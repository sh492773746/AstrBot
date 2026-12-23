"""Authenticated dashboard controls for finite, verified group calls."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from astrbot.core.platform.sources.wangshangliao.database import account_guard
from astrbot.core.platform.sources.wangshangliao.identity import account_nickname
from astrbot.core.utils.astrbot_path import get_astrbot_root

from .call_state import CallLease, call_directory

BOT = "43506527"
TEST_INSTANCE = "wangshangliao_f79c5b81"
ACTIVE = {"starting", "connected"}
SCREEN_MODES = {"none", "clock", "countdown", "webpage"}


@dataclass(frozen=True)
class Preview:
    """Bind a single-use confirmation to the visible dashboard selection."""

    actor: str
    bot: str
    group: str
    seconds: int
    screen: str
    expires: float
    label: str


class GroupCallControl:
    """Launch and observe one fixed-account call using the pinned web SDK."""

    def __init__(self, page):
        self.page = page
        self.lock = asyncio.Lock()
        self.previews: dict[str, Preview] = {}
        self.workers: dict[str, asyncio.subprocess.Process] = {}
        self.reapers: set[asyncio.Task] = set()

    @staticmethod
    def _status():
        try:
            raw = (call_directory() / "status.json").read_text(encoding="utf-8")
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def status(self, group: str) -> dict:
        """Return only the selected group's call state and countdown."""
        row = self._status()
        current = row if row.get("group") == group else {}
        if row.get("status") in ACTIVE:
            current = row
        age = time.time() - current.get("updated_at", 0)
        state = current.get("status", "inactive")
        if state in ACTIVE and age > 45:
            state = "unconfirmed"
        return {
            "group_id": group,
            "active_group_id": current.get("group", ""),
            "state": state,
            "seconds": current.get("seconds", 0),
            "screen": current.get("screen", "none"),
            "started_at": current.get("started_at"),
            "ends_at": current.get("ends_at"),
            "remaining_seconds": max(0, int(current["ends_at"] - time.time()))
            if isinstance(current.get("ends_at"), (int, float))
            else 0,
            "sharing": state == "connected" and current.get("sharing") is True,
            "cleanup": current.get("cleanup", ""),
            "peer_observed": current.get("peer_observed", False),
            "run_id": current.get("run_id", ""),
        }

    def _plugin_account(self, bot: str):
        """Return the fixed, live production account without selecting a group."""
        if bot != TEST_INSTANCE:
            raise ValueError("请选择小满机器人已开通的群。")
        service = getattr(self.page.plugin, "open_service", None)
        if not service or not service.integrated or not service.active:
            raise ValueError("旺商聊群管服务未运行。")
        if service.settings.get("paused") or service.capacity_paused:
            raise ValueError("群管服务已暂停。")
        adapter = self.page._adapter(bot)
        if (
            adapter is None
            or str(adapter.account) != BOT
            or adapter.connection_state != "online"
            or adapter.config.get("enable") is False
        ):
            raise ValueError("小满当前未在线。")
        return service, adapter

    def _plugin_service(self, bot: str, group: str):
        """Verify the one production robot and its current management tenant."""
        if not isinstance(group, str) or not group.isascii() or not group.isdecimal():
            raise ValueError("请选择小满机器人已开通的群。")
        service, adapter = self._plugin_account(bot)
        tenant = service.tenants.get((BOT, group))
        if (
            not tenant
            or not tenant.get("present")
            or not tenant.get("active")
            or tenant.get("paused")
            or tenant.get("admission", "legacy") not in {"legacy", "verified"}
            or tenant.get("native_role") not in {"GROUP_ROLE_ADMIN", "GROUP_ROLE_OWNER"}
        ):
            raise ValueError("小满不是该群有效管理员，或群授权已暂停。")
        return service, tenant, adapter

    async def _preflight(self, bot: str, group: str) -> tuple[str, str]:
        """Recheck durable scope and actual native group permission."""
        from scripts.check_wsl_test_call import HostScope, room_state, verify_host

        service, tenant, adapter = self._plugin_service(bot, group)
        scope = HostScope(
            group,
            tenant["team"],
            tenant["epoch"],
            tenant["version"],
        )
        native_guard = account_guard(adapter)

        def guard():
            native_guard()
            latest = service.tenants.get((BOT, group))
            if (
                not self.page.active
                or latest != tenant
                or service.settings.get("paused")
                or service.capacity_paused
                or adapter.connection_state != "online"
            ):
                raise ValueError("群或机器人状态已变化，请刷新后重试。")

        guard()
        if tuple(await asyncio.to_thread(self._current_binding, scope)) != (
            tenant["epoch"],
            tenant["version"],
            tenant["native_role"],
        ):
            raise ValueError("群授权刚有变化，请刷新后重试。")
        check_binding = (tenant["epoch"], tenant["version"], tenant["native_role"])
        await verify_host(
            adapter.business,
            str(adapter.nim_account),
            check_binding,
            guard,
            group=group,
        )
        room = await room_state(
            adapter.business, str(adapter.nim_account), guard, group=group
        )
        guard()
        if room.status != "inactive":
            raise ValueError("该群已有通话，未提交新通话。")
        return str(tenant.get("name") or group), account_nickname(adapter)

    @staticmethod
    def _current_binding(scope):
        """Load the selected scope from the plugin's read-only SQLite database."""
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        path = (
            Path(get_astrbot_data_path())
            / "plugin_data/wangshangliao_open/open-service.sqlite3"
        )
        with closing(
            sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1)
        ) as db:
            row = db.execute(
                "SELECT epoch,version,native_role FROM tenants "
                "WHERE account=? AND group_id=? AND team=? AND present=1 AND active=1 "
                "AND paused=0 AND leave_state='' AND admission IN ('legacy','verified') "
                "AND cleanup_epoch<=cleanup_done AND EXISTS "
                "(SELECT 1 FROM settings WHERE id=1 AND paused=0)",
                (BOT, scope.group, scope.team),
            ).fetchone()
        if not row:
            raise ValueError("群授权已暂停或撤销。")
        return tuple(row)

    async def handle(self):
        """Handle a strict, authenticated read/preview/start/stop request."""
        from astrbot.api.web import request
        from astrbot.dashboard.responses import ApiError, ok

        await self.page.authorize()
        if request._request.method == "GET":
            body = dict(request.query)
            if body.get("operation") == "groups" and set(body) == {
                "operation",
                "bot_id",
            }:
                try:
                    service, _adapter = self._plugin_account(body["bot_id"])
                    groups = [
                        {
                            "id": row["group_id"],
                            "name": row["name"] or row["group_id"],
                            "role": row["native_role"],
                        }
                        for (account, _), row in service.tenants.items()
                        if account == BOT
                        and row.get("present")
                        and row.get("active")
                        and not row.get("paused")
                        and row.get("admission", "legacy") in {"legacy", "verified"}
                        and row.get("native_role")
                        in {"GROUP_ROLE_ADMIN", "GROUP_ROLE_OWNER"}
                    ]
                except ValueError as exc:
                    raise ApiError(str(exc), status_code=409) from None
                return ok({"groups": sorted(groups, key=lambda row: row["id"])})
            if set(body) != {"operation", "bot_id", "group_id"}:
                raise ApiError("群通话参数无效。", status_code=400)
            operation = body["operation"]
            if operation != "status":
                raise ApiError("群通话操作无效。", status_code=400)
            try:
                self._plugin_service(body["bot_id"], body["group_id"])
            except ValueError as exc:
                raise ApiError(str(exc), status_code=409) from None
            return ok(self.status(body["group_id"]))

        raw = bytearray()
        async for chunk in request._request.stream():
            raw.extend(chunk)
            if len(raw) > 8192:
                raise ApiError("群通话请求过大。", status_code=413)
        try:
            body = json.loads(raw)
        except (ValueError, UnicodeError):
            raise ApiError("群通话参数无效。", status_code=400) from None
        if not isinstance(body, dict) or not isinstance(body.get("operation"), str):
            raise ApiError("群通话参数无效。", status_code=400)
        op = body["operation"]
        expected = {
            "preview": {"operation", "bot_id", "group_id", "minutes", "screen"},
            "start": {"operation", "bot_id", "group_id", "confirmation"},
            "stop": {"operation", "bot_id", "group_id", "run_id"},
        }.get(op)
        if expected is None or set(body) != expected:
            raise ApiError("群通话参数无效。", status_code=400)
        bot, group = body["bot_id"], body["group_id"]
        if not isinstance(bot, str) or not isinstance(group, str):
            raise ApiError("群通话参数无效。", status_code=400)
        actor = request.username
        try:
            if op == "preview":
                if (
                    type(body["minutes"]) is not int
                    or not 1 <= body["minutes"] <= 60
                    or body["screen"] not in SCREEN_MODES
                ):
                    raise ValueError(
                        "时长为1—60分钟；请选择不共享、北京时间、通话倒计时或轻量动态网页。"
                    )
                async with self.lock:
                    current = self.status(group)
                    if current["state"] in ACTIVE or current["state"] == "unconfirmed":
                        raise ValueError("已有群通话或状态待核对，请勿重复启动。")
                    label, account_name = await self._preflight(bot, group)
                    token = secrets.token_urlsafe(24)
                    self.previews[token] = Preview(
                        actor,
                        bot,
                        group,
                        body["minutes"] * 60,
                        body["screen"],
                        time.monotonic() + 120,
                        label,
                    )
                    self.previews = {
                        key: value
                        for key, value in self.previews.items()
                        if value.expires > time.monotonic()
                    }
                return ok(
                    {
                        "confirmation": token,
                        "group_name": label,
                        "account_name": account_name,
                        "minutes": body["minutes"],
                        "screen": body["screen"],
                    }
                )
            if op == "start":
                token = body["confirmation"]
                preview = (
                    self.previews.pop(token, None) if isinstance(token, str) else None
                )
                if (
                    not preview
                    or preview.expires <= time.monotonic()
                    or (preview.actor, preview.bot, preview.group)
                    != (actor, bot, group)
                ):
                    raise ValueError("确认已过期或群已切换，请重新预览。")
                async with self.lock:
                    current = self.status(group)
                    if current["state"] in ACTIVE or current["state"] == "unconfirmed":
                        raise ValueError("已有通话或状态待核对；未提交第二场。")
                    await self._preflight(bot, group)
                    directory = call_directory()
                    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                    run_id = secrets.token_hex(16)
                    lease = CallLease(
                        group, preview.seconds, preview.screen, run_id=run_id
                    )
                    lease.publish({"status": "starting"})
                    sdk = Path("/opt/astrbot-runtime/wsl-call/NERTC.js")
                    if not sdk.is_file():
                        lease.publish({"status": "failed", "reason": "sdk_unavailable"})
                        raise ValueError("服务器实时通话组件不可用。")
                    root = Path(get_astrbot_root())
                    tenant = self.page.plugin.open_service.tenants[(BOT, group)]
                    command = [
                        sys.executable,
                        "-B",
                        "-m",
                        "scripts.start_wsl_test_call",
                        "--run-id",
                        run_id,
                        "--group",
                        group,
                        "--team",
                        tenant["team"],
                        "--epoch",
                        str(tenant["epoch"]),
                        "--version",
                        str(tenant["version"]),
                        "--minutes",
                        str(preview.seconds // 60),
                        "--screen",
                        preview.screen,
                        str(sdk),
                    ]
                    log = (directory / "call-worker.log").open("ab", buffering=0)
                    os.chmod(log.name, 0o600)
                    try:
                        worker = await asyncio.create_subprocess_exec(
                            *command,
                            cwd=root,
                            stdin=subprocess.DEVNULL,
                            stdout=log,
                            stderr=log,
                            close_fds=True,
                            start_new_session=True,
                        )
                        self.workers[run_id] = worker
                        reaper = asyncio.create_task(worker.wait())
                        self.reapers.add(reaper)
                        reaper.add_done_callback(self.reapers.discard)
                        reaper.add_done_callback(
                            lambda _task, key=run_id: self.workers.pop(key, None)
                        )
                    except OSError:
                        lease.publish(
                            {"status": "failed", "reason": "worker_unavailable"}
                        )
                        raise ValueError("通话任务启动失败，未提交群操作。") from None
                    finally:
                        log.close()
                    return ok(self.status(group))

            if op == "stop":
                run_id = body["run_id"]
                if not isinstance(run_id, str) or len(run_id) != 32:
                    raise ValueError("通话已变化，请刷新状态。")
                async with self.lock:
                    current = self.status(group)
                    stored = self._status()
                    if (
                        current["state"] != "connected"
                        or stored.get("group") != group
                        or stored.get("run_id") != run_id
                    ):
                        raise ValueError("当前通话状态已变化；请刷新核对。")
                    stop = call_directory() / "stop.tmp"
                    stop.write_text(run_id, encoding="ascii")
                    os.chmod(stop, 0o600)
                    os.replace(stop, call_directory() / "stop")
                    return ok({"state": "stopping"})
        except ValueError as exc:
            raise ApiError(str(exc), status_code=409) from None
        except Exception as exc:
            if type(getattr(exc, "number", None)) is int:
                message = f"平台拒绝群通话，错误码 {exc.number}；请核对群权限后重试。"
            else:
                message = "群通话未启动或状态未确认，请刷新核对，勿重复提交。"
            raise ApiError(message, status_code=409) from None
