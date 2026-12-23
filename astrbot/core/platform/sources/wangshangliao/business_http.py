"""Shared signed HTTP exchange for reviewed native and plugin operations."""

import asyncio
import inspect
import json
import struct
import time
from contextlib import AsyncExitStack, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import aiohttp
import nacl.bindings
from nacl.signing import SigningKey

from . import wire
from .business import SECURITY_ERRORS, BusinessError

DIRECTORY_ROUTES = frozenset(
    {
        "/v1/group/get-group-list",
        "/v1/group/get-group-members",
        "/v1/group/get-group-apply-list",
        "/v1/group/get-apply-logs",
    }
)
DIRECTORY_HTTP_SECONDS = 4.0
DIRECTORY_WAIT_SECONDS = 4.0
MUTE_LOOKUP_SECONDS = 8.0
_mute_deadline = ContextVar("wsl_mute_deadline", default=None)


@contextmanager
def mute_lookup_window():
    """Share one lookup budget across a command and its native mute action.

    Yields:
        Control without cancelling local transactions or submitted mutations.
    """
    task = asyncio.current_task()
    previous = _mute_deadline.get()
    if previous is not None and previous[0] is task:
        yield
        return
    deadline = asyncio.get_running_loop().time() + MUTE_LOOKUP_SECONDS
    token = _mute_deadline.set((task, deadline))
    try:
        yield
    finally:
        _mute_deadline.reset(token)


def lookup_seconds(limit: float) -> float:
    """Bound a blocking read; background jobs must not inherit a command deadline.

    Args:
        limit: Local maximum wait in seconds.

    Returns:
        Remaining time allowed for this read or queue admission.

    Raises:
        BusinessError: If the caller already exhausted its lookup window.
    """
    window = _mute_deadline.get()
    if window is None or window[0] is not asyncio.current_task():
        return limit
    remaining = window[1] - asyncio.get_running_loop().time()
    if remaining <= 0:
        raise BusinessError("moderation_lookup_timeout")
    return min(limit, remaining)


def _directory_reason(message: object) -> str:
    """Classify roster refusals without retaining free-form provider text."""
    if not isinstance(message, str):
        return "unspecified"
    for reason, markers in (
        ("group_missing", ("群不存在", "群聊不存在", "群组不存在")),
        ("group_dissolved", ("群已解散", "群聊已解散", "群组已解散")),
        (
            "group_restricted",
            (
                "群已被封",
                "群聊被封",
                "群组被封",
                "已封禁",
                "被封禁",
                "已被禁用",
                "已被限制",
                "群状态异常",
            ),
        ),
        (
            "membership_required",
            (
                "不在群",
                "不在该群",
                "不是群成员",
                "不是该群成员",
                "已退群",
                "已退出该群",
                "未加入该群",
                "非群成员",
            ),
        ),
        (
            "permission_denied",
            (
                "无权限",
                "没有权限",
                "权限不足",
                "无权查看",
                "禁止查看",
                "仅群主",
                "仅管理员",
            ),
        ),
        ("rate_limited", ("频繁", "请求过多", "访问次数过多")),
        ("temporary", ("系统繁忙", "服务繁忙", "稍后重试", "稍后再试", "服务超时")),
    ):
        if any(marker in message[:256] for marker in markers):
            return reason
    return "unspecified"


