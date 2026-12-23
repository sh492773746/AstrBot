"""Native manager selection and observable AI admission without external calls."""

import re

import pytest

from astrbot.builtin_stars.wangshangliao_moderation.group_management import (
    native_manager_ids,
)
from astrbot.builtin_stars.wangshangliao_moderation.open_rpc import OpenCall, OpenRPC
from astrbot.builtin_stars.wangshangliao_moderation.open_store import OpenError
from tests.test_wangshangliao_command_parity import setup as setup
from tests.test_wangshangliao_open_rpc_guards import (
    rpc_scope as rpc_scope,
)
from tests.test_wangshangliao_open_rpc_guards import (
    tenant_payload,
)

pytestmark = pytest.mark.usefixtures("wsl_active_policy", "wsl_command_classifier")


def test_native_candidates_exclude_members_unknown_roles_and_bot():
    rows = [
        {"userId": "1", "nimId": "101", "groupRole": "GROUP_ROLE_OWNER"},
        {"userId": "2", "nimId": "102", "groupRole": "GROUP_ROLE_ADMIN"},
        {"userId": "3", "nimId": "103", "groupRole": "GROUP_ROLE_MEMBER"},
        {"userId": "4", "nimId": "104"},
        {"userId": "5", "groupRole": "GROUP_ROLE_ADMIN"},
        {"userId": "99", "nimId": "199", "groupRole": "GROUP_ROLE_ADMIN"},
    ]
    assert native_manager_ids(rows, "99") == {"1", "2"}


@pytest.mark.asyncio
async def test_member_api_preserves_directory_but_exposes_native_roles(rpc_scope):
    value, _, rows = rpc_scope
    rows[1]["accountId"] = 123456789
    rows[2]["accountId"] = "99887766"
    result = await OpenRPC(value).dispatch(
        OpenCall(
            action="tenant_members",
            actor="dashboard/test",
            payload={"account": "99", "group_id": "5"},
        )
    )
    assert {r["id"]: r["role"] for r in result["members"]} == {
        "1": "GROUP_ROLE_OWNER",
        "2": "GROUP_ROLE_MEMBER",
    }
    assert {r["id"]: r.get("account_id") for r in result["members"]} == {
        "1": "123456789",
        "2": None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["tenant_preview", "tenant"])
async def test_crafted_dashboard_member_grant_is_rejected(rpc_scope, action):
    value, _, _ = rpc_scope
    before = value.store.tenant("99", "5")
    payload = tenant_payload(value)
    if action == "tenant":
        payload["confirmation"] = value.store.preview_control(
            "99",
            "5",
            before["version"],
            "dashboard/test",
            before["rules"],
            payload["managers"],
            False,
        )
    with pytest.raises(OpenError, match="manager_native_role_required"):
        await OpenRPC(value).dispatch(
            OpenCall(action=action, actor="dashboard/test", payload=payload)
        )
    assert value.store.tenant("99", "5") == before
    with value.store.connect() as db:
        assert not db.execute("SELECT 1 FROM capabilities WHERE used=1").fetchone()


@pytest.mark.asyncio
async def test_native_demotion_during_commit_rolls_back_grant(rpc_scope, monkeypatch):
    value, _, rows = rpc_scope
    rows[2]["groupRole"] = "GROUP_ROLE_ADMIN"
    rpc = OpenRPC(value)
    payload = tenant_payload(value)
    preview = await rpc.dispatch(
        OpenCall(action="tenant_preview", actor="dashboard/test", payload=payload)
    )
    payload["confirmation"] = preview["confirmation"]
    before = value.store.tenant("99", "5")
    original = value.store.log

    def demote(*args, **kwargs):
        original(*args, **kwargs)
        if args[4] == "tenant_changed":
            value.member_evidence[("99", "5")]["2"]["groupRole"] = "GROUP_ROLE_MEMBER"

    monkeypatch.setattr(value.store, "log", demote)
    with pytest.raises(OpenError, match="manager_native_role_required"):
        await rpc.dispatch(
            OpenCall(action="tenant", actor="dashboard/test", payload=payload)
        )
    assert value.store.tenant("99", "5") == before
    with value.store.connect() as db:
        assert db.execute("SELECT used FROM capabilities").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_native_admin_can_be_granted_after_explicit_preview(rpc_scope):
    value, _, rows = rpc_scope
    rows[2]["groupRole"] = "GROUP_ROLE_ADMIN"
    rpc = OpenRPC(value)
    payload = tenant_payload(value)
    preview = await rpc.dispatch(
        OpenCall(action="tenant_preview", actor="dashboard/test", payload=payload)
    )
    await rpc.dispatch(
        OpenCall(
            action="tenant",
            actor="dashboard/test",
            payload={**payload, "confirmation": preview["confirmation"]},
        )
    )
    assert value.store.tenant("99", "5")["managers"] == ["1", "2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("demote_after_preview", [False, True])
async def test_chat_cannot_add_native_member_or_use_a_demoted_preview(
    setup, demote_after_preview
):
    value, commands, event = setup
    key = (id(event.platform), "1", "2", event.unified_msg_origin)
    commands.selections[key] = {
        "group": "5",
        "expires": float("inf"),
        "members": [{"userId": "3", "nimId": "903"}],
    }
    roster = value.roster.return_value
    before = value.store.tenant("1", "5")
    if demote_after_preview:
        roster["3"]["groupRole"] = "GROUP_ROLE_ADMIN"
        preview = await value.manager_command(event, "添加管理员 1")
        token = re.search(r"确认授权 ([A-Za-z0-9_-]+)", preview)[1]
        event.message_obj.message_id = "confirm"
        roster["3"]["groupRole"] = "GROUP_ROLE_MEMBER"
        command = "确认授权 " + token
    else:
        command = "添加管理员 1"
    with pytest.raises(OpenError, match="manager_native_role_required"):
        await value.manager_command(event, command)
    assert value.store.tenant("1", "5") == before
