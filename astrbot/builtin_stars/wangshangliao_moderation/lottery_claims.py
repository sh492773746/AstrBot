"""Winner self-service and read-only settlement status. No money moves here."""

import json
import re
import secrets
import time
from decimal import Decimal

from astrbot.core.platform.sources.wangshangliao.database import AsyncDatabase
from astrbot.core.platform.sources.wangshangliao.event import is_managed_account
from astrbot.core.platform.sources.wangshangliao.wire import ProtocolError

from .activity_store import database, settle_claims
from .lottery_rules import credit_tier_amount
from .lottery_time import settlement_text
from .policy import is_fresh_message


def award(row, winner):
    """Render only amounts already frozen at draw time, including any bonus."""
    from .activities import clean

    if "amount" not in winner:
        return clean(row["prize"])
    if winner["amount"] == credit_tier_amount(row):
        prize = f"{Decimal(winner['amount']) / 100:f}元彩金"
        if winner.get("bonus_amount"):
            prize += f"＋额外奖励{Decimal(winner['bonus_amount']) / 100:f}元"
        return prize
    amount = winner["amount"] + winner.get("bonus_amount", 0)
    return f"{Decimal(amount) / 100:f}元"


def display_name(winner):
    from .activities import clean

    name = clean(winner.get("name") or "", 48)
    return name if name and name not in {winner["uid"], winner["peer"]} else "群友"


async def _identity(activities, event, group, published):
    """Only the authenticated original account may register or check its own result."""
    adapter = event.platform
    actor = str(event.get_sender_id())
    payload = event.get_extra("wangshangliao_payload") or {}
    if not isinstance(payload, dict) or payload.get("sender") != actor:
        raise ProtocolError("claim_sender")
    route = payload.get("recall_route") or {}
    peer = route.get("peer") if isinstance(route, dict) else None
    identity = getattr(event, "actor_identity", None)
    if (
        not peer
        or identity is None
        or (identity.account, identity.peer, identity.verified_uid)
        != (str(adapter.account), peer, actor)
        or adapter.members.get(group, {}).get(actor) != peer
        or not is_fresh_message(payload, time.time())
    ):
        raise ProtocolError("claim_sender")
    # A queued command from before publication must not register a claim.
    stamp = route.get("time")
    sent = float(stamp) if stamp is not None else payload["created_at"] / 1000
    if sent > 100000000000:
        sent /= 1000
    if sent < published:
        raise ProtocolError("claim_early")
    members = await activities.roster(adapter, group, signup_uid=actor)
    sender = members.get(actor, {})
    if (
        sender.get("accountState") != "ACCOUNT_STATE_GOOD"
        or str(sender.get("nimId")) != peer
        or is_managed_account(actor)
    ):
        raise ProtocolError("claim_sender")
    return actor, peer


def winner_for(row, uid, peer):
    winners = json.loads(row["results"])
    matches = [w for w in winners if w["uid"] == uid or w["peer"] == peer]
    if not matches:
        return None
    if len(matches) != 1 or (matches[0]["uid"], matches[0]["peer"]) != (uid, peer):
        raise ProtocolError("claim_identity_changed")
    return matches[0]


