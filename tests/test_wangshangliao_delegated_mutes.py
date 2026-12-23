"""Report-member mute grants never become general administrator privileges."""

import asyncio
import copy
import json
import sqlite3
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

from astrbot.builtin_stars.wangshangliao_moderation import (
    automatic_whitelist,
    delegated_mutes,
    member_exemptions,
)
from astrbot.builtin_stars.wangshangliao_moderation.open_store import OpenError
from astrbot.builtin_stars.wangshangliao_moderation.syntax import (
    recognize_command,
)
from astrbot.core.platform.sources.wangshangliao.event import managed_group_control
from astrbot.core.platform.sources.wangshangliao.identity import ActorIdentity
from tests.test_wangshangliao_command_parity import setup as setup

pytestmark = pytest.mark.usefixtures("wsl_active_policy", "wsl_command_classifier")


@pytest_asyncio.fixture
async def scope(setup, tmp_path, monkeypatch):
    """Build a non-administrator delegate with separate report and grant files.

    Args:
        setup: Existing isolated native service.
        tmp_path: Private test persistence.
        monkeypatch: Scoped dependency replacements.

    Returns:
        Service, native event, mutable roster, grant path and temporary root.
    """
    value, _, event = setup
    monkeypatch.setattr(delegated_mutes, "instance_dir", lambda _: tmp_path)
    monkeypatch.setattr(member_exemptions, "instance_dir", lambda _: tmp_path)
    monkeypatch.setattr(automatic_whitelist, "instance_dir", lambda _: tmp_path)
    monkeypatch.setattr(
        "astrbot.builtin_stars.wangshangliao_moderation.speech_activity.instance_dir",
        lambda _: tmp_path,
    )
    report = {
        "account": "1",
        "groups": [{"id": "5", "name": "Group"}],
        "members": [{"id": "4", "name": "Delegate"}],
    }
    (tmp_path / "speech_report.json").write_text(json.dumps(report))
    grant = tmp_path / "mute_delegates.json"
    grant.write_text(json.dumps({"account": "1", "groups": ["5"], "members": ["4"]}))
    rows = copy.deepcopy(value.roster.return_value)
    rows["4"] = {
        "userId": "4",
        "nimId": "904",
        "groupRole": "GROUP_ROLE_MEMBER",
        "userNick": "Delegate",
    }
    event.message_obj.sender.user_id = "4"
    event.actor_identity = ActorIdentity("1", "4", "904", "4")
    event.platform.members["5"] = {uid: str(row["nimId"]) for uid, row in rows.items()}
    text = "@Target 禁言128"
    event.message_str = text
    payload = event.get_extra("wangshangliao_payload")
    payload.update(
        text=text,
        sender="4",
        mentions=["903"],
        mention_spans=[{"uid": "903", "nick": "Target", "start": 0, "end": 7}],
    )
    value.roster = AsyncMock(side_effect=lambda *a, **kw: copy.deepcopy(rows))
    monkeypatch.setattr(delegated_mutes, "is_exempt", lambda *a: False)
    monkeypatch.setattr(delegated_mutes, "is_managed_account", lambda _: False)
    monkeypatch.setattr(
        delegated_mutes, "muted_member_ids", AsyncMock(return_value=set())
    )
    await value.delegated_mutes.refresh(event.platform)

    async def execute(request, *, authorize):
        await authorize()
        return {"status": "accepted", "operation": request.operation}

    event.platform.execute_action.side_effect = execute
    return value, event, rows, grant, tmp_path


@pytest_asyncio.fixture(params=["manual", "automatic", "both"])
async def whitelist_scope(scope, monkeypatch, request):
    """Seed real scoped exemptions and unrelated bindings for override tests.

    Args:
        scope: Isolated delegate, native identities and persistence.
        monkeypatch: Scoped exemption lookup restoration.
        request: Manual, automatic or overlapping exemption source.

    Returns:
        Original scope with an effectively whitelisted ordinary target.
    """
    _, _, _, _, root = scope
    monkeypatch.setattr(delegated_mutes, "is_exempt", member_exemptions.is_exempt)
    for group, member, peer in [("6", "3", "903"), ("5", "4", "904")]:
        member_exemptions.set_exemption(
            "fixture",
            "1",
            group,
            member,
            peer,
            enabled=True,
            actor="server/test",
            reason="Unrelated grant",
            guard=lambda: None,
        )
    if request.param in {"manual", "both"}:
        member_exemptions.set_exemption(
            "fixture",
            "1",
            "5",
            "3",
            "903",
            enabled=True,
            actor="server/test",
            reason="Target manual grant",
            guard=lambda: None,
        )
    if request.param in {"automatic", "both"}:
        now = time.time()
        day = datetime.fromtimestamp(now, ZoneInfo("Asia/Shanghai")).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        with sqlite3.connect(root / "automatic_exemptions.sqlite3") as db:
            db.execute(
                "CREATE TABLE automatic_exemptions("
                "account TEXT,group_id TEXT,member TEXT,peer TEXT,name TEXT,"
                "messages INTEGER,day_start REAL,valid_until REAL,"
                "ranking_day TEXT,last_activity REAL)"
            )
            db.execute(
                "INSERT INTO automatic_exemptions VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    "1",
                    "5",
                    "3",
                    "903",
                    "Target",
                    150,
                    day.timestamp(),
                    now + 90,
                    "yesterday",
                    now - 60,
                ),
            )
    assert member_exemptions.is_exempt("fixture", "1", "5", "3", "903")
    return scope


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("@大蛤 禁言128", "禁言 @大蛤 128"),
        ("@大蛤 禁言 128", "禁言 @大蛤 128"),
        ("@大蛤 禁言128分钟", "禁言 @大蛤 128"),
        ("@大蛤 禁言30分", "禁言 @大蛤 30"),
        ("@大蛤 禁言30分钟。", "禁言 @大蛤 30"),
        ("@大蛤 禁言。", "禁言 @大蛤"),
        ("@大蛤 禁言", "禁言 @大蛤"),
        ("@Name With Space 禁言 128", "禁言 @Name With Space 128"),
        ("@大蛤 禁言0", "禁言 @大蛤 0"),
        ("@大蛤 禁言1441", "禁言 @大蛤 1441"),
        ("不要@大蛤 禁言128", ""),
        ("@大蛤 禁言128 然后踢人", ""),
        ("@大蛤 禁言128\n加黑", ""),
        ("@大蛤 禁言-1", ""),
        ("@大蛤 禁言1.5", ""),
        ("@大蛤 今天不禁言", ""),
        ("@大蛤 禁言是什么意思", ""),
    ],
)
def test_exact_mention_suffix_syntax(text, expected):
    assert recognize_command(text) == expected


