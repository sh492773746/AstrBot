"""Explicit group blacklists with durable, evidence-bound rejoin enforcement."""

import asyncio
import hashlib
import json
import secrets
import sqlite3
import time
from contextlib import closing
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter

from astrbot.core.platform.sources.wangshangliao.actions import ActionRequest
from astrbot.core.platform.sources.wangshangliao.blacklist import (
    BlacklistStore,
    protected_target,
)
from astrbot.core.platform.sources.wangshangliao.database import (
    AsyncDatabase,
    account_guard,
)
from astrbot.core.platform.sources.wangshangliao.diagnostics import (
    ERROR_LABELS,
    failure_evidence,
)
from astrbot.core.platform.sources.wangshangliao.directory import (
    member_account_ids,
    muted_member_ids,
)
from astrbot.core.platform.sources.wangshangliao.event import is_managed_account
from astrbot.core.platform.sources.wangshangliao.invitations import (
    latest_membership_events,
)
from astrbot.core.platform.sources.wangshangliao.wire import ProtocolError

from .custom_rules import normalize
from .member_exemptions import read_exemptions
from .member_whitelist import TOKEN, Scope, member_name
from .open_store import OpenError

COMMANDS = {
    "黑名单",
    "黑名单列表",
    "添加黑名单",
    "移除黑名单",
    "选择黑名单",
    "确认黑名单",
}


class Read(Scope):
    operation: Literal["read"]


class Search(Scope):
    operation: Literal["search"]
    mode: Literal["add", "remove"]
    query: str = Field(min_length=1, max_length=64)


class Preview(Scope):
    operation: Literal["preview"]
    selection: TOKEN
    index: int = Field(ge=1, le=20)


class Commit(Scope):
    operation: Literal["commit"]
    token: TOKEN


class SettingsPreview(Scope):
    operation: Literal["settings_preview"]
    minutes: int = Field(ge=1, le=41760)


REQUEST = TypeAdapter(
    Annotated[
        Read | Search | Preview | Commit | SettingsPreview,
        Field(discriminator="operation"),
    ]
)


