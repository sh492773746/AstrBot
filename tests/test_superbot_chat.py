"""Explicit opt-in and role-dependent chat isolation."""

import time
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import Update

from data.plugins.astrbot_plugin_superbot.main import Main
from data.plugins.astrbot_plugin_superbot.moderation import Moderation
from data.plugins.astrbot_plugin_superbot.store import Store
from data.plugins.astrbot_plugin_superbot.tenants import Tenants


async def support_call(plugin, event, request, identity, *, private=True):
    """Bind the provider hook to one authenticated, ordinary native message."""
    chat = (
        {"id": 2, "type": "private", "first_name": "Test"}
        if private
        else {
            "id": -1001,
            "type": "supergroup",
            "title": "Test Group",
        }
    )
    event.message_obj = SimpleNamespace(
        raw_message=Update.de_json(
            {
                "update_id": identity,
                "message": {
                    "message_id": identity,
                    "date": int(time.time()),
                    "chat": chat,
                    "from": {"id": 2, "is_bot": False, "first_name": "Test"},
                    "text": "如何使用？",
                },
            },
            plugin.bot,
        )
    )
    await plugin.chat_guard(event, request)


async def enable_group_support(plugin, store):
    """Give the synthetic live group an explicit paid-service grant."""
    plugin.application = SimpleNamespace(
        bot=SimpleNamespace(
            id=9,
            username="fixture_bot",
            get_chat_member=AsyncMock(return_value=SimpleNamespace(status="member")),
        )
    )
    Moderation(plugin)
    store.register_group("-1001", "Support test")
    plugin.tenants = Tenants(plugin)
    plugin.tenants.resource_grant("1", "-1001", "chat", 20, 0)
    await plugin.tenants.select_resource("2", "-1001", "chat")


@pytest.mark.asyncio
async def test_chat_gate_role_change_and_fresh_conversation(tmp_path):
    store = Store(tmp_path / "chat.db", "1")
    manager = SimpleNamespace(
        new_conversation=AsyncMock(return_value="fresh"),
        get_conversation=AsyncMock(return_value="new-history"),
    )
    plugin = Main(
        SimpleNamespace(conversation_manager=manager), {"platform_id": "dedicated"}
    )
    plugin.store = store
    await enable_group_support(plugin, store)
    ids = count(1)
    event = MagicMock()
    event.get_platform_id.return_value = "dedicated"
    event.get_sender_id.return_value = "2"
    event.get_group_id.return_value = ""
    event.is_private_chat.return_value = True
    event.unified_msg_origin = "dedicated:FriendMessage:2"
    request = SimpleNamespace(
        contexts=[{"role": "assistant", "content": "old-admin-context"}],
        system_prompt="",
        func_tool=object(),
    )
    await support_call(plugin, event, request, next(ids))
    event.stop_event.assert_called_once()
    plugin.chat_sessions[("2", "2")] = (time.monotonic() + 100, (), True)
    await support_call(plugin, event, request, next(ids))
    assert request.contexts == [] and request.conversation == "new-history"
    assert "普通用户口径" in request.system_prompt and request.func_tool is None
    assert "1—3个短句" in request.system_prompt
    assert "广告投递：先选择目标群" in request.system_prompt
    assert "充值及余额支付已停用" in request.system_prompt
    with store.tx() as db:
        store.put(db, "modules", {"points": True})
        store.put(
            db,
            "points",
            {
                "enabled": True,
                "checkin": 25,
                "chat": 2,
                "interval": 15,
                "cap": 60,
                "groups": ["-secret"],
            },
        )
    await support_call(plugin, event, request, next(ids))
    assert "签到25积分" in request.system_prompt
    assert "间隔15秒" in request.system_prompt
    assert "-secret" not in request.system_prompt
    assert "互斥的30分钟房间" in request.system_prompt
    assert "公开可见" in request.system_prompt
    assert "当前成员" in request.system_prompt
    assert "积分快三：未开启" in request.system_prompt
    with store.tx() as db:
        store.put(db, "modules", {"game": True, "k3": True, "slots": True})
    await support_call(plugin, event, request, next(ids))
    assert "积分快三：总开关已开启" in request.system_prompt
    assert "老虎机PvP：总开关已开启" in request.system_prompt
    assert "双人挑战：总开关已开启" in request.system_prompt
    assert "扫雷接龙：未开启" in request.system_prompt
    assert "不代表任何群" in request.system_prompt
    with store.tx() as db:
        store.put(db, "modules", {"game": False, "k3": True, "slots": True})
    await support_call(plugin, event, request, next(ids))
    assert "积分快三：未开启" in request.system_prompt
    assert "老虎机PvP：未开启" in request.system_prompt
    manager.new_conversation.assert_awaited_once()
    token = store.grant("1", "2", ["points"], 1)
    store.accept_grant("2", token)
    event.stop_event.reset_mock()
    await support_call(plugin, event, request, next(ids))
    event.stop_event.assert_called_once()
    plugin.chat_sessions[("2", "2")] = (time.monotonic() + 100, ("points",), True)
    request.system_prompt = ""
    await support_call(plugin, event, request, next(ids))
    assert "已验证业务管理员" in request.system_prompt
    event.get_group_id.return_value = "-1001"
    event.is_private_chat.return_value = False
    plugin.chat_sessions[("-1001", "2")] = (time.monotonic() + 100, ("points",), True)
    request.system_prompt = ""
    event.stop_event.reset_mock()
    await support_call(plugin, event, request, next(ids), private=False)
    event.stop_event.assert_called_once()
    assert request.system_prompt == ""
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("usdt_enabled", [False, True])
@pytest.mark.parametrize("ads_enabled", [False, True])
async def test_chat_snapshot_never_reopens_retired_wallet(
    tmp_path, usdt_enabled, ads_enabled
):
    with_store = Store(tmp_path / "wallet-snapshot.db", "1")
    try:
        plugin = Main(
            SimpleNamespace(),
            {"platform_id": "dedicated", "usdt_enabled": usdt_enabled},
        )
        plugin.store = with_store
        await enable_group_support(plugin, with_store)
        with with_store.tx() as db:
            with_store.put(db, "modules", {"ads": ads_enabled})
        plugin.chat_sessions[("2", "2")] = (time.monotonic() + 100, (), False)
        event = SimpleNamespace(
            get_platform_id=lambda: "dedicated",
            get_sender_id=lambda: "2",
            get_group_id=lambda: "",
            is_private_chat=lambda: True,
            stop_event=MagicMock(),
        )
        request = SimpleNamespace(system_prompt="", func_tool=object())
        await support_call(plugin, event, request, 1)
        event.stop_event.assert_not_called()
        assert request.func_tool is None
        assert "广告投递：先选择目标群" in request.system_prompt
        assert "该群当前投递入口核验" in request.system_prompt
        assert "充值及余额支付已停用" in request.system_prompt
        assert "直付订单" in request.system_prompt
        assert "广告充值：已配置开启" not in request.system_prompt
        assert "创建充值单以「我的」菜单" not in request.system_prompt
    finally:
        with_store.close()