@pytest.mark.asyncio
async def test_nonadmin_report_delegate_can_only_submit_scoped_mute(scope):
    value, event, _, _, _ = scope
    assert not value.management.allowed(event, "5")
    result = await value.manager_command(event, recognize_command(event.message_str))
    assert "128分钟" in result
    request = event.platform.execute_action.await_args.args[0]
    assert (request.action, request.group, request.member, request.minutes) == (
        "mute",
        5,
        3,
        128,
    )
    assert request.expected_nim == "903"
    assert request.delegated_mute is True
    assert request.blacklist_intent is None
    for verify in delegated_mutes.muted_member_ids.await_args_list:
        assert verify.kwargs["directory"] == {
            "complete": True,
            "groupMemberInfo": list(value.roster.side_effect().values()),
        }
    assert not value.management.allowed(event, "5")
    for command in ("踢出 @Target", "白名单 @Target", "黑名单 @Target", "解禁 @Target"):
        event.platform.execute_action.reset_mock()
        try:
            reply = await value.manager_command(event, command)
        except OpenError:
            pass
        else:
            assert reply != "禁言已受理：128分钟。"
        event.platform.execute_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("minutes", ["0", "4321", "99999", "", "-1", "1.5"])
async def test_duration_is_explicit_bounded_integer(scope, minutes):
    value, event, *_ = scope
    result = await value.manager_command(event, "禁言 @Target " + minutes)
    assert "1至4320" in result
    event.platform.execute_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("minutes", [1, 1440, 1441, 4320])
async def test_duration_boundaries(scope, minutes):
    value, event, *_ = scope
    reply = await value.manager_command(event, f"禁言 @Target {minutes}")
    assert f"{minutes}分钟" in reply


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["missing", "wrong_account", "wrong_group", "report"]
)
async def test_grants_do_not_follow_reports_or_cross_scope(scope, change):
    value, event, _, path, root = scope
    if change == "missing":
        path.unlink()
    elif change == "report":
        (root / "speech_report.json").unlink()
    else:
        config = json.loads(path.read_text())
        config["account" if change == "wrong_account" else "groups"] = (
            "8" if change == "wrong_account" else ["6"]
        )
        path.write_text(json.dumps(config))
    reply = await value.manager_command(event, "禁言 @Target 128")
    assert reply == "未执行：你没有本群专属禁言授权。"
    event.platform.execute_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_additional_grants_stay_in_their_configured_report_group(scope):
    value, event, _, path, root = scope
    report_path = root / "speech_report.json"
    report = json.loads(report_path.read_text())
    report["groups"].append({"id": "6", "name": "Other group"})
    report["members"].append({"id": "7", "name": "Additional delegate"})
    report_path.write_text(json.dumps(report))
    config = json.loads(path.read_text())
    config["groups"].extend(["6", "8"])
    config["members"] = ["7"]
    config["group_members"] = {"5": ["4", "7", "9"], "8": ["4"]}
    path.write_text(json.dumps(config))

    grants = delegated_mutes.read_grants(event.platform.config["id"], "1")
    assert grants == {"5": ["7", "4"], "6": ["7"]}
    await value.delegated_mutes.refresh(event.platform)
    assert value.delegated_mutes.grants["1"] == grants
    result = await value.manager_command(event, "禁言 @Target 128")
    assert "128分钟" in result
    request = event.platform.execute_action.await_args.args[0]
    assert (request.group, request.minutes, request.delegated_mute) == (5, 128, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("group_members", [[], {"6": ["4"]}, {"5": ["4", "4"]}])
async def test_invalid_group_specific_grants_fail_closed(scope, group_members):
    value, event, _, path, _ = scope
    config = json.loads(path.read_text())
    config["group_members"] = group_members
    path.write_text(json.dumps(config))

    reply = await value.manager_command(event, "禁言 @Target 128")
    assert reply == "未执行：你没有本群专属禁言授权。"
    event.platform.execute_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["fake", "multiple", "span", "mismatch", "quote"])
