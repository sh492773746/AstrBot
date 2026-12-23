"""Explain blacklist target failures without changing lists or submitting actions."""

import asyncio
import inspect
import json
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.builtin_stars.wangshangliao_moderation import (
    dashboard,
    member_blacklist,
    open_service,
)
from astrbot.builtin_stars.wangshangliao_moderation.open_store import OpenError
from astrbot.core.platform.sources.wangshangliao import moderation
from astrbot.core.platform.sources.wangshangliao.adapter import WangshangliaoAdapter
from astrbot.core.platform.sources.wangshangliao.business import BusinessError
from astrbot.dashboard.responses import ApiError
from tests.test_wangshangliao_command_menu import step
from tests.test_wangshangliao_command_parity import setup as setup
from tests.test_wangshangliao_member_blacklist import direct, enroll, mention
from tests.test_wangshangliao_member_blacklist import scope as scope

pytestmark = pytest.mark.usefixtures("wsl_active_policy", "wsl_command_classifier")


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["mention", "reply"])
@pytest.mark.parametrize("remove", [False, True])
async def test_absent_member_feedback_does_not_claim_departure_or_change_state(
    scope, source, remove
):
    value, event, rows, store = scope
    if remove:
        enroll(event, store)
    before = store.read("1", "5")
    command = "解除黑名单" if remove else "黑名单"
    text = f"@Target {command}" if source == "mention" else command
    mention(event, text=text if source == "mention" else f"@Target {command}")
    payload = event.get_extra("wangshangliao_payload")
    if source == "reply":
        await event.platform.ledger.ingest(
            "1",
            "5",
            "original",
            {"sender": "3", "recall_route": {"peer": "903", "client": "client"}},
            state="done",
        )
        payload.update(
            mentions=[],
            mention_spans=[],
            reply={"server": "original", "client": "client"},
        )
    payload.update(sender="2", created_at=time.time() * 1000)
    rows.pop("3")

    reply = await step(value, event, text, native=True)

    assert reply == "未改黑名单：成员不在当前群名单。"
    assert store.read("1", "5") == before
    assert store.pending("1") == []
    event.platform.execute_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["reply", "duplicate_peer"])
async def test_changed_or_ambiguous_identity_has_distinct_feedback(scope, source):
    value, event, rows, store = scope
    text = "@Target 黑名单"
    mention(event, text=text)
    payload = event.get_extra("wangshangliao_payload")
    if source == "reply":
        await event.platform.ledger.ingest(
            "1",
            "5",
            "original",
            {"sender": "3", "recall_route": {"peer": "903", "client": "client"}},
            state="done",
        )
        payload.update(
            mentions=[],
            mention_spans=[],
            reply={"server": "original", "client": "client"},
        )
        rows["3"]["nimId"] = "999"
        text = "黑名单"
    else:
        rows["4"] = {**rows["3"], "userId": "4"}
    payload.update(sender="2", created_at=time.time() * 1000)

    reply = await step(value, event, text, native=True)

    assert reply == "未改黑名单：目标身份无法核实。"
    assert "可能已退群" not in reply
    assert store.read("1", "5") == (0, [])
    event.platform.execute_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["missing", "wrong_client", "conflict"])
async def test_unverified_quote_and_conflicting_targets_have_distinct_feedback(
    scope, source
):
    value, event, rows, store = scope
    await event.platform.ledger.ingest(
        "1",
        "5",
        "original",
        {"sender": "3", "recall_route": {"peer": "903", "client": "client"}},
        state="done",
    )
    text = "黑名单"
    payload = {
        "reply": {
            "server": "missing" if source == "missing" else "original",
            "client": "wrong" if source == "wrong_client" else "client",
        },
        "sender": "2",
        "created_at": time.time() * 1000,
    }
    if source == "conflict":
        rows["4"] = {**rows["3"], "userId": "4", "nimId": "904"}
        text = "@Target 黑名单"
        mention(event, peer="904", text=text)
        payload.update(event.get_extra("wangshangliao_payload"))
    elif source == "wrong_client":
        rows.pop("3")
    event.set_extra("wangshangliao_payload", payload)

    reply = await step(value, event, text, native=True)

    if source == "conflict":
        assert "@成员与回复对象不是同一人" in reply
    else:
        assert "无法核实回复的同群原消息" in reply
        assert "请真正 @ 成员" in reply
    assert "可能已退群" not in reply
    assert store.read("1", "5") == (0, [])
    event.platform.execute_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["span", "many", "plain"])
