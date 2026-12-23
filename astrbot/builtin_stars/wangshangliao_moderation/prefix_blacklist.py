"""Operator-authorized nickname prefixes, separate from chat or AI authority."""

import asyncio
import json
import re
import time
import unicodedata

from astrbot.core.platform.sources.wangshangliao.actions import ActionRequest
from astrbot.core.platform.sources.wangshangliao.blacklist import (
    PREFIX_MUTE_MINUTES,
    BlacklistStore,
    protected_target,
)
from astrbot.core.platform.sources.wangshangliao.directory import muted_member_ids
from astrbot.core.platform.sources.wangshangliao.storage import instance_dir
from astrbot.core.platform.sources.wangshangliao.wire import ProtocolError

from .member_exemptions import read_exemptions
from .member_whitelist import member_name
from .open_store import OpenError

ALL_MANAGED_GROUPS = "all_managed"
# Native solicitation names can put the contact number before the configured phrase.
CONTACT_PREFIX = re.compile(r"\u52a0 *[:+]? *[0-9]{6,12} *[:+\-]? *")
CONTACT_SUFFIX = re.compile(r" *(?:[+\-]? *[0-9]{1,8} *)?[!.~]?")


def read_prefix_rule(instance, account, group):
    """Read a bounded private rule explicitly installed by the server operator.

    Args:
        instance: Saved receiving platform instance.
        account: Authenticated robot UID.
        group: Exact business group.

    Returns:
        Valid seven-day configuration, or None when absent, invalid or out of scope.
    """
    path = instance_dir(instance) / "blacklist_prefixes.json"
    try:
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 8192:
            return None
        rule = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(rule, dict) or set(rule) != {
            "account",
            "groups",
            "prefixes",
            "minutes",
            "actor",
        }:
            return None
        groups = [group] if rule["groups"] == ALL_MANAGED_GROUPS else rule["groups"]
        if (
            rule["account"] != account
            or type(rule["minutes"]) is not int
            or rule["minutes"] != PREFIX_MUTE_MINUTES
            or not isinstance(rule["actor"], str)
            or not rule["actor"].startswith("dashboard/")
            or not 10 < len(rule["actor"]) <= 256
            or not rule["actor"].isprintable()
            or not isinstance(groups, list)
            or not 1 <= len(groups) <= 20
            or any(
                not isinstance(value, str)
                or not value.isascii()
                or not value.isdecimal()
                or len(value) > 19
                or not 0 < int(value) < 1 << 63
                or str(int(value)) != value
                for value in groups
            )
            or len(set(groups)) != len(groups)
            or group not in groups
            or not isinstance(rule["prefixes"], list)
            or not 1 <= len(rule["prefixes"]) <= 16
            or any(
                not isinstance(value, str)
                or not 1 <= len(value) <= 64
                or value != value.strip()
                or not value.isprintable()
                for value in rule["prefixes"]
            )
            or len(
                {
                    unicodedata.normalize("NFKC", value).casefold()
                    for value in rule["prefixes"]
                }
            )
            != len(rule["prefixes"])
        ):
            return None
        return rule
    except (OSError, ValueError, TypeError):
        return None