async def test_real_unique_target_is_required(scope, change):
    value, event, *_ = scope
    payload = event.get_extra("wangshangliao_payload")
    command = "禁言 @Target 128"
    if change == "fake":
        payload.update(mentions=[], mention_spans=[])
    elif change == "multiple":
        payload["mentions"] = ["903", "902"]
    elif change == "span":
        payload["mention_spans"][0]["start"] = 1
    elif change == "mismatch":
        command = "禁言 @Another 128"
    else:
        payload["reply"] = {"server": "", "client": ""}
    with pytest.raises(OpenError):
        await value.manager_command(event, command)
    event.platform.execute_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("protection", "reason"),
    [
        ("admin", "delegated_mute_target_admin"),
        ("owner", "delegated_mute_target_admin"),
        ("bot", "delegated_mute_target_bot"),
        ("muted", "delegated_mute_existing"),
        ("role_unknown", "delegated_mute_protected"),
        ("bot_demoted", "moderation_permission"),
    ],
)
@pytest.mark.parametrize("minutes", [128, 4320])
async def test_protected_and_existing_mutes_are_not_overridden(
    scope, monkeypatch, protection, reason, minutes
):
    value, event, rows, *_ = scope
    if protection == "admin":
        rows["3"]["groupRole"] = "GROUP_ROLE_ADMIN"
    elif protection == "owner":
        rows["3"]["groupRole"] = "GROUP_ROLE_OWNER"
    elif protection == "bot":
        monkeypatch.setattr(delegated_mutes, "is_managed_account", lambda _: True)
    elif protection == "muted":
        delegated_mutes.muted_member_ids.return_value = {"3"}
    elif protection == "role_unknown":
        rows["3"]["groupRole"] = ""
    else:
        rows["1"]["groupRole"] = "GROUP_ROLE_MEMBER"
    with pytest.raises(OpenError, match=f"^{reason}$"):
        await value.manager_command(event, f"禁言 @Target {minutes}")
    event.platform.execute_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("already_muted", [False, True])
@pytest.mark.parametrize("minutes", [128, 4320])
async def test_blacklist_enrollment_does_not_protect_an_unmuted_target(
    scope, monkeypatch, already_muted, minutes
):
    value, event, rows, _, root = scope
    from astrbot.core.platform.sources.wangshangliao import blacklist

    monkeypatch.setattr(blacklist, "instance_dir", lambda _: root)
    store = blacklist.BlacklistStore(event.platform.config["id"])
    store.set_member(
        "1", "5", "3", "903", "Old name", True, "dashboard/test", lambda: None
    )
    store.configure("1", "5", 10080, "dashboard/test", lambda: None)
    with sqlite3.connect(store.path) as db:
        before = list(db.iterdump())
    event.platform.config["moderation"]["permissions"]["5"].append("recall")
    value.member_evidence[("1", "5")] = copy.deepcopy(rows)
    delegated_mutes.muted_member_ids.return_value = {"3"} if already_muted else set()
    value.message_recalls.delegate = AsyncMock(return_value=None)
    if already_muted:
        with pytest.raises(OpenError, match="^delegated_mute_existing$"):
            await value.manager_command(event, f"禁言 @Target {minutes}")
        event.platform.execute_action.assert_not_awaited()
        value.message_recalls.delegate.assert_not_awaited()
    else:
        result = await value.manager_command(event, f"禁言 @Target {minutes}")
        assert f"禁言已受理：{minutes}分钟。" in result
        request = event.platform.execute_action.await_args.args[0]
        assert request.minutes == minutes
        assert request.delegated_mute is True
        assert request.blacklist_intent is None
        value.message_recalls.delegate.assert_awaited_once()
        await value.message_recalls.delegate.await_args.args[-1]()
    with sqlite3.connect(store.path) as db:
        assert list(db.iterdump()) == before


@pytest.mark.asyncio
async def test_self_target_has_specific_rejection(scope):
    value, event, *_ = scope
    event.get_extra("wangshangliao_payload").update(
        text="@Delegate 禁言128",
        mentions=["904"],
        mention_spans=[{"uid": "904", "nick": "Delegate", "start": 0, "end": 9}],
    )
    with pytest.raises(OpenError, match="^delegated_mute_self$"):
        await value.manager_command(event, "禁言 @Delegate 128")
    event.platform.execute_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["GROUP_ROLE_ADMIN", "GROUP_ROLE_OWNER"])
