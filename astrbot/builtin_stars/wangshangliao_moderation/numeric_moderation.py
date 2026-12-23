"""Fixed one-minute content sanctions, independent of warning escalation."""

import asyncio
import copy
import json
import time
from collections import OrderedDict

from astrbot.core.platform.sources.wangshangliao.actions import ActionRequest
from astrbot.core.platform.sources.wangshangliao.business import BusinessClient
from astrbot.core.platform.sources.wangshangliao.diagnostics import failure_evidence
from astrbot.core.platform.sources.wangshangliao.directory import muted_member_ids
from astrbot.core.platform.sources.wangshangliao.group_scope import group_revision
from astrbot.core.platform.sources.wangshangliao.wire import ProtocolError


def hint_key_for(adapter, group, sender, peer):
    return (
        str(adapter.account),
        group,
        sender,
        peer,
        group_revision(adapter.config, group),
        adapter.config.get("_business_epoch"),
        id(adapter.nim),
        id(adapter.business),
        str(adapter.nim_account),
        adapter.groups.get(group),
    )


def remember_mute(adapter, key, accepted_at):
    """Cover only messages already received when the native mute succeeded."""
    hints = getattr(adapter, "_numeric_mute_hints", None)
    if hints is None:
        hints = adapter._numeric_mute_hints = OrderedDict()
    hints[key] = (time.monotonic() + 60, accepted_at)
    hints.move_to_end(key)
    while len(hints) > 256:
        hints.popitem(last=False)


def buffered_member(adapter, group, sender, payload):
    """Supply a recall-only candidate. The ledger and native port still verify it."""
    if not isinstance(getattr(adapter, "business", None), BusinessClient):
        return None
    peer = payload.get("recall_route", {}).get("peer")
    stamp = payload.get("_ingress_content", {}).get("received_at")
    if not peer or adapter.members.get(group, {}).get(sender) != peer:
        return None
    hint = getattr(adapter, "_numeric_mute_hints", {}).get(
        hint_key_for(adapter, group, sender, peer)
    )
    if (
        isinstance(hint, tuple)
        and len(hint) == 2
        and hint[0] > time.monotonic()
        and type(stamp) in (int, float)
        and 0 < stamp <= hint[1]
    ):
        return {"userId": sender, "nimId": peer, "buffered_only": True}
    return None


async def enforce(adapter, group, mid, payload, member, guard):
    """Mute once before independent recall without shortening an existing mute.

    Args:
        adapter: Existing audit-wrapped native action port.
        group: Authorized business group.
        mid: Fresh message already reserved by the content evidence store.
        payload: Original authenticated message envelope.
        member: Verified ordinary member from the current complete directory.
        guard: Caller-owned account, policy and exemption fence.

    Returns:
        Independent mute receipt, or a recall-only result if already muted.
        Refusals and unknown submissions are retained without retrying.
    """
    from .content_rules import FIXED_MUTE_CATEGORIES, content_category

    account = str(adapter.account)
    sender = str(member["userId"])
    category = content_category(payload, adapter.config.get("moderation", {}))
    evidence = payload.get("_ingress_content", {})
    rows = await adapter.ledger.db.execute_fetchall(
        "SELECT payload,sender,received_at,state FROM inbox "
        "WHERE account=? AND team=? AND message=?",
        (account, group, str(mid)),
    )
    guard()
    original = json.loads(rows[0][0]) if len(rows) == 1 else {}
    if (
        len(rows) != 1
        or category not in FIXED_MUTE_CATEGORIES
        or rows[0][1] != sender
        or rows[0][3] not in {"pending", "processing", "processed"}
        or not 0 <= time.time() - rows[0][2] <= 300
        or (
            evidence.get("category"),
            evidence.get("account"),
            evidence.get("group"),
            evidence.get("sender"),
            evidence.get("message"),
            evidence.get("received_at"),
        )
        != (category, account, group, sender, str(mid), rows[0][2])
        or any(
            original.get(key) != payload.get(key)
            for key in (
                "sender",
                "text",
                "mentions",
                "mention_spans",
                "kind",
                "recall_route",
                "_open_revision",
                "_ingress_content",
                "_test_rule_window",
            )
        )
    ):
        raise ProtocolError("content_policy_changed")
    return await enforce_one_minute(
        adapter,
        group,
        mid,
        payload,
        member,
        guard,
        category=category,
        operation=f"{'numeric' if category == 'consecutive_digits' else category}/"
        f"{adapter.account}/{group}/{mid}",
    )