async def claim_command(activities, event, group, argument, guard):
    """An open draft or new enrollment must not hide the last published result."""
    if event.is_private_chat() or event.get_group_id() != group:
        return "请在开奖群内操作。"
    if argument and not re.fullmatch(r"[1-9][0-9]{0,9}", argument):
        return "格式：我要领奖 或 我要领奖 期数。"
    adapter = event.platform
    params = (adapter.account, group)
    query = (
        "SELECT l.rowid AS number,l.id,l.prize,l.results,l.status,c.published,"
        "l.packet_mode,l.remarks,l.prize_tiers "
        "FROM lotteries l JOIN lottery_claim_rounds c ON c.lottery=l.id "
        "WHERE l.account=? AND l.group_id=? AND l.status='finished' "
    )
    if argument:
        query += "AND l.rowid=?"
        params += (int(argument),)
    else:
        query += "ORDER BY l.rowid DESC LIMIT 1"
    async with AsyncDatabase(lambda: database(adapter), guard=guard) as db:
        row = await db.fetchone(query, params)
    if not row or row["status"] != "finished" or not row["published"]:
        return "本期暂未开放领奖。往期请在命令后加空格和期数。"
    try:
        uid, peer = await _identity(activities, event, group, row["published"])
    except ProtocolError as exc:
        if str(exc) == "claim_early":
            return "请在开奖公布后重新发送。"
        return "未能核实本人身份，请使用中奖原账号稍后重试。"
    guard()
    if adapter.members.get(group, {}).get(uid) != peer:
        return "账号身份已变化，未登记，请联系管理员核对。"
    try:
        winner = winner_for(row, uid, peer)
    except ProtocolError:
        return "账号与开奖记录不一致，未登记，请联系管理员核对。"
    label = f"第{row['number']}期"
    if not winner:
        return label + "：您未中奖。"

    def claim_guard():
        guard()
        bindings = adapter.members.get(group, {})
        if bindings.get(uid) != peer:
            raise ProtocolError("claim_identity_changed")

    async with AsyncDatabase(
        lambda: database(adapter), write=True, guard=claim_guard
    ) as db:
        now = time.time()
        current = await db.fetchone(
            "SELECT c.published + l.settlement_hours * 3600 AS deadline,a.completed "
            "FROM lotteries l JOIN lottery_claim_rounds c ON c.lottery=l.id "
            "LEFT JOIN lottery_claim_archives a ON a.lottery=l.id "
            "WHERE l.id=? AND l.account=? AND l.group_id=? AND l.status='finished' "
            "AND l.results=? AND c.published=?",
            (row["id"], adapter.account, group, row["results"], row["published"]),
        )
        if not current:
            return "本期记录已变化，请重新查询。"
        settled = current["completed"] is not None or now >= current["deadline"]
        if settled and current["completed"] is None:
            await db.call(settle_claims, adapter.account, row["id"], now)
        if not settled:
            await db.execute(
                "INSERT INTO lottery_claims(lottery,member,peer,reference,requested) "
                "VALUES(?,?,?,?,?) ON CONFLICT(lottery,member) DO NOTHING",
                (row["id"], uid, peer, secrets.token_hex(5).upper(), now),
            )
        claim = await db.fetchone(
            "SELECT * FROM lottery_claims WHERE lottery=? AND member=? AND peer=?",
            (row["id"], uid, peer),
        )
    if claim and claim["paid"] is not None:
        return f"{label}：您已经领过奖品了。"
    prize = award(row, winner)
    if settled:
        completed = current["completed"] if current["completed"] is not None else now
        return (
            f"{label}：您中奖 {prize}，{settlement_text(current['deadline'], completed)}"
            "\n实际发放请联系发奖人核对。"
        )
    if not claim:
        return "未登记，请联系管理员核对。"
    return (
        f"{label}：您中奖 {prize}，已登记。请联系发奖人核对。\n"
        f"{settlement_text(current['deadline'])}"
    )


async def list_claims(adapter, group, selected, guard):
    """Exclude past draws without a reliable manual-disbursement ledger."""
    async with AsyncDatabase(lambda: database(adapter), guard=guard) as db:
        rounds = await db.fetchall(
            "SELECT l.id,l.rowid AS number,l.prize,c.published,c.notice,"
            "c.published+l.settlement_hours*3600 AS deadline,a.completed "
            "FROM lotteries l JOIN lottery_claim_rounds c ON c.lottery=l.id "
            "LEFT JOIN lottery_claim_archives a ON a.lottery=l.id "
            "WHERE l.account=? AND l.group_id=? AND l.status='finished' "
            "ORDER BY l.rowid DESC LIMIT 100",
            (adapter.account, group),
        )
        selected = selected or (rounds[0]["id"] if rounds else "")
        current = next((r for r in rounds if r["id"] == selected), None)
        if not current:
            if selected:
                raise ProtocolError("claim_round")
            return {"rounds": [], "selected": "", "items": []}
        row = await db.fetchone(
            "SELECT results,prize,packet_mode,remarks,prize_tiers FROM lotteries "
            "WHERE id=? AND account=? AND group_id=? "
            "AND status='finished'",
            (selected, adapter.account, group),
        )
        claims = await db.fetchall(
            "SELECT * FROM lottery_claims WHERE lottery=?", (selected,)
        )
    by_pair = {(r["member"], r["peer"]): r for r in claims}
    items = []
    for winner in json.loads(row["results"]):
        item = {"name": display_name(winner), "award": award(row, winner)}
        if current["completed"] is not None:
            item["settled"] = current["completed"]
        claim = by_pair.get((winner["uid"], winner["peer"]))
        if claim:
            item.update({k: claim[k] for k in ("reference", "requested", "paid")})
        items.append(item)
    return {"rounds": [dict(r) for r in rounds], "selected": selected, "items": items}
