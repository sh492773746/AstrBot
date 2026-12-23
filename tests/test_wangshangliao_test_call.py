"""Verify the read-only, single-group call probe without network access."""

import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import check_wsl_test_call as call


def _room(**changes):
    return {
        "gid": int(call.GROUP),
        "roomUuid": call.GROUP,
        "roomArchiveId": "instance_A-1",
        "createNid": 12345,
        "pwd": "",
        **changes,
    }


def test_call_instance_and_creator():
    observed = call.parse_room(_room(), "999")
    assert observed.status == "external_room"
    assert observed == call.parse_room(_room(roomUuid=int(call.GROUP), pwd=None), "999")
    assert observed != call.parse_room(_room(roomArchiveId="instance_B"), "999")
    assert observed != call.parse_room(_room(createNid=4567), "999")
    assert call.parse_room(_room(), "12345").status == "own_room"
    assert "instance_A" not in repr(observed) and "12345" not in repr(observed)
    for data in ({}, {"roomUuid": 0}, {"roomUuid": None}, {"roomUuid": ""}):
        assert call.parse_room(data, "999").status == "inactive"
    for value in (0, "0045", 2**31, " 123", None, True):
        assert (
            call.parse_room(_room(createNid=value), "999").status
            == "creator_unverified"
        )


def test_call_must_be_explicitly_passwordless():
    for pwd in ("sensitive", " ", "0"):
        result = call.parse_room(_room(pwd=pwd), "999")
        assert result == call.Room("password_protected")
        assert "sensitive" not in repr(result)
    data = _room()
    del data["pwd"]
    for invalid in (data, _room(pwd=0), _room(pwd=[]), _room(pwd=False)):
        assert call.parse_room(invalid, "999") == call.Room("password_status_unknown")


@pytest.mark.parametrize(
    "data",
    [
        None,
        [],
        {"gid": call.GROUP},
        _room(gid="123"),
        _room(roomUuid="64031167010"),
        _room(roomUuid=0),
        _room(roomArchiveId="../bad"),
        _room(roomArchiveId=""),
        _room(roomArchiveId="a" * 129),
        _room(roomArchiveId=123),
    ],
)
def test_reject_other_or_ambiguous_rooms(data):
    with pytest.raises(call.ProtocolError):
        call.parse_room(data, "999")


def test_enabled_test_group_only(tmp_path, monkeypatch):
    monkeypatch.setattr(call, "get_astrbot_data_path", lambda: str(tmp_path))
    config = tmp_path / "cmd_config.json"
    platform = {
        "id": call.INSTANCE,
        "type": "wangshangliao",
        "account_id": call.BOT,
        "enable": True,
    }
    config.write_text(json.dumps({"platform": [platform]}))
    db_path = tmp_path / "plugin_data/wangshangliao_open/open-service.sqlite3"
    db_path.parent.mkdir(parents=True)
    with sqlite3.connect(db_path) as db:
        db.execute(
            "CREATE TABLE tenants(account,group_id,team,present,active,paused,leave_state,epoch,version,native_role)"
        )
        db.execute(
            "INSERT INTO tenants VALUES(?,?,?,1,1,0,'',1,3,'GROUP_ROLE_ADMIN')",
            (call.BOT, call.GROUP, "64031167010"),
        )
        db.commit()
        assert call.current_binding() == (1, 3, "GROUP_ROLE_ADMIN")
        db.execute("UPDATE tenants SET paused=1")
        db.commit()
        with pytest.raises(call.ProtocolError, match="test_group_unavailable"):
            call.current_binding()
    config.write_text(json.dumps({"platform": [{**platform, "enable": False}]}))
    with pytest.raises(call.ProtocolError, match="test_account_unavailable"):
        call.current_binding()


def test_scoped_call_requires_exact_live_admin_tenant(tmp_path, monkeypatch):
    monkeypatch.setattr(call, "get_astrbot_data_path", lambda: str(tmp_path))
    config = tmp_path / "cmd_config.json"
    config.write_text(
        json.dumps(
            {
                "platform": [
                    {
                        "id": call.INSTANCE,
                        "type": "wangshangliao",
                        "enable": True,
                        "account_id": call.BOT,
                    }
                ]
            }
        )
    )
    database = tmp_path / "plugin_data/wangshangliao_open/open-service.sqlite3"
    database.parent.mkdir(parents=True)
    with sqlite3.connect(database) as db:
        db.execute(
            "CREATE TABLE tenants(account,group_id,team,present,active,paused,leave_state,"
            "epoch,version,native_role,admission,cleanup_epoch,cleanup_done)"
        )
        db.execute("CREATE TABLE settings(id,paused)")
        db.execute("INSERT INTO settings VALUES(1,0)")
        db.execute(
            "INSERT INTO tenants VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                call.BOT,
                "1517858",
                "64031167010",
                1,
                1,
                0,
                "",
                4,
                7,
                "GROUP_ROLE_ADMIN",
                "verified",
                2,
                2,
            ),
        )
    scope = call.HostScope("1517858", "64031167010", 4, 7)
    assert call.current_binding(scope) == (4, 7, "GROUP_ROLE_ADMIN")
    with pytest.raises(call.ProtocolError, match="call_scope_changed"):
        call.current_binding(call.HostScope("1517858", "64031167010", 4, 8))
    with sqlite3.connect(database) as db:
        db.execute("UPDATE tenants SET native_role='GROUP_ROLE_MEMBER'")
    with pytest.raises(call.ProtocolError, match="call_scope_changed"):
        call.current_binding(scope)


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_probe_rechecks_authorization_after_response(monkeypatch, changed):
    versions = iter([1, 1, 2 if changed else 1])
    monkeypatch.setattr(call, "current_binding", lambda: next(versions))
    saved = {"business": {"uid": call.BOT}, "nim_id": "999"}
    monkeypatch.setattr(call, "Vault", lambda _: SimpleNamespace(load=lambda: saved))
    monkeypatch.setattr(call, "Deployment", SimpleNamespace(load=lambda: None))
    fake = SimpleNamespace(
        restore=lambda _: None, protocol_version="2.8.3", fields={3: call.BOT}
    )
    monkeypatch.setattr(call, "BusinessClient", lambda *_: fake)
    calls = []

    async def request(client, path, body, *, authorize):
        authorize()
        calls.append((path, body))
        return _room()

    monkeypatch.setattr(call, "_exchange_business", request)
    if changed:
        with pytest.raises(call.ProtocolError, match="test_scope_changed"):
            await call.read_test_room()
    else:
        assert (await call.read_test_room()).status == "external_room"
    assert calls == [("/v1/rtc/get_live_room", {"gid": int(call.GROUP)})]