async def enforce_one_minute(
    adapter, group, mid, payload, member, guard, *, category, operation
):
    """Submit a fixed mute after the caller verifies and reserves its evidence.

    Args:
        adapter: Authenticated native action port.
        group: Group owning the verified evidence.
        mid: Triggering message ID.
        payload: Original authenticated envelope.
        member: Directory-bound member and transport identity.
        guard: Frozen caller authorization check.
        category: Ledger-verified rule category.
        operation: Durable operation key reserved by the caller.

    Returns:
        Independent mute receipt, or recall-only if already muted.
    """
    from .content_rules import content_category, flood_category

    sender, peer = str(member["userId"]), str(member["nimId"])
    burst = category == "message_flood"
    frozen = copy.deepcopy(payload)
    identity = (
        adapter.nim,
        adapter.business,
        str(adapter.nim_account),
        adapter.groups.get(group),
    )
    result = {"action": "mute", "status": "rejected", "submitted": False}
    native = isinstance(adapter.business, BusinessClient)
    hints = getattr(adapter, "_numeric_mute_hints", None)
    if hints is None:
        hints = OrderedDict()
        adapter._numeric_mute_hints = hints
    hint_key = hint_key_for(adapter, group, sender, peer)

    async def authorize():
        """Fence the fixed rule and reread native mute state at HTTP submission."""
        guard()
        if (
            payload != frozen
            or sender != str(payload.get("sender", ""))
            or adapter.members.get(group, {}).get(sender) != peer
            or (
                flood_category(adapter, group, mid, payload)
                if burst
                else content_category(payload, adapter.config.get("moderation", {}))
            )
            != category
            or identity
            != (
                adapter.nim,
                adapter.business,
                str(adapter.nim_account),
                adapter.groups.get(group),
            )
        ):
            raise ProtocolError("content_policy_changed")
        if getattr(
            adapter.business, "_authorization_task", None
        ) is asyncio.current_task() and sender in await muted_member_ids(
            adapter, group, authorize=guard, expected_member=(sender, peer)
        ):
            raise ProtocolError("automatic_existing_native_mute")
        guard()

    try:
        await authorize()
        if not burst and buffered_member(adapter, group, sender, payload):
            gauges = getattr(adapter.diagnostics, "gauges", {})
            gauges["numeric_buffered_covered"] = (
                gauges.get("numeric_buffered_covered", 0) + 1
            )
            return {
                "action": "recall",
                "status": "pending",
                "covered_by_accepted_mute": True,
                "submitted": False,
            }
        if member.get("buffered_only"):
            raise ProtocolError("content_policy_changed")
        hint = hints.pop(hint_key, None)
        if (
            native
            and isinstance(hint, tuple)
            and len(hint) == 2
            and hint[0] > time.monotonic()
        ):
            # Messages received after acceptance still need live native state;
            # a receipt must never override manual unmute, rejoin or promotion.
            current = await muted_member_ids(
                adapter, group, authorize=guard, expected_member=(sender, peer)
            )
            await authorize()
            if sender in current:
                hints[hint_key] = (time.monotonic() + 60, hint[1])
                return {
                    "action": "recall",
                    "status": "pending",
                    "existing_mute": True,
                    "submitted": False,
                }
        # Native clients always repeat this read at the final HTTP fence.
        # A preliminary duplicate adds another roster and IM round trip.
        if not native and sender in await muted_member_ids(
            adapter, group, authorize=guard, expected_member=(sender, peer)
        ):
            guard()
            return {
                "action": "recall",
                "status": "pending",
                "existing_mute": True,
                "submitted": False,
            }
        await authorize()
        result = {"action": "mute", "status": "unknown"}
        receipt = await adapter.execute_action(
            ActionRequest.bind(
                adapter,
                operation,
                "mute",
                int(group),
                member=int(sender),
                expected_nim=peer,
                minutes=1,
            ),
            authorize=authorize,
        )
        if native and receipt.get("status") in {"accepted", "verified"}:
            remember_mute(adapter, hint_key, time.time())
        return {**receipt, "action": "mute"}
    except Exception as exc:
        if str(exc) == "automatic_existing_native_mute":
            if native:
                # Native presence alone does not prove this rule covered a burst.
                hints[hint_key] = (time.monotonic() + 60, 0)
                while len(hints) > 256:
                    hints.popitem(last=False)
            return {
                "action": "recall",
                "status": "pending",
                "existing_mute": True,
                "submitted": False,
            }
        return {
            **failure_evidence(exc),
            "action": "mute",
            "status": getattr(exc, "action_status", result["status"]),
            "submitted": getattr(exc, "submitted", result.get("submitted")),
        }
