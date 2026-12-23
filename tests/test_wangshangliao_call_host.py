"""Offline tests for the isolated passwordless test call."""

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from scripts import check_wsl_test_call as call
from scripts import start_wsl_test_call as host

SELF = "999"
BINDING = (1, 2, "GROUP_ROLE_ADMIN")
EMPTY = call.Room("inactive")
OURS = call.Room("own_room", "test-archive", SELF)
OTHER = call.Room("external_room", "replaced", "123")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "sent"),
    [
        ({}, True),
        ({"bytes": 200}, False),
        ({"draws": 2}, False),
        ({"width": 0}, False),
        ({"kbps": 0}, False),
        ({"fps": 0}, False),
        ({"fps": True}, False),
        ({"bytes": float("nan")}, False),
    ],
)
async def test_live_screen_needs_new_draws_and_outgoing_media(change, sent):
    base = {"draws": 2, "bytes": 200, "width": 960, "height": 540, "fps": 2, "kbps": 80}
    live = {**base, "bytes": 400, "draws": 4, "unrelated": "not-persisted", **change}
    page = SimpleNamespace(evaluate=AsyncMock(side_effect=[base, live, TimeoutError]))
    report = {}
    await host.sample_screen(page, report)
    assert report["sharing"] is False
    await host.sample_screen(page, report)
    assert report["sharing"] is sent
    assert "not-persisted" not in json.dumps(report)
    await host.sample_screen(page, report)
    assert report == {"sharing": False}


