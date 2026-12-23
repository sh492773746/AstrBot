"""Native-member search, selection and confirmation for scoped speech exemptions."""

import asyncio
import secrets
import sqlite3
import time
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from astrbot.core.platform.sources.wangshangliao.directory import member_account_ids

from .custom_rules import normalize
from .member_exemptions import read_exemptions, set_exemption
from .open_store import OpenError

TOKEN = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{16,64}$")]
UID = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,19}$")]


class Scope(BaseModel):
    """Keep every request tied to an exact versioned group."""

    model_config = ConfigDict(extra="forbid", strict=True)
    account: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    group_id: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    tenant_version: int = Field(ge=1)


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


class History(Scope):
    operation: Literal["history"]
    member_ids: list[UID] = Field(min_length=1, max_length=5)
    list_version: int = Field(ge=0)
    period: Literal["recent", "today", "yesterday"] = "recent"
    query: str = Field(default="", max_length=64)


REQUEST = TypeAdapter(
    Annotated[
        Read | Search | Preview | Commit | History, Field(discriminator="operation")
    ]
)


def member_name(row):
    """Render a native name without control characters or forged reply lines.

    Args:
        row: Verified native member record.

    Returns:
        Bounded single-line display name.
    """
    name = str(row.get("groupMemberNick") or row.get("userNick") or "群成员")
    return (
        " ".join("".join(c for c in name if c.isprintable() or c.isspace()).split())[
            :128
        ]
        or "群成员"
    )


