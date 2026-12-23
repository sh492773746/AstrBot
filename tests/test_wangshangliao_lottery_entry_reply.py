"""Enrollment receipts stay brief and never expose internal identities."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from astrbot.api.event import MessageChain
from astrbot.api.message_components import Plain, Reply
from astrbot.builtin_stars.wangshangliao_moderation import activity_store
from astrbot.builtin_stars.wangshangliao_moderation.commands import Commands
from astrbot.builtin_stars.wangshangliao_moderation.lottery_rules import (
    matches_entry_phrase,
    validate_entry_phrase,
)
from astrbot.builtin_stars.wangshangliao_moderation.open_service import (
    recognize_integrated,
)
from tests.test_wangshangliao_activities import configure, event, latest
from tests.test_wangshangliao_activities import setup as setup
from tests.test_wangshangliao_integrated_service import service as integrated_service
from tests.test_wangshangliao_plain_commands import native_event


@pytest.mark.asyncio
async def test_upgrade_preserves_open_lottery_entries_and_default_reply(setup):
    service, adapter, _, _, _, _ = setup
    caller = await configure(setup)
    await service.command(caller, "5", "开启抽奖", "")
    await service.command(event(adapter, "2", private=False), "5", "参加抽奖", "")
    entries = "SELECT lottery,member,peer,name,joined FROM lottery_entries"
    with activity_store.database(adapter) as db:
        saved = db.execute(entries).fetchall()
        assert len(saved) == 1
        db.execute("ALTER TABLE lottery_settings DROP COLUMN entry_reply")
        db.execute("ALTER TABLE lotteries DROP COLUMN entry_reply")

    with activity_store.database(adapter) as db:
        assert (
            db.execute("SELECT entry_reply FROM lottery_settings").fetchone()[0] == ""
        )
        assert (
            db.execute(
                "SELECT entry_reply FROM lotteries WHERE status='open'"
            ).fetchone()[0]
            == ""
        )
        assert db.execute(entries).fetchall() == saved

    reply = await service.command(
        event(adapter, "3", private=False), "5", "参加抽奖", ""
    )
    assert reply == "已参与人数：2\nMember 3，参加抽奖成功。"


@pytest.mark.parametrize(
    "question",
    [
        "抽奖 ",
        "抽奖规则",
        "如何参加抽奖？",
        "怎么抽奖",
        "抽奖口令是什么？",
        "抽奖关键词",
        "抽奖规则关键词是啥",
    ],
)
def test_lottery_hint_only_recognizes_specific_questions(question):
    assert recognize_integrated(question) == "抽奖口令"
    assert recognize_integrated("抽奖状态") == "抽奖状态"
    assert recognize_integrated("参与抽奖") == "参加抽奖"
    assert not recognize_integrated("我们明天再来抽奖吧")
    assert not recognize_integrated("抽奖\n其他内容")
    assert not recognize_integrated("抽奖规则关键词是：今晚见")


@pytest.mark.asyncio
async def test_lottery_hint_is_scoped_read_only_and_never_uses_stale_drafts(setup):
    service, adapter, _, _, now, _ = setup
    caller = await configure(setup)
    user = event(adapter, "2", private=False)
    user.message_str = "抽奖"
    with activity_store.database(adapter) as db:
        db.execute("UPDATE lottery_settings SET entry_phrase='我们 一起出发！'")
    unavailable = "当前没有开放报名的抽奖。"
    assert await service.command(user, "5", "抽奖口令", "") == unavailable
    await service.command(caller, "5", "开启抽奖", "")
    adapter.get_moderation_members.reset_mock()
    with activity_store.database(adapter) as db:
        db.execute("UPDATE lottery_settings SET entry_phrase='未来草稿'")
    assert await service.command(user, "5", "抽奖口令", "") == (
        "抽奖规则关键词是：我们 一起出发！\n（此条消息不算参与抽奖成功）"
    )
    assert await service.command(user, "6", "抽奖口令", "") == unavailable
    adapter.get_moderation_members.assert_not_awaited()
    with activity_store.database(adapter) as db:
        assert db.execute("SELECT COUNT(*) FROM lottery_entries").fetchone()[0] == 0
        db.execute("UPDATE lotteries SET status='scheduled'")
    assert await service.command(user, "5", "抽奖口令", "") == unavailable
    with activity_store.database(adapter) as db:
        db.execute("UPDATE lotteries SET status='open'")
    now[0] += 60
    assert await service.command(user, "5", "抽奖口令", "") == unavailable


@pytest.mark.parametrize("suffix", ["！", "!"])
def test_entry_can_omit_one_final_exclamation(suffix):
    phrase = "集合，出发18" + suffix
    assert matches_entry_phrase("集合, 出发18", phrase)
    assert not matches_entry_phrase("集合，出发18！", "集合，出发18")
    assert not matches_entry_phrase("集合，出发18", "集合，出发18。")
    assert not matches_entry_phrase("集合，出发18！", "集合，出发18！！")
    assert not matches_entry_phrase("", suffix)
    assert not matches_entry_phrase("抽奖", "抽奖" + suffix)
    assert not matches_entry_phrase("排名", "排名" + suffix)
    assert not matches_entry_phrase("123", "123" + suffix)


@pytest.mark.parametrize(
    "text",
    [
        "集合，出发",
        "集合，出发19！",
        "集合，出发１８！",
        "集合，出发18！！",
        "集合，出发18？",
        "我说集合，出发18！",
        "集合，出发18！收到",
        "集合，\n出发18！",
        "集合，\u200b出发18！",
    ],
)
def test_entry_requires_the_whole_phrase(text):
    assert not matches_entry_phrase(text, "集合，出发18！")


@pytest.mark.asyncio
async def test_pasted_entry_registers_once_across_punctuation_and_spacing(setup):
    service, adapter, _, _, _, _ = setup
    caller = await configure(setup)
    phrase = "今天一起出发，第一站集合，第二站打卡，活动时间10点到18点！"
    with activity_store.database(adapter) as db:
        db.execute(
            "UPDATE lottery_settings SET entry_phrase=?,entry_reply=?",
            (validate_entry_phrase(phrase), "报名完成，共{人数}人"),
        )
    await service.command(caller, "5", "开启抽奖", "")
    user = event(adapter, "2", private=False)
    user.message_str = phrase.replace("，", ", \u3000\u00a0").replace("！", "!")
    assert len(user.message_str) > 33
    assert await service.entry_command(user) == "参加抽奖"
    assert await service.command(user, "5", "参加抽奖", "") == "报名完成，共1人"
    for variant in (phrase[:-1], phrase[:-1] + "!", phrase):
        user.message_str = variant
        assert await service.entry_command(user) == "参加抽奖"
        assert "请勿重复报名" in await service.command(user, "5", "参加抽奖", "")
    user.message_str = phrase.replace("18", "19")
    assert await service.entry_command(user) == ""
    assert "本期请在群内发送" in await service.command(user, "5", "参加抽奖", "")
    with activity_store.database(adapter) as db:
        assert db.execute("SELECT entry_phrase FROM lotteries").fetchone()[0] == phrase
        assert db.execute("SELECT COUNT(*) FROM lottery_entries").fetchone()[0] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("phrase", ["抽奖", "怎么抽奖？", "抽奖口令"])
async def test_exact_phrase_beats_query_and_keeps_normal_entry_checks(setup, phrase):
    service, adapter, _, _, _, _ = setup
    caller = await configure(setup)
    with activity_store.database(adapter) as db:
        db.execute(
            "UPDATE lottery_settings SET entry_phrase=?,entry_reply=?",
            (validate_entry_phrase(phrase), "报名完成，共{人数}人"),
        )
    await service.command(caller, "5", "开启抽奖", "")
    user = event(adapter, "2", private=False)
    user.message_str = phrase
    action = recognize_integrated(phrase)
    assert await service.command(user, "5", action, "") == "报名完成，共1人"
    user.message_str = phrase.replace("？", "?")
    assert "请勿重复报名" in await service.command(user, "5", action, "")
    with activity_store.database(adapter) as db:
        assert db.execute("SELECT COUNT(*) FROM lottery_entries").fetchone()[0] == 1


@pytest.mark.usefixtures("wsl_active_policy", "wsl_command_classifier")
@pytest.mark.asyncio
async def test_query_then_immediate_signup_via_integrated_service(
    setup, tmp_path, monkeypatch
):
    service, adapter, _, _, _, _ = setup
    caller = await configure(setup)
    with activity_store.database(adapter) as db:
        db.execute(
            "UPDATE lottery_settings SET entry_phrase='一起出发',entry_reply=?",
            ("报名完成！\n共{人数}人",),
        )
    await service.command(caller, "5", "开启抽奖", "")
    with activity_store.database(adapter) as db:
        db.execute("UPDATE lottery_settings SET entry_reply='下一期'")
    runtime = integrated_service(tmp_path)
    runtime.plugin.activities = service
    runtime.plugin.commands = Commands(activities=service)
    adapter.members = {"5": {"2": "902"}}
    adapter.send_reply_text.reset_mock()
    monkeypatch.setattr(
        "astrbot.core.platform.astr_message_event.AstrMessageEvent.send", AsyncMock()
    )
    cleanup = AsyncMock()
    monkeypatch.setattr(
        "astrbot.core.platform.sources.wangshangliao.reply_recall.schedule_command",
        cleanup,
    )
    for mid, text in enumerate(("抽奖 ", "抽奖规则", "一起出发")):
        message = native_event(text)
        message.platform = adapter
        message.message_obj.message_id = str(mid + 1)
        await runtime._on_event(message)
        if mid < 2:
            cleanup.assert_not_awaited()
            assert adapter.send_reply_text.await_count == 1
            assert message.get_extra("wsl_lottery_entry_result") is None
    hint, receipt = adapter.send_reply_text.await_args_list
    assert hint.args[2] == "抽奖规则关键词是：一起出发\n（此条消息不算参与抽奖成功）"
    assert not hint.kwargs.get("mentions")
    assert not hint.kwargs.get("reply_to")
    assert receipt.args[2] == "报名完成！\n共1人"
    assert receipt.kwargs["reply_to"] == "3"
    assert not receipt.kwargs.get("mentions")
    cleanup.assert_not_awaited()
    for call in (hint, receipt):
        assert not call.kwargs.get("auto_recall")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,full",
    [
        ("prize", False),
        ("ordinary", False),
        ("ordinary", True),
        ("lucky", False),
        ("lucky", True),
        ("tiered", False),
        ("tiered", True),
    ],
)
async def test_signup_replies_only_with_brief_receipt(setup, mode, full):
    service, adapter, _, _, now, _ = setup
    caller = await configure(setup, capacity=3)
    with activity_store.database(adapter) as db:
        db.execute(
            "UPDATE lottery_settings SET prize='群友福利',contact='活动管理员',"
            "packet_mode=?,total_amount=?,prize_tiers=?,luckiest_bonus=?,"
            "draw_on_full=?,integer_packets=?,by_invites=0,remarks=?",
            (
                mode,
                0 if mode == "prize" else 10000,
                json.dumps([{"amount": 3000, "count": 1}])
                if mode == "tiered"
                else "[]",
                2000 if mode == "lucky" else 0,
                int(full),
                int(mode != "prize"),
                "请使用活动头像\n领奖时核对昵称",
            ),
        )
    await service.command(caller, "5", "开启抽奖", "")
    announcement = adapter.send_reply_text.await_args.args[2]
    frozen = latest(adapter)
    with activity_store.database(adapter) as db:
        db.execute(
            "UPDATE lottery_settings SET prize='下一期活动',"
            "contact='另一管理员',remarks='下一期备注',duration=600"
        )
    now[0] += 20
    user = event(adapter, "2", private=False)
    reply = await service.command(user, "5", "参加抽奖", "")
    assert reply == "已参与人数：1\nMember 2，参加抽奖成功。"
    marker, entry = user.set_extra.call_args.args
    assert marker == "wsl_lottery_entry_result"
    assert entry[0] == "2" and entry[2:] == ("Member 2", 1)
    assert announcement.startswith("🎉 群友福利")
    assert "下一期" not in reply and "另一管理员" not in reply
    assert "UID" not in reply and "902" not in reply
    assert latest(adapter)["packet_amounts"] == frozen["packet_amounts"]
    assert adapter.send_reply_text.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["card", "profile", "sender", "none"])
@pytest.mark.parametrize("identity", ["uid", "peer", "account", "fullwidth_uid"])
async def test_signup_never_uses_an_identity_as_the_display_name(
    setup, source, identity
):
    service, adapter, roster, _, _, _ = setup
    caller = await configure(setup)
    await service.command(caller, "5", "开启抽奖", "")
    member = roster["2"]
    member["accountId"] = 123456789
    internal = {
        "uid": "2",
        "peer": "902",
        "account": "123456789",
        "fullwidth_uid": "２",
    }[identity]
    member["groupMemberNick"] = internal
    member["userNick"] = internal
    user = event(adapter, "2", private=False)
    user.get_sender_name = lambda: internal
    if source == "card":
        member["groupMemberNick"] = "小明"
    elif source == "profile":
        member["userNick"] = "小明"
    elif source == "sender":
        user.get_sender_name = lambda: "小明"
    reply = await service.command(user, "5", "参加抽奖", "")
    assert reply.split("\n\n")[-1] == (
        "已参与人数：1\n" + ("小明，" if source != "none" else "") + "参加抽奖成功。"
    )
    assert internal not in reply.split("\n\n")[-1].splitlines()[-1]


@pytest.mark.asyncio
async def test_signup_snapshot_only_for_known_members(setup):
    service, adapter, roster, *_ = setup
    adapter.supports_signup_snapshot = True
    adapter.members = {"5": {"2": str(roster["2"]["nimId"])}}
    page = {"complete": True, "groupMemberInfo": list(roster.values())}
    adapter.get_moderation_members = AsyncMock(return_value=page)
    await service.roster(adapter, "5", signup_uid="2")
    adapter.get_moderation_members.assert_awaited_once_with("5", max_age=1)
    adapter.get_moderation_members.reset_mock()
    await service.roster(adapter, "5", signup_uid="99")
    assert adapter.get_moderation_members.await_count == 2
    adapter.get_moderation_members.assert_awaited_with("5")
    adapter.get_moderation_members.reset_mock()
    await service.roster(adapter, "5")
    adapter.get_moderation_members.assert_awaited_once_with("5")


@pytest.mark.asyncio
async def test_concurrent_entries_report_unique_committed_counts(setup):
    service, adapter, _, _, _, _ = setup
    caller = await configure(setup, capacity=3)
    await service.command(caller, "5", "开启抽奖", "")
    replies = await asyncio.gather(
        *[
            service.command(event(adapter, uid, private=False), "5", "参加抽奖", "")
            for uid in ("2", "3", "4", "2")
        ]
    )
    assert sum(reply.endswith("参加抽奖成功。") for reply in replies) == 3
    for count in (1, 2, 3):
        assert sum(f"已参与人数：{count}\n" in reply for reply in replies) == 1
    assert replies.count("你已参加本次抽奖，请勿重复报名。") == 1


@pytest.mark.usefixtures("wsl_active_policy", "wsl_command_classifier")
@pytest.mark.asyncio
@pytest.mark.parametrize("keep_reply", [False, True])
@pytest.mark.parametrize("mapped", [True, False])
async def test_native_signup_quotes_only_current_verified_message(
    monkeypatch, keep_reply, mapped
):
    message = native_event("参与抽奖")
    message.message_obj.message_id = "456"
    message.set_extra("wsl_plain_command", True)
    message.set_extra("wsl_lottery_entry_result", ("2", "22", "小明", 1))
    message.set_extra("wsl_keep_reply", keep_reply)
    message.get_sender_name = lambda: "123456789"
    message.platform.members["5"]["2"] = "22" if mapped else "33"
    monkeypatch.setattr(
        "astrbot.core.platform.astr_message_event.AstrMessageEvent.send", AsyncMock()
    )
    text = (
        "群友福利\n群内发送“参与抽奖”即可报名。\n\n已参与人数：1\n小明，参加抽奖成功。"
    )
    await message.send(MessageChain([Reply(id="123"), Plain(text)]))
    call = message.platform.send_reply_text.await_args
    assert call.args[2] == "参与成功！当前已参与1人"
    assert call.kwargs.get("reply_to") == ("456" if mapped else None)
    assert not call.kwargs.get("mentions")
    assert not call.kwargs.get("auto_recall")
    assert "123456789" not in call.args[2]


@pytest.mark.usefixtures("wsl_active_policy", "wsl_command_classifier")
@pytest.mark.asyncio
async def test_signup_marker_does_not_change_noncommand_replies(monkeypatch):
    message = native_event("你好")
    message.eligible = True
    message.set_extra("wsl_lottery_entry_result", True)
    monkeypatch.setattr(
        "astrbot.core.platform.astr_message_event.AstrMessageEvent.send", AsyncMock()
    )
    await message.send(MessageChain([Plain("你好")]))
    call = message.platform.send_reply_text.await_args
    assert call.args[2] == "@Member 你好"
    assert call.kwargs["mentions"][0]["uid"] == 902