@pytest.mark.asyncio
async def test_no_browser_or_sdk_for_protected_calls(tmp_path):
    for status in (
        "inactive",
        "own_room",
        "password_protected",
        "password_status_unknown",
    ):
        result = await call.join_test_call(
            None,
            origin="https://portal.invalid",
            rtc_sdk=tmp_path / "absent.js",
            confirmed=call.Room(status),
        )
        assert result["status"] == "join_unavailable" and not result["joined"]
    for origin in (
        "http://portal.invalid",
        "https://portal.invalid/other",
        "https://user@portal.invalid",
    ):
        with pytest.raises(call.ProtocolError, match="portal_origin_invalid"):
            await call.join_test_call(
                None,
                origin=origin,
                rtc_sdk=tmp_path / "absent.js",
                confirmed=call.parse_room(_room(), "999"),
            )


@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.getenv("WSL_TEST_NERTC_JS"), reason="Optional local RTC browser fixture"
)
async def test_browser_preflight_with_offline_sdk(monkeypatch):
    """Run the pinned browser SDK against a fake portal that never issues media."""
    playwright = pytest.importorskip("playwright.async_api")
    origin = "https://portal.invalid"
    group = "00000000-0000-4000-8000-000000000001"
    bot = "00000000-0000-4000-8000-000000000002"
    path = f"/api/v1/groups/{group}/group-call"
    confirmed = call.parse_room(_room(), "999")
    observed = confirmed
    requests = []

    async def read():
        return observed

    monkeypatch.setattr(call, "current_binding", lambda: (1, 3, "GROUP_ROLE_ADMIN"))
    monkeypatch.setattr(call, "read_test_room", read)

    async def offline(route):
        request = route.request
        url = request.url.removeprefix(origin)
        requests.append((request.method, url))
        if url == "/":
            await route.fulfill(
                body="<title>Isolated SDK test</title>",
                content_type="text/html",
                headers={
                    "Set-Cookie": "wsl_csrf=fixture; Path=/; Secure; SameSite=Strict"
                },
            )
            return
        if url == "/api/v1/groups":
            data = [
                {
                    "native_id": call.GROUP,
                    "group_id": group,
                    "platform": "wsl",
                    "primary_account_id": bot,
                    "active": True,
                    "version": 5,
                }
            ]
        elif url == "/api/v1/accounts":
            data = [
                {
                    "id": bot,
                    "native_uid": call.BOT,
                    "platform": "wsl",
                    "workspace": "wsl",
                    "purpose": "management",
                    "connection_enabled": True,
                    "auth_state": "authenticated",
                }
            ]
        elif url == path:
            from datetime import datetime, timezone

            data = {
                "active": True,
                "started_here": False,
                "actions": {"join_group_call": True},
                "join_target": "b" * 64,
                "binding_version": 5,
                "sampled_at": datetime.now(timezone.utc).isoformat(),
            }
        elif url == path + "/join" and request.headers.get("x-csrf-token") == "fixture":
            data = {"operation": {"status": "failed"}}
        else:
            await route.abort()
            return
        await route.fulfill(json={"code": 0, "data": data})

    async with playwright.async_playwright() as driver:
        browser = await driver.chromium.launch(channel="chromium")
        try:
            context = await browser.new_context(service_workers="block", offline=True)
            await context.route("**/*", offline)
            await context.route_web_socket("**/*", lambda socket: socket.close())
            for changed in (True, False):
                requests.clear()
                observed = (
                    call.parse_room(_room(roomArchiveId="new"), "999")
                    if changed
                    else confirmed
                )
                result = await call.join_test_call(
                    context,
                    origin=origin,
                    rtc_sdk=Path(os.environ["WSL_TEST_NERTC_JS"]),
                    confirmed=confirmed,
                )
                assert result["status"] == (
                    "room_changed" if changed else "admission_rejected"
                )
                assert not result["joined"] and not context.pages
                assert [url for method, url in requests if method != "GET"] == (
                    [] if changed else [path + "/join"]
                )
        finally:
            await browser.close()
