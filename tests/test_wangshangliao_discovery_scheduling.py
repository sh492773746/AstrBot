"""Slow directory reads must not block independent scheduling or survive close."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.builtin_stars.wangshangliao_moderation.open_service import OpenService
from astrbot.core.platform.sources.wangshangliao.business import BusinessError


@pytest.mark.asyncio
@pytest.mark.parametrize("rejected", [False, True])
async def test_directory_read_is_single_flight_without_blocking_ticks(
    tmp_path, rejected
):
    entered, release = asyncio.Event(), asyncio.Event()
    adapter = SimpleNamespace(
        account="99",
        connection_state="online",
        diagnostics=SimpleNamespace(emit=Mock()),
    )

    async def discover(current):
        assert current is adapter
        entered.set()
        await release.wait()
        if rejected:
            raise BusinessError("http_rejected", 502)

    service = SimpleNamespace(
        active=True,
        root=tmp_path,
        last_maintenance=time.time(),
        discovery_tasks={},
        last_discovery={},
        tenants={},
        store=SimpleNamespace(membership_pending=Mock(return_value=[])),
        adapters=lambda: [adapter],
        discover=AsyncMock(side_effect=discover),
        membership_wakeup=asyncio.Event(),
        rule_replies=SimpleNamespace(tick=Mock()),
        member_blacklist=SimpleNamespace(tick=Mock()),
        raid_defense=SimpleNamespace(tick=Mock()),
        welcome=SimpleNamespace(tick=Mock()),
    )
    poll = asyncio.create_task(OpenService.poll(service))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        for component in (
            service.rule_replies,
            service.member_blacklist,
            service.raid_defense,
            service.welcome,
        ):
            component.tick.assert_called_once()
        service.membership_wakeup.set()
        for _ in range(100):
            if service.rule_replies.tick.call_count >= 2:
                break
            await asyncio.sleep(0.01)
        assert service.rule_replies.tick.call_count >= 2
        assert service.welcome.tick.call_count >= 2
        assert service.discover.await_count == len(service.discovery_tasks) == 1
        task = service.discovery_tasks["99"]
        release.set()
        await task
        if rejected:
            assert adapter.diagnostics.emit.call_args.kwargs["provider_code"] == 502
        else:
            adapter.diagnostics.emit.assert_not_called()
    finally:
        service.active = False
        service.membership_wakeup.set()
        await asyncio.wait_for(poll, 1)
        for task in service.discovery_tasks.values():
            task.cancel()
        await asyncio.gather(*service.discovery_tasks.values(), return_exceptions=True)


@pytest.mark.asyncio
async def test_close_reaps_directory_task_before_closing_dependents(monkeypatch):
    from astrbot.core.star.component_runtime import component_runtime

    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def discover():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def close_component():
        assert cancelled.is_set()

    task = asyncio.create_task(discover())
    await entered.wait()
    close = AsyncMock(side_effect=close_component)
    service = SimpleNamespace(
        active=True,
        discovery_tasks={"99": task},
        message_recalls=SimpleNamespace(close=close),
        navigation=SimpleNamespace(sessions={}),
        member_whitelist=SimpleNamespace(pending={}, chat_search={}),
        member_blacklist=SimpleNamespace(close=close),
        raid_defense=SimpleNamespace(close=close),
        welcome=SimpleNamespace(close=close),
        rule_replies=SimpleNamespace(close=close),
        candidate_tasks=set(),
        rpc=None,
    )
    runtime_close = AsyncMock()
    monkeypatch.setattr(component_runtime, "close", runtime_close)
    await OpenService.close(service)
    assert task.cancelled()
    assert not service.discovery_tasks
    assert not service.active
    assert close.await_count == 5
    runtime_close.assert_awaited_once_with("wangshangliao_moderation")


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [1001, -1, 401, 429])
async def test_discovery_isolates_only_group_local_roster_refusals(code):
    groups = ["5", "6", "7"]
    catalog = [
        {"groupId": g, "groupCloudId": "10" + g, "groupName": "group" + g}
        for g in groups
    ]
    adapter = SimpleNamespace(
        account="99",
        nim_account="1099",
        groups={},
        group_names={},
        members={},
        enabled_groups=groups,
        diagnostics=SimpleNamespace(emit=Mock()),
    )
    error = {401: "reauth_required", 429: "rate_limited"}.get(code, "business_rejected")

    async def refresh(group, *, background):
        assert background
        if group != "7":
            raise BusinessError(error, code)
        adapter.members[group] = {"99": "1099"}

    adapter.refresh_member_mapping = AsyncMock(side_effect=refresh)
    service = SimpleNamespace(
        write_guard=Mock(return_value=Mock()),
        membership_request=AsyncMock(return_value={"member": catalog, "owner": []}),
        store=SimpleNamespace(
            membership_pending=Mock(return_value=[]),
            discover=lambda account, entries, **kwargs: entries,
            label=Mock(return_value=""),
        ),
        refresh=AsyncMock(),
        roster=AsyncMock(),
        integrated=False,
        tenants={},
        seen_accounts=set(),
        capabilities={("99", g): {"state": "available"} for g in groups},
        member_evidence={("99", g): {"99": {}} for g in groups},
    )
    if code in (401, 429):
        with pytest.raises(BusinessError, match=error):
            await OpenService.discover(service, adapter)
        assert adapter.refresh_member_mapping.await_count == 1
        return
    await OpenService.discover(service, adapter)
    assert adapter.members == {"7": {"99": "1099"}}
    assert list(adapter.groups) == groups
    assert list(service.capabilities) == [("99", "7")]
    assert list(service.member_evidence) == [("99", "7")]
    service.roster.assert_awaited_once_with(adapter, "7")
    adapter.diagnostics.emit.assert_any_call(
        "open_discovery", "partial", action="member_directory"
    )
