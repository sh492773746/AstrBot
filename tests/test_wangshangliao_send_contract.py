import asyncio
from unittest.mock import AsyncMock

import pytest

from astrbot.api.event import MessageChain
from astrbot.api.message_components import Plain
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.sources.wangshangliao.adapter import WangshangliaoAdapter
from astrbot.core.platform.sources.wangshangliao.storage import Ledger
from astrbot.core.platform.sources.wangshangliao.wire import ProtocolError

pytestmark = pytest.mark.usefixtures("wsl_active_policy")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key", ["lottery-start/1/a", "lottery-reminder/1/a/300", "lottery-result/1/a", "1/5/7/0"]
)
async def test_mobile_lottery_lines(tmp_path, key):
    adapter = WangshangliaoAdapter({"id": "test", "account_id": "1"}, {}, asyncio.Queue())
    adapter.ledger = Ledger(tmp_path / "ledger.sqlite")
    await adapter.ledger.open()
    adapter.send_text = AsyncMock(return_value="accepted")
    try:
        line = "群内发送“测试口令”即可报名。\n"
        text = line + "测试奖品，模拟开奖。\n" * 32
        if key == "1/5/7/0":
            text += "已参与人数：1"
        assert await adapter.send_reply_text("5", key, text, auto_recall=False) == "accepted"
        parts = [call.args[2] for call in adapter.send_text.call_args_list]
        assert len(parts) > 1
        for call in adapter.send_text.await_args_list:
            assert not call.kwargs.get("auto_recall")
        assert all(part.strip() and len(part.encode()) <= 480 for part in parts)
        assert all(part.endswith("\n") for part in parts[:-1])
        assert "".join(parts) == text
    finally:
        await adapter.ledger.close()


@pytest.mark.asyncio
async def test_lottery_roster_survives_mobile_segments_and_duplicate_tick(tmp_path):
    from astrbot.builtin_stars.wangshangliao_moderation.activities import (
        GroupActivities,
    )

    adapter = WangshangliaoAdapter({"id": "test", "account_id": "1"}, {}, asyncio.Queue())
    adapter.ledger = Ledger(tmp_path / "ledger.sqlite")
    await adapter.ledger.open()
    adapter.send_text = AsyncMock(return_value="accepted")
    try:
        members = {str(i): str(900 + i) for i in range(2, 102)}
        entries = [
            {"member": uid, "peer": peer, "name": "\U0001f31f" * (48 if i < 5 else 2)}
            for i, (uid, peer) in enumerate(members.items())
        ]
        text, mentions = GroupActivities._append_entry_mentions(
            "报名口令\n" * 25, entries, members
        )
        for _ in range(2):
            assert await adapter.send_reply_text(
                "5", "lottery-reminder/1/a/300", text, mentions=mentions, auto_recall=False
            ) == "accepted"
        calls = adapter.send_text.await_args_list
        assert len(calls) > 1
        assert "".join(call.args[2] for call in calls) == text
        peers = []
        for call in calls:
            part = call.args[2]
            assert len(part.encode()) <= 480
            encoded = part.encode("utf-16-le")
            for m in call.kwargs["mentions"] or []:
                peers.append(str(m["uid"]))
                span = encoded[m["start"] * 2 : m["end"] * 2]
                assert span.decode("utf-16-le") == f"@{m['nick']} "
        assert peers == list(members.values())
    finally:
        await adapter.ledger.close()


@pytest.mark.asyncio
async def test_logical_segments_retries_and_conflicts(tmp_path):
    adapter = WangshangliaoAdapter({"id": "test", "account_id": "1"}, {}, asyncio.Queue())
    adapter.ledger = Ledger(tmp_path / "ledger.sqlite")
    await adapter.ledger.open()
    adapter.send_text = AsyncMock(return_value="accepted")
    try:
        text = "中文" * 2000
        assert await adapter.send_reply_text("5", "op", text) == "accepted"
        calls = adapter.send_text.call_args_list
        assert len(calls) > 1
        assert "".join(call.args[2] for call in calls) == text
        assert all(len(call.args[2].encode()) <= 4096 for call in calls)
        before = len(calls)
        await adapter.send_reply_text("5", "op", text)
        assert adapter.send_text.await_count == before
        with pytest.raises(ProtocolError, match="send_key_conflict"):
            await adapter.send_reply_text("6", "op", text)
        adapter.send_text.reset_mock()
        adapter.send_text.return_value = "unknown"
        assert await adapter.send_reply_text("5", "uncertain", text) == "unknown"
        assert adapter.send_text.await_count == 1
        await adapter.send_reply_text("5", "uncertain", text)
        assert adapter.send_text.await_count == 1
    finally:
        await adapter.ledger.close()


@pytest.mark.asyncio
async def test_independent_proactive_ids_and_missing_grant(tmp_path):
    adapter = WangshangliaoAdapter({"id": "test", "account_id": "1", "enabled_groups": ["5"], "proactive_send": {"enabled": True}}, {}, asyncio.Queue())
    adapter.groups = {"5": "55"}
    adapter.connection_state = "online"
    adapter.ledger = Ledger(tmp_path / "ledger.sqlite")
    await adapter.ledger.open()
    try:
        with pytest.raises(ProtocolError, match="proactive_not_authorized"):
            await adapter.send_text("5", "denied", "hello", proactive=True)
        adapter.send_reply_text = AsyncMock(return_value="accepted")
        session = MessageSession("test", MessageType.GROUP_MESSAGE, "1/5")
        message = MessageChain([Plain("same reminder")])
        first = await adapter.send_by_session(session, message)
        second = await adapter.send_by_session(session, message)
        assert first["operation_id"] != second["operation_id"]
    finally:
        await adapter.ledger.close()