async def enforce_prefixes(owner, adapter, group):
    """Enroll current matching members and submit a single durable seven-day mute.

    Args:
        owner: Existing bounded blacklist worker and its lifecycle.
        adapter: Original authenticated receiving account.
        group: Explicit worker group; never inferred from a nickname or message.

    All-managed scans are spaced per account and coalesce native join wakeups.
    They never download media, wait for OCR or retry unresolved mutations.
    """
    service, account = owner.service, str(adapter.account)
    key = (account, group)
    tenant = dict(service.tenants.get(key, {}))
    if (
        not tenant
        or not tenant["active"]
        or not tenant["present"]
        or tenant["paused"]
        or tenant.get("native_role") not in {"GROUP_ROLE_OWNER", "GROUP_ROLE_ADMIN"}
        or group not in adapter.config.get("enabled_groups", ())
        or service.settings["paused"]
    ):
        return
    rule = await asyncio.to_thread(
        read_prefix_rule, adapter.config["id"], account, group
    )
    if rule is None:
        return
    all_managed, now = rule["groups"] == ALL_MANAGED_GROUPS, time.monotonic()
    previous = owner.prefix_scans.get(key)
    if previous and previous[1] == rule:
        interval = (
            (30 if previous[2] else 120) if all_managed else (0 if previous[2] else 60)
        )
        if now - previous[0] < interval:
            return
    if all_managed:
        if (
            account in owner.prefix_scanning
            or now - owner.prefix_starts.get(account, -3) < 3
        ):
            return
        owner.prefix_scanning.add(account)
        owner.prefix_starts[account] = now
    owner.prefix_scans[key] = (now, rule, False)
    counts = {
        "matched": 0,
        "added": 0,
        "accepted": 0,
        "rejected": 0,
        "unknown": 0,
        "already_muted": 0,
        "blocked": 0,
        "paused": 0,
    }
    try:
        frozen = service.write_guard(adapter)
        members = await service.roster(adapter, group, background=True)
        frozen()
        authority = service.write_guard(
            adapter,
            group=group,
            tenant=tenant,
            members={account: members[account]},
            control=True,
        )

        def base_guard():
            authority()
            if (
                service.settings["paused"]
                or tenant["paused"]
                or group not in adapter.config.get("enabled_groups", ())
                or service.store.tenant(account, group) != tenant
                or read_prefix_rule(adapter.config["id"], account, group) != rule
            ):
                raise OpenError("blacklist_prefix_revoked")

        base_guard()
        prefixes = tuple(
            unicodedata.normalize("NFKC", value).casefold()
            for value in rule["prefixes"]
        )

        def matching_name(row):
            """Match an explicit nickname prefix or a narrow contact-number pattern.

            Args:
                row: Fresh authoritative native group member.

            Returns:
                Whether the effective display name matches the installed rule.
            """
            name = unicodedata.normalize(
                "NFKC", str(row.get("groupMemberNick") or row.get("userNick") or "")
            ).casefold()
            if name.startswith(prefixes):
                return True
            contact = CONTACT_PREFIX.match(name) if len(name) <= 128 else None
            if contact is None:
                return False
            phrase = name[contact.end() :]
            return any(
                phrase.startswith(prefix)
                and CONTACT_SUFFIX.fullmatch(phrase[len(prefix) :]) is not None
                for prefix in prefixes
            )

        candidates = [
            (uid, row)
            for uid, row in members.items()
            if row.get("groupRole") == "GROUP_ROLE_MEMBER"
            and row.get("accountState")
            not in {"ACCOUNT_STATE_BAN", "ACCOUNT_STATUS_CANCELLED"}
            and matching_name(row)
            and not protected_target(adapter, group, uid, str(row.get("nimId", "")))
        ]
        counts["matched"] = len(candidates)
        if candidates:
            store = await asyncio.to_thread(BlacklistStore, adapter.config["id"])
            _, exemptions = await asyncio.to_thread(
                read_exemptions, adapter.config["id"], account, group
            )
            exemption_ids = {value.lstrip("0") for value in exemptions}
            _, entries = await asyncio.to_thread(store.read, account, group)
            base_guard()
            by_uid = {entry["member"]: entry for entry in entries}
            ready = []
            for uid, row in candidates:
                peer = str(row.get("nimId", ""))
                entry = by_uid.get(uid)
                if (
                    not peer
                    or uid in exemption_ids
                    or entry is not None
                    and (
                        entry["peer"] != peer or entry["enforcement_status"] is not None
                    )
                ):
                    counts["blocked"] += 1
                else:
                    ready.append((uid, row, peer, entry))
            muted = (
                await muted_member_ids(adapter, group, authorize=base_guard)
                if ready
                else set()
            )
            for uid, row, peer, entry in ready:
                if (
                    sum(counts[state] for state in ("accepted", "rejected", "unknown"))
                    >= 20
                ):
                    owner.prefix_scans.pop(key, None)
                    break

                def guard(uid=uid, peer=peer):
                    base_guard()
                    live = service.member_evidence.get(key, {}).get(uid, {})
                    if (
                        str(live.get("nimId", "")) != peer
                        or live.get("groupRole") != "GROUP_ROLE_MEMBER"
                        or live.get("accountState")
                        in {"ACCOUNT_STATE_BAN", "ACCOUNT_STATUS_CANCELLED"}
                        or not matching_name(live)
                        or protected_target(adapter, group, uid, peer)
                    ):
                        raise OpenError("blacklist_prefix_target_changed")

                async def authorize():
                    guard()
                    await service.roster(adapter, group)
                    guard()

                try:
                    await authorize()
                except OpenError as exc:
                    if str(exc) != "blacklist_prefix_target_changed":
                        raise
                    counts["blocked"] += 1
                    continue
                if entry is None:
                    try:
                        _, saved = await asyncio.to_thread(
                            store.set_member,
                            account,
                            group,
                            uid,
                            peer,
                            member_name(row),
                            enabled=True,
                            actor=rule["actor"],
                            guard=guard,
                        )
                    except ProtocolError as exc:
                        if str(exc) != "member_list_conflict":
                            raise
                        counts["blocked"] += 1
                        continue
                    entry = next(item for item in saved if item["member"] == uid)
                    counts["added"] += 1
                if uid in muted:
                    counts["already_muted"] += 1
                    continue
                intent = await asyncio.to_thread(
                    store.reserve_prefix, account, group, uid, peer, entry["id"], guard
                )
                if intent is None:
                    counts["blocked"] += 1
                    continue
                result = {"status": "unknown"}
                try:
                    request = ActionRequest.bind(
                        adapter,
                        intent.operation,
                        "mute",
                        int(group),
                        member=int(uid),
                        minutes=intent.minutes,
                        expected_nim=peer,
                        blacklist_intent=intent,
                        blacklist_guard=guard,
                    )
                    receipt = await adapter.execute_action(request, authorize=authorize)
                    if isinstance(receipt, dict):
                        result = dict(receipt)
                except (OpenError, ProtocolError, OSError, TimeoutError) as exc:
                    result = {
                        "status": "rejected"
                        if getattr(exc, "submitted", None) is False
                        else "unknown",
                        "submitted": getattr(exc, "submitted", None),
                    }
                finally:
                    status = await asyncio.shield(
                        asyncio.to_thread(store.done, intent, result)
                    )
                counts[
                    "accepted"
                    if status in {"accepted", "verified"}
                    else status
                    if status in {"rejected", "unknown"}
                    else "blocked"
                ] += 1
        adapter.diagnostics.emit("member_blacklist_prefix", "scanned", group=group)
    except (OpenError, ProtocolError, OSError, TimeoutError) as exc:
        counts["paused"] = 1
        if not counts["matched"] and str(exc) in {
            "member_directory_group_missing",
            "member_directory_group_dissolved",
        }:
            # The shared reader reports each real refusal. A scheduled check
            # during its cooldown is not a failed blacklist action.
            return
        adapter.diagnostics.emit(
            "member_blacklist_prefix",
            "paused",
            group=group,
            failed=True,
            error="permission_denied"
            if str(exc)
            in {"blacklist_prefix_revoked", "blacklist_prefix_target_changed"}
            else "operation_failed",
        )
    finally:
        if all_managed:
            owner.prefix_scanning.discard(account)
        for name, value in counts.items():
            adapter.diagnostics.gauges[f"blacklist_prefix_{group}_{name}"] = value
        adapter.diagnostics.gauges[f"blacklist_prefix_{group}_checked_at"] = int(
            time.time()
        )
