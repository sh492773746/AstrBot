"""Probe the WSL test call. The CLI only reads the room.

An authorized server-side ARTWSLBOt operator can pass a dedicated, signed-in
Playwright context and the confirmed read to join_test_call. Never import client
browser storage, place credentials on the command line, or use a presenter grant.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sqlite3
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import aiohttp

from astrbot.core.platform.sources.wangshangliao.business import (
    BusinessClient,
    BusinessError,
    Deployment,
)
from astrbot.core.platform.sources.wangshangliao.business_http import _exchange_business
from astrbot.core.platform.sources.wangshangliao.directory import member_directory
from astrbot.core.platform.sources.wangshangliao.storage import Vault
from astrbot.core.platform.sources.wangshangliao.wire import ProtocolError
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext

BOT = "43506527"
GROUP = "1459282"
INSTANCE = "wangshangliao_f79c5b81"
RTC_SHA256 = "42c2411bb2aa047577a941f5b5084623064a24d77db807487e95247c60bebf35"


def valid_transport_id(value: str) -> bool:
    """Check a canonical positive 31-bit native account number."""
    return bool(re.fullmatch(r"[1-9][0-9]{0,9}", value)) and int(value) < 2**31


@dataclass(frozen=True)
class Room:
    """Only the status may leave the test process."""

    status: str
    archive: str = field(default="", repr=False)
    creator: str = field(default="", repr=False)


def parse_room(data: object, self_id: str, *, group: str = GROUP) -> Room:
    """Check native group identity and the individual call instance.

    Args:
        data: Provider response to the scoped room read.
        self_id: Current robot's native transport identity.
        group: Business group, never the transport team ID.

    Returns:
        Room state, not permission to join or share.

    Raises:
        ProtocolError: If the group or room evidence is ambiguous.
    """
    if not isinstance(data, dict) or str(data.get("gid", group)) != group:
        raise ProtocolError("room_group_mismatch")
    if not data:
        return Room("inactive")
    room = (
        ""
        if "roomUuid" in data and data["roomUuid"] is None
        else str(data.get("roomUuid"))
    )
    archive = data.get("roomArchiveId", "")
    if room in {"", "0"} and archive in ("", None):
        return Room("inactive")
    if (
        room != group
        or not isinstance(archive, str)
        or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", archive)
    ):
        raise ProtocolError("room_identity_unverified")
    if "pwd" not in data or (
        data["pwd"] is not None and not isinstance(data["pwd"], str)
    ):
        return Room("password_status_unknown")
    if data["pwd"] not in ("", None):
        return Room("password_protected")
    creator = str(data.get("createNid"))
    if not valid_transport_id(creator):
        return Room("creator_unverified")
    if not valid_transport_id(self_id):
        raise ProtocolError("test_identity_unverified")
    return Room("own_room" if creator == self_id else "external_room", archive, creator)


@dataclass(frozen=True)
class HostScope:
    """Immutable dashboard selection, also checked against the live tenant."""

    group: str
    team: str
    epoch: int
    version: int


def current_binding(scope: HostScope | None = None) -> tuple:
    """Check the exact dashboard selection or the fixed CLI test group."""
    root = Path(get_astrbot_data_path())
    config = json.loads((root / "cmd_config.json").read_text(encoding="utf-8-sig"))
    if not any(
        row.get("id") == INSTANCE
        and row.get("type") == "wangshangliao"
        and row.get("enable") is True
        and str(row.get("account_id")) == BOT
        for row in config["platform"]
    ):
        raise ProtocolError("test_account_unavailable")
    path = root / "plugin_data/wangshangliao_open/open-service.sqlite3"
    with closing(
        sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1)
    ) as db:
        conditions = ""
        if scope is not None:
            if not valid_transport_id(scope.group) or not re.fullmatch(
                r"[1-9][0-9]{0,19}", scope.team
            ):
                raise ProtocolError("call_scope_invalid")
            conditions = (
                " AND admission IN ('legacy','verified') AND cleanup_epoch<=cleanup_done "
                "AND EXISTS (SELECT 1 FROM settings WHERE id=1 AND paused=0)"
            )
        row = db.execute(
            "SELECT epoch,version,native_role FROM tenants WHERE account=? "
            "AND group_id=? AND team=? AND present=1 AND active=1 AND paused=0 "
            "AND leave_state=''" + conditions,
            (BOT, scope.group, scope.team) if scope else (BOT, GROUP, "64031167010"),
        ).fetchone()
    if scope and (
        not row
        or row[:2] != (scope.epoch, scope.version)
        or row[2] not in {"GROUP_ROLE_ADMIN", "GROUP_ROLE_OWNER"}
    ):
        raise ProtocolError("call_scope_changed")
    if not row or row[2] not in {
        "GROUP_ROLE_ADMIN",
        "GROUP_ROLE_OWNER",
        "GROUP_ROLE_MEMBER",
    }:
        raise ProtocolError("test_group_unavailable")
    return row


async def verify_host(
    client: BusinessClient, self_id: str, binding: tuple, guard, *, group: str = GROUP
) -> None:
    """Verify the host's native account policy and current group role.

    Args:
        client: Authenticated WSL desktop client.
        self_id: Bot's native transport ID.
        binding: Expected local group epoch, version and role.
        guard: Check the original group and bot scope after lock acquisition.
        group: Selected group.

    Raises:
        ProtocolError: If policy, current group membership or identity is uncertain.
    """
    guard()
    if client.security_required:
        raise ProtocolError("call_security_required")
    settings = await _exchange_business(
        client, "/v1/settings/query-app-settings", {"v": "0"}, authorize=guard
    )
    if not isinstance(settings, dict) or str(settings.get("uid")) != BOT:
        raise ProtocolError("test_identity_unverified")
    if settings.get("audioVideoOpen") is False:
        raise ProtocolError("audio_video_disabled")
    if settings.get("audioVideoOpen") is not True:
        raise ProtocolError("audio_video_unverified")
    guard()
    roster = await member_directory(client, group)
    guard()
    members = [row for row in roster["groupMemberInfo"] if row["userId"] == BOT]
    if (
        not roster["complete"]
        or len(members) != 1
        or members[0]["nimId"] != self_id
        or members[0].get("accountState") != "ACCOUNT_STATE_GOOD"
        or members[0].get("groupRole") != binding[2]
        or binding[2] not in {"GROUP_ROLE_ADMIN", "GROUP_ROLE_OWNER"}
    ):
        raise ProtocolError("host_role_unverified")


@asynccontextmanager
async def test_client(scope: HostScope | None = None):
    """Open one scoped desktop client without starting another IM connection.

    Yields:
        Business client, local identity, scope snapshot and pre-submission guard.
    """

    def read_binding():
        return current_binding(scope) if scope else current_binding()

    binding = read_binding()
    saved = Vault(INSTANCE).load()
    if (
        not saved
        or str(saved["business"]["uid"]) != BOT
        or not valid_transport_id(str(saved.get("nim_id")))
    ):
        raise ProtocolError("test_identity_unverified")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as http:
        client = BusinessClient(Deployment.load(), http)
        client.restore(saved["business"])

        def guard():
            if client.protocol_version != "2.8.3":
                raise ProtocolError("desktop_call_required")
            if str(client.fields[3]) != BOT or read_binding() != binding:
                raise ProtocolError("test_scope_changed")

        yield client, str(saved["nim_id"]), binding, guard


async def room_state(
    client: BusinessClient, self_id: str, guard, *, group: str = GROUP
) -> Room:
    """Read a single native observation with pre- and post-request scope checks."""
    data = await _exchange_business(
        client, "/v1/rtc/get_live_room", {"gid": int(group)}, authorize=guard
    )
    guard()
    return parse_room(data, self_id, group=group)


async def read_test_room(*, host_preflight: bool = False) -> Room:
    """Read the native room and optionally verify host eligibility, without writes.

    Args:
        host_preflight: Also check live account settings and group membership.

    Returns:
        The current call state, never permission to submit a new call.
    """
    async with test_client() as (client, self_id, binding, guard):
        if host_preflight:
            await verify_host(client, self_id, binding, guard)
        return await room_state(client, self_id, guard)


async def join_test_call(
    context: BrowserContext, *, origin: str, rtc_sdk: Path, confirmed: Room
) -> dict:
    """Run one presence check without publishing or subscribing to media.

    Args:
        context: Dedicated, authorized, ephemeral server browser without tracing.
        origin: Operator-configured HTTPS origin of the trusted Go deployment.
        rtc_sdk: Local public NERTC 5.8.35 bundle.
        confirmed: Explicitly approved external call from read_test_room.

    Returns:
        Sanitized outcome for this attempt; never a live connection handle.

    Raises:
        ProtocolError: If the origin, SDK or local scope is not trusted.
    """
    url = urlsplit(origin)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or origin != f"https://{url.netloc}"
        or "\\" in origin
    ):
        raise ProtocolError("portal_origin_invalid")
    if (
        confirmed.status != "external_room"
        or not confirmed.archive
        or not confirmed.creator
    ):
        return {"status": "join_unavailable", "joined": False, "clean": True}
    sdk = rtc_sdk.read_bytes()
    if hashlib.sha256(sdk).hexdigest() != RTC_SHA256:
        raise ProtocolError("rtc_version_unverified")
    binding = current_binding()
    checked = approved = False

    async def confirm_scope() -> bool:
        """Check the native call once without exposing its archive to the page."""
        nonlocal checked, approved
        if checked or urlsplit(page.url)[:2] != url[:2]:
            return False
        checked = True
        try:
            approved = (
                await read_test_room() == confirmed and current_binding() == binding
            )
            return approved
        except Exception:
            return False

    script = (
        Path(__file__)
        .with_name("wsl_join_test_participant.js")
        .read_text(encoding="utf-8")
    )
    page = await context.new_page()
    try:
        response = await page.goto(origin, wait_until="domcontentloaded", timeout=10000)
        if not response or not response.ok or urlsplit(page.url)[:2] != url[:2]:
            raise ProtocolError("portal_origin_invalid")
        await page.expose_function("confirmWslTestScope", confirm_scope)
        await page.add_script_tag(content=sdk.decode())
        result = await asyncio.wait_for(
            page.evaluate(script, {"origin": origin, "confirm": True}), timeout=110
        )
        if not isinstance(result, dict) or result.get("status") not in {
            "scope_unverified",
            "join_unavailable",
            "sdk_unavailable",
            "room_changed",
            "admission_unknown",
            "admission_rejected",
            "admission_invalid",
            "media_unknown",
            "media_unverified",
            "receipt_unknown",
            "presence_interrupted",
            "presence_confirmed",
        }:
            raise ProtocolError("participant_result_invalid")
        presence = result["status"] in {"presence_interrupted", "presence_confirmed"}
        if result.get("joined") is not presence or (presence and not approved):
            raise ProtocolError("participant_result_invalid")
        return {
            "status": result["status"],
            "joined": result.get("joined") is True,
            "clean": result.get("clean") is True,
            "verifiedByReceiver": False,
        }
    except Exception:
        return {"status": "attempt_unknown", "joined": None, "clean": False}
    finally:
        await page.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host-preflight", action="store_true")
    args = parser.parse_args()
    try:
        snapshot = asyncio.run(read_test_room(host_preflight=args.host_preflight))
    except BusinessError as error:
        print(
            json.dumps(
                {"mode": "read_only", "status": "read_failed", "code": error.number}
            )
        )
        raise SystemExit(1) from None
    except ProtocolError as error:
        status = str(error)
        if status not in {
            "room_group_mismatch",
            "room_identity_unverified",
            "test_identity_unverified",
            "test_group_unavailable",
            "test_account_unavailable",
            "desktop_call_required",
            "test_scope_changed",
            "call_security_required",
            "audio_video_disabled",
            "audio_video_unverified",
            "host_role_unverified",
        }:
            status = "read_failed"
        print(json.dumps({"mode": "read_only", "status": status}))
        raise SystemExit(1) from None
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error):
        raise SystemExit("Test call state unavailable.") from None
    print(
        json.dumps(
            {
                "group": GROUP,
                "status": snapshot.status,
                "mode": "read_only",
                "host_checks_passed": True if args.host_preflight else None,
            }
        )
    )
