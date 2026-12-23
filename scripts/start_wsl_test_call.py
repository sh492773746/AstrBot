"""Host a bounded passwordless WSL call without invitations.

The CLI is fixed to the test group. The authenticated dashboard passes an
explicit tenant binding and an optional isolated browser canvas.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import re
import time
from pathlib import Path

import aiohttp
from playwright.async_api import async_playwright

from astrbot.builtin_stars.wangshangliao_moderation.call_state import CallLease
from astrbot.core.platform.sources.wangshangliao.business import BusinessError
from astrbot.core.platform.sources.wangshangliao.business_http import _exchange_business
from astrbot.core.platform.sources.wangshangliao.wire import ProtocolError
from scripts.check_wsl_test_call import (
    GROUP,
    RTC_SHA256,
    Room,
    room_state,
    test_client,
    verify_host,
)

SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
ORIGIN = "https://wsl-test.invalid"


def valid_ticket(value) -> bool:
    """Accept only nonempty, bounded printable provider tickets."""
    return isinstance(value, str) and bool(re.fullmatch(r"[!-~]{1,8192}", value))


async def roomkit(
    client, self_id, guard, ticket, *, room=None, group=GROUP, screen=None
):
    """Call only the official RoomKit login or this test room's host admission.

    Args:
        client: The scoped desktop client.
        self_id: Verified transport identity.
        guard: Check the fixed account, group and deadline before submission.
        ticket: Dedicated application-issued RoomKit credential, never the IM login.
        room: Independently checked, newly created native room for admission.
        group: Exact selected business group.
        screen: Optional sub-video stream registration or release.

    Returns:
        Only a one-use RTC admission on entry, otherwise None.

    Raises:
        ProtocolError: On an unrelated operation, rejected or ambiguous response.
    """
    app, device = client.deployment.app_key, client.deployment.device_id
    if (
        not SAFE_ID.fullmatch(app)
        or not SAFE_ID.fullmatch(device)
        or not valid_ticket(ticket)
    ):
        raise ProtocolError("call_identity_invalid")
    path, body, send, extra = "/v1/login", None, client.http.post, {}
    if not re.fullmatch(r"[1-9][0-9]{0,9}", group) or not self_id.isdecimal():
        raise ProtocolError("call_identity_invalid")
    if screen is not None and (type(screen) is not bool or room is None):
        raise ProtocolError("call_screen_invalid")
    if room is not None:
        if room.status != "own_room" or room.creator != self_id or not room.archive:
            raise ProtocolError("call_owner_unverified")
        path = f"/v2/rooms/{group}/entry"
        body = {"userName": self_id, "role": "host", "password": ""}
        if screen is not None:
            path = f"/v1/rooms/{group}/members/{self_id}/streams/subVideo"
            body = {"value": int(screen)}
            send = client.http.put if screen else client.http.delete
            extra = {"X-Operation-Number": "0" if screen else "1"}
    guard()
    async with send(
        f"https://roomkit.netease.im/scene/apps/{app}{path}",
        json=body,
        headers={
            "AppKey": app,
            "ClientType": "web",
            "User": self_id,
            "DeviceId": device,
            "VersionCode": "1.31.5",
            "RoomKitVer": "1.31.5",
            "Token": ticket,
            "Content-Type": "application/json",
            "Accept": "application/json",
            **extra,
        },
        allow_redirects=False,
        timeout=aiohttp.ClientTimeout(total=8),
    ) as response:
        if response.status != 200:
            raise ProtocolError("roomkit_http_rejected")
        raw = bytearray()
        async for part in response.content.iter_chunked(16384):
            raw.extend(part)
            if len(raw) > 1024 * 1024:
                raise ProtocolError("roomkit_response_invalid")
        result = json.loads(raw)
    if type(result.get("code")) is not int or result["code"] != 0:
        raise ProtocolError("roomkit_rejected")
    if screen is not None:
        return None
    data = result["data"]
    if room is None:
        if data.get("userUuid") != self_id or data.get("imKey") != app:
            raise ProtocolError("roomkit_identity_mismatch")
        return None
    current, member = data["room"], data["member"]
    uid = str(member.get("rtcUid"))
    if (
        current.get("roomUuid") != group
        or current.get("roomArchiveId") != room.archive
        or member.get("userUuid") != self_id
        or member.get("role") != "host"
        or not re.fullmatch(r"[1-9][0-9]{0,15}", uid)
        or int(uid) >= 2**53
        or not SAFE_ID.fullmatch(member.get("rtcKey", ""))
        or not valid_ticket(member.get("rtcToken"))
        or member["rtcToken"] == ticket
    ):
        raise ProtocolError("roomkit_entry_mismatch")
    return {
        "channel": group,
        "uid": int(uid),
        "appKey": member["rtcKey"],
        "token": member["rtcToken"],
    }


async def authorize_host(client, self_id, guard):
    """Prepare a separate RoomKit identity using the desktop client's RTC binding.

    Args:
        client: Configured desktop business client.
        self_id: Live verified NIM account.
        guard: Single test scope guard.

    Returns:
        The application-bound RoomKit credential for this operation in memory.

    Raises:
        ProtocolError: When the separate call identity cannot be verified.
    """
    params = {}

    def authorize():
        guard()
        params.update(
            nimDeviceId=client.deployment.device_id,
            uid=client.fields[3],
            loginToken=client.jwt,
        )

    try:
        issued = await client.request(
            "/v1/user/get-nim-token", params, authorize=authorize
        )
    finally:
        params.clear()
    ticket = issued.pop("staticNimToken", None)
    if (
        not valid_ticket(ticket)
        or not valid_ticket(issued.get("nimToken"))
        or ticket == issued["nimToken"]
        or issued.get("kind", "NIM_LOGIN_KIND_CALLBACK") != "NIM_LOGIN_KIND_CALLBACK"
    ):
        raise ProtocolError("call_identity_unavailable")
    issued.clear()
    result = await _exchange_business(
        client, "/v1/rtc/bind_live_user", {"nimToken": ticket}, authorize=guard
    )
    if result not in (None, {}):
        raise ProtocolError("call_binding_unverified")
    await roomkit(client, self_id, guard, ticket)
    return ticket


async def screen_owner(client, room, guard):
    """Return only a verified screen owner, never assume an ambiguous reply is free."""
    data = await _exchange_business(
        client,
        "/v1/rtc/get_live_room_screen_share",
        {"roomArchiveId": room.archive},
        authorize=guard,
    )
    guard()
    if data == {} or isinstance(data, dict) and str(data.get("nid")) in {"", "0"}:
        return ""
    if isinstance(data, dict) and re.fullmatch(
        r"[1-9][0-9]{0,9}", str(data.get("nid"))
    ):
        return str(data["nid"])
    raise ProtocolError("call_screen_unverified")


async def sample_screen(page, report):
    """Distinguish a live canvas from a screen actually sending video.

    Args:
        page: The isolated browser hosting this call.
        report: Sanitized lease report, including the previous sample if any.
    """
    previous = report.pop("screen_stats", None)
    report["sharing"] = False
    try:
        raw = await asyncio.wait_for(page.evaluate("hostCall.stats()"), 2)
    except Exception:
        # A stats timeout is not a request to republish or end the room.
        return
    if not isinstance(raw, dict):
        return
    sample = {}
    for key in ("draws", "bytes", "width", "height", "fps", "kbps"):
        value = raw.get(key)
        if type(value) not in (int, float) or not 0 <= value < 2**53:
            return
        sample[key] = (
            math.floor(value) if key not in {"fps", "kbps"} else round(value, 2)
        )
    report["screen_stats"] = sample
    report["sharing"] = (
        previous is not None
        and sample["draws"] > previous["draws"]
        and sample["bytes"] > previous["bytes"]
        and all(sample[k] > 0 for k in ("width", "height", "fps", "kbps"))
    )


async def run_host(
    client, self_id, binding, check, page, *, seconds=210, lease=None, group=GROUP
):
    """Start one test call, verify two independent layers and leave after the window.

    Args:
        client: Scoped application client.
        self_id: Bot's native identity.
        binding: Original test-group binding.
        check: Verify the original scope.
        page: Isolated, preflighted NERTC tab.
        seconds: Connected duration in seconds.
        lease: Explicit timed host request; dissolve this room even with peers at expiry.
        group: Exact group verified in the client scope.

    Returns:
        Sanitized status and cleanup evidence only.
    """
    report = {
        "group": group,
        "status": "preflight",
        "created": False,
        "joined": False,
        "cleanup": "not_needed",
    }
    created = ticket = None
    screen = getattr(lease, "screen", "none")
    registered = stream_attempted = False
    if (
        screen not in {"none", "clock", "countdown", "webpage"}
        or getattr(lease, "group", group) != group
    ):
        raise ValueError("Invalid call selection")
    if type(seconds) is not int or not 0 <= seconds <= (3600 if lease else 210):
        raise ValueError("Invalid call duration")
    deadline = time.monotonic() + (90 if lease else 275)

    def guard():
        check()
        if time.monotonic() >= deadline or client.security_required or not client.jwt:
            raise ProtocolError("call_revoked")

    async def observe():
        return await room_state(client, self_id, guard, group=group)

    try:
        await verify_host(client, self_id, binding, guard, group=group)
        if (await observe()).status != "inactive":
            report["status"] = "busy"
            return report
        report["status"] = "host_authorization_unconfirmed"
        ticket = await authorize_host(client, self_id, guard)
        await verify_host(client, self_id, binding, guard, group=group)
        if (await observe()).status != "inactive":
            report["status"] = "busy"
            return report
        report.update(status="create_unknown", created=None, cleanup="unconfirmed")
        raw = await _exchange_business(
            client,
            "/v1/rtc/new_live_room",
            {"gid": int(group), "pwd": ""},
            authorize=guard,
        )
        candidate = await observe()
        if (
            candidate.status != "own_room"
            or not isinstance(raw, dict)
            or str(raw.get("gid", group)) != group
            or str(raw.get("roomUuid")) != group
            or raw.get("roomArchiveId") != candidate.archive
            or str(raw.get("createNid")) != self_id
            or raw.get("pwd") not in (None, "")
        ):
            return report
        created = candidate
        report.update(created=True, status="admission_unconfirmed")
        media = await roomkit(client, self_id, guard, ticket, room=created, group=group)
        if screen == "none":
            ticket = None
        if await observe() != created:
            report["status"] = "room_changed"
            return report
        report["status"] = "rtc_unconfirmed"
        try:
            connected = await asyncio.wait_for(
                page.evaluate("m => hostCall.join(m)", media), 25
            )
        finally:
            media.clear()
        if (
            connected is not True
            or await observe() != created
            or (await asyncio.wait_for(page.evaluate("hostCall.state()"), 5)).get(
                "active"
            )
            is not True
        ):
            return report
        started = int(time.time())
        until = time.monotonic() + seconds
        if lease:
            deadline = until + 75
        if screen != "none":
            report["status"] = "screen_unconfirmed"
            if await screen_owner(client, created, guard):
                report["status"] = "screen_busy"
                return report
            await _exchange_business(
                client,
                "/v1/rtc/start_live_room_screen_share",
                {"roomArchiveId": created.archive},
                authorize=guard,
            )
            if (
                await observe() != created
                or await screen_owner(client, created, guard) != self_id
            ):
                return report
            registered = True
            stream_attempted = True
            sharing = await asyncio.wait_for(
                page.evaluate(
                    "s => hostCall.share(s)",
                    {
                        "mode": screen,
                        "until": (started + seconds) * 1000,
                        "duration": seconds,
                    },
                ),
                12,
            )
            if (
                sharing is not True
                or await observe() != created
                or await screen_owner(client, created, guard) != self_id
            ):
                return report
            await roomkit(
                client, self_id, guard, ticket, room=created, group=group, screen=True
            )
            state = await asyncio.wait_for(page.evaluate("hostCall.state()"), 5)
            if state.get("sharing") is not True or state.get("active") is not True:
                return report
            await sample_screen(page, report)
        report.update(
            status="connected",
            joined=True,
            started_at=started,
            ends_at=started + seconds,
        )
        if lease:
            lease.publish(report)
        else:
            until = min(deadline - 10, until)
        print(json.dumps(report), flush=True)
        check_room_at = time.monotonic() + (6 if registered else 15)
        missed = 0
        while time.monotonic() < until:
            await asyncio.sleep(min(2, until - time.monotonic()))
            guard()
            if lease and lease.stopping():
                report["status"] = "stopped"
                return report
            state = await asyncio.wait_for(page.evaluate("hostCall.state()"), 5)
            report["peer_observed"] = state.get("peer") is True
            if state["active"] is not True:
                report["status"] = "disconnected"
                return report
            if registered and state.get("sharing") is not True:
                report["status"] = "screen_interrupted"
                return report
            if check_room_at <= time.monotonic() < until - 8:
                try:
                    latest = await observe()
                    if latest != created:
                        report["status"] = "room_changed"
                        return report
                    if (
                        registered
                        and await screen_owner(client, created, guard) != self_id
                    ):
                        report["status"] = "screen_interrupted"
                        return report
                except (TimeoutError, aiohttp.ClientError, BusinessError) as exc:
                    if (
                        isinstance(exc, BusinessError)
                        and str(exc) != "transport_timeout"
                    ):
                        raise
                    missed += 1
                    if missed > 1:
                        raise
                    if registered:
                        report["sharing"] = False
                else:
                    missed = 0
                    if registered:
                        await sample_screen(page, report)
                if lease:
                    lease.publish(report)
                check_room_at = time.monotonic() + 15
        report["status"] = "test_elapsed"
    except BusinessError as exc:
        if type(exc.number) is int:
            report["provider_code"] = exc.number
    except ProtocolError as exc:
        if str(exc) in {
            "call_identity_unavailable",
            "call_identity_invalid",
            "call_binding_unverified",
            "roomkit_rejected",
            "roomkit_identity_mismatch",
            "roomkit_http_rejected",
            "roomkit_entry_mismatch",
            "call_revoked",
        }:
            report["reason"] = str(exc)
    except Exception:
        pass
    finally:
        if created:
            if report["status"] == "connected":
                report["status"] = "interrupted"
            dissolve = lease is not None
            peer_unknown = True
            if registered:
                report["sharing"] = False
                try:
                    if (
                        await observe() == created
                        and await screen_owner(client, created, guard) == self_id
                    ):
                        if stream_attempted:
                            await roomkit(
                                client,
                                self_id,
                                guard,
                                ticket,
                                room=created,
                                group=group,
                                screen=False,
                            )
                        if (
                            await observe() == created
                            and await screen_owner(client, created, guard) == self_id
                        ):
                            await _exchange_business(
                                client,
                                "/v1/rtc/close_live_room_screen_share",
                                {"roomArchiveId": created.archive, "nid": self_id},
                                authorize=guard,
                            )
                except Exception:
                    report["reason"] = "screen_release_unconfirmed"
            try:
                state = await asyncio.wait_for(page.evaluate("hostCall.state()"), 4)
                report["peer_observed"] = state.get("peer") is True
                await asyncio.wait_for(page.evaluate("hostCall.leave()"), 5)
                state = await asyncio.wait_for(page.evaluate("hostCall.state()"), 4)
                report["peer_observed"] |= state.get("peer") is True
                peer_unknown = state.get("peer") is not False or report["peer_observed"]
            except Exception:
                pass
            try:
                latest = await observe()
                if latest == Room("inactive"):
                    report["cleanup"] = "inactive"
                elif latest != created or (peer_unknown and not dissolve):
                    report["cleanup"] = "left_only"
                else:
                    await _exchange_business(
                        client,
                        "/v1/rtc/close_live_room",
                        {"gid": int(group), "roomArchiveId": created.archive},
                        authorize=guard,
                    )
                    if (await observe()).status == "inactive":
                        report["cleanup"] = "inactive"
            except Exception:
                report["cleanup"] = "unconfirmed"
    return report


async def main(sdk_path: Path, lease=None, *, scope=None) -> dict:
    """Start a clean server browser without granting any capture permissions."""
    group = scope.group if scope else GROUP
    sdk = sdk_path.read_bytes()
    if hashlib.sha256(sdk).hexdigest() != RTC_SHA256:
        raise ProtocolError("rtc_version_unverified")
    script = Path(__file__).with_name("wsl_test_host.js").read_text(encoding="utf-8")
    async with async_playwright() as driver:
        browser = await driver.chromium.launch(channel="chromium")
        try:
            ctx = await browser.new_context(service_workers="block", permissions=[])
            page = await ctx.new_page()
            await page.route(
                f"{ORIGIN}/",
                lambda route: route.fulfill(
                    body="<title>WSL test call</title>",
                    content_type="text/html",
                    headers={
                        "Permissions-Policy": "camera=(), microphone=(), display-capture=()"
                    },
                ),
            )
            await page.goto(ORIGIN)
            await page.add_script_tag(content=sdk.decode())
            if await page.evaluate(script, group) is not True:
                raise ProtocolError("sdk_unavailable")
            async with test_client(scope) as scoped:
                return await run_host(
                    *scoped,
                    page,
                    seconds=lease.seconds if lease else 210,
                    lease=lease,
                    group=group,
                )
        finally:
            await browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-1459282", action="store_true")
    parser.add_argument("--group")
    parser.add_argument("--team")
    parser.add_argument("--epoch", type=int)
    parser.add_argument("--version", type=int)
    parser.add_argument("--run-id")
    parser.add_argument("--minutes", type=int, choices=range(1, 61), metavar="1..60")
    parser.add_argument(
        "--screen", choices=("none", "clock", "countdown", "webpage"), default="none"
    )
    parser.add_argument("sdk", type=Path)
    args = parser.parse_args()
    try:
        if args.start_1459282:
            if (
                any((args.group, args.team, args.epoch, args.version, args.run_id))
                or args.screen != "none"
            ):
                raise ProtocolError("call_scope_invalid")
            group, scope = GROUP, None
        else:
            if (
                not all((args.group, args.team))
                or args.epoch is None
                or args.version is None
                or not args.run_id
            ):
                raise ProtocolError("call_scope_invalid")
            group = args.group
            from scripts.check_wsl_test_call import HostScope

            scope = HostScope(group, args.team, args.epoch, args.version)
        with CallLease(
            group,
            args.minutes * 60 if args.minutes else 210,
            args.screen,
            run_id=args.run_id,
        ).claim() as lease:
            result = asyncio.run(main(args.sdk, lease, scope=scope))
            lease.publish(result)
    except Exception as exc:
        error = {"error_type": type(exc).__name__}
        if isinstance(exc, ProtocolError) and re.fullmatch(
            r"[a-z0-9_]{1,64}", str(exc)
        ):
            error["reason"] = str(exc)
        if isinstance(exc, BusinessError) and type(exc.number) is int:
            error["provider_code"] = exc.number
        print(json.dumps({"status": "worker_failed", **error}), flush=True)
        raise SystemExit(
            "Test attempt unavailable or unconfirmed. Do not retry."
        ) from None
    print(json.dumps(result), flush=True)
    if not result["joined"] or result["cleanup"] == "unconfirmed":
        raise SystemExit(1)
