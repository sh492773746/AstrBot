"""Shared native group commands and cancellation helpers."""

from unittest.mock import AsyncMock

import pytest

from astrbot.builtin_stars.wangshangliao_moderation.open_service import (
    OPEN_COMMANDS,
)
from astrbot.core.platform.sources.wangshangliao.group_scope import group_revision
from tests.test_wangshangliao_command_parity import setup as setup

pytestmark = pytest.mark.usefixtures("wsl_active_policy", "wsl_command_classifier")


async def step(value, event, text, *, native=False, pace=True):
    """Deliver a fresh group command without sleeping through its cooldown.

    Args:
        value: Isolated service.
        event: Native fixture whose sender and conversation remain unchanged.
        text: Actual user input.
        native: Exercise the full plugin event route, not only navigation.
        pace: Advance only the command cooldown for routine test steps.

    Returns:
        Last emitted text, or an empty string for a consumed duplicate.
    """
    if pace:
        value.command_at = {k: v - 4 for k, v in value.command_at.items()}
    event.message_obj.message_id += "/next"
    event.message_str = text
    event.send = AsyncMock()
    payload = event.get_extra("wangshangliao_payload")
    payload["text"] = text
    payload["_open_revision"] = group_revision(
        event.platform.config, event.get_group_id() or ""
    )
    if native:
        await value.on_event(event)
    else:
        await value.navigation.handle(event, text)
    if not event.send.await_count:
        return ""
    result = event.send.call_args.args[0]
    return result if isinstance(result, str) else result.chain[0].text


def test_only_member_unmute_is_restored_and_other_manual_mutes_stay_retired():
    from astrbot.builtin_stars.wangshangliao_moderation.command_capabilities import (
        COMMAND_SPECS,
    )
    from astrbot.builtin_stars.wangshangliao_moderation.syntax import (
        RETIRED_CHAT_ACTIONS,
    )

    assert not OPEN_COMMANDS & RETIRED_CHAT_ACTIONS
    assert "解禁" in OPEN_COMMANDS
    assert COMMAND_SPECS["解禁"].role == "group_manager"
    assert COMMAND_SPECS["禁言"].role == "mute_delegate"
    assert not {"全员禁言", "解除全员禁言"} & COMMAND_SPECS.keys()
    assert {"定时禁言", "确认定时", "定时状态", "恢复定时"} <= COMMAND_SPECS.keys()


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["", "管理 ", "/管理 ", "群管 "])
@pytest.mark.parametrize("command", ["全员禁言", "解除全员禁言"])
async def test_retired_chat_mutes_only_explain_app_without_executing(
    setup, prefix, command
):
    value, engine, event = setup
    engine.run = AsyncMock(return_value="should never execute")
    reply = await step(value, event, prefix + command, native=True)
    assert reply == "未执行：此命令已停用，请在旺商聊 App 操作。"
    engine.run.assert_not_awaited()
    event.platform.execute_action.assert_not_awaited()