@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.getenv("WSL_TEST_NERTC_JS"), reason="Optional local RTC browser fixture"
)
async def test_webpage_reaches_a_second_local_decoder(tmp_path):
    sdk = Path(os.environ["WSL_TEST_NERTC_JS"]).read_text()
    script = Path(host.__file__).with_name("wsl_test_host.js").read_text()
    loopback = Path(__file__).with_name("fixtures") / "wsl_call_loopback.js"
    async with host.async_playwright() as driver:
        browser = await driver.chromium.launch(channel="chromium")
        try:
            # Offline emulation also blocks host ICE. Block HTTP and WS instead.
            ctx = await browser.new_context(service_workers="block", permissions=[])
            page = await ctx.new_page()
            await page.route("**/*", lambda route: route.abort())
            await page.route(
                host.ORIGIN + "/",
                lambda route: route.fulfill(
                    body="<title>Offline</title>", content_type="text/html"
                ),
            )
            await page.route_web_socket("**/*", lambda ws: ws.close())
            await page.goto(host.ORIGIN)
            await page.add_script_tag(content=sdk)
            await page.evaluate(loopback.read_text())
            assert await page.evaluate(script, call.GROUP)
            async with asyncio.timeout(20):
                result = await page.evaluate("checkLoopback()")
                assert result["decoded"] >= 2
                assert result["changed"] > 20
                assert result["contrast"] > 1000
                assert result["size"] == [960, 540]
                await page.locator("video#receiver").screenshot(
                    path=tmp_path / "decoded.png"
                )
                await page.evaluate("hostCall.leave()")
                assert await page.evaluate("loopbackStopped()")
        finally:
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "peer", "role", "ok"),
    [
        (True, SELF, BINDING[2], True),
        (False, SELF, BINDING[2], False),
        (None, SELF, BINDING[2], False),
        (1, SELF, BINDING[2], False),
        (True, "1000", BINDING[2], False),
        (True, SELF, "GROUP_ROLE_MEMBER", False),
    ],
)
async def test_live_host_permission(monkeypatch, enabled, peer, role, ok):
    settings = AsyncMock(return_value={"uid": call.BOT, "audioVideoOpen": enabled})
    roster = AsyncMock(
        return_value={
            "complete": True,
            "groupMemberInfo": [
                {
                    "userId": call.BOT,
                    "nimId": peer,
                    "groupRole": role,
                    "accountState": "ACCOUNT_STATE_GOOD",
                }
            ],
        }
    )
    monkeypatch.setattr(call, "_exchange_business", settings)
    monkeypatch.setattr(call, "member_directory", roster)
    check = call.verify_host(
        SimpleNamespace(security_required=False), SELF, BINDING, lambda: None
    )
    if ok:
        await check
    else:
        with pytest.raises(call.ProtocolError):
            await check
    if enabled is not True:
        roster.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "expected", "cleanup"),
    [
        ("ready", "test_elapsed", "inactive"),
        ("peer", "test_elapsed", "left_only"),
        ("timed_peer", "test_elapsed", "inactive"),
        ("timed_replaced", "test_elapsed", "left_only"),
        ("lost_ack", "create_unknown", "unconfirmed"),
        ("occupied", "busy", "not_needed"),
        ("raced", "busy", "not_needed"),
        ("replaced", "create_unknown", "unconfirmed"),
        ("late_change", "room_changed", "left_only"),
        ("protected", "create_unknown", "unconfirmed"),
        ("wrong_creator", "create_unknown", "unconfirmed"),
        ("media_failed", "rtc_unconfirmed", "inactive"),
    ],
)
async def test_only_newly_verified_own_room(
    monkeypatch, scenario, expected, cleanup, capsys
):
    reads = [
        OTHER if scenario == "occupied" else EMPTY,
        OTHER if scenario == "raced" else EMPTY,
        OTHER if scenario == "replaced" else OURS,
    ]
    reads.extend(
        [OTHER, OTHER] if scenario == "late_change" else [OURS, OURS, OURS, EMPTY]
    )
    if scenario == "media_failed":
        reads = [EMPTY, EMPTY, OURS, OURS, OURS, EMPTY]
    if scenario == "timed_replaced":
        reads[-2] = OTHER
    monkeypatch.setattr(host, "verify_host", AsyncMock())
    monkeypatch.setattr(host, "room_state", AsyncMock(side_effect=reads))
    monkeypatch.setattr(host, "authorize_host", AsyncMock(return_value="fake-only"))
    admit = AsyncMock(return_value={"token": "fake-only"})
    monkeypatch.setattr(host, "roomkit", admit)
    writes = []

    async def request(client, path, body, *, authorize):
        authorize()
        writes.append((path, body))
        if scenario == "lost_ack":
            raise TimeoutError
        return {
            "roomUuid": call.GROUP,
            "roomArchiveId": OURS.archive,
            "createNid": "456" if scenario == "wrong_creator" else SELF,
            "pwd": "locked" if scenario == "protected" else "",
        }

    async def browser(expr, *args):
        if expr == "hostCall.state()":
            return {
                "active": True,
                "peer": scenario in {"peer", "timed_peer", "timed_replaced"},
            }
        return scenario != "media_failed"

    monkeypatch.setattr(host, "_exchange_business", request)
    client = SimpleNamespace(security_required=False, jwt="synthetic")
    result = await host.run_host(
        client,
        SELF,
        BINDING,
        lambda: None,
        SimpleNamespace(evaluate=browser),
        seconds=0,
        lease=SimpleNamespace(publish=lambda _: None)
        if scenario.startswith("timed_")
        else None,
    )
    assert result["status"] == expected
    assert result["cleanup"] == cleanup
    expected_writes = (
        []
        if expected == "busy"
        else [("/v1/rtc/new_live_room", {"gid": int(call.GROUP), "pwd": ""})]
    )
    if cleanup == "inactive":
        expected_writes.append(
            (
                "/v1/rtc/close_live_room",
                {"gid": int(call.GROUP), "roomArchiveId": OURS.archive},
            )
        )
    assert writes == expected_writes
    assert admit.await_count == int(expected not in {"busy", "create_unknown"})
    assert "fake-only" not in capsys.readouterr().out + json.dumps(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["missing", "same", "invalid", "denied", "valid"])
async def test_roomkit_binding_uses_only_dedicated_grant(monkeypatch, kind):
    issue = {"nimToken": "synthetic-im"}
    if kind != "missing":
        issue["staticNimToken"] = "synthetic-im" if kind == "same" else "synthetic-rtc"
    if kind == "invalid":
        issue["kind"] = "NIM_LOGIN_KIND_STATIC"
    client = SimpleNamespace(
        deployment=SimpleNamespace(device_id="fixture"),
        fields={3: int(call.BOT)},
        jwt="fixture",
    )

    async def request(path, params, *, authorize):
        authorize()
        assert path == "/v1/user/get-nim-token"
        assert params["uid"] == int(call.BOT)
        return issue

    client.request = request
    binding = AsyncMock(return_value={"unexpected": True} if kind == "denied" else {})
    login = AsyncMock()
    monkeypatch.setattr(host, "_exchange_business", binding)
    monkeypatch.setattr(host, "roomkit", login)
    action = host.authorize_host(client, SELF, lambda: None)
    if kind == "valid":
        assert await action == "synthetic-rtc"
        login.assert_awaited_once()
    else:
        with pytest.raises(call.ProtocolError):
            await action
        login.assert_not_awaited()
    if kind in {"valid", "denied"}:
        assert binding.await_args.args[1:] == (
            "/v1/rtc/bind_live_user",
            {"nimToken": "synthetic-rtc"},
        )
    else:
        binding.assert_not_awaited()