async def test_group_feedback_names_the_actual_target_protection(scope, role):
    value, event, rows, *_ = scope
    event.platform.config = value.policy_values("1", event.platform.config)
    payload = event.get_extra("wangshangliao_payload")
    from astrbot.core.platform.sources.wangshangliao.group_scope import group_revision

    payload["_open_revision"] = group_revision(event.platform.config, "5")
    value.navigation.handle = AsyncMock(return_value=False)
    rows["3"]["groupRole"] = role
    await value.on_event(event)
    reply = event.platform.send_reply_text.await_args.args[2]
    assert "目标当前是群主或管理员" in reply
    assert "或黑名单成员" not in reply
    event.platform.execute_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["grant", "pause", "identity", "promotion", "caller"]
)
@pytest.mark.parametrize("minutes", [128, 4320])
async def test_queued_action_rechecks_revocation_and_native_identity(
    scope, change, minutes
):
    value, event, rows, grant, _ = scope

    async def waiting(request, *, authorize):
        if change == "grant":
            grant.unlink()
        elif change == "pause":
            value.settings["paused"] = True
        elif change == "promotion":
            rows["3"]["groupRole"] = "GROUP_ROLE_ADMIN"
        elif change == "caller":
            rows.pop("4")
        else:
            rows["3"]["nimId"] = "999"
        await authorize()
        pytest.fail("Revoked action reached submission")

    event.platform.execute_action.side_effect = waiting
    with pytest.raises(OpenError):
        await value.manager_command(event, f"禁言 @Target {minutes}")


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["roster", "fence", "submitted"])
async def test_mute_timeout_only_reports_not_sent_before_submission(scope, stage):
    value, event, *_ = scope
    error = delegated_mutes.BusinessError("transport_timeout")
    error.submitted = stage != "fence"
    if stage == "roster":
        value.roster.side_effect = error
    else:
        event.platform.execute_action.side_effect = error
    expected_error = (
        delegated_mutes.BusinessError if stage == "submitted" else OpenError
    )
    expected_reason = (
        "transport_timeout" if stage == "submitted" else "moderation_lookup_timeout"
    )
    with pytest.raises(expected_error, match=expected_reason):
        await value.manager_command(event, "禁言 @Target 128")
    assert event.platform.execute_action.await_count == int(stage != "roster")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["accepted", "rejected", "unknown"])
async def test_receipt_feedback_does_not_retry_or_claim_success(scope, status):
    value, event, *_ = scope
    event.platform.execute_action.side_effect = None
    event.platform.execute_action.return_value = {"status": status}
    result = await value.manager_command(event, "禁言 @Target 128")
    assert {"accepted": "受理", "rejected": "拒绝", "unknown": "待核对"}[
        status
    ] in result
    event.platform.execute_action.assert_awaited_once()


@pytest.mark.asyncio
async def test_transport_exception_allows_mute_not_other_management(scope):
    value, event, *_ = scope
    event.platform.config = value.policy_values("1", event.platform.config)
    payload = event.get_extra("wangshangliao_payload")
    from astrbot.core.platform.sources.wangshangliao.group_scope import group_revision

    payload.update(
        _open_revision=group_revision(event.platform.config, "5"),
        recall_route={"peer": "904"},
    )
    event.platform.config.update(_business_active=True)
    assert managed_group_control(event.platform, "5", payload) == "禁言 @Target 128"
    payload["text"] = "踢出 @Target"
    assert managed_group_control(event.platform, "5", payload) == ""
    payload["text"] = "@Target 黑名单"
    assert managed_group_control(event.platform, "5", payload) == ""


@pytest.mark.asyncio
async def test_full_group_event_routes_to_delegate_without_ai_or_admin_upgrade(scope):
    value, event, *_ = scope
    event.platform.config = value.policy_values("1", event.platform.config)
    payload = event.get_extra("wangshangliao_payload")
    from astrbot.core.platform.sources.wangshangliao.group_scope import group_revision

    payload["_open_revision"] = group_revision(event.platform.config, "5")
    value.navigation.handle = AsyncMock(return_value=False)
    await value.on_event(event)
    event.platform.execute_action.assert_awaited_once()
    assert "128分钟" in event.platform.send_reply_text.await_args.args[2]
    assert not value.management.allowed(event, "5")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "minutes", "has_mention", "feedback"),
    [
        ("@Target 禁言30分", 30, True, ""),
        ("@Target 禁言30分钟。", 30, True, ""),
        ("禁言 @Target 30分", 30, True, ""),
        ("禁言 @Target 30分钟。", 30, True, ""),
        ("@Target 禁言", None, True, "缺少禁言时长"),
        ("@Target 禁言。", None, True, "缺少禁言时长"),
        ("@Target 禁言8888", None, True, "禁言时长超出范围"),
        ("@Target 禁言288", None, False, "请用群聊的 @ 功能选择一名成员"),
    ],
)
@pytest.mark.parametrize("reply_enabled", [True, False])
async def test_mute_format_receives_specific_feedback(
    scope, text, minutes, has_mention, feedback, reply_enabled
):
    value, event, *_ = scope
    event.message_str = text
    payload = event.get_extra("wangshangliao_payload")
    start = text.index("@Target")
    payload.update(
        text=text,
        mentions=["903"] if has_mention else [],
        mention_spans=[
            {"uid": "903", "nick": "Target", "start": start, "end": start + 7}
        ]
        if has_mention
        else [],
        recall_route={"peer": "904"},
    )
    event.platform.config = value.policy_values("1", event.platform.config)
    from astrbot.core.platform.sources.wangshangliao.group_scope import group_revision

    payload["_open_revision"] = group_revision(event.platform.config, "5")
    event.platform.config["reply_groups"] = {"5": reply_enabled}
    event.platform.config["_business_active"] = True
    admitted = managed_group_control(event.platform, "5", payload)
    assert admitted == recognize_command(text) and admitted.startswith("禁言 ")
    event.set_extra("_wsl_managed_group_control", admitted)
    value.navigation.handle = AsyncMock(return_value=False)
    value.rule_replies.observe = AsyncMock(return_value=False)
    await value.on_event(event)
    event.platform.send_reply_text.assert_awaited_once()
    reply = event.platform.send_reply_text.await_args.args[2]
    if minutes is None:
        assert "未执行" in reply and feedback in reply
        value.roster.assert_not_awaited()
        event.platform.execute_action.assert_not_awaited()
    else:
        assert f"禁言已受理：{minutes}分钟。" in reply
        assert event.platform.execute_action.await_args.args[0].minutes == minutes
    assert not hasattr(value, "group_ai")
    value.rule_replies.observe.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("promote", [False, True])
