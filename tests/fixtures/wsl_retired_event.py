"""Synthetic input for verifying that retired private traffic stays isolated."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from astrbot.core.platform.sources.wangshangliao.identity import ActorIdentity


def chat_event(adapter, message="offline"):
    """Return an isolated private event without a network transport.

    Args:
        adapter: Fixture account.
        message: Message identifier for this test.
    """
    extras = {"_wsl_native_reply_result": "accepted"}
    return SimpleNamespace(
        platform=adapter,
        actor_identity=ActorIdentity("99", "1", "1001"),
        get_sender_id=lambda: "1",
        get_group_id=lambda: "",
        is_private_chat=lambda: True,
        unified_msg_origin=f"{adapter.config['id']}:FriendMessage:99/private/1001",
        message_obj=SimpleNamespace(message_id=message),
        message_str="hello",
        get_extra=extras.get,
        set_extra=lambda key, val: extras.update({key: val}),
        send=AsyncMock(),
        plain_result=lambda text: text,
    )
