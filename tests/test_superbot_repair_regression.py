"""Fault-injection regressions for the staged Superbot repair."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from telegram import Update
from telegram.error import RetryAfter, TimedOut
from test_superbot_activity_designated import (  # noqa: F401
    active,
    activity_case,
    speech,
)
from test_superbot_ad_killer import env  # noqa: F401
from test_superbot_community import community  # noqa: F401
from test_superbot_k3 import k3  # noqa: F401
from test_superbot_moderation import setup  # noqa: F401
from test_superbot_slots import slots  # noqa: F401
from test_superbot_tenants import ADDRESS, transfer

from data.plugins.astrbot_plugin_superbot.activities import Activities
from data.plugins.astrbot_plugin_superbot.activity_ui import (
    public_action,
    public_message,
)
from data.plugins.astrbot_plugin_superbot.game import Game
from data.plugins.astrbot_plugin_superbot.group_authority import (
    GroupAuthority,
    versions,
)
from data.plugins.astrbot_plugin_superbot.group_keyboard import GroupKeyboard
from data.plugins.astrbot_plugin_superbot.group_points import migrate
from data.plugins.astrbot_plugin_superbot.k3 import K3
from data.plugins.astrbot_plugin_superbot.main import Main
from data.plugins.astrbot_plugin_superbot.merchant_ads import MerchantAds
from data.plugins.astrbot_plugin_superbot.message_policy import register_recall
from data.plugins.astrbot_plugin_superbot.moderation import Moderation
from data.plugins.astrbot_plugin_superbot.rules import room_defaults
from data.plugins.astrbot_plugin_superbot.store import (
    MAX_POINTS,
    Rejected,
    Store,
    encode,
)
from data.plugins.astrbot_plugin_superbot.tenants import Tenants

CHAT = "-1001"
OTHER = "-1002"


@pytest.fixture
def runtime(tmp_path):
    ticks = [1800000000.0]
    store = Store(tmp_path / "repair.sqlite", "1", lambda: ticks[0])
    roles = {
        CHAT: {1: "creator", 2: "administrator", 3: "member", 9: "administrator"},
        OTHER: {1: "member", 2: "creator", 3: "member", 9: "administrator"},
    }
    bot = SimpleNamespace(
        id=9,
        username="test_bot",
        get_chat=AsyncMock(return_value=SimpleNamespace(type="supergroup")),
        get_chat_member=AsyncMock(
            side_effect=lambda chat, uid: SimpleNamespace(
                status=roles[str(chat)][uid],
                can_delete_messages=True,
                user=SimpleNamespace(id=uid, is_bot=uid == 9),
            )
        ),
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=500)),
    )
    run = SimpleNamespace(
        bot=bot,
        clock=ticks,
        roles=roles,
        store=store,
        authority_events_ready=True,
        report=lambda *args: None,
        application=SimpleNamespace(running=True, bot=bot),
    )
    Moderation(run)
    run.tenants = Tenants(run)
    run.tenants.designation_continuity(True)
    store.register_group(CHAT, "First", "1")
    store.register_group(OTHER, "Second", "2")
    migrate(store, CHAT)
    yield run
    store.close()


@pytest.mark.asyncio
async def test_demotion_update_invalidates_grant_and_old_buttons(runtime):
    authority = GroupAuthority(runtime)
    await runtime.tenants.designate(
        "1", CHAT, "2", True, versions(runtime.store, CHAT)[0]
    )
    async with authority.session("2", CHAT):
        token = runtime.store.callback(
            "2", "2", {"action": "activity_group", "chat": CHAT}
        )
        with pytest.raises(Rejected):
            runtime.store.require("2", chat=OTHER)
    runtime.clock[0] += 2
    user = {"id": 2, "is_bot": False, "first_name": "Tester"}
    raw = Update.de_json(
        {
            "update_id": 50,
            "chat_member": {
                "chat": {"id": int(CHAT), "title": "First", "type": "supergroup"},
                "from": {"id": 1, "is_bot": False, "first_name": "Owner"},
                "date": int(runtime.clock[0]),
                "old_chat_member": {
                    "status": "administrator",
                    "user": user,
                    "is_anonymous": False,
                    "can_be_edited": True,
                    "can_manage_chat": True,
                    "can_delete_messages": True,
                    "can_manage_video_chats": False,
                    "can_restrict_members": False,
                    "can_promote_members": False,
                    "can_change_info": False,
                    "can_invite_users": False,
                    "can_post_stories": False,
                    "can_edit_stories": False,
                    "can_delete_stories": False,
                },
                "new_chat_member": {"status": "member", "user": user},
            },
        },
        runtime.bot,
    )
    await Main.receive_update(runtime, raw, None)
    # Even if Telegram already reports the same UID as administrator again,
    # the group owner's earlier grant was revoked by the real event shape.
    with pytest.raises(Rejected):
        async with authority.session("2", CHAT):
            pytest.fail("demoted grant accepted")
    with pytest.raises(Rejected, match="变化"):
        runtime.store.resolve(token[3:], "2", "2")
    runtime.clock[0] += 2
    await runtime.tenants.designate(
        "1", CHAT, "2", True, versions(runtime.store, CHAT)[0]
    )
    await Main.receive_update(runtime, raw, None)
    async with authority.session("2", CHAT):
        runtime.store.require("2", chat=CHAT)


@pytest.mark.asyncio
async def test_polling_gap_requires_owner_confirmation(runtime):
    store, tenants = runtime.store, runtime.tenants
    runtime.authority_checkpoint = 0
    runtime.stopping = False
    runtime.active_updates = set()
    runtime.receive_update = AsyncMock()
    incoming = Update(49)
    await Main.receive(runtime, incoming, None)
    await tenants.designate("1", CHAT, "2", True, versions(store, CHAT)[0])
    runtime.clock[0] += 24 * 3600
    with pytest.raises(Rejected, match="更新连续性"):
        async with GroupAuthority(runtime).session("2", CHAT):
            pytest.fail("stale heartbeat authorized a background action")
    runtime.authority_checkpoint = 0
    await Main.receive(runtime, Update(50), None)
    assert runtime.receive_update.await_count == 2
    with pytest.raises(Rejected, match="待确认"):
        async with GroupAuthority(runtime).session("2", CHAT):
            pytest.fail("gap was ignored")
    await tenants.designate("1", CHAT, "2", True, versions(store, CHAT)[0])
    async with GroupAuthority(runtime).session("2", CHAT):
        store.require("2", chat=CHAT)


@pytest.mark.asyncio
async def test_paid_chat_needs_live_membership_and_atomic_positive_quota(runtime):
    tenants, store = runtime.tenants, runtime.store
    assert not tenants.resource_allowed("3", CHAT, "chat")
    with pytest.raises(Rejected):
        await tenants.select_resource("3", CHAT, "chat")
    tenants.resource_grant("1", CHAT, "chat", 2, 0)
    await tenants.select_resource("3", CHAT, "chat")
    await tenants.reserve_chat("3", CHAT, "part-1")
    with pytest.raises(Rejected, match="重复"):
        await tenants.reserve_chat("3", CHAT, "part-1")
    outcomes = await asyncio.gather(
        tenants.reserve_chat("3", CHAT, "part-2"),
        tenants.reserve_chat("3", CHAT, "part-3"),
        return_exceptions=True,
    )
    assert sum(result is None for result in outcomes) == 1
    assert not tenants.resource_allowed("3", CHAT, "chat")
    assert not tenants.resource_allowed("3", OTHER, "chat")
    tenants.resource_grant("1", CHAT, "chat", 3, 1)
    runtime.roles[CHAT][3] = "left"
    with pytest.raises(Rejected, match="当前成员"):
        await tenants.reserve_chat("3", CHAT, "left-request")
    assert (
        store.db.execute("SELECT used FROM tenant_resource_grants").fetchone()[0] == 2
    )


@pytest.mark.asyncio
async def test_merchant_page_persists_and_bad_receipt_does_not_block_valid_one(runtime):
    now = runtime.clock[0]
    store = runtime.store
    invoice = {"amount": 10000501, "address": ADDRESS, "created": now - 30}
    index, receipt = transfer(invoice)
    delayed, _ = transfer(invoice, tx="b" * 64)
    store.db.execute(
        "INSERT INTO ads(id,uid,kind,body,contact,package,status,at) "
        "VALUES('in','3','normal','Test','','{}','pending',?)",
        (now - 30,),
    )
    store.db.execute(
        "INSERT INTO merchant_invoices(id,tenant,chat,uid,address,address_version,base,amount,"
        "created,expires,watch_until,status) VALUES('in','platform',?,'3',?,1,10000000,?,?,?,?,'pending')",
        (CHAT, ADDRESS, invoice["amount"], now - 30, now + 100, now + 1000),
    )
    store.db.execute("INSERT INTO merchant_scans(address) VALUES(?)", (ADDRESS,))
    store.db.execute(
        "INSERT INTO merchant_addresses VALUES(?,1,'platform',?,?)",
        (CHAT, ADDRESS, now - 30),
    )

    def respond(request):
        if request.method == "GET":
            return httpx.Response(
                200, json={"success": True, "data": [delayed, None, index]}
            )
        if (b"a" * 64) in request.content:
            return httpx.Response(200, json=receipt)
        return httpx.Response(429, headers={"Retry-After": "301"})

    async with httpx.AsyncClient(
        base_url="https://test.invalid", transport=httpx.MockTransport(respond)
    ) as client:
        runtime.payments = SimpleNamespace(client=client)
        service = MerchantAds(runtime)
        await service.scan(ADDRESS)
        assert store.db.execute("SELECT at FROM merchant_scans").fetchone()[0] == now
        assert (
            store.db.execute("SELECT count(*) FROM merchant_scan_entries").fetchone()[0]
            == 3
        )
        await service.tick()
        assert (
            store.db.execute("SELECT status FROM merchant_invoices").fetchone()[0]
            == "paid"
        )
        assert (
            store.db.execute("SELECT count(*) FROM payment_claims").fetchone()[0] == 1
        )
        async with GroupAuthority(runtime).session("1", CHAT):
            jobs = service.scan_reviews("1", CHAT)
            bad = next(job for job in jobs if job["retryable"])
            assert bad["error"] == "Receipt HTTP 429"
            service.retry_scan_review("1", CHAT, ADDRESS, bad["entry"], bad["version"])
            with pytest.raises(Rejected):
                service.retry_scan_review(
                    "1", CHAT, ADDRESS, bad["entry"], bad["version"]
                )
        async with GroupAuthority(runtime).session("2", OTHER):
            assert not service.scan_reviews("2", OTHER)
            with pytest.raises(Rejected):
                service.retry_scan_review(
                    "2", OTHER, ADDRESS, bad["entry"], bad["version"] + 1
                )
        state, due = store.db.execute(
            "SELECT status,next FROM merchant_scan_entries WHERE entry=?",
            (bad["entry"],),
        ).fetchone()
        assert (state, due) == ("pending", now + 301)


def test_wallet_head_waits_without_blocking_other_wallets_or_reposting(runtime):
    store = runtime.store
    with store.tx() as db:
        store.credit(db, "cap", "3", MAX_POINTS, "test", chat=CHAT)
        assert not store.credit_award(db, "win1", "3", 20, "award", chat=CHAT)
        assert not store.credit_award(db, "win2", "3", 1, "award", chat=CHAT)
        assert store.credit_award(db, "win1", "3", 7, "award", chat=OTHER)
    store.post_due_awards()
    assert store.pending_award(CHAT, "win1") == 20
    assert store.balance("3", OTHER) == 7
    reopened = Store(store.path, "1", store.clock)
    try:
        with reopened.tx() as db:
            reopened.credit(db, "spend", "3", -21, "test", chat=CHAT)
        for _ in range(3):
            reopened.post_due_awards()
        assert reopened.balance("3", CHAT) == MAX_POINTS
        with reopened.tx() as db:
            assert reopened.credit_award(db, "win1", "3", 20, "award", chat=CHAT)
        assert (
            reopened.db.execute(
                "SELECT count(*) FROM group_ledger WHERE chat=? AND reason='award'",
                (CHAT,),
            ).fetchone()[0]
            == 2
        )
    finally:
        reopened.close()


def test_draw_evidence_and_good_bets_survive_an_invalid_bet(runtime):
    store = runtime.store
    engine = Game(store)
    now = store.clock()
    engine.ingest(
        [{"issue": 1, "at": now, "raw": list(range(1, 21)), "evidence": {}}],
        settle_now=False,
    )
    snapshot = encode(room_defaults()["room18"])
    store.db.executemany(
        "INSERT INTO bets(id,uid,room,issue,play,amount,snapshot,at,points_chat) "
        "VALUES(?,'3','room18',1,'big',10,?,?,?)",
        [("broken", "{", now, CHAT), ("good", snapshot, now, OTHER)],
    )
    engine.settle()
    assert store.db.execute("SELECT count(*) FROM draws").fetchone()[0] == 1
    assert (
        store.db.execute("SELECT status FROM bets WHERE id='good'").fetchone()[0]
        == "win"
    )
    assert (
        store.db.execute(
            "SELECT attempts FROM game_settlement_review WHERE bet='broken'"
        ).fetchone()[0]
        == 1
    )
    engine.settle()
    assert (
        store.db.execute(
            "SELECT attempts FROM game_settlement_review WHERE bet='broken'"
        ).fetchone()[0]
        == 1
    )


@pytest.mark.asyncio
async def test_slot_deadline_uses_confirmed_panel_time(slots):  # noqa: F811
    service = slots.engine
    identity = service.create("menu", "2", CHAT, 80, 100, "Owner", 1)
    assert (
        slots.store.db.execute("SELECT deadline FROM slots_tables").fetchone()[0] == 0
    )
    with pytest.raises(Rejected, match="尚未确认"):
        service.participate(identity, "3", CHAT, 90, "Second", "join", "click", 1)
    slots.now[0] += 29
    await service.deliver()
    panel = slots.store.db.execute("SELECT * FROM slots_tables").fetchone()
    assert panel["message"] == 100
    assert panel["deadline"] == slots.now[0] + 50
    service.finish(identity)
    assert (
        slots.store.db.execute("SELECT status FROM slots_tables").fetchone()[0]
        == "open"
    )


@pytest.mark.asyncio
async def test_k3_panel_rate_limit_and_unknown_send_are_different(k3):  # noqa: F811
    engine = k3.engine
    engine.place(CHAT, "2", 2, [("big", 10)], k3.now[0])
    k3.runtime.bot.send_message.side_effect = [RetryAfter(9), TimedOut()]
    row = k3.store.db.execute("SELECT * FROM k3_rounds").fetchone()
    assert not await engine.panel(row, "open")
    assert not await engine.panel(row, "open")
    assert k3.runtime.bot.send_message.await_count == 1
    k3.now[0] += 10
    assert not await engine.panel(row, "open")
    next_engine = K3(k3.runtime)
    await next_engine.draw(row)
    assert k3.runtime.bot.send_message.await_count == 2
    assert k3.store.db.execute("SELECT status FROM k3_rounds").fetchone()[0] == "review"
    assert k3.store.balance("2", CHAT) == 9990


@pytest.mark.asyncio
async def test_activity_freezes_public_rank_independent_of_draw_order(activity_case):  # noqa: F811
    s = activity_case
    svc = s.runtime.activities
    cutoff = active(s, kind="random")
    for uid, count in ((2, 3), (3, 1)):
        await svc.enroll("a", str(uid), f"U{uid}")
        for n in range(count):
            speech(s, uid, 100 * uid + n)
    s.clock[0] = cutoff
    await svc.freeze("a")
    s.store.db.execute("DELETE FROM ga_receipts")
    event = SimpleNamespace(
        effective_chat=s.group,
        effective_user=SimpleNamespace(id=3, is_bot=False),
        callback_query=SimpleNamespace(
            data="ga:a:rank", message=SimpleNamespace(message_id=888)
        ),
        message=None,
    )
    await public_action(s.runtime, event)
    shown = s.bot.send_message.await_args.kwargs["text"]
    assert shown.index("U2 · 3条") < shown.index("U3 · 1条")
    assert "我的有效发言：1条" in shown


@pytest.mark.asyncio
async def test_unknown_activity_result_reconciles_reply_then_delivers_next_page(
    activity_case,  # noqa: F811
    monkeypatch,
):
    s = activity_case
    svc, identity = s.runtime.activities, "0123456789ab"
    active(s, identity=identity)
    s.store.db.execute("UPDATE ga_activities SET state='finalizing'")
    s.store.db.execute(
        "INSERT INTO ga_delivery(id,activity,kind,status) VALUES(?,?,'result','pending')",
        (identity + ":result", identity),
    )
    monkeypatch.setattr(
        Activities, "render", lambda *_args, **_kwargs: (["Page A", "Page B"], None)
    )
    s.bot.send_message.side_effect = [
        TimedOut(),
        SimpleNamespace(message_id=901),
        SimpleNamespace(message_id=902),
    ]
    await svc.tick()
    await svc.tick()
    assert s.bot.send_message.await_count == 1
    assert svc.row(identity)["state"] == "delivery_review"
    original = s.bot.send_message.await_args.kwargs["text"]
    reply = SimpleNamespace(
        chat_id=int(CHAT),
        from_user=SimpleNamespace(id=s.bot.id, is_bot=True),
        date=datetime.fromtimestamp(s.clock[0], UTC),
        text=original,
        message_id=900,
    )
    event = SimpleNamespace(
        effective_chat=s.group,
        effective_user=SimpleNamespace(id=1, is_bot=False),
        message=SimpleNamespace(
            reply_to_message=reply,
            text="核对活动投递",
            message_id=11,
        ),
    )
    assert await public_message(s.runtime, event)
    assert svc.row(identity)["state"] == "finalizing"
    await svc.tick()
    assert svc.row(identity)["state"] == "closed"
    assert "Page B" in s.bot.send_message.await_args.kwargs["text"]
    assert (
        s.store.db.execute(
            "SELECT count(*) FROM ga_delivery WHERE message IN (900,902)",
        ).fetchone()[0]
        == 2
    )


@pytest.mark.asyncio
async def test_keyboard_preserves_desired_and_confirmed_states_separately(runtime):
    keyboard = GroupKeyboard(runtime)
    runtime.bot.send_message.side_effect = TimedOut()
    await keyboard.set_for_chat(CHAT, "1", True)
    await keyboard.sync(CHAT)
    assert runtime.bot.send_message.await_count == 1
    row = runtime.store.db.execute("SELECT * FROM group_keyboards").fetchone()
    assert row["status"] == "review" and row["applied_enabled"] is None
    assert (
        runtime.store.db.execute(
            "SELECT enabled FROM group_keyboard_settings"
        ).fetchone()[0]
        == 1
    )
    runtime.bot.send_message.side_effect = None
    await keyboard.set_for_chat(CHAT, "1", False, manual=True)
    assert runtime.bot.send_message.await_count == 2
    assert (
        runtime.store.db.execute(
            "SELECT applied_enabled FROM group_keyboards"
        ).fetchone()[0]
        == 0
    )
    runtime.store.suspend_group(CHAT)
    assert not runtime.store.db.execute("SELECT 1 FROM group_keyboards").fetchone()


def test_only_unseen_discovery_auto_activates_and_unknown_recall_is_ignored(runtime):
    store = runtime.store
    store.db.execute("UPDATE mod_groups SET enabled=0 WHERE chat=?", (CHAT,))
    store.discover_group(CHAT, "Existing")
    store.register_group(CHAT, "Existing", "1", activate_discovery=True)
    assert (
        store.db.execute(
            "SELECT enabled FROM mod_groups WHERE chat=?", (CHAT,)
        ).fetchone()[0]
        == 0
    )
    new = "-1003"
    store.discover_group(new, "New")
    store.register_group(new, "New", "1", activate_discovery=True)
    assert (
        store.db.execute(
            "SELECT enabled FROM mod_groups WHERE chat=?", (new,)
        ).fetchone()[0]
        == 1
    )
    store.db.execute(
        "CREATE TABLE gt_delete(chat TEXT,message INTEGER,source INTEGER,due REAL,next REAL,"
        "receiver TEXT,ephemeral INTEGER,PRIMARY KEY(chat,message))"
    )
    register_recall(runtime, CHAT, None, "help")
    register_recall(runtime, CHAT, 1, "help", source=1)
    register_recall(runtime, CHAT, 20, "help", source=1)
    rows = store.db.execute("SELECT message,source,due,next FROM gt_delete").fetchall()
    expected = store.clock() + 60
    assert list(map(tuple, rows)) == [(20, 1, expected, expected)]