async def test_intermediate_fences_are_local_but_http_fence_reloads_roster(
    scope, promote
):
    value, event, rows, *_ = scope
    client = object.__new__(delegated_mutes.BusinessClient)
    event.platform.business = client

    async def execute(request, *, authorize):
        before = value.roster.await_count
        for _ in range(4):
            await authorize()
        assert value.roster.await_count == before
        client._authorization_task = asyncio.current_task()
        if promote:
            rows["3"]["groupRole"] = "GROUP_ROLE_ADMIN"
        try:
            await authorize()
        finally:
            client._authorization_task = None
        return {"status": "accepted"}

    event.platform.execute_action.side_effect = execute
    if promote:
        with pytest.raises(OpenError, match="delegated_mute_target_admin"):
            await value.manager_command(event, "禁言 @Target 128")
    else:
        assert "128分钟" in await value.manager_command(event, "禁言 @Target 128")
    assert value.roster.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown", [False, True])
@pytest.mark.parametrize("minutes", [128, 1441, 4320])
async def test_native_operation_preserves_minutes_and_never_replays_same_message(
    scope, monkeypatch, unknown, minutes
):
    value, event, rows, _, root = scope
    from astrbot.core.platform.sources.wangshangliao import moderation
    from tests.fixtures.wsl_actions import bind_action_port

    monkeypatch.setattr(moderation, "instance_dir", lambda _: root / "operations")
    monkeypatch.setattr(moderation, "is_managed_account", lambda _: False)
    writes = []

    async def request(route, params, *, authorize=None):
        if authorize:
            await authorize()
        if route == "/v1/group/get-group-list":
            return {"owner": [{"groupId": "5", "me": {"role": "GROUP_ROLE_ADMIN"}}]}
        if route == "/v1/group/get-group-members":
            return {"groupMemberInfo": list(copy.deepcopy(rows).values())}
        assert route == "/v1/group/set-member-mute"
        writes.append(params)
        if unknown:
            raise TimeoutError()
        return {}

    client = SimpleNamespace(fields=[0, 0, 0, "1"], request=request)

    async def execute(
        operation,
        action,
        group,
        member,
        text="",
        *,
        minutes,
        action_check,
        delegated_mute=False,
        expected_nim=None,
    ):
        return await moderation.execute(
            client,
            "fixture",
            "1",
            operation,
            action,
            group,
            member,
            minutes=minutes,
            authorize=action_check,
            delegated_mute=delegated_mute,
            expected_nim=expected_nim,
        )

    bind_action_port(event.platform)
    event.platform.execute_moderation.side_effect = execute
    first = await value.manager_command(event, f"禁言 @Target {minutes}")
    second = await value.manager_command(event, f"禁言 @Target {minutes}")
    assert first == second
    assert ("待核对" if unknown else "受理") in first
    assert writes == [{"groupId": 5, "userId": 3, "min": minutes}]


@pytest.mark.asyncio
@pytest.mark.parametrize("blacklisted", [False, True])
async def test_three_day_mute_reaches_real_adapter_and_native_ledger(
    scope, monkeypatch, blacklisted
):
    value, event, rows, _, root = scope
    from astrbot.core.platform.sources.wangshangliao import blacklist, moderation
    from astrbot.core.platform.sources.wangshangliao.adapter import WangshangliaoAdapter
    from tests.fixtures.wsl_actions import bind_action_port

    monkeypatch.setattr(moderation, "instance_dir", lambda _: root / "operations")
    monkeypatch.setattr(moderation, "is_managed_account", lambda _: False)
    if blacklisted:
        monkeypatch.setattr(blacklist, "instance_dir", lambda _: root)
        store = blacklist.BlacklistStore(event.platform.config["id"])
        store.set_member(
            "1", "5", "3", "903", "Old name", True, "dashboard/test", lambda: None
        )
        with sqlite3.connect(store.path) as db:
            before = list(db.iterdump())
    writes = []

    async def request(route, params, *, authorize=None):
        if authorize:
            await authorize()
        if route == "/v1/group/get-group-list":
            return {"owner": [{"groupId": "5", "me": {"role": "GROUP_ROLE_ADMIN"}}]}
        if route == "/v1/group/get-group-members":
            return {"groupMemberInfo": list(copy.deepcopy(rows).values())}
        assert route == "/v1/group/set-member-mute"
        writes.append(params)
        return {}

    adapter = event.platform
    adapter.business = SimpleNamespace(fields=[0, 0, 0, "1"], request=request)
    adapter.stopping = asyncio.Event()
    adapter.get_moderation_members = AsyncMock(
        return_value={"complete": True, "groupMemberInfo": list(rows.values())}
    )
    bind_action_port(adapter)
    adapter.execute_moderation = WangshangliaoAdapter.execute_moderation.__get__(
        adapter
    )
    adapter._execute_moderation = WangshangliaoAdapter._execute_moderation.__get__(
        adapter
    )
    assert "4320分钟" in await value.manager_command(event, "禁言 @Target 4320")
    adapter.get_moderation_members.assert_not_awaited()
    assert writes == [{"groupId": 5, "userId": 3, "min": 4320}]
    if blacklisted:
        with sqlite3.connect(store.path) as db:
            assert list(db.iterdump()) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "promote", "revoke", "already_muted"])