class MemberWhitelist:
    """Share one server-resolved member workflow between dashboard and fixed chat."""

    def __init__(self, service):
        self.service = service
        self.pending = {}
        self.chat_search = {}
        self.history_slots = asyncio.Semaphore(2)

    def cancel(self, event):
        """Invalidate this conversation's unresolved member selections and previews.

        Args:
            event: Original native conversation being cancelled or reset.
        """
        key = self.service.navigation.key(event)
        self.chat_search.pop(key, None)
        for token, row in list(self.pending.items()):
            if row["session"] == key:
                self.pending.pop(token, None)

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
        member_ids=None,
        list_version=None,
        period="recent",
        history_query="",
    ):
        """Authorize fresh native membership before each read, selection or commit.

        Args:
            adapter: Existing authenticated collector.
            group: Server-selected current group, never a member-provided scope.
            operation: Read, search, preview, commit, dashboard history or native direct.
            actor: Verified caller audit identity.
            session: Exact authenticated conversation or dashboard principal.
            event: Native event, absent only for the authenticated dashboard.
            tenant_version: Expected dashboard group version.
            mode: Add or remove, only for name searches.
            query: Literal name search within this group.
            selection: Server-issued search token.
            index: One-based choice from that exact search.
            token: Server-issued immutable preview token.
            member_ids: At most five exact saved whitelist members for history.
            list_version: Expected whitelist audit version for a history read.
            period: Today, yesterday or the retained two-day window.
            history_query: Optional literal message-content filter.

        Returns:
            Bounded current members, an immutable preview or committed result.

        Raises:
            OpenError: If identity, permission, selection or version changed.
        """
        if event is not None and event.is_private_chat():
            raise OpenError("private_messages_retired")
        service = self.service
        account = str(adapter.account)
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
            raise OpenError("member_whitelist_permission")
        base = service.write_guard(adapter, event)
        members = await service.roster(adapter, group)
        base()
        if service.tenants.get((account, group)) != tenant:
            raise OpenError("tenant_changed")
        authority_guard = service.write_guard(
            adapter,
            event,
            group=group,
            tenant=tenant,
            members=members,
            control=event is None,
        )
        candidate = None

        def guard():
            authority_guard()
            if service.store.tenant(account, group) != tenant:
                raise OpenError("tenant_changed")
            latest = service.member_evidence.get((account, group), {})
            if event is not None and latest.get(event.get_sender_id(), {}).get(
                "groupRole"
            ) not in {"GROUP_ROLE_OWNER", "GROUP_ROLE_ADMIN"}:
                raise OpenError("member_whitelist_permission")
            if candidate is not None and mode == "add":
                live = latest.get(candidate["id"], {})
                if (
                    str(live.get("nimId", "")) != candidate["peer"]
                    or member_name(live) != candidate["name"]
                    or live.get("groupRole")
                    not in {"GROUP_ROLE_MEMBER", "GROUP_ROLE_ADMIN", "GROUP_ROLE_OWNER"}
                    or live.get("accountState")
                    in {"ACCOUNT_STATE_BAN", "ACCOUNT_STATUS_CANCELLED"}
                ):
                    raise OpenError("member_whitelist_changed")

        guard()
        if event is not None and (
            event.actor_identity.verified_uid != event.get_sender_id()
            or str(members.get(event.get_sender_id(), {}).get("nimId"))
            != event.actor_identity.peer
        ):
            raise OpenError("private_identity_unverified")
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
        if event is not None and operation in {"search", "preview", "commit"}:
            choices = service.plugin.commands.selections.get(
                (
                    id(adapter),
                    adapter.account,
                    event.get_sender_id(),
                    event.unified_msg_origin,
                ),
                {},
            )
            current_stamp += (service.navigation.stamp(event), choices.get("expires"))
        version, entries = await asyncio.to_thread(
            read_exemptions,
            adapter.config["id"],
            account,
            group,
            include_names=True,
            include_conflicts=operation == "read",
            include_automatic=True,
        )
        guard()
        eligible = {
            uid: row
            for uid, row in members.items()
            if uid != account
            and row.get("groupRole")
            in {"GROUP_ROLE_MEMBER", "GROUP_ROLE_ADMIN", "GROUP_ROLE_OWNER"}
            and row.get("accountState")
            not in {"ACCOUNT_STATE_BAN", "ACCOUNT_STATUS_CANCELLED"}
            and str(row.get("nimId", "")).isascii()
            and str(row.get("nimId", "")).isdigit()
        }
        numbers = member_account_ids(members.values()) if event is None else {}

        def number_fields(uid, peer):
            if uid in numbers and str(eligible.get(uid, {}).get("nimId", "")) == peer:
                return {"account_id": numbers[uid]}
            return {}

        visible = []
        for uid, entry in entries.items():
            live = eligible.get(uid, {})
            name = (
                member_name(live)
                if str(live.get("nimId", "")) == entry["peer"]
                else entry["name"] or "已离群成员"
            )
            visible.append(
                {
                    "id": uid,
                    "name": name,
                    **number_fields(uid, entry["peer"]),
                    **(
                        {"source": entry["source"], "count": entry["count"]}
                        if entry.get("source") == "daily_top30"
                        else {}
                    ),
                    **({"conflict": True} if entry.get("conflict") else {}),
                }
            )
        if operation == "read":
            return {"version": version, "members": visible}
        if operation == "history":
            from .speech_activity import day_window

            history_day = day_window(time.time())[1]
            if (
                event is not None
                or list_version != version
                or not isinstance(member_ids, list)
                or not 1 <= len(member_ids) <= 5
                or len(set(member_ids)) != len(member_ids)
                or any(uid not in entries for uid in member_ids)
            ):
                raise OpenError("member_whitelist_changed")
            path = getattr(getattr(adapter, "ledger", None), "path", None)
            if not path:
                raise OpenError("member_whitelist_history_unavailable")
            if self.history_slots.locked():
                raise OpenError("service_busy")
            selected = [
                row for uid in member_ids for row in visible if row["id"] == uid
            ]
            expected = {uid: entries[uid] for uid in member_ids}
            async with self.history_slots:
                try:
                    result = await asyncio.to_thread(
                        service.plugin.speech_activity.history,
                        adapter.config["id"],
                        account,
                        group,
                        path,
                        selected,
                        period=period,
                        query=history_query,
                    )
                except (sqlite3.Error, OSError, ValueError):
                    raise OpenError("member_whitelist_history_unavailable") from None
            guard()
            latest_version, latest_entries = await asyncio.to_thread(
                read_exemptions,
                adapter.config["id"],
                account,
                group,
                include_names=True,
                include_automatic=True,
            )
            guard()
            if (
                latest_version != version
                or day_window(time.time())[1] != history_day
                or any(latest_entries.get(uid) != expected[uid] for uid in member_ids)
            ):
                raise OpenError("member_whitelist_changed")
            return {"version": version, **result}
        if operation == "direct":
            mentions = (
                (event.get_extra("wangshangliao_payload") or {}).get("mentions", [])
                if event is not None
                else []
            )
            if (
                event is None
                or event.is_private_chat()
                or not isinstance(mentions, list)
                or not any(str(peer) != str(adapter.nim_account) for peer in mentions)
            ):
                raise OpenError("member_whitelist_target")
            mode = "add"
            try:
                uid, peer = await service.member_blacklist.target(event, members)
            except OpenError:
                raise OpenError("member_whitelist_target") from None
            live = eligible.get(uid)
            if not live or str(live["nimId"]) != peer:
                raise OpenError("member_whitelist_target")
            candidate = {"id": uid, "peer": peer, "name": member_name(live)}
            guard()
            entry = entries.get(uid)
            if entry and entry["peer"] == peer and not entry.get("source"):
                return {"saved": False, "already": True, "member": candidate["name"]}
            await asyncio.to_thread(
                set_exemption,
                adapter.config["id"],
                account,
                group,
                uid,
                peer,
                enabled=True,
                actor="server/" + actor,
                reason="Native administrator mention speech exemption",
                name=candidate["name"],
                guard=guard,
                expected_version=version,
            )
            self.cancel(event)
            return {"saved": True, "mode": "add", "member": candidate["name"]}
        now = time.monotonic()
        self.pending = {
            key: row for key, row in self.pending.items() if row["expires"] > now
        }
        self.chat_search = {
            key: value
            for key, value in self.chat_search.items()
            if value in self.pending
        }
        if operation == "search":
            payload = (
                event.get_extra("wangshangliao_payload") or {}
                if event is not None
                else {}
            )
            if (
                mode == "remove"
                and event is not None
                and (
                    query.startswith("@")
                    or isinstance(payload.get("mentions"), list)
                    and any(
                        str(peer) != str(adapter.nim_account)
                        for peer in payload["mentions"]
                    )
                )
            ):
                try:
                    mentions = payload.get("mentions", [])
                    if not isinstance(mentions, list) or not any(
                        str(peer) != str(adapter.nim_account) for peer in mentions
                    ):
                        raise OpenError("member_whitelist_remove_target")
                    query, peer = await service.member_blacklist.target(event, members)
                    if query in entries and entries[query]["peer"] != peer:
                        raise OpenError("member_whitelist_changed")
                except OpenError as exc:
                    if str(exc) == "member_whitelist_changed":
                        raise
                    raise OpenError("member_whitelist_remove_target") from None
                guard()
            if (
                mode not in {"add", "remove"}
                or not isinstance(query, str)
                or not 1 <= len(query) <= 64
                or not normalize(query)
                or any(not char.isprintable() for char in query)
            ):
                raise OpenError("member_whitelist_query")
            candidates = []
            source = eligible if mode == "add" else entries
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
                if mode == "add" and uid in entries:
                    continue
                live = eligible.get(uid, {})
                peer = str(row["nimId"]) if mode == "add" else row["peer"]
                names = (
                    [
                        str(live.get(field) or "")
                        for field in ("groupMemberNick", "userNick")
                    ]
                    if str(live.get("nimId", "")) == peer
                    else []
                )
                if mode == "remove":
                    names.append(row["name"])
                if (
                    uid in exact
                    or any(normalize(query) in normalize(name) for name in names)
                    or (mode == "remove" and query == uid)
                ):
                    candidates.append(
                        {
                            "id": uid,
                            "peer": peer,
                            "name": (
                                member_name(live)
                                if str(live.get("nimId", "")) == peer
                                else row["name"] or "已离群成员"
                            ),
                        }
                    )
            if len(candidates) > 20:
                raise OpenError("member_whitelist_narrow")
            if len(self.pending) >= 4096:
                raise OpenError("service_busy")
            # A newer search replaces this conversation's older choices and drafts.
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
        saved = self.pending.get(selection if operation == "preview" else token)
        if (
            not saved
            or saved["actor"] != actor
            or saved["session"] != session
            or saved["stamp"] != current_stamp
            or saved["version"] != version
            or saved["kind"] != ("search" if operation == "preview" else "preview")
        ):
            raise OpenError("member_whitelist_changed")
        mode = saved["mode"]
        if operation == "preview":
            if type(index) is not int or not 1 <= index <= len(saved["candidates"]):
                raise OpenError("member_whitelist_selection")
            candidate = saved["candidates"][index - 1]
        elif operation == "commit":
            candidate = saved["member"]
            if event is not None and saved["message"] == str(
                event.message_obj.message_id
            ):
                raise OpenError("member_whitelist_confirmation")
        else:
            raise OpenError("member_whitelist_arguments")
        live = eligible.get(candidate["id"], {})
        entry = entries.get(candidate["id"])
        if (
            mode == "add"
            and (
                str(live.get("nimId", "")) != candidate["peer"]
                or member_name(live) != candidate["name"]
                or entry is not None
            )
            or mode == "remove"
            and (entry is None or entry["peer"] != candidate["peer"])
        ):
            raise OpenError("member_whitelist_changed")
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
                "mode": saved["mode"],
                "member": {
                    "id": candidate["id"],
                    "name": candidate["name"],
                    **number_fields(candidate["id"], candidate["peer"]),
                },
            }
        self.pending.pop(token, None)
        await asyncio.to_thread(
            set_exemption,
            adapter.config["id"],
            account,
            group,
            candidate["id"],
            candidate["peer"],
            enabled=saved["mode"] == "add",
            actor="server/" + actor,
            reason="Confirmed group speech exemption: " + saved["mode"],
            name=candidate["name"],
            guard=guard,
            expected_version=version,
        )
        return {"saved": True, "mode": saved["mode"], "member": candidate["name"]}

    async def command(self, event, command):
        """Resolve chat scope from the existing authorized group selection only.

        Args:
            event: Real native sender and conversation.
            command: Recognized fixed whitelist command.

        Returns:
            Literal workflow feedback, never a model-generated success claim.
        """
        if event.is_private_chat():
            return ""
        action, _, argument = command.partition(" ")
        session = self.service.navigation.key(event)
        if action == "添加白名单":
            self.cancel(event)
            return "请真正 @ 一名成员，发送「加白」。"
        group = event.get_group_id()
        if not group:
            return "请先发送「群列表」「选择群 序号」，再搜索该群成员。"
        options = {}
        operation = "read"
        payload = event.get_extra("wangshangliao_payload") or {}
        if action == "白名单" and (
            argument
            or isinstance(payload.get("mentions"), list)
            and any(
                str(peer) != str(event.platform.nim_account)
                for peer in payload["mentions"]
            )
        ):
            result = await self.run(
                event.platform,
                group,
                "direct",
                actor=event.actor_identity.principal,
                session=session,
                event=event,
            )
            return (
                f"已在白名单：{result['member']}。"
                if result.get("already")
                else f"已加入白名单：{result['member']}。不自动解禁。"
            )
        if action == "移除白名单":
            if not argument:
                return "请真正 @ 一人或发送「删白 名称」，再选择并确认。"
            operation = "search"
            options = {
                "mode": "remove",
                "query": argument,
            }
        elif action == "选择白名单":
            if not argument.isascii() or not argument.isdecimal():
                return "请先按对方名称搜索，再发送「选择白名单 搜索结果序号」。"
            operation = "preview"
            options = {
                "selection": self.chat_search.get(session, ""),
                "index": int(argument),
            }
        elif action == "确认白名单":
            operation = "commit"
            options = {"token": argument}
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
                    f" · 自动白名单（达标时{row['count']}条，7天无有效聊天退出）"
                    if row.get("source") == "daily_top30"
                    else ""
                )
                for n, row in enumerate(result["members"], 1)
            ]
            if operation == "read":
                return (
                    "【本群发言白名单】\n"
                    + ("\n".join(lines) or "暂无本群成员。")
                    + "\n真正 @ 成员：加白／删白（删白须确认）。"
                )
            return "【本群成员搜索结果】\n" + (
                "\n".join(lines) + "\n发送「选择白名单 序号」，核对后再确认。"
                if lines
                else "没有符合条件的本群成员，请核对名称或白名单状态后重新搜索。"
            )
        if operation == "preview":
            return (
                f"预览：{'加入' if result['mode'] == 'add' else '移出'}本群发言白名单\n"
                f"{result['member']['name']} · UID {result['member']['id']}\n"
                "仅影响本群自动处罚，不授予管理权限，不自动解禁已有禁言。\n"
                f"请在当前对话发新消息：确认白名单 {result['token']}\n十分钟有效。"
            )
        return f"已{'加入' if result['mode'] == 'add' else '移出'}本群发言白名单：{result['member']}。"