async def request_business(client, route, params, exchange=None, *, authorize=None):
    """Use an existing authenticated session without creating another login.

    Args:
        client: Native business client owning the shared HTTP lock and credentials.
        route: Fixed reviewed business route.
        params: Operation-specific JSON object.
        exchange: Sealed login exchange, only for login.
        authorize: Optional account/lifecycle guard checked after lock admission.

    Returns:
        Validated provider data, without exposing authentication material.

    Raises:
        BusinessError: On expiry, rejection, transport or malformed response.
    """
    allowed = {
        "/v1/user/login",
        "/v1/user/get-change-device-verify",
        "/v1/verify/sms-anon",
        "/v1/user/RefreshToken",
        "/v1/user/get-nim-token",
        "/v1/user/get_safe_code",
        "/v1/user/verify_safe_code",
        "/v1/group/get-group-list",
        "/v1/group/get-group-members",
        "/v1/group/get-group-apply-list",
        "/v1/group/get-apply-logs",
        "/v1/group/set-member-mute",
        "/v1/group/set-member-nickname",
        "/v1/group/remove-group-member",
        "/v1/group/member-mute-cancel",
        "/v1/group/set-group-mute",
        "/v1/group/add-notice",
        "/v1/group/notice-list",
        "/v1/group/leave-group",
    }
    if route not in allowed:
        raise BusinessError("unsupported_route")
    if route == "/v1/user/verify_safe_code" and (
        client.protocol_version not in {"3.7.3", "2.8.3"}
        or not client.security_required
        or set(params) != {"code"}
        or not isinstance(params["code"], str)
        or len(params["code"]) != 6
        or not params["code"].isascii()
        or not params["code"].isdigit()
    ):
        raise BusinessError("security_code_input")
    submission = {"started": False, "rejected": False}
    try:
        return await _exchange_business(
            client, route, params, exchange, authorize=authorize, submission=submission
        )
    except BaseException as exc:
        # Only this request's pre-IO failures are definitive non-submissions.
        exc.submitted = submission["started"]
        exc.provider_rejected = submission["rejected"]
        raise