async def test_delegated_intermediate_snapshot_cannot_authorize_submission(
    scope, monkeypatch, change
):
    value, event, rows, grant, root = scope
    from astrbot.core.platform.sources.wangshangliao import moderation
    from astrbot.core.platform.sources.wangshangliao.adapter import WangshangliaoAdapter
    from tests.fixtures.wsl_actions import bind_action_port

    monkeypatch.setattr(moderation, "instance_dir", lambda _: root / "operations")
    monkeypatch.setattr(moderation, "is_managed_account", lambda _: False)
    adapter = event.platform
    client = object.__new__(delegated_mutes.BusinessClient)
    client.fields = [0, 0, 0, "1"]
    adapter.business = client
    adapter.stopping = asyncio.Event()
    initial = {"complete": True, "groupMemberInfo": list(copy.deepcopy(rows).values())}
    adapter.get_moderation_members = AsyncMock(return_value=initial)
    writes = []

    async def native_mutes(*args, **kwargs):
        assert client._authorization_task is asyncio.current_task()
        return {"3"} if change == "already_muted" else set()

    delegated_mutes.muted_member_ids.side_effect = native_mutes

    async def request(route, params, *, authorize=None):
        if route == "/v1/group/get-group-list":
            return {"owner": [{"groupId": "5", "me": {"role": "GROUP_ROLE_ADMIN"}}]}
        assert route == "/v1/group/set-member-mute"
        if change == "promote":
            rows["3"]["groupRole"] = "GROUP_ROLE_ADMIN"
        elif change == "revoke":
            grant.unlink()
        client._authorization_task = asyncio.current_task()
        try:
            await authorize()
        finally:
            client._authorization_task = None
        writes.append(params)
        return {}

    client.request = request
    bind_action_port(adapter)
    adapter.execute_moderation = WangshangliaoAdapter.execute_moderation.__get__(
        adapter
    )
    adapter._execute_moderation = WangshangliaoAdapter._execute_moderation.__get__(
        adapter
    )
    reply = await value.manager_command(event, "禁言 @Target 128")
    adapter.get_moderation_members.assert_awaited_once_with("5", max_age=1)
    if change in {"none", "already_muted"}:
        delegated_mutes.muted_member_ids.assert_awaited_once()
    else:
        delegated_mutes.muted_member_ids.assert_not_awaited()
    if change == "none":
        assert "128分钟" in reply
        assert writes == [{"groupId": 5, "userId": 3, "min": 128}]
        assert value.roster.await_count == 2
    else:
        assert not writes
        assert "已受理" not in reply


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["grant", "exempt", "muted"])
async def test_authority_change_during_native_mute_lookup_stops_submission(
    scope, monkeypatch, change
):
    value, event, _, grant, _ = scope
    protected = False
    calls = 0
    monkeypatch.setattr(delegated_mutes, "is_exempt", lambda *a: protected)

    async def lookup(*a, **kw):
        nonlocal protected, calls
        calls += 1
        if calls == 2:
            if change == "grant":
                grant.unlink()
            elif change == "muted":
                return {"3"}
            else:
                protected = True
        return set()

    delegated_mutes.muted_member_ids.side_effect = lookup
    with pytest.raises(OpenError):
        await value.manager_command(event, "禁言 @Target 128")
    event.platform.execute_action.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("minutes", [128, 4320])
