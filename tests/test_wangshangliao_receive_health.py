"""Receive diagnostics distinguish undecoded packets from failed chat messages."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.core.platform.sources.wangshangliao import wire
from astrbot.core.platform.sources.wangshangliao.adapter import WangshangliaoAdapter
from astrbot.core.platform.sources.wangshangliao.nim import NimClient
from astrbot.core.platform.sources.wangshangliao.runtime_policy import runtime
from astrbot.core.platform.sources.wangshangliao.storage import Ledger


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ('{"unexpected":"private-secret"}', "wrapper"),
        ("invalid-base64-with-private-secret!", "encoding"),
        (wire.b64(wire.Envelope(aad=1).SerializeToString()), "envelope"),
        (
            wire.b64(
                wire.Envelope(
                    aad=1, nonce=2, body=b"invalid", tag=bytes(16)
                ).SerializeToString()
            ),
            "authentication",
        ),
    ],
)
def test_decode_diagnostics_never_preserve_unverified_message_content(value, reason):
    with pytest.raises(wire.ProtocolError, match="^message_decode$") as caught:
        wire.open_message(bytes(32), value)
    assert caught.value.reason == reason
    assert caught.value.__context__ is not None
    assert caught.value.__suppress_context__ is True
    assert "private-secret" not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_message", [False, True])
async def test_unhandled_packets_do_not_become_message_decode_failures(
    tmp_path, invalid_message
):
    adapter = WangshangliaoAdapter(
        {"id": "receive-health", "account_id": "1", "enabled_groups": []},
        {},
        asyncio.Queue(),
    )
    adapter.ledger = Ledger(tmp_path / "messages.sqlite3")
    await adapter.ledger.open()
    adapter.business = SimpleNamespace(
        deployment=SimpleNamespace(key=lambda _: bytes(32))
    )
    adapter.nim = NimClient(None)
    adapter.nim.acknowledge = AsyncMock()
    adapter.diagnostics.emit = Mock()
    packet = (99, 99, 0, 200, b"")
    if invalid_message:
        packet = (
            7,
            2,
            0,
            200,
            wire.properties(
                [
                    (0, b"1"),
                    (1, b"9005"),
                    (2, b"1002"),
                    (7, b"1000"),
                    (8, b"100"),
                    (10, b"invalid!"),
                    (12, b"77"),
                ]
            ),
        )
    await adapter.nim.pushes.put(packet)
    task = asyncio.create_task(adapter.consume_nim_pushes(adapter.nim))
    try:
        field = "decode_failures" if invalid_message else "unhandled_packets"
        for _ in range(200):
            if adapter.receive_health[field] == 1:
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("Expected receive health counter was not published")
        assert adapter.unsupported_pushes == int(invalid_message)
        assert adapter.receive_health["decode_failures"] == int(invalid_message)
        assert adapter.receive_health["unhandled_packets"] == int(not invalid_message)
        assert adapter.decode_reasons == ({"encoding": 1} if invalid_message else {})
        if invalid_message:
            assert (
                adapter.diagnostics.snapshot()["timings"]["message_decode"]["count"]
                == 1
            )
        if invalid_message:
            adapter.nim.acknowledge.assert_awaited_once_with(1, "77")
            assert adapter.diagnostics.emit.call_args.kwargs["action"] == "encoding"
            async with adapter.ledger.db.execute(
                "SELECT payload,state FROM inbox"
            ) as cursor:
                assert await cursor.fetchall() == [("{}", "unsupported")]
        else:
            adapter.nim.acknowledge.assert_not_awaited()
            adapter.diagnostics.emit.assert_not_called()
        assert adapter._event_queue.empty()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await adapter.ledger.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subtype", "state"),
    [
        (1, "application_notice"),
        (403, "application_notice"),
        (555, "unsupported"),
        (False, "unsupported"),
        (-1, "unsupported"),
    ],
)
async def test_group_notices_keep_only_bounded_subtype_and_do_not_trigger_policy(
    tmp_path, monkeypatch, subtype, state
):
    adapter = WangshangliaoAdapter(
        {"id": "notice-health", "account_id": "1", "enabled_groups": ["34"]},
        {},
        asyncio.Queue(),
    )
    adapter.groups = {"34": "9005"}
    adapter.ledger = Ledger(tmp_path / "notices.sqlite3")
    await adapter.ledger.open()
    adapter.nim = SimpleNamespace(acknowledge=AsyncMock())
    adapter.diagnostics.emit = Mock()
    monkeypatch.setattr(runtime, "open_service", None)
    observer = Mock()
    monkeypatch.setattr(runtime, "observe", observer)
    outer = {
        0: "1",
        1: "9005",
        2: "1002",
        7: "1000",
        8: "5",
        12: "77",
        10: json.dumps({"id": subtype, "data": {"ids": ["42"], "text": "private"}}),
    }
    try:
        await adapter.ingest(outer)
        await adapter.ingest(outer)
        async with adapter.ledger.db.execute(
            "SELECT payload,state FROM inbox"
        ) as cursor:
            [(encoded, saved)] = await cursor.fetchall()
        known = state == "application_notice"
        assert saved == state
        expected = {
            "transport_type": 5,
            "reason": "team_notice" if known else "unsupported_transport_type",
        }
        if type(subtype) is int and subtype >= 0:
            expected["notice_id"] = subtype
        assert json.loads(encoded) == expected
        assert adapter.receive_health["team_notices"] == int(known)
        assert adapter.receive_health["unsupported_transport_messages"] == int(
            not known
        )
        assert adapter.nim.acknowledge.await_count == 2
        observer.assert_not_called()
        assert adapter._event_queue.empty()
    finally:
        await adapter.ledger.close()


@pytest.mark.asyncio
async def test_replayed_unverified_message_acknowledges_twice_but_counts_once(
    tmp_path, monkeypatch
):
    adapter = WangshangliaoAdapter(
        {"id": "unsigned-health", "account_id": "1", "enabled_groups": ["34"]},
        {},
        asyncio.Queue(),
    )
    adapter.groups = {"34": "9005"}
    adapter.ledger = Ledger(tmp_path / "unsigned.sqlite3")
    await adapter.ledger.open()
    adapter.nim = SimpleNamespace(acknowledge=AsyncMock())
    adapter.business = SimpleNamespace(deployment=SimpleNamespace(key=Mock()))
    adapter.diagnostics.emit = Mock()
    error = wire.ProtocolError("message_decode")
    error.unverified = {"format": 0, "reason": "unsigned_plaintext"}
    monkeypatch.setattr(wire, "open_message", Mock(side_effect=error))
    outer = {0: "1", 1: "9005", 2: "1002", 8: "100", 10: "private", 12: "77"}
    try:
        await adapter.ingest(outer)
        await adapter.ingest(outer)
        assert adapter.nim.acknowledge.await_count == 2
        assert adapter.receive_health["unverified_messages"] == 1
        assert adapter.unsupported_pushes == 1
        assert adapter.unverified_formats == {"0": 1}
        assert adapter._event_queue.empty()
        async with adapter.ledger.db.execute(
            "SELECT payload,state FROM inbox"
        ) as cursor:
            [(encoded, saved)] = await cursor.fetchall()
        assert saved == "unverified_message"
        assert json.loads(encoded) == error.unverified
    finally:
        await adapter.ledger.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outer_type", "archived_type"), [("101", 101), ("65536", -1), ("secret", -1)]
)
async def test_unhandled_group_transport_archives_only_bounded_type(
    tmp_path, monkeypatch, outer_type, archived_type
):
    adapter = WangshangliaoAdapter(
        {"id": "transport-health", "account_id": "1", "enabled_groups": ["34"]},
        {},
        asyncio.Queue(),
    )
    adapter.groups = {"34": "9005"}
    adapter.ledger = Ledger(tmp_path / "messages.sqlite3")
    await adapter.ledger.open()
    adapter.nim = SimpleNamespace(acknowledge=AsyncMock())
    adapter.diagnostics.emit = Mock()
    monkeypatch.setattr(runtime, "open_service", None)
    observer = Mock()
    monkeypatch.setattr(runtime, "observe", observer)
    outer = {
        0: "1",
        1: "9005",
        2: "1002",
        7: "1000",
        8: outer_type,
        10: "opaque-body-must-not-be-copied",
        12: "77",
    }
    try:
        await adapter.ingest(outer)
        await adapter.ingest(outer)
        async with adapter.ledger.db.execute(
            "SELECT team,payload,state FROM inbox"
        ) as cursor:
            [(group, encoded, state)] = await cursor.fetchall()
        assert group == "34" and state == "unsupported"
        assert json.loads(encoded) == {
            "transport_type": archived_type,
            "reason": "unsupported_transport_type",
        }
        assert adapter.receive_health["unsupported_transport_messages"] == 1
        assert adapter.receive_health["decode_failures"] == 0
        assert adapter.unsupported_pushes == 1
        assert adapter.nim.acknowledge.await_count == 2
        adapter.nim.acknowledge.assert_awaited_with(1, "77")
        observer.assert_not_called()
        assert not adapter.dispatch_wakeup.is_set()
        assert adapter._event_queue.empty()
    finally:
        await adapter.ledger.close()