class MemberBlacklist:
    """Share scoped administration and fail-closed native rejoin processing."""

    def __init__(self, service):
        self.service = service
        self.pending = {}
        self.chat_search = {}
        self.tasks = {}
        self.last_poll = {}
        self.prefix_scans = {}
        self.prefix_scanning = set()
        self.prefix_starts = {}

    def notice_scope(self, adapter, tenant):
        """Capture the receiving authority without persisting private identities."""
        return {
            "tenant_epoch": tenant["epoch"],
            "tenant_version": tenant["version"],
            "business_epoch": adapter.config.get("_business_epoch"),
            "business_revision": adapter.config.get("_business_revision"),
        }

    def cancel(self, event):
        """Discard drafts belonging to the exact cancelled native conversation.

        Args:
            event: Original authenticated conversation.
        """
        session = self.service.navigation.key(event)
        self.chat_search.pop(session, None)
        for token, row in list(self.pending.items()):
            if row["session"] == session:
                self.pending.pop(token, None)

    async def target(self, event, members):
        """Resolve one real mention or same-group original-message reference.

        Args:
            event: Authenticated original native group message.
            members: Fresh complete directory for this exact group.

        Returns:
            Business UID and native peer of the uniquely proven target.

        Raises:
            OpenError: If the target is missing, conflicting or unproven.
        """
        payload = event.get_extra("wangshangliao_payload") or {}
        adapter = event.platform
        mentions = payload.get("mentions", [])
        spans = payload.get("mention_spans", [])
        if not isinstance(mentions, list) or not isinstance(spans, list):
            raise OpenError("blacklist_target")
        peers = {
            str(peer) for peer in mentions if str(peer) != str(adapter.nim_account)
        }
        if len(peers) > 1:
            raise OpenError("blacklist_target")
        target = None
        if peers:
            peer = next(iter(peers))
            selected = [
                uid for uid, row in members.items() if str(row["nimId"]) == peer
            ]
            matching = [row for row in spans if str(row.get("uid")) == peer]
            text = str(payload.get("text", "")).encode("utf-16-le")
            if len(matching) != 1:
                raise OpenError("blacklist_target")
            span = matching[0]
            start, end = span.get("start"), span.get("end")
            if (
                type(start) is not int
                or type(end) is not int
                or not 0 <= start < end <= len(text) // 2
                or not isinstance(span.get("nick"), str)
            ):
                raise OpenError("blacklist_target")
            try:
                label = text[start * 2 : end * 2].decode("utf-16-le").strip()
            except UnicodeError:
                raise OpenError("blacklist_target") from None
            if label != "@" + span["nick"]:
                raise OpenError("blacklist_target")
            if not selected:
                raise OpenError("blacklist_member_unavailable")
            if len(selected) != 1:
                raise OpenError("blacklist_identity_changed")
            target = (selected[0], peer)
        reply = payload.get("reply")
        if reply is not None:
            if (
                type(reply) is not dict
                or set(reply) != {"server", "client"}
                or any(not isinstance(value, str) for value in reply.values())
                or not reply["server"]
                or any(len(value.encode()) > 128 for value in reply.values())
            ):
                raise OpenError("blacklist_quote")
            # The quoted display text is deliberately never an identity source.
            async with adapter.ledger.ingress_lock:
                async with adapter.ledger.db.execute(
                    "SELECT message,payload,state FROM inbox "
                    "WHERE account=? AND team=? AND message=?",
                    (str(adapter.account), event.get_group_id(), reply["server"]),
                ) as cursor:
                    rows = await cursor.fetchall()
            if len(rows) != 1 or rows[0][2] in {
                "rejected_identity",
                "unsupported",
                "business_suspended",
            }:
                raise OpenError("blacklist_quote")
            try:
                original = json.loads(rows[0][1])
                uid = original["sender"]
                route = original["recall_route"]
                peer = route["peer"]
            except (KeyError, ValueError, TypeError):
                raise OpenError("blacklist_quote") from None
            if (
                not isinstance(uid, str)
                or not isinstance(peer, str)
                or reply["client"]
                and route.get("client") != reply["client"]
            ):
                raise OpenError("blacklist_quote")
            if uid not in members:
                raise OpenError("blacklist_member_unavailable")
            if str(members[uid].get("nimId", "")) != peer:
                raise OpenError("blacklist_identity_changed")
            if target is not None and target != (uid, peer):
                raise OpenError("blacklist_target_conflict")
            target = (uid, peer)
        if target is None:
            raise OpenError("blacklist_target")
        return target

    async def run(
        self,
        adapter,
        group,
        operation,
        *,
        actor,
        session,
        event=None,
        tenant_version=None,
        mode="",
        query="",
        selection="",
        index=0,
        token="",
        minutes=None,
    ):
        """Authorize the original scope before each management transaction.

        Args:
            adapter: Existing receiving account, not a caller-selected client.
            group: Exact current group.
            operation: Read, search, preview, settings_preview, commit or native direct.
            actor: Authenticated dashboard or native audit principal.
            session: Immutable conversation or dashboard identity.
            event: Original native command, absent only for dashboard calls.
            tenant_version: Dashboard expected tenant version.
            mode: Add or remove.
            query: Member display-name search, not an account identifier.
            selection: Opaque server-issued search result.
            index: One-based selection.
            token: Opaque server-issued preview.
            minutes: Whole minutes for a future-rejoin policy preview.

        Returns:
            Current entries, a frozen preview or the persisted mutation result.

        Raises:
            OpenError: On missing permission, stale selection or unsafe target.
        """
        if event is not None and event.is_private_chat():
            raise OpenError("private_messages_retired")
        service, account = self.service, str(adapter.account)
        tenant = dict(service.tenants.get((account, group), {}))
        if (
            not tenant
            or tenant_version is not None
            and tenant_version != tenant["version"]
            or event is not None
            and (
                group != event.get_group_id()
                or not service.management.allowed(event, group)
            )
            or event is None
            and not actor.startswith("dashboard/")
        ):
            raise OpenError("blacklist_permission")
        base = service.write_guard(adapter, event)
        members = await service.roster(adapter, group)
        base()
        authority = service.write_guard(
            adapter,
            event,
            group=group,
            tenant=tenant,
            members=(
                {
                    uid: members[uid]
                    for uid in (account, event.actor_identity.verified_uid)
                    if uid in members
                }
                if event is not None and operation == "direct"
                else members
            ),
            control=event is None,
        )
        candidate = None

        def guard(*, intent=None):
            authority()
            if (
                service.settings["paused"]
                or tenant["paused"]
                or service.store.tenant(account, group) != tenant
            ):
                raise OpenError("blacklist_changed")
            latest = service.member_evidence.get((account, group), {})
            if event is not None:
                identity = event.actor_identity
                source = latest.get(identity.verified_uid, {})
                if (
                    identity.verified_uid != event.get_sender_id()
                    or str(source.get("nimId", "")) != identity.peer
                    or source.get("groupRole")
                    not in {"GROUP_ROLE_OWNER", "GROUP_ROLE_ADMIN"}
                ):
                    raise OpenError("blacklist_permission")
            if candidate is not None and mode == "add":
                live = latest.get(candidate["id"], {})
                if (
                    str(live.get("nimId", "")) != candidate["peer"]
                    or live.get("groupRole") != "GROUP_ROLE_MEMBER"
                    or candidate["id"] == account
                    or protected_target(
                        adapter,
                        group,
                        candidate["id"],
                        candidate["peer"],
                        fixture=getattr(service, "_blacklist_fixture", None),
                        intent=intent,
                    )
                    or live.get("accountState")
                    in {"ACCOUNT_STATE_BAN", "ACCOUNT_STATUS_CANCELLED"}
                ):
                    raise OpenError("blacklist_protected")

        guard()
        store = await asyncio.to_thread(BlacklistStore, adapter.config["id"])
        settings = await asyncio.to_thread(store.settings, account, group)
        version, entries = await asyncio.to_thread(store.read, account, group)
        guard()
        if version != settings["version"]:
            raise OpenError("blacklist_changed")
        current_stamp = (
            adapter.config["id"],
            account,
            group,
            tenant["version"],
            tenant["epoch"],
            service.settings["version"],
            adapter.config.get("_business_epoch"),
            adapter.config.get("_business_revision"),
            service.management.versions.get(service.management.key(adapter, group), 0),
        )
        if event is not None and operation in {
            "search",
            "preview",
            "commit",
            "settings_preview",
        }:
            current_stamp += (service.navigation.stamp(event),)
        by_uid = {str(row.get("member", row.get("id"))): row for row in entries}
        numbers = member_account_ids(members.values()) if event is None else {}

        def number_fields(uid, peer):
            if uid in numbers and str(members.get(uid, {}).get("nimId", "")) == peer:
                return {"account_id": numbers[uid]}
            return {}

        visible = [
            {
                **{
                    key: value
                    for key, value in row.items()
                    if key != "enforcement_result"
                },
                "id": uid,
                "name": member_name(members[uid]) if uid in members else row["name"],
                **number_fields(uid, row["peer"]),
                "phase": "mute",
                "status": row.get("enforcement_status") or "idle",
            }
            for uid, row in by_uid.items()
        ]
        if operation == "read":
            _, exemptions = await asyncio.to_thread(
                read_exemptions, adapter.config["id"], account, group
            )
            guard()
            exemption_ids = {uid.lstrip("0") for uid in exemptions}
            for row in visible:
                if row["id"] in exemption_ids:
                    row["conflict"] = True
                try:
                    receipt = json.loads(
                        by_uid[row["id"]].get("enforcement_result") or "{}"
                    )
                except (ValueError, TypeError):
                    receipt = {}
                if isinstance(receipt, dict):
                    if receipt.get("error") in ERROR_LABELS:
                        row["error"] = receipt["error"]
                    code = receipt.get("provider_code")
                    if type(code) is int and -(1 << 31) <= code < 1 << 31:
                        row["provider_code"] = code
                    if receipt.get("error_phase") in {"submission", "readback"}:
                        row["error_phase"] = receipt["error_phase"]
            # Dashboard reads reconcile present state, never the old mutation receipt.
            unresolved = [row for row in visible if row["status"] == "unknown"]
            if event is None and unresolved:
                identities = {
                    row["id"]: row["peer"]
                    for row in unresolved
                    if row["id"] in members
                    and str(members[row["id"]].get("nimId")) == row["peer"]
                }
                muted, check_error = None, ""
                if identities:
                    try:
                        muted = await asyncio.wait_for(
                            muted_member_ids(
                                adapter,
                                group,
                                authorize=guard,
                                expected_members=identities,
                                directory={
                                    "complete": True,
                                    "groupMemberInfo": list(members.values()),
                                },
                            ),
                            timeout=8,
                        )
                    except (ProtocolError, OSError, TimeoutError) as exc:
                        check_error = failure_evidence(exc)["error"]
                guard()
                for row in unresolved:
                    membership = (
                        "absent"
                        if row["id"] not in members
                        else "present"
                        if row["id"] in identities
                        else "identity_changed"
                    )
                    row["current_state"] = {
                        "membership": membership,
                        "mute": (
                            "unavailable"
                            if membership != "present" or muted is None
                            else "muted"
                            if row["id"] in muted
                            else "not_muted"
                        ),
                        "checked_at": time.time(),
                    }
                    if check_error:
                        row["current_state"]["error"] = check_error
            return {
                "version": version,
                "mute_minutes": settings["mute_minutes"],
                "members": visible,
            }
        now = time.monotonic()
        self.pending = {
            key: value for key, value in self.pending.items() if value["expires"] > now
        }
        if operation == "settings_preview":
            if type(minutes) is not int or not 1 <= minutes <= 41760:
                raise OpenError("blacklist_minutes")
            if len(self.pending) >= 4096:
                raise OpenError("service_busy")
            for key, row in list(self.pending.items()):
                if row["session"] == session:
                    self.pending.pop(key, None)
            self.chat_search.pop(session, None)
            token = secrets.token_urlsafe(18)
            self.pending[token] = {
                "kind": "preview",
                "actor": actor,
                "session": session,
                "stamp": current_stamp,
                "version": version,
                "mode": "settings",
                "minutes": minutes,
                "message": str(event.message_obj.message_id)
                if event is not None
                else "",
                "expires": now + 600,
            }
            return {
                "token": token,
                "version": version,
                "policy_version": settings["policy_version"],
                "mode": "settings",
                "mute_minutes": minutes,
            }
        if operation == "direct":
            if (
                event is None
                or event.is_private_chat()
                or mode not in {"add", "remove"}
            ):
                raise OpenError("blacklist_target")
            uid, peer = await self.target(event, members)
            candidate = {"id": uid, "peer": peer, "name": member_name(members[uid])}
        elif operation == "search":
            if (
                mode not in {"add", "remove"}
                or not isinstance(query, str)
                or not 1 <= len(query) <= 64
                or not normalize(query)
                or any(not char.isprintable() for char in query)
            ):
                raise OpenError("blacklist_query")
            candidates = []
            source = members if mode == "add" else by_uid
            exact = {
                uid
                for uid, number in numbers.items()
                if number == query
                and uid in source
                and (mode == "add" or number_fields(uid, source[uid]["peer"]))
            }
            if event is None and query in source:
                exact.add(query)
            if exact:
                source = {uid: source[uid] for uid in sorted(exact)}
            elif mode == "remove" and query in source:
                source = {query: source[query]}
            for uid, row in source.items():
                if mode == "add" and (
                    uid in by_uid
                    or uid == account
                    or protected_target(
                        adapter,
                        group,
                        uid,
                        str(row.get("nimId", "")),
                        fixture=getattr(service, "_blacklist_fixture", None),
                    )
                    or row.get("groupRole") != "GROUP_ROLE_MEMBER"
                    or row.get("accountState")
                    in {"ACCOUNT_STATE_BAN", "ACCOUNT_STATUS_CANCELLED"}
                ):
                    continue
                live = members.get(uid, {})
                same_peer = str(live.get("nimId", "")) == str(row.get("peer", ""))
                name = (
                    member_name(row)
                    if mode == "add"
                    else member_name(live)
                    if same_peer
                    else row["name"]
                )
                names = (
                    [
                        str(row.get(field) or "")
                        for field in ("userNick", "groupMemberNick")
                    ]
                    if mode == "add"
                    else [
                        row["name"],
                        *(
                            [
                                str(live.get(field) or "")
                                for field in ("userNick", "groupMemberNick")
                            ]
                            if same_peer
                            else []
                        ),
                    ]
                )
                if (
                    uid in exact
                    or any(normalize(query) in normalize(name) for name in names)
                    or (mode == "remove" and query == uid)
                ):
                    candidates.append(
                        {
                            "id": uid,
                            "peer": str(row["nimId"]) if mode == "add" else row["peer"],
                            "name": name,
                        }
                    )
            if len(candidates) > 20:
                raise OpenError("blacklist_narrow")
            if len(self.pending) >= 4096:
                raise OpenError("service_busy")
            for key, row in list(self.pending.items()):
                if row["session"] == session:
                    self.pending.pop(key, None)
            selection = secrets.token_urlsafe(18)
            if candidates:
                self.pending[selection] = {
                    "kind": "search",
                    "actor": actor,
                    "session": session,
                    "stamp": current_stamp,
                    "version": version,
                    "mode": mode,
                    "candidates": candidates,
                    "expires": now + 600,
                }
                if event is not None:
                    self.chat_search[session] = selection
            else:
                self.chat_search.pop(session, None)
            return {
                "selection": selection if candidates else "",
                "version": version,
                "members": [
                    {
                        "id": row["id"],
                        "name": row["name"],
                        **number_fields(row["id"], row["peer"]),
                    }
                    for row in candidates
                ],
            }
        else:
            saved = self.pending.get(selection if operation == "preview" else token)
            if (
                not saved
                or saved["actor"] != actor
                or saved["session"] != session
                or saved["stamp"] != current_stamp
                or saved["version"] != version
                or saved["kind"] != ("search" if operation == "preview" else "preview")
            ):
                raise OpenError("blacklist_changed")
            mode = saved["mode"]
            if operation == "preview":
                if type(index) is not int or not 1 <= index <= len(saved["candidates"]):
                    raise OpenError("blacklist_selection")
                candidate = saved["candidates"][index - 1]
            elif operation == "commit":
                if event is not None and saved["message"] == str(
                    event.message_obj.message_id
                ):
                    raise OpenError("blacklist_confirmation")
                if mode == "settings":
                    guard()
                    self.pending.pop(token, None)
                    configured = await asyncio.to_thread(
                        store.configure,
                        account,
                        group,
                        saved["minutes"],
                        actor=event.actor_identity if event is not None else actor,
                        guard=guard,
                        expected_version=version,
                    )
                    guard()
                    return {"saved": True, "mode": mode, **configured}
                candidate = saved["member"]
            else:
                raise OpenError("blacklist_arguments")
            live = (
                members.get(candidate["id"], {})
                if mode == "add"
                else by_uid.get(candidate["id"], {})
            )
            if (
                str(live.get("nimId" if mode == "add" else "peer", ""))
                != candidate["peer"]
                or mode == "add"
                and member_name(live) != candidate["name"]
            ):
                raise OpenError("blacklist_changed")
            guard()
            if operation == "preview":
                token = secrets.token_urlsafe(18)
                self.pending.pop(selection, None)
                self.pending[token] = {
                    **saved,
                    "kind": "preview",
                    "member": candidate,
                    "message": str(event.message_obj.message_id)
                    if event is not None
                    else "",
                }
                return {
                    "token": token,
                    "version": version,
                    "mode": mode,
                    "mute_minutes": settings["mute_minutes"],
                    "member": {
                        "id": candidate["id"],
                        "name": candidate["name"],
                        **number_fields(candidate["id"], candidate["peer"]),
                    },
                }
            self.pending.pop(token, None)
        guard()
        saved_version, saved_entries = await asyncio.to_thread(
            store.set_member,
            account,
            group,
            candidate["id"],
            candidate["peer"],
            candidate["name"],
            enabled=mode == "add",
            actor=event.actor_identity if event is not None else actor,
            guard=guard,
            expected_version=version,
        )
        result = {
            "saved": True,
            "mode": mode,
            "member": candidate["name"],
            "mute_minutes": settings["mute_minutes"],
        }
        if operation == "direct" and mode == "add":
            entry = next(
                row for row in saved_entries if row["member"] == candidate["id"]
            )
            result["enforcement"] = await self.mute_command(
                adapter, group, event, store, entry, guard
            )
        elif operation == "direct" and mode == "remove":
            result["release"] = await self.unmute_command(
                adapter, group, event, store, candidate, saved_version, guard
            )
        else:
            guard()
        return result

    async def unmute_command(
        self, adapter, group, event, store, candidate, version, guard
    ):
        """Release the exact native removal target and verify current mute state.

        Args:
            adapter: Original receiving account.
            group: Original authenticated group.
            event: Original single-target native removal command.
            store: Scoped durable blacklist.
            candidate: Proven business and transport identities.
            version: List version immediately after removal.
            guard: Original management and lifecycle authorization.

        Returns:
            Independent release status without concealing a partial failure.
        """
        account, uid, peer = str(adapter.account), candidate["id"], candidate["peer"]
        identity = event.actor_identity
        message = str(event.message_obj.message_id)
        attempted = False
        result = {"status": "rejected", "verified": False, "submitted": False}

        def release_guard():
            guard()
            live = self.service.member_evidence.get((account, group), {}).get(uid, {})
            if (
                event.actor_identity != identity
                or str(event.message_obj.message_id) != message
                or str(live.get("nimId", "")) != peer
                or live.get("groupRole") != "GROUP_ROLE_MEMBER"
                or protected_target(adapter, group, uid, peer)
            ):
                raise OpenError("blacklist_changed")

        async def authorize():
            release_guard()
            fresh = await self.service.roster(adapter, group)
            release_guard()
            if await self.target(event, fresh) != (uid, peer):
                raise OpenError("blacklist_changed")
            current_version, entries = await asyncio.to_thread(
                store.read, account, group
            )
            release_guard()
            if current_version != version or any(
                row["member"] == uid for row in entries
            ):
                raise OpenError("blacklist_changed")
            return fresh

        try:
            fresh = await authorize()
            current = await muted_member_ids(
                adapter,
                group,
                authorize=release_guard,
                expected_member=(uid, peer),
                directory={"complete": True, "groupMemberInfo": list(fresh.values())},
            )
            release_guard()
            if uid not in current:
                await authorize()
                return {
                    "status": "already_unmuted",
                    "verified": True,
                    "submitted": False,
                }
            digest = hashlib.sha256(
                json.dumps(
                    [account, group, uid, peer, identity.principal, message],
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            request = ActionRequest.bind(
                adapter,
                "blacklist-release/" + digest,
                "unmute",
                int(group),
                member=int(uid),
                expected_nim=peer,
            )
            attempted = True
            receipt = await adapter.execute_action(request, authorize=authorize)
            result = {
                **(receipt if isinstance(receipt, dict) else {"status": "unknown"}),
                "verified": False,
            }
            if result.get("status") in {"accepted", "verified"}:
                current = await muted_member_ids(
                    adapter, group, authorize=release_guard, expected_member=(uid, peer)
                )
                await authorize()
                result["verified"] = uid not in current
        except (OpenError, ProtocolError, OSError, TimeoutError) as exc:
            if result.get("status") not in {"accepted", "verified"}:
                result = {
                    **failure_evidence(exc),
                    "status": "rejected"
                    if not attempted or getattr(exc, "submitted", None) is False
                    else "unknown",
                    "verified": False,
                    "submitted": getattr(exc, "submitted", None)
                    if attempted
                    else False,
                }
        return result

    async def mute_command(self, adapter, group, event, store, entry, guard):
        """Immediately mute one proven command target without inventing a join."""
        service, account = self.service, str(adapter.account)
        uid, peer = entry["member"], entry["peer"]
        command_message = str(event.message_obj.message_id)
        identity = event.actor_identity
        intent = None
        attempted = final_checked = False

        def submission_guard():
            guard(intent=intent)
            if (
                event.actor_identity != identity
                or str(event.message_obj.message_id) != command_message
                or event.get_group_id() != group
            ):
                raise OpenError("blacklist_changed")

        async def authorize():
            submission_guard()

        async def command_check(directory):
            nonlocal final_checked
            submission_guard()
            fresh = {str(row["userId"]): row for row in directory["groupMemberInfo"]}
            issuer = fresh.get(identity.verified_uid, {})
            if str(issuer.get("nimId", "")) != identity.peer or issuer.get(
                "groupRole"
            ) not in {"GROUP_ROLE_OWNER", "GROUP_ROLE_ADMIN"}:
                raise OpenError("blacklist_permission")
            receiver = fresh.get(account, {})
            if str(receiver.get("nimId", "")) != str(
                adapter.nim_account
            ) or receiver.get("groupRole") not in {
                "GROUP_ROLE_OWNER",
                "GROUP_ROLE_ADMIN",
            }:
                raise ProtocolError("moderation_permission")
            if await self.target(event, fresh) != (uid, peer):
                raise OpenError("blacklist_identity_changed")
            target = fresh[uid]
            if target.get("groupRole") != "GROUP_ROLE_MEMBER" or target.get(
                "accountState"
            ) in {"ACCOUNT_STATE_BAN", "ACCOUNT_STATUS_CANCELLED"}:
                raise OpenError("blacklist_protected")
            submission_guard()
            final_checked = True

        result = {"status": "unknown", "submitted": None}
        try:
            intent = await asyncio.to_thread(
                store.reserve_command,
                account,
                group,
                uid,
                peer,
                command_message,
                submission_guard,
            )
            if intent is None:
                return {"status": "duplicate_or_unresolved", "submitted": False}
            request = ActionRequest.bind(
                adapter,
                intent.operation,
                "mute",
                int(group),
                member=int(uid),
                minutes=intent.minutes,
                expected_nim=peer,
                blacklist_intent=intent,
                blacklist_fixture=(
                    getattr(service, "_blacklist_fixture", None)
                    if is_managed_account(uid)
                    else None
                ),
                blacklist_guard=submission_guard,
                blacklist_command_check=command_check,
            )
            attempted = True
            receipt = await adapter.execute_action(request, authorize=authorize)
            result = dict(receipt) if isinstance(receipt, dict) else result
        except (OpenError, ProtocolError, OSError, sqlite3.Error) as exc:
            submitted = getattr(exc, "submitted", None)
            if not attempted or (
                submitted is None
                and not final_checked
                and isinstance(exc, (OpenError, ProtocolError))
            ):
                # No mutation can pass the native HTTP fence without this check.
                submitted = False
            result = {
                **failure_evidence(exc),
                "status": "rejected" if submitted is False else "unknown",
                "submitted": submitted,
            }
        finally:
            if intent is not None:
                try:
                    result["status"] = await asyncio.shield(
                        asyncio.to_thread(store.done, intent, result)
                    )
                except (OSError, ProtocolError, sqlite3.Error):
                    diagnostic = getattr(adapter, "diagnostics", None)
                    if diagnostic is not None:
                        diagnostic.emit(
                            "blacklist_command",
                            "receipt_unavailable",
                            group=group,
                            error="operation_failed",
                            failed=True,
                        )
                    result["status"] = "receipt_unavailable"
        if (
            result["status"] == "rejected"
            and result.get("submitted") is True
            and result.get("error") == "member_mute_rejected"
        ):
            # Reconcile current state only. The original refusal stays a refusal.
            try:
                async with asyncio.timeout(2):
                    submission_guard()
                    current = await service.roster(adapter, group)
                    caller = current.get(identity.verified_uid, {})
                    if (
                        not service.management.allowed(event, group)
                        or event.actor_identity != identity
                        or str(caller.get("nimId", "")) != identity.peer
                        or caller.get("groupRole")
                        not in {"GROUP_ROLE_OWNER", "GROUP_ROLE_ADMIN"}
                    ):
                        raise OpenError("blacklist_permission")
                    if uid not in current:
                        result["current_state"] = "absent"
                    elif str(
                        current[uid]["nimId"]
                    ) == peer and uid in await muted_member_ids(
                        adapter,
                        group,
                        authorize=submission_guard,
                        expected_member=(uid, peer),
                        directory={
                            "complete": True,
                            "groupMemberInfo": list(current.values()),
                        },
                    ):
                        result["current_state"] = "muted"
            except (OpenError, ProtocolError, OSError, sqlite3.Error):
                pass
        return result

    async def command(self, event, command):
        """Provide authenticated group commands without private selections.

        Args:
            event: Original authenticated native conversation.
            command: Recognized fixed blacklist command.

        Returns:
            Literal persisted-state feedback or corrective instructions.
        """
        if event.is_private_chat():
            return ""
        action, _, argument = command.partition(" ")
        if action not in COMMANDS or (
            action == "确认黑名单"
            and self.pending.get(argument, {}).get("mode") == "settings"
        ):
            return ""
        session = self.service.navigation.key(event)
        group = event.get_group_id()
        if not group:
            return "请先发送「群列表」「选择群 序号」，再管理该群黑名单。"
        options, operation = {}, "read"
        payload = event.get_extra("wangshangliao_payload") or {}
        if not event.is_private_chat() and action in {"黑名单", "移除黑名单"}:
            operation = "direct"
            options["mode"] = "add" if action == "黑名单" else "remove"
            if (
                action == "移除黑名单"
                and not payload.get("reply")
                and not payload.get("mentions")
            ):
                if not argument:
                    return "回复成员原消息或真正@一人，发送「移除黑名单」；已离群成员可按名称搜索。"
                operation = "search"
                options["query"] = argument
        elif action in {"添加黑名单", "移除黑名单"}:
            if not argument:
                return f"请发送「{action} 成员名称」，搜索后选择并确认。"
            if not event.is_private_chat() and action == "添加黑名单":
                return "请回复原消息或真正 @ 一名成员，发送「加黑」。"
            operation = "search"
            options = {
                "mode": "add" if action == "添加黑名单" else "remove",
                "query": argument,
            }
        elif action == "选择黑名单":
            if not argument.isascii() or not argument.isdecimal():
                return "先搜索成员，再发送「选择黑名单 搜索结果序号」。"
            operation = "preview"
            options = {
                "selection": self.chat_search.get(session, ""),
                "index": int(argument),
            }
        elif action == "确认黑名单":
            operation, options = "commit", {"token": argument}
        result = await self.run(
            event.platform,
            group,
            operation,
            actor=event.actor_identity.principal,
            session=session,
            event=event,
            **options,
        )
        if operation in {"read", "search"}:
            lines = [
                f"{n}. {row['name']} · UID {row['id']}"
                + (
                    f" · 每次重进禁言{result['mute_minutes']}分钟"
                    + (f" · {row['status']}" if row.get("status") else "")
                    if operation == "read"
                    else ""
                )
                for n, row in enumerate(result["members"], 1)
            ]
            return (
                ("【本群黑名单】\n" if operation == "read" else "【本群成员搜索】\n")
                + ("\n".join(lines) or "暂无匹配成员。")
                + (
                    "\n真正 @ 或回复成员：加黑／删黑。"
                    if operation == "read"
                    else "\n发送「选择黑名单 序号」，核对后确认。"
                )
            )
        if operation == "preview":
            return (
                f"预览：{'加入' if result['mode'] == 'add' else '移出'}本群黑名单\n"
                f"{result['member']['name']} · UID {result['member']['id']}\n"
                f"加入不立即处罚；每次可信真实重新入群禁言{result['mute_minutes']}分钟，不踢人。移除不自动解禁。\n"
                f"请在本对话发新消息：确认黑名单 {result['token']}\n十分钟有效。"
            )
        if result["mode"] == "add" and operation == "direct":
            enforcement = result["enforcement"]
            status = enforcement["status"]
            if status in {"verified", "accepted"}:
                evidence = "已核实" if status == "verified" else "平台已受理"
                outcome = f"{evidence}禁言{enforcement['minutes']}分钟。"
            elif status == "duplicate_or_unresolved":
                outcome = "已有处理记录，未重复提交禁言。"
            elif status == "receipt_unavailable":
                outcome = "禁言回执未保存，请在后台核对，勿重发。"
            elif status == "rejected" and enforcement.get("submitted") is False:
                detail = {
                    "blacklist_member_unavailable": "成员已不在当前群名单",
                    "member_directory_rejected": "群成员名单暂不可用",
                    "member_pagination_incomplete": "群成员名单不完整",
                    "membership_unproven": "群成员名单无法核实",
                    "blacklist_permission": "你的本群管理权限已变",
                    "moderation_permission": "机器人不是本群管理员",
                    "blacklist_protected": "目标当前受保护",
                    "blacklist_target_changed": "目标身份或群角色已变",
                    "blacklist_identity_changed": "目标身份已变",
                    "moderation_target": "目标身份或群角色已变",
                    "blacklist_changed": "名单、成员或授权已变",
                    "blacklist_intent_stale": "黑名单或禁言时长已变化",
                    "membership_changed": "群成员身份已变",
                    "operation_revoked": "群状态或权限已变",
                    "rate_limited": "旺商聊限流",
                    "reauth_required": "机器人登录已失效",
                    "transport_timeout": "核验超时",
                    "business_queue_timeout": "平台请求排队超时",
                    "moderation_lookup_timeout": "成员核验超时",
                    "mute_list_timeout": "禁言名单查询超时",
                    "transport": "连接异常",
                }.get(enforcement.get("error"), "提交前核验未通过")
                outcome = f"{detail}，未提交禁言。"
            elif status == "rejected":
                code = enforcement.get("provider_code")
                label = f"（{code}）" if type(code) is int else ""
                outcome = {
                    "rate_limited": "旺商聊限流，禁言未受理。",
                    "reauth_required": "机器人登录已失效，禁言未受理。",
                }.get(enforcement.get("error"), f"旺商聊拒绝本次禁言{label}。")
                outcome += {
                    "absent": "复查：成员已不在群。",
                    "muted": "复查：成员当前已禁言。",
                }.get(enforcement.get("current_state"), "")
            else:
                detail = {
                    "transport_timeout": "请求超时，",
                    "transport": "连接异常，",
                    "business_rejected": "平台响应异常，",
                }.get(enforcement.get("error"), "")
                outcome = f"{detail}禁言结果待核对，未自动重试。"
            return f"已拉黑：{result['member']}。{outcome}"
        if result["mode"] == "remove" and operation == "direct":
            release = result["release"]
            if release.get("verified"):
                outcome = (
                    "当前未禁言，无需解禁。"
                    if release["status"] == "already_unmuted"
                    else "已解除禁言，恢复发言。"
                )
            else:
                outcome = {
                    "accepted": "平台已受理解禁，待核实。",
                    "verified": "平台已受理解禁，待核实。",
                    "rejected": "解禁未完成，请查看禁言名单。",
                }.get(
                    release.get("status"),
                    "解禁结果待核对，未自动重试。",
                )
            return f"已移出黑名单：{result['member']}。{outcome}"
        return (
            f"已{'加入' if result['mode'] == 'add' else '移出'}本群黑名单：{result['member']}。"
            + (
                f"当前不立即处罚；每次可信真实重新入群禁言{result['mute_minutes']}分钟，不踢人。"
                if result["mode"] == "add"
                else "已有禁言不自动解除，需单独解禁。"
            )
        )

    async def receive(self, adapter, group, message, notification):
        """Durably enqueue authenticated join metadata before the native ACK.

        Args:
            adapter: Original receiving transport.
            group: Server-resolved business group.
            message: Original native server message ID.
            notification: Strictly parsed native join notification.
        """
        stamp = notification.get("event_at")
        tenant = self.service.tenants.get((str(adapter.account), group), {})
        if (
            type(stamp) is not int
            or not 0 < stamp <= int((time.time() + 60) * 1000)
            or len(str(stamp)) != 13
            or not tenant
            or not tenant.get("active")
            or tenant.get("paused")
            or self.service.settings["paused"]
        ):
            return
        guard = account_guard(adapter)
        store = await asyncio.to_thread(BlacklistStore, adapter.config["id"])
        await asyncio.to_thread(
            store.observe,
            str(adapter.account),
            group,
            message,
            notification["member_peers"],
            stamp / 1000,
            guard=guard,
            scope=self.notice_scope(adapter, tenant),
        )
        self.service.membership_wakeup.set()
        key = (str(adapter.account), group)
        self.last_poll.pop(key, None)
        if checked := self.prefix_scans.get(key):
            self.prefix_scans[key] = (checked[0], checked[1], True)
        self.tick(urgent=key)

    def tick(self, *, urgent=None):
        """Start bounded workers without blocking discovery or message handling."""
        for key, task in list(self.tasks.items()):
            if task.done():
                if not task.cancelled():
                    task.exception()
                self.tasks.pop(key, None)
        if not self.service.active or self.service.settings["paused"]:
            return
        for adapter in self.service.adapters():
            account = str(adapter.account)
            if adapter.connection_state != "online":
                continue
            tenants = sorted(
                self.service.tenants.values(),
                key=lambda row: (
                    (account, row["group_id"]) != urgent,
                    self.last_poll.get((account, row["group_id"]), -3),
                ),
            )
            for tenant in tenants:
                group = tenant["group_id"]
                key = (account, group)
                if (
                    tenant["account"] != account
                    or not tenant["present"]
                    or not tenant["active"]
                    or tenant["paused"]
                    or key in self.tasks
                    or len(self.tasks) >= 4
                    or time.monotonic() - self.last_poll.get(key, -3) < 3
                ):
                    continue
                self.last_poll[key] = time.monotonic()
                self.tasks[key] = asyncio.create_task(
                    self.process(adapter, group=group)
                )

    async def process(self, adapter, *, notice=None, group=None, preflight=None):
        """Corroborate each real admission, then submit at most one durable intent.

        Args:
            adapter: Current authenticated receiving account.
            notice: Optional already persisted notification.
            group: Optional worker scope; other groups never wait on its network IO.
            preflight: Batch-local initial evidence; final authorization stays fresh.
        """
        service, account = self.service, str(adapter.account)
        frozen = account_guard(adapter)
        try:
            store = await asyncio.to_thread(BlacklistStore, adapter.config["id"])
            if notice is None:
                notices = await asyncio.to_thread(store.pending, account, group=group)
                preflight = {}
                for item in notices[:20]:
                    await self.process(adapter, notice=item, preflight=preflight)
                if group is not None:
                    from .prefix_blacklist import enforce_prefixes

                    await enforce_prefixes(self, adapter, group)
                return
            notices = [notice]
            for notice in notices[:20]:
                group = notice["group"]
                tenant = dict(service.tenants.get((account, group), {}))
                if (
                    not tenant
                    or notice.get("scope") != self.notice_scope(adapter, tenant)
                    or not tenant["present"]
                    or not tenant["active"]
                    or tenant.get("native_role")
                    not in {"GROUP_ROLE_OWNER", "GROUP_ROLE_ADMIN"}
                    or service.settings["paused"]
                    or tenant.get("paused")
                ):
                    await asyncio.to_thread(
                        store.finish_notice,
                        account,
                        group,
                        notice["message"],
                        "revoked",
                    )
                    continue
                version, entries = await asyncio.to_thread(store.read, account, group)
                peers = set(notice["peers"])
                entries = [entry for entry in entries if entry["peer"] in peers]
                if not entries:
                    await asyncio.to_thread(
                        store.finish_notice,
                        account,
                        group,
                        notice["message"],
                        "ignored",
                    )
                    continue
                cached = (preflight or {}).get(group)
                if cached and time.monotonic() - cached[0] < 3:
                    if cached[1] is None:
                        raise OpenError("blacklist_evidence_unavailable")
                    members, events = cached[1:]
                else:
                    if preflight is not None:
                        preflight[group] = (time.monotonic(), None, None)
                    members = await service.roster(adapter, group)
                    frozen()
                    if not callable(getattr(adapter, "refresh_member_mapping", None)):
                        await adapter.get_moderation_members(group)
                        frozen()
                    events = latest_membership_events(
                        await adapter.business.request("/v1/group/get-apply-logs", {}),
                        group,
                    )
                    frozen()
                    if preflight is not None:
                        preflight[group] = (time.monotonic(), members, events)
                base = service.write_guard(
                    adapter, group=group, tenant=tenant, members=members, control=True
                )

                def guard():
                    base()
                    if (
                        service.settings["paused"]
                        or tenant["paused"]
                        or service.store.tenant(account, group) != tenant
                    ):
                        raise OpenError("blacklist_changed")

                guard()
                waiting = []
                outcomes = set()
                for entry in entries:
                    uid = str(entry.get("member", entry.get("id")))
                    row, evidence = members.get(uid, {}), events.get(uid)
                    if (
                        uid == account
                        or row.get("groupRole")
                        in {"GROUP_ROLE_OWNER", "GROUP_ROLE_ADMIN"}
                        or protected_target(
                            adapter,
                            group,
                            uid,
                            entry["peer"],
                            fixture=getattr(service, "_blacklist_fixture", None),
                        )
                    ):
                        outcomes.add("protected")
                        continue
                    reason = (
                        "member_missing"
                        if not row
                        else "identity_pending"
                        if row.get("groupRole") != "GROUP_ROLE_MEMBER"
                        or str(row.get("nimId", "")) != entry["peer"]
                        else "event_missing"
                        if not evidence
                        else "event_ambiguous"
                        if evidence["ambiguous"]
                        else "event_pending"
                        if evidence["row"].get("state") != "MEMBER_STATE_GOOD"
                        or evidence["row"].get("groupApplyType")
                        not in {"INVITATION", "APPLY"}
                        or str(evidence["row"]["applicant"].get("nimId", ""))
                        != entry["peer"]
                        else "event_stale"
                        if abs(evidence["timestamp"] - notice["event_at"]) > 120
                        else "notice_expired"
                        if time.time() - notice["event_at"] > 120
                        else ""
                    )
                    if reason:
                        waiting.append(reason)
                        continue
                    join_id = str(evidence["row"]["applyId"])

                    intent = None
                    fixture = (
                        getattr(service, "_blacklist_fixture", None)
                        if is_managed_account(uid)
                        else None
                    )

                    def submission_guard(entry=entry, uid=uid):
                        guard()
                        latest = service.member_evidence.get((account, group), {})
                        current_target = latest.get(uid, {})
                        creator_uid = entry.get("actor", "")
                        creator_peer = entry.get("actor_peer", "")
                        creator = latest.get(creator_uid, {})
                        if (
                            str(current_target.get("nimId", "")) != entry["peer"]
                            or current_target.get("groupRole") != "GROUP_ROLE_MEMBER"
                            or creator_uid
                            and not creator_uid.startswith("dashboard/")
                            and (
                                creator_uid not in tenant.get("managers", [])
                                or str(creator.get("nimId", "")) != creator_peer
                                or creator.get("groupRole")
                                not in {"GROUP_ROLE_ADMIN", "GROUP_ROLE_OWNER"}
                            )
                        ):
                            raise OpenError("blacklist_permission")

                    async def authorize(entry=entry, uid=uid, join_id=join_id):
                        guard()
                        fresh = await service.roster(adapter, group)
                        guard()
                        target = fresh.get(uid, {})
                        if (
                            str(target.get("nimId", "")) != entry["peer"]
                            or target.get("groupRole") != "GROUP_ROLE_MEMBER"
                            or protected_target(
                                adapter,
                                group,
                                uid,
                                entry["peer"],
                                fixture=getattr(service, "_blacklist_fixture", None),
                                intent=intent,
                            )
                        ):
                            raise OpenError("blacklist_protected")
                        creator_uid = entry.get("actor", "")
                        creator_peer = entry.get("actor_peer", "")
                        if creator_uid and not creator_uid.startswith("dashboard/"):
                            source = fresh.get(creator_uid, {})
                            current = service.tenants.get((account, group), {})
                            if (
                                creator_uid not in current.get("managers", [])
                                or str(source.get("nimId", "")) != creator_peer
                                or source.get("groupRole")
                                not in {"GROUP_ROLE_ADMIN", "GROUP_ROLE_OWNER"}
                            ):
                                raise OpenError("blacklist_permission")
                        current_events = latest_membership_events(
                            await adapter.business.request(
                                "/v1/group/get-apply-logs", {}
                            ),
                            group,
                        )
                        guard()
                        current = current_events.get(uid)
                        if (
                            not current
                            or current["ambiguous"]
                            or str(current["row"]["applyId"]) != join_id
                            or current["row"].get("state") != "MEMBER_STATE_GOOD"
                        ):
                            raise OpenError("blacklist_join_changed")
                        submission_guard()

                    # The initial complete directory/log read already proves this
                    # round. Native execution repeats fresh authorization before IO.
                    submission_guard()
                    intent = await asyncio.to_thread(
                        store.reserve,
                        account,
                        group,
                        uid,
                        entry["peer"],
                        join_id,
                        evidence["timestamp"],
                        guard=guard,
                    )
                    if intent is None:
                        async with AsyncDatabase(
                            lambda: sqlite3.connect(
                                store.path.resolve().as_uri() + "?mode=ro",
                                uri=True,
                            ),
                            guard=guard,
                        ) as db:
                            settled = await db.fetchone(
                                "SELECT i.finished,MAX(a.recorded),i.status "
                                "FROM blacklist_intents i LEFT JOIN blacklist_audit a "
                                "ON a.account=i.account AND a.group_id=i.group_id "
                                "AND a.kind='done' "
                                "AND json_extract(a.payload,'$.intent')=i.id "
                                "WHERE i.account=? AND i.group_id=? AND i.member=? "
                                "AND i.join_id=? GROUP BY i.id",
                                (account, group, uid, join_id),
                            )
                        # A later real notice cannot be consumed by an earlier
                        # completed round while the platform log is still stale.
                        if (
                            not settled
                            or not settled[0]
                            or settled[1] is None
                            or notice["event_at"] > settled[1]
                        ):
                            waiting.append("round_unconfirmed")
                        else:
                            outcomes.add(settled[2])
                        continue
                    result = {"status": "unknown"}
                    inspect_native = False
                    try:
                        request = ActionRequest.bind(
                            adapter,
                            "blacklist/" + intent.id,
                            intent.action,
                            int(group),
                            member=int(uid),
                            minutes=intent.minutes,
                            expected_nim=entry["peer"],
                            blacklist_intent=intent,
                            blacklist_fixture=fixture,
                            blacklist_guard=submission_guard,
                        )
                        result = await adapter.execute_action(
                            request, authorize=authorize
                        )
                    except BaseException as exc:
                        if getattr(exc, "submitted", None) is False:
                            result = {
                                **failure_evidence(exc),
                                "status": "rejected",
                                "submitted": False,
                            }
                        else:
                            inspect_native = True
                        raise
                    finally:

                        def finish_intent():
                            receipt = result
                            if inspect_native and receipt.get("status") not in {
                                "accepted",
                                "verified",
                            }:
                                # Native writes persist this ID first. Missing files
                                # or schema also prove absence without external deletion.
                                try:
                                    path = store.path.with_name("moderation.sqlite3")
                                    try:
                                        path.stat()
                                    except FileNotFoundError:
                                        absent = True
                                    else:
                                        with closing(
                                            sqlite3.connect(
                                                path.resolve().as_uri() + "?mode=ro",
                                                uri=True,
                                            )
                                        ) as db:
                                            table = db.execute(
                                                "SELECT 1 FROM sqlite_master "
                                                "WHERE type='table' AND name='operations'"
                                            ).fetchone()
                                            absent = (
                                                table is None
                                                or db.execute(
                                                    "SELECT 1 FROM operations WHERE id=?",
                                                    (intent.operation,),
                                                ).fetchone()
                                                is None
                                            )
                                    if absent:
                                        receipt = {
                                            "status": "rejected",
                                            "submitted": False,
                                        }
                                except (sqlite3.Error, OSError):
                                    pass
                            return store.done(intent, receipt)

                        completed_status = await asyncio.shield(
                            asyncio.to_thread(finish_intent)
                        )
                    outcomes.add(completed_status or "unknown")
                if waiting:
                    expired = time.time() - notice["event_at"] > 120
                    adapter.diagnostics.emit(
                        "member_blacklist",
                        "needs_review" if expired else "awaiting_evidence",
                        notice["message"],
                        group=group,
                        failed=True,
                        error=waiting[0],
                        action=waiting[0],
                        aggregate=True,
                    )
                    if not expired:
                        continue
                    state = "review_" + waiting[0]
                elif "unknown" in outcomes:
                    state = "review_action_unknown"
                elif "rejected" in outcomes:
                    state = "review_action_rejected"
                else:
                    state = "protected" if outcomes == {"protected"} else "processed"
                await asyncio.to_thread(
                    store.finish_notice, account, group, notice["message"], state
                )
        except asyncio.CancelledError:
            raise
        except (OpenError, ProtocolError, OSError, sqlite3.Error) as exc:
            if notice is not None and time.time() - notice["event_at"] > 120:
                await asyncio.to_thread(
                    store.finish_notice,
                    account,
                    notice["group"],
                    notice["message"],
                    "review_authorization_unavailable",
                )
            adapter.diagnostics.emit(
                "member_blacklist",
                "paused",
                failed=True,
                error=str(exc)[:128],
            )

    async def close(self):
        """Stop native workers before closing the underlying service."""
        self.pending.clear()
        self.chat_search.clear()
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()
        self.prefix_scans.clear()
        self.prefix_scanning.clear()
        self.prefix_starts.clear()