async def test_invalid_mention_does_not_claim_member_is_missing(scope, change):
    value, event, rows, store = scope
    mention(event)
    payload = event.get_extra("wangshangliao_payload")
    rows.pop("3")
    if change == "span":
        payload["mention_spans"][0]["end"] -= 1
    elif change == "many":
        payload["mentions"].append("904")
    else:
        payload.update(mentions=[], mention_spans=[])

    with pytest.raises(OpenError, match="^blacklist_target$"):
        await direct(value, event)

    assert store.read("1", "5") == (0, [])
    event.platform.execute_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "outcome", "posts", "reads", "receipt_status"),
    [
        ("ok", "平台已受理禁言41760分钟。", 1, 2, "accepted"),
        ("directory", "群成员名单暂不可用，未提交禁言。", 0, 2, "rejected"),
        ("directory_http", "群成员名单暂不可用，未提交禁言。", 0, 2, "rejected"),
        ("directory_incomplete", "群成员名单不完整，未提交禁言。", 0, 2, "rejected"),
        ("directory_timeout", "核验超时，未提交禁言。", 0, 2, "rejected"),
        ("departed", "成员已不在当前群名单，未提交禁言。", 0, 2, "rejected"),
        ("demoted", "你的本群管理权限已变，未提交禁言。", 0, 2, "rejected"),
        ("bot_demoted", "机器人不是本群管理员，未提交禁言。", 0, 1, "rejected"),
        (
            "left_after_rejection",
            "旺商聊拒绝本次禁言（1021）。复查：成员已不在群。",
            1,
            3,
            "rejected",
        ),
        (
            "muted_after_rejection",
            "旺商聊拒绝本次禁言（1021）。复查：成员当前已禁言。",
            1,
            3,
            "rejected",
        ),
        ("unexplained_rejection", "旺商聊拒绝本次禁言（1021）。", 1, 3, "rejected"),
        ("timeout", "请求超时，禁言结果待核对，未自动重试。", 1, 2, "unknown"),
        ("receipt_unavailable", "禁言回执未保存，请在后台核对，勿重发。", 1, 2, None),
    ],
)
async def test_native_blacklist_persists_list_and_reports_actual_execution(
    scope, monkeypatch, change, outcome, posts, reads, receipt_status
):
    value, event, rows, store = scope
    adapter = event.platform
    adapter.members["5"] = {uid: row["nimId"] for uid, row in rows.items()}
    value.roster = open_service.OpenService.roster.__get__(value)
    monkeypatch.setattr(moderation, "instance_dir", lambda _: store.path.parent)
    if change == "receipt_unavailable":
        monkeypatch.setattr(
            type(store), "done", Mock(side_effect=sqlite3.OperationalError())
        )
    groups_read, reads_seen, mutations = 0, 0, []
    client = SimpleNamespace(fields=[0, 0, 0, "1"], lock=asyncio.Lock())
    adapter.business = client
    for name in ("execute_action", "execute_moderation", "_execute_moderation"):
        setattr(adapter, name, getattr(WangshangliaoAdapter, name).__get__(adapter))

    async def request(route, params, *, authorize=None):
        """Record authorized mock writes, separate from native preflight reads."""
        nonlocal groups_read, reads_seen
        if route == "/v1/group/get-group-list":
            groups_read += 1
            role = "MEMBER" if change == "bot_demoted" else "ADMIN"
            return {"member": [{"groupId": 5, "me": {"role": f"GROUP_ROLE_{role}"}}]}
        if route == "/v1/group/get-group-members":
            reads_seen += 1
            current = {uid: dict(row) for uid, row in rows.items()}
            if reads_seen == 2:
                if change == "directory":
                    raise BusinessError("business_rejected", -1)
                if change == "directory_http":
                    raise BusinessError("http_rejected", 502)
                if change == "directory_incomplete":
                    return {
                        "hasMore": True,
                        "groupMemberInfo": list(current.values()),
                    }
                if change == "directory_timeout":
                    raise TimeoutError()
                if change == "departed":
                    current.pop("3")
                if change == "demoted":
                    current["2"]["groupRole"] = "GROUP_ROLE_MEMBER"
            elif reads_seen == 3 and change == "left_after_rejection":
                current.pop("3")
            return {"groupMemberInfo": list(current.values())}
        assert route == "/v1/group/set-member-mute"
        async with client.lock:
            try:
                checked = authorize()
                if inspect.isawaitable(checked):
                    await checked
            except Exception as exc:
                exc.submitted = False
                raise
            mutations.append(params)
            if change.endswith("rejection"):
                exc = BusinessError("member_mute_rejected", 1021)
                exc.submitted = exc.provider_rejected = True
                raise exc
            if change == "timeout":
                raise TimeoutError()
            return {}

    client.request = request
    read_mutes = AsyncMock(
        return_value={"3"} if change == "muted_after_rejection" else set()
    )
    monkeypatch.setattr(member_blacklist, "muted_member_ids", read_mutes)
    mention(event, text="@Target 加黑")
    event.get_extra("wangshangliao_payload").update(
        sender="2", created_at=time.time() * 1000
    )

    reply = await step(value, event, "@Target 加黑", native=True)

    assert reply == f"已拉黑：Target。{outcome}"
    assert len(mutations) == posts
    assert reads_seen == reads and groups_read == 1
    adapter.get_moderation_members.assert_not_awaited()
    if change == "left_after_rejection":
        read_mutes.assert_not_awaited()
    elif change in {"muted_after_rejection", "unexplained_rejection"}:
        read_mutes.assert_awaited_once()
    version, entries = store.read("1", "5")
    assert version == 1 and entries[0]["member"] == "3"
    assert store.read("1", "6") == (0, [])
    if receipt_status is None:
        assert entries[0]["enforcement_status"] == "pending"
        assert json.loads(entries[0]["enforcement_result"]) == {}
        return
    receipt = json.loads(entries[0]["enforcement_result"])
    assert receipt["status"] == receipt_status
    assert receipt["submitted"] is bool(posts)
    if change in {"directory", "directory_http"}:
        assert receipt["error"] == "member_directory_rejected"
        assert receipt["provider_code"] == (-1 if change == "directory" else 502)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "message"),
    [
        ("blacklist_member_unavailable", "可能已退群或成员资料尚未同步"),
        ("blacklist_identity_changed", "当前成员身份绑定不一致或不唯一"),
        ("blacklist_target_conflict", "@成员与回复对象不是同一人"),
    ],
)
async def test_dashboard_maps_target_errors_without_generic_format_blame(
    monkeypatch, reason, message
):
    monkeypatch.setattr(
        dashboard,
        "request",
        SimpleNamespace(_request=SimpleNamespace(method="GET"), username="test"),
    )
    page = dashboard.DashboardPage(SimpleNamespace())
    page.authorize = AsyncMock()
    page.plugin = SimpleNamespace(
        open_service=SimpleNamespace(
            active=True,
            integrated=True,
            rpc=SimpleNamespace(
                lock=asyncio.Lock(),
                dispatch=AsyncMock(side_effect=OpenError(reason)),
            ),
        )
    )

    with pytest.raises(ApiError, match=message):
        await page.open_service()
