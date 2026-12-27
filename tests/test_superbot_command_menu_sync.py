"""Telegram menu reconciliation, including disabled and migrated groups."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram import BotCommand
from telegram.error import BadRequest, ChatMigrated, RetryAfter

from data.plugins.astrbot_plugin_superbot import availability
from data.plugins.astrbot_plugin_superbot import main as superbot


@pytest.fixture
def menu(monkeypatch):
    clock = SimpleNamespace(now=1000)
    monkeypatch.setattr(superbot, "time", SimpleNamespace(monotonic=lambda: clock.now))
    refresh = AsyncMock()
    monkeypatch.setattr(availability, "refresh", refresh)
    monkeypatch.setattr(
        availability,
        "snapshot",
        lambda *_: dict.fromkeys(("points", "activate", "k3", "avatar"), False),
    )
    groups = [
        {"chat": "-100001", "enabled": 0},
        {"chat": "-100002", "enabled": 0},
        {"chat": "-100003", "enabled": 1},
    ]
    runtime = SimpleNamespace(
        store=SimpleNamespace(
            db=Mock(**{"execute.return_value.fetchall.return_value": groups}),
            get=Mock(return_value={}),
        ),
        bot=SimpleNamespace(get_my_commands=AsyncMock(), set_my_commands=AsyncMock()),
        group_command_versions={},
        group_command_checked={},
        group_command_retry={},
        report=Mock(),
    )
    return runtime, groups, clock, refresh


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [BadRequest("Chat not found"), ChatMigrated(-10099)])
async def test_retired_group_backoff_does_not_block_live_menu_or_cleanup(menu, error):
    runtime, _, clock, refresh = menu

    async def current(scope, language_code):
        if scope.chat_id == -100001:
            raise error
        if scope.chat_id == -100002 and scope.type == "chat" and language_code == "zh":
            return [BotCommand("old", "旧入口")]
        return []

    runtime.bot.get_my_commands.side_effect = current
    await superbot.Main.sync_group_commands(runtime)
    retired = [
        call
        for call in runtime.bot.get_my_commands.await_args_list
        if call.kwargs["scope"].chat_id == -100001
    ]
    assert len(retired) == 1
    assert runtime.group_command_retry["-100001"] == (clock.now + 3600, False)
    assert "-100001" not in runtime.group_command_versions
    runtime.report.assert_not_called()
    refresh.assert_awaited_once_with(runtime, "-100003")
    clears = []
    live = []
    for call in runtime.bot.set_my_commands.await_args_list:
        (commands,) = call.args
        if call.kwargs["scope"].chat_id == -100002:
            assert commands == []
            clears.append(call.kwargs["language_code"])
        else:
            assert call.kwargs["scope"].chat_id == -100003
            assert [entry.command for entry in commands] == ["help", "my", "service"]
            live.append((call.kwargs["scope"].type, call.kwargs["language_code"]))
    assert clears == ["zh"]
    assert len(set(live)) == 6
    runtime.bot.get_my_commands.reset_mock()
    clock.now += 31
    await superbot.Main.sync_group_commands(runtime)
    runtime.bot.get_my_commands.assert_not_awaited()


@pytest.mark.asyncio
async def test_unexpected_or_enabled_group_rejections_are_not_hidden(menu):
    runtime, _, clock, _ = menu

    async def current(scope, language_code):
        if scope.chat_id == -100001:
            raise BadRequest("Invalid command description")
        if scope.chat_id == -100003:
            raise BadRequest("Chat not found")
        return []

    runtime.bot.get_my_commands.side_effect = current
    await superbot.Main.sync_group_commands(runtime)
    assert runtime.report.call_count == 2
    assert all(
        call.args[0] == "group_commands" for call in runtime.report.call_args_list
    )
    assert runtime.group_command_retry == {
        "-100001": (clock.now + 300, False),
        "-100003": (clock.now + 300, True),
    }
    runtime.bot.set_my_commands.assert_not_awaited()


@pytest.mark.asyncio
async def test_reenabled_group_is_checked_but_rate_limit_survives_toggle(menu):
    runtime, groups, clock, _ = menu
    groups[:] = groups[:1]
    runtime.bot.get_my_commands.side_effect = BadRequest("Chat not found")
    await superbot.Main.sync_group_commands(runtime)
    groups[0]["enabled"] = 1
    runtime.bot.get_my_commands.side_effect = RetryAfter(90)
    await superbot.Main.sync_group_commands(runtime)
    assert runtime.bot.get_my_commands.await_count == 2
    assert runtime.group_command_retry["-100001"] == (clock.now + 91, None)
    groups[0]["enabled"] = 0
    await superbot.Main.sync_group_commands(runtime)
    assert runtime.bot.get_my_commands.await_count == 2


@pytest.mark.asyncio
async def test_already_present_menu_is_not_republished(menu):
    runtime, groups, _, _ = menu
    groups[:] = groups[-1:]
    runtime.bot.get_my_commands.return_value = (
        BotCommand("help", "本群使用帮助"),
        BotCommand("my", "本群个人入口（仅本人可见）"),
        BotCommand("service", "客服与本群业务联系"),
    )
    await superbot.Main.sync_group_commands(runtime)
    assert runtime.bot.get_my_commands.await_count == 6
    runtime.bot.set_my_commands.assert_not_awaited()