@pytest.mark.parametrize("native_fence", [False, True])
async def test_explicit_mute_removes_only_target_exemption_at_submission(
    whitelist_scope, minutes, native_fence
):
    value, event, rows, _, root = whitelist_scope
    adapter = event.platform
    adapter.config["moderation"]["permissions"]["5"].append("recall")
    value.member_evidence[("1", "5")] = copy.deepcopy(rows)
    value.message_recalls.delegate = AsyncMock(return_value=None)
    if native_fence:
        adapter.business = object.__new__(delegated_mutes.BusinessClient)

    async def execute(request, *, authorize):
        assert member_exemptions.is_exempt("fixture", "1", "5", "3", "903")
        if native_fence:
            await authorize()
            assert member_exemptions.is_exempt("fixture", "1", "5", "3", "903")
            adapter.business._authorization_task = asyncio.current_task()
        try:
            await authorize()
            await authorize()
        finally:
            if native_fence:
                adapter.business._authorization_task = None
        assert not member_exemptions.is_exempt("fixture", "1", "5", "3", "903")
        return {"status": "accepted", "operation": request.operation}

    adapter.execute_action.side_effect = execute
    reply = await value.manager_command(event, f"禁言 @Target {minutes}")
    assert reply.startswith("已移出白名单。禁言已受理")
    assert f"{minutes}分钟" in reply
    assert member_exemptions.is_exempt("fixture", "1", "6", "3", "903")
    assert member_exemptions.is_exempt("fixture", "1", "5", "4", "904")
    assert automatic_whitelist.read_automatic("fixture", "1", "5") == {}
    value.message_recalls.delegate.assert_awaited_once()
    await value.message_recalls.delegate.await_args.args[-1]()
    with sqlite3.connect(root / "member_exemptions.sqlite3") as db:
        records = db.execute(
            "SELECT enabled,actor,reason FROM exemption_audit "
            "WHERE account='1' AND group_id='5' AND member='3' AND enabled=0"
        ).fetchall()
    assert len(records) == 1
    assert records[0][1].startswith("server/delegate-mute/4/")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["minutes", "mention", "admin", "owner", "bot", "muted", "grant"]
)
async def test_invalid_or_protected_command_never_removes_whitelist(
    whitelist_scope, monkeypatch, change
):
    value, event, rows, grant, _ = whitelist_scope
    command = "禁言 @Target 128"
    if change == "minutes":
        command = "禁言 @Target 0"
    elif change == "mention":
        event.get_extra("wangshangliao_payload")["mentions"] = []
    elif change in {"admin", "owner"}:
        rows["3"]["groupRole"] = "GROUP_ROLE_" + change.upper()
    elif change == "bot":
        monkeypatch.setattr(delegated_mutes, "is_managed_account", lambda _: True)
    elif change == "muted":
        delegated_mutes.muted_member_ids.return_value = {"3"}
    else:
        grant.unlink()
    try:
        await value.manager_command(event, command)
    except OpenError:
        pass
    event.platform.execute_action.assert_not_awaited()
    assert member_exemptions.is_exempt("fixture", "1", "5", "3", "903")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["grant", "promotion", "pause"])
async def test_revocation_while_waiting_for_http_does_not_remove_whitelist(
    whitelist_scope, change
):
    value, event, rows, grant, _ = whitelist_scope
    adapter = event.platform
    adapter.business = object.__new__(delegated_mutes.BusinessClient)

    async def execute(request, *, authorize):
        await authorize()
        assert member_exemptions.is_exempt("fixture", "1", "5", "3", "903")
        if change == "grant":
            grant.unlink()
        elif change == "promotion":
            rows["3"]["groupRole"] = "GROUP_ROLE_ADMIN"
        else:
            value.settings["paused"] = True
        adapter.business._authorization_task = asyncio.current_task()
        try:
            await authorize()
        finally:
            adapter.business._authorization_task = None
        pytest.fail("Revoked command reached submission")

    adapter.execute_action.side_effect = execute
    with pytest.raises(OpenError):
        await value.manager_command(event, "禁言 @Target 128")
    assert member_exemptions.is_exempt("fixture", "1", "5", "3", "903")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["rejected", "unknown", "exception"])