async def _exchange_business(
    client, route, params, exchange=None, *, authorize=None, submission=None
):
    """Perform signed IO after a caller has validated its fixed operation scope.

    Args:
        client: Credential-owning business client.
        route: Fixed route already checked by the production or offline-test caller.
        params: Validated operation-specific parameters.
        exchange: Login-only sealed exchange.
        authorize: Synchronous or asynchronous identity and lifecycle guard.
        submission: Internal request-local submission evidence.

    Returns:
        Validated provider data.

    Raises:
        BusinessError: On rejection, malformed responses or transport uncertainty.
    """
    anonymous = {
        "/v1/user/login",
        "/v1/user/get-change-device-verify",
        "/v1/verify/sms-anon",
    }
    response_limit = {
        "/v1/group/get-apply-logs": wire.INVITATION_LOG_LIMIT,
        "/v1/group/get-group-members": wire.MEMBER_DIRECTORY_LIMIT,
    }.get(route, wire.LIMIT)
    task = asyncio.current_task()
    # An async authorization callback may refresh the roster through this client.
    # Only that same task may reuse the lock; unrelated requests still serialize.
    reentrant = getattr(client, "_authorization_task", None) is task
    directory = route in DIRECTORY_ROUTES
    mute = route == "/v1/group/set-member-mute"
    window = _mute_deadline.get()
    urgent = mute or (window is not None and window[0] is task)
    diagnostics = getattr(client, "diagnostics", None)
    waiting = time.monotonic()
    async with AsyncExitStack() as locks:
        if not reentrant:
            try:
                # Admit at most one routine reader ahead of a waiting mute.
                # Never reacquire either lock during final authorization.
                if directory or mute:
                    async with asyncio.timeout(lookup_seconds(DIRECTORY_WAIT_SECONDS)):
                        if directory and not urgent:
                            await locks.enter_async_context(client.directory_gate)
                        await locks.enter_async_context(client.lock)
                else:
                    await locks.enter_async_context(client.lock)
            except TimeoutError:
                raise BusinessError("business_queue_timeout") from None
            finally:
                if diagnostics is not None:
                    diagnostics.observe(
                        "business_lock_wait", time.monotonic() - waiting
                    )
        if authorize is not None:
            previous = getattr(client, "_authorization_task", None)
            client._authorization_task = task
            checking = time.monotonic()
            try:
                checked = authorize()
                if inspect.isawaitable(checked):
                    await checked
            finally:
                client._authorization_task = previous
                if mute and diagnostics is not None:
                    diagnostics.observe(
                        "mute_authorization", time.monotonic() - checking
                    )
        if not client.jwt and route not in anonymous:
            raise BusinessError("reauth_required", 401)
        if route == "/v1/user/verify_safe_code" and not client.security_required:
            raise BusinessError("security_code_input")
        if client.protocol_version == "2.8.3" and route in {
            "/v1/user/login",
            "/v1/user/get-nim-token",
        }:
            # Verified official 2.8.4 release; the desktop wire version is unchanged.
            params = {
                **params,
                "client": {
                    "kind": "CLIENT_KIND_DESKTOP_MAC_X64",
                    "version": "2.8.4",
                    "v1": "7579ca83a1c636de85d622fccbcc5a0f49e9a4acb06f969a3a29e851e5d86e54",
                    "v2": "34251676bf6ecfacb4a14365b14e5e5690d4b818f06c71a088b2847225ec6cef",
                },
            }
            if route == "/v1/user/login":
                params["version"] = "2.8.4"
        now = time.time_ns()
        current = getattr(client, "protocol_version", "3.7.1") == "3.7.3"
        request_id = max(now // 1_000_000 if current else now, client.last_request + 1)
        client.last_request = request_id
        plain = json.dumps(params, ensure_ascii=False, separators=(",", ":")).encode()
        version = 1703240058615 if current else 0x019C411FDEAF
        body = wire.seal_business(
            client.deployment.key("body_key"),
            request_id,
            plain,
            client.fields[0],
            version=version,
        )
        fields = list(client.fields)
        if current:
            fields[1:3] = [3, 1]
            fields[10:12], fields[13] = [0, 0], 0
        digest, aad = wire.binding(request_id, plain, fields[0], version=version)
        fields[5:8] = [request_id, len(plain), digest]
        fields[9], fields[12] = now // 1_000_000_000, 1
        fields[8] = (
            int.from_bytes(
                nacl.bindings.crypto_shorthash_siphash24(
                    struct.pack("<QQQ", fields[0], request_id, fields[9]), client.mac
                ),
                "little",
            )
            if client.mac and (not current or fields[3] > 0)
            else 0
        )
        metadata = wire.metadata(fields)
        signer = SigningKey(client.deployment.key("signing_seed"))
        headers = {
            k: v
            for k, v in client.deployment.headers.items()
            if k in {"x-version", "x-device", "accept", "content-type"}
        }
        if current:
            headers.update(
                {"x-version": "1.1703240058615.0", "x-device": "3", "x-client": "2"}
            )
        elif client.protocol_version == "2.8.3":
            # Published desktop 2.8.3 uses the legacy signed envelope, not Android's.
            headers.update(
                {"x-version": "1.1770619133615.0", "x-device": "1", "x-client": "11"}
            )
        headers.update(
            {
                "x-request": wire.b64(metadata),
                "x-seed": wire.b64(bytes(signer.verify_key)),
                "x-hash": wire.b64(signer.sign(metadata).signature),
                "x-trace-id": f"{fields[0]}.{request_id}",
            }
        )
        if client.jwt:
            headers.update(
                {
                    "x-id": str(fields[3]),
                    "x-token": str(fields[3]),
                    "x-jwt": client.jwt,
                }
            )
        if exchange:
            headers["x-context"] = wire.b64(exchange)
        # Do not let a lookup deadline abort a mutation already on the wire.
        timeout = (
            aiohttp.ClientTimeout(total=lookup_seconds(DIRECTORY_HTTP_SECONDS))
            if directory
            else aiohttp.ClientTimeout(total=20, connect=3 if mute else None)
        )
        started = time.monotonic()
        try:
            if submission is not None:
                submission["started"] = True
            async with client.http.post(
                client.deployment.origin.rstrip("/") + route,
                headers=headers,
                data=body,
                allow_redirects=False,
                timeout=timeout,
            ) as response:
                # Submission and reviewed rejection are independent evidence.
                if submission is not None and response.status in {401, 403, 429}:
                    submission["rejected"] = True
                if response.status == 401:
                    client.jwt, client.mac = "", b""
                    client.auth_error = "reauth_required"
                    raise BusinessError("reauth_required", 401)
                if response.status == 429:
                    retry_after = 30.0
                    value = response.headers.get("Retry-After", "")
                    try:
                        retry_after = float(value)
                    except ValueError:
                        try:
                            retry_after = (
                                parsedate_to_datetime(value)
                                - datetime.now(timezone.utc)
                            ).total_seconds()
                        except (ValueError, TypeError, OverflowError):
                            pass
                    raise BusinessError(
                        "rate_limited", 429, max(1, min(retry_after, 86400))
                    )
                if response.status != 200:
                    raise BusinessError("http_rejected", response.status)
                rotated = response.headers.get("x-set-jwt", "")
                chunks = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    chunks.extend(chunk)
                    if len(chunks) > response_limit + 4096:
                        raise BusinessError("response_limit")
            decoded = (
                bytes(chunks)
                if chunks.startswith(b'{"')
                else wire.open_business(
                    client.deployment.key("body_key"),
                    aad,
                    bytes(chunks),
                    limit=response_limit,
                )
            )
            if len(decoded) > response_limit:
                raise BusinessError("response_limit")
            value = json.loads(decoded)
            if type(value.get("code")) is not int:
                raise BusinessError("response_shape")
            if value["code"] != 0:
                if route == "/v1/group/set-member-mute" and value["code"] == 1021:
                    if submission is not None:
                        submission["rejected"] = True
                    # Preserve the refusal without guessing why this member failed.
                    raise BusinessError("member_mute_rejected", 1021)
                if submission is not None and (
                    value["code"] in {401, 403, 429} or value["code"] in SECURITY_ERRORS
                ):
                    submission["rejected"] = True
                if value["code"] == 401:
                    client.jwt, client.mac = "", b""
                    client.auth_error = "reauth_required"
                    raise BusinessError("reauth_required", 401)
                if value["code"] == 429:
                    raise BusinessError("rate_limited", 429, 30)
                if value["code"] == 1200:
                    if submission is not None:
                        submission["rejected"] = True
                    # Only classify explicit upgrade instructions. Never echo the response.
                    message = value.get("msg")
                    if isinstance(message, str) and any(
                        marker in message[:256]
                        for marker in (
                            "版本过低",
                            "版本太低",
                            "版本已过期",
                            "请升级",
                            "请更新至",
                            "请更新客户端",
                            "更新到最新",
                            "升级至最新",
                            "升级到最新",
                            "客户端需要升级",
                        )
                    ):
                        raise BusinessError("client_upgrade_required", 1200)
                    raise BusinessError("client_check_failed", 1200)
                if value["code"] in SECURITY_ERRORS:
                    raise BusinessError(SECURITY_ERRORS[value["code"]], value["code"])
                if route == "/v1/user/login" and value["code"] == 1001:
                    # DEFAULT_CODE does not establish a password error or ban.
                    raise BusinessError("login_rejected_unspecified", 1001)
                if route == "/v1/group/get-group-members" and value["code"] == 1001:
                    raise BusinessError(
                        "business_rejected",
                        1001,
                        directory_reason=_directory_reason(value.get("msg")),
                    )
                feedback = {
                    "账号或密码错误": "invalid_credentials",
                    "密码错误": "invalid_credentials",
                    "验证码错误": "invalid_sms",
                    "短信验证码错误": "invalid_sms",
                    "验证码已过期": "sms_expired",
                }
                raise BusinessError(
                    "phone_not_found"
                    if value["code"] == 1039
                    else feedback.get(value.get("msg"), "business_rejected"),
                    value["code"],
                )
            if route == "/v1/user/verify_safe_code":
                # The official SDK gives x-set-jwt precedence, but rotation is
                # optional. The success code is the verification receipt.
                returned = value.get("data")
                if returned is None:
                    returned = {}
                token = (
                    rotated
                    if rotated
                    else returned.get("jwtToken", "")
                    if isinstance(returned, dict)
                    else None
                )
                if (
                    not isinstance(returned, dict)
                    or not isinstance(token, str)
                    or len(token) > 8192
                    or not token.isascii()
                    or any(c.isspace() for c in token)
                    or not client.jwt
                    or not client.security_required
                ):
                    raise BusinessError("security_rotation_missing")
                if token:
                    client.jwt = token
                client.security_required = False
            if current and client.jwt:
                client.fields[4] = (client.fields[4] + 1) & 0x7FFFFFFF
            # The desktop call binding and close ACKs may consist of code 0 only.
            if route in {"/v1/rtc/bind_live_user", "/v1/rtc/close_live_room"}:
                return value.get("data")
            # Once accepted, a mutation receipt remains evidence after revocation.
            return returned if route == "/v1/user/verify_safe_code" else value["data"]
        except BusinessError:
            raise
        except wire.ProtocolError as exc:
            raise BusinessError(str(exc)) from None
        except asyncio.TimeoutError:
            raise BusinessError("transport_timeout") from None
        except aiohttp.ClientError:
            raise BusinessError("transport") from None
        except Exception:
            raise BusinessError("response_invalid") from None
        finally:
            if diagnostics is not None:
                elapsed = time.monotonic() - started
                diagnostics.observe("business_http", elapsed)
                if route == "/v1/group/set-member-mute":
                    diagnostics.observe("mute_http", elapsed)