@pytest.mark.asyncio
async def test_wrong_role_or_archive_blocks_rtc():
    member = {
        "userUuid": SELF,
        "role": "host",
        "rtcKey": "test",
        "rtcUid": "56",
        "rtcToken": "fake",
    }
    room = {"roomUuid": call.GROUP, "roomArchiveId": OURS.archive}

    class Response:
        status = 200

        async def __aenter__(self):
            self.content = self
            return self

        async def __aexit__(self, *_):
            pass

        async def iter_chunked(self, size):
            yield json.dumps(
                {"code": 0, "data": {"member": member, "room": room}}
            ).encode()

    client = SimpleNamespace(
        deployment=SimpleNamespace(app_key="test", device_id="test"),
        http=SimpleNamespace(post=lambda *args, **kwargs: Response()),
    )
    args = (client, SELF, lambda: None, "separate")
    assert (await host.roomkit(*args, room=OURS))["uid"] == 56
    member["role"] = "audience"
    with pytest.raises(call.ProtocolError):
        await host.roomkit(*args, room=OURS)
    member["role"] = "host"
    room["roomArchiveId"] = "another"
    with pytest.raises(call.ProtocolError):
        await host.roomkit(*args, room=OURS)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "method", "number", "value"),
    [
        (True, "put", "0", 1),
        (False, "delete", "1", 0),
    ],
)
async def test_screen_registration_uses_only_the_current_group_member_stream(
    monkeypatch, enabled, method, number, value
):
    member = {
        "userUuid": SELF,
        "role": "host",
        "rtcKey": "test",
        "rtcUid": "56",
        "rtcToken": "fake",
    }
    room = {"roomUuid": call.GROUP, "roomArchiveId": OURS.archive}
    requests = []

    class Response:
        status = 200

        async def __aenter__(self):
            self.content = self
            return self

        async def __aexit__(self, *_):
            return None

        async def iter_chunked(self, size):
            yield json.dumps(
                {"code": 0, "data": {"member": member, "room": room}}
            ).encode()

    class Http:
        def __getattr__(self, name):
            def record(url, **kwargs):
                requests.append((name, url, kwargs))
                return Response()

            return record

    client = SimpleNamespace(
        deployment=SimpleNamespace(app_key="app", device_id="device"),
        http=Http(),
    )
    result = await host.roomkit(
        client,
        SELF,
        lambda: None,
        "ticket",
        room=OURS,
        screen=enabled,
    )
    assert result is None
    name, url, request = requests[0]
    assert name == method
    assert url.endswith(f"/v1/rooms/{call.GROUP}/members/{SELF}/streams/subVideo")
    assert request["json"] == {"value": value}
    assert request["headers"]["X-Operation-Number"] == number


@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.getenv("WSL_TEST_NERTC_JS"), reason="Optional local RTC browser fixture"
)
async def test_host_bootstrap_offline():
    sdk = Path(os.environ["WSL_TEST_NERTC_JS"]).read_text()
    script = Path(host.__file__).with_name("wsl_test_host.js").read_text()
    async with host.async_playwright() as driver:
        browser = await driver.chromium.launch(channel="chromium")
        try:
            ctx = await browser.new_context(offline=True, service_workers="block")
            page = await ctx.new_page()
            await page.route(
                "**/*",
                lambda route: route.fulfill(
                    body="<title>fixture</title>", content_type="text/html"
                ),
            )
            await page.route_web_socket("**/*", lambda ws: ws.close())
            await page.goto(host.ORIGIN)
            await page.add_script_tag(content=sdk)
            assert await page.evaluate(script, call.GROUP) is True
            assert await page.evaluate("hostCall.join({channel:'another'})") is False
            assert await page.evaluate("hostCall.state()") == {
                "active": False,
                "peer": False,
            }
            await page.evaluate("hostCall.leave()")
        finally:
            await browser.close()