async def test_partial_result_reports_removed_whitelist_without_claiming_mute(
    whitelist_scope, status
):
    value, event, *_ = whitelist_scope
    value.message_recalls.delegate = AsyncMock()

    async def execute(request, *, authorize):
        await authorize()
        if status == "exception":
            raise OpenError("delegated_mute_revoked")
        return {"status": status}

    event.platform.execute_action.side_effect = execute
    reply = await value.manager_command(event, "禁言 @Target 128")
    assert "已移出白名单" in reply
    assert {"rejected": "拒绝", "unknown": "待核对", "exception": "未获成功回执"}[
        status
    ] in reply
    assert "禁言已受理" not in reply
    assert not member_exemptions.is_exempt("fixture", "1", "5", "3", "903")
    value.message_recalls.delegate.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_whitelist_readdition_stops_recalls_without_removing_again(
    whitelist_scope,
):
    value, event, rows, _, root = whitelist_scope
    event.platform.config["moderation"]["permissions"]["5"].append("recall")
    value.member_evidence[("1", "5")] = copy.deepcopy(rows)
    value.message_recalls.delegate = AsyncMock(return_value=None)
    assert "已移出白名单" in await value.manager_command(event, "禁言 @Target 128")
    member_exemptions.set_exemption(
        "fixture",
        "1",
        "5",
        "3",
        "903",
        enabled=True,
        actor="server/admin",
        reason="New administrator decision",
        guard=lambda: None,
    )
    with pytest.raises(OpenError, match="delegated_mute_exempt"):
        await value.message_recalls.delegate.await_args.args[-1]()
    assert member_exemptions.is_exempt("fixture", "1", "5", "3", "903")
    with sqlite3.connect(root / "member_exemptions.sqlite3") as db:
        assert (
            db.execute(
                "SELECT COUNT(*) FROM exemption_audit "
                "WHERE member='3' AND group_id='5' AND enabled=0"
            ).fetchone()[0]
            == 1
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown", [False, True])
async def test_native_duplicate_does_not_remove_a_new_whitelist_grant(
    whitelist_scope, monkeypatch, unknown
):
    value, event, rows, _, root = whitelist_scope
    from astrbot.core.platform.sources.wangshangliao import moderation
    from tests.fixtures.wsl_actions import bind_action_port

    monkeypatch.setattr(moderation, "instance_dir", lambda _: root / "operations")
    monkeypatch.setattr(moderation, "is_managed_account", lambda _: False)
    writes = []
    client = object.__new__(delegated_mutes.BusinessClient)
    client.fields = [0, 0, 0, "1"]
    event.platform.business = client

    async def request(route, params, *, authorize=None):
        if route == "/v1/group/get-group-list":
            return {"owner": [{"groupId": "5", "me": {"role": "GROUP_ROLE_ADMIN"}}]}
        if route == "/v1/group/get-group-members":
            return {"groupMemberInfo": list(copy.deepcopy(rows).values())}
        assert route == "/v1/group/set-member-mute"
        client._authorization_task = asyncio.current_task()
        try:
            if authorize:
                await authorize()
            assert not member_exemptions.is_exempt("fixture", "1", "5", "3", "903")
            writes.append(params)
            if unknown:
                raise TimeoutError()
            return {}
        finally:
            client._authorization_task = None

    client.request = request

    async def execute(
        operation,
        action,
        group,
        member,
        text="",
        *,
        minutes,
        action_check,
        delegated_mute=False,
        expected_nim=None,
    ):
        return await moderation.execute(
            client,
            "fixture",
            "1",
            operation,
            action,
            group,
            member,
            minutes=minutes,
            authorize=action_check,
            delegated_mute=delegated_mute,
            expected_nim=expected_nim,
        )

    bind_action_port(event.platform)
    event.platform.execute_moderation.side_effect = execute
    first = await value.manager_command(event, "禁言 @Target 128")
    assert "已移出白名单" in first
    member_exemptions.set_exemption(
        "fixture",
        "1",
        "5",
        "3",
        "903",
        enabled=True,
        actor="server/admin",
        reason="New administrator decision",
        guard=lambda: None,
    )
    second = await value.manager_command(event, "禁言 @Target 128")
    assert "已移出白名单" not in second
    assert ("待核对" if unknown else "受理") in second
    assert member_exemptions.is_exempt("fixture", "1", "5", "3", "903")
    assert writes == [{"groupId": 5, "userId": 3, "min": 128}]


@pytest.mark.asyncio
async def test_concurrent_list_change_aborts_without_deleting_target(
    whitelist_scope, monkeypatch
):
    value, event, *_ = whitelist_scope
    read = member_exemptions.read_exemptions

    def concurrent(*args, **kwargs):
        version, entries = read(*args, **kwargs)
        member_exemptions.set_exemption(
            "fixture",
            "1",
            "5",
            "4",
            "904",
            enabled=True,
            actor="server/admin",
            reason="Concurrent administrator decision",
            guard=lambda: None,
        )
        return version, entries

    monkeypatch.setattr(delegated_mutes, "read_exemptions", concurrent)
    with pytest.raises(OpenError, match="delegated_mute_exempt"):
        await value.manager_command(event, "禁言 @Target 128")
    assert member_exemptions.is_exempt("fixture", "1", "5", "3", "903")


@pytest.mark.asyncio
async def test_real_group_route_announces_whitelist_removal_and_mute(whitelist_scope):
    value, event, *_ = whitelist_scope
    event.platform.config = value.policy_values("1", event.platform.config)
    from astrbot.core.platform.sources.wangshangliao.group_scope import group_revision

    event.get_extra("wangshangliao_payload")["_open_revision"] = group_revision(
        event.platform.config, "5"
    )
    value.navigation.handle = AsyncMock(return_value=False)
    await value.on_event(event)
    reply = event.platform.send_reply_text.await_args.args[2]
    assert "已移出白名单。禁言已受理：128分钟" in reply
    assert not member_exemptions.is_exempt("fixture", "1", "5", "3", "903")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["grant", "pause", "promotion", "identity"])
async def test_whitelist_commit_rechecks_authority_after_database_wait(
    whitelist_scope, monkeypatch, change
):
    value, event, rows, grant, _ = whitelist_scope
    value.member_evidence[("1", "5")] = copy.deepcopy(rows)
    write = member_exemptions.set_exemption

    def blocked(*args, **kwargs):
        if change == "grant":
            grant.unlink()
        elif change == "pause":
            value.settings["paused"] = True
        elif change == "promotion":
            value.member_evidence[("1", "5")]["3"]["groupRole"] = "GROUP_ROLE_ADMIN"
        else:
            event.platform.members["5"]["3"] = "999"
        return write(*args, **kwargs)

    monkeypatch.setattr(delegated_mutes, "set_exemption", blocked)
    with pytest.raises(OpenError):
        await value.manager_command(event, "禁言 @Target 128")
    assert member_exemptions.is_exempt("fixture", "1", "5", "3", "903")
