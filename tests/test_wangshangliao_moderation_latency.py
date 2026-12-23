"""Verify control-path deadlines and transient media failures without network IO."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest

from astrbot.builtin_stars.wangshangliao_moderation import media_moderation
from astrbot.core.platform.sources.wangshangliao import (
    adapter as native,
)
from astrbot.core.platform.sources.wangshangliao import (
    business_http,
    directory,
)
from astrbot.core.platform.sources.wangshangliao.business import BusinessError
from astrbot.core.platform.sources.wangshangliao.wire import ProtocolError
from tests.test_wangshangliao_mapping_refresh import make_adapter
from tests.test_wangshangliao_native_guide_upload import (
    Response as MediaResponse,
)
from tests.test_wangshangliao_native_guide_upload import (
    Session,
)
from tests.test_wangshangliao_transport_hardening import Response, http_client

pytestmark = pytest.mark.asyncio
MEMBERS = "/v1/group/get-group-members"
MUTE = "/v1/group/set-member-mute"


async def test_mute_passes_waiting_directory_readers_and_reenters_for_final_check():
    posts = []

    def post(url, **options):
        posts.append((url.rsplit("/", 1)[1], options["timeout"].total))
        return Response()

    client = http_client(post)

    async def authorize():
        assert client.lock.locked()
        assert client._authorization_task is asyncio.current_task()
        await client.request("/v1/group/get-group-list", {})

    async with client.lock:
        readers = [asyncio.create_task(client.request(MEMBERS, {})) for _ in range(5)]
        await asyncio.sleep(0)
        assert client.directory_gate.locked()
        mute = asyncio.create_task(client.request(MUTE, {}, authorize=authorize))
        await asyncio.sleep(0)
    await asyncio.wait_for(asyncio.gather(*readers, mute), timeout=1)
    assert posts == [
        ("get-group-members", 4),
        ("get-group-list", 4),
        ("set-member-mute", 20),
        *[("get-group-members", 4)] * 4,
    ]
    assert not client.lock.locked() and not client.directory_gate.locked()


@pytest.mark.parametrize("route", [MUTE, MEMBERS])
async def test_lock_wait_timeout_does_not_submit_or_leak_locks(monkeypatch, route):
    post = Mock(return_value=Response())
    client = http_client(post)
    monkeypatch.setattr(business_http, "DIRECTORY_WAIT_SECONDS", 0.02)
    async with client.lock:
        with pytest.raises(BusinessError, match="business_queue_timeout") as failure:
            await client.request(route, {})
        assert failure.value.submitted is False
        post.assert_not_called()
        assert not client.directory_gate.locked()
    await client.request(route, {})
    post.assert_called_once()


async def test_nested_lookup_budget_expires_but_does_not_abort_submitted_mute(
    monkeypatch,
):
    class SlowReceipt(Response):
        async def __aenter__(self):
            await asyncio.sleep(0.03)
            return self

    post = Mock(return_value=SlowReceipt())
    client = http_client(post)
    monkeypatch.setattr(business_http, "MUTE_LOOKUP_SECONDS", 0.01)
    with business_http.mute_lookup_window():
        await client.request(MUTE, {})
        with business_http.mute_lookup_window():
            with pytest.raises(BusinessError, match="moderation_lookup_timeout"):
                await client.request(MEMBERS, {})
        post.assert_called_once()
        await asyncio.create_task(client.request(MEMBERS, {}))
    assert post.call_count == 2
    assert post.call_args.kwargs["timeout"].total == 4


@pytest.mark.parametrize("reason", ["business_queue_timeout", "transport_timeout"])
async def test_directory_timeout_is_shared_but_never_returns_stale_roles(
    monkeypatch, reason
):
    adapter = make_adapter()
    adapter.members["5"] = {"2": "old"}
    fetch = AsyncMock(side_effect=BusinessError(reason))
    monkeypatch.setattr(native, "member_directory", fetch)
    errors = await asyncio.gather(
        *(adapter.refresh_member_mapping("5") for _ in range(8)),
        return_exceptions=True,
    )
    assert all(isinstance(e, BusinessError) and str(e) == reason for e in errors)
    fetch.assert_awaited_once()
    assert not adapter.group_directory_state["5"]["complete"]
    assert "5" not in adapter.member_snapshots
    fetch.side_effect = None
    fetch.return_value = {"complete": True, "groupMemberInfo": []}
    assert await adapter.refresh_member_mapping("6") == fetch.return_value


async def test_stalled_mute_list_is_not_treated_as_an_empty_list(monkeypatch):
    adapter = make_adapter()
    adapter.groups = {"5": "905"}
    monkeypatch.setattr(directory, "MUTE_LIST_SECONDS", 0.01)

    async def stalled(team):
        await asyncio.Event().wait()

    adapter.nim = SimpleNamespace(get_team_muted_members=stalled)
    with pytest.raises(BusinessError, match="mute_list_timeout"):
        await directory.muted_member_ids(adapter, "5", directory={"complete": True})


@pytest.mark.parametrize("status", [502, 503, 504, None])
async def test_image_download_rechecks_authority_before_one_transient_retry(
    monkeypatch, status
):
    first = (
        MediaResponse(status=status)
        if status
        else MediaResponse(error=aiohttp.ClientConnectionError())
    )
    session = Session([first, MediaResponse(b"ok")])
    monkeypatch.setattr(media_moderation.aiohttp, "ClientSession", lambda **_: session)
    monkeypatch.setattr(media_moderation, "DOWNLOAD_RETRY_SECONDS", 0)
    runtime = media_moderation.MediaModeration()
    guard = Mock()
    data = await runtime._download_checked(
        "key", ("", "https://offline.invalid/"), "1", guard
    )
    assert data == b"ok" and len(session.calls) == 2
    guard.assert_called_once()
    assert runtime.counts["download_retries"] == 1
    assert not runtime.downloads


@pytest.mark.parametrize("status", [302, 403, 429, 503])
async def test_permanent_or_throttled_image_download_is_not_replayed(
    monkeypatch, status
):
    first = MediaResponse(status=status)
    if status == 503:
        first.headers = {"Retry-After": "30"}
    session = Session([first])
    monkeypatch.setattr(media_moderation.aiohttp, "ClientSession", lambda **_: session)
    runtime = media_moderation.MediaModeration()
    with pytest.raises(ProtocolError):
        await runtime._download_checked(
            "key", ("", "https://offline.invalid/"), "1", Mock()
        )
    assert len(session.calls) == 1 and not runtime.downloads


async def test_download_retry_does_not_extend_original_budget(monkeypatch):
    runtime = media_moderation.MediaModeration()
    runtime._download = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(media_moderation, "DOWNLOAD_SECONDS", 0.01)
    monkeypatch.setattr(media_moderation, "DOWNLOAD_RETRY_SECONDS", 1)
    with pytest.raises(ProtocolError, match="media_download_timeout"):
        await runtime._download_checked("key", (), "1", Mock())
    runtime._download.assert_awaited_once()


async def test_download_retry_stops_on_revocation(monkeypatch):
    runtime = media_moderation.MediaModeration()
    runtime._download = AsyncMock(side_effect=aiohttp.ClientConnectionError())
    monkeypatch.setattr(media_moderation, "DOWNLOAD_RETRY_SECONDS", 0)
    guard = Mock(side_effect=ProtocolError("content_policy_changed"))
    with pytest.raises(ProtocolError, match="content_policy_changed"):
        await runtime._download_checked("key", (), "1", guard)
    runtime._download.assert_awaited_once()
    assert runtime.counts["download_retries"] == 0
