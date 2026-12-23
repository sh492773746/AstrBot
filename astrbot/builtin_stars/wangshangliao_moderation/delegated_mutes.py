"""Explicit report-member mute grants, separate from administrator authority."""

import asyncio
import hashlib
import json
import re

from astrbot.api import logger
from astrbot.core.platform.sources.wangshangliao.actions import ActionRequest
from astrbot.core.platform.sources.wangshangliao.business import (
    BusinessClient,
    BusinessError,
)
from astrbot.core.platform.sources.wangshangliao.directory import muted_member_ids
from astrbot.core.platform.sources.wangshangliao.event import is_managed_account
from astrbot.core.platform.sources.wangshangliao.policy import (
    DELEGATED_MUTE_MAX_MINUTES,
    authorize_action,
)
from astrbot.core.platform.sources.wangshangliao.storage import instance_dir
from astrbot.core.platform.sources.wangshangliao.wire import ProtocolError

from .member_exemptions import is_exempt, read_exemptions, set_exemption
from .open_store import OpenError
from .speech_activity import SpeechActivity
from .syntax import RETIRED_CHAT_REPLY


def read_grants(instance, account):
    """Intersect the shared and group-specific mute grants with the report.

    Args:
        instance: Saved native instance ID.
        account: Receiving robot's authenticated business UID.

    Returns:
        A group-to-member-list mapping; missing or invalid files grant nothing.
    """
    path = instance_dir(instance) / "mute_delegates.json"
    try:
        if not path.is_file():
            return {}
        if path.is_symlink() or path.stat().st_size > 16384:
            return {}
        config = json.loads(path.read_text(encoding="utf-8"))
        required = {"account", "groups", "members"}
        if (
            not isinstance(config, dict)
            or not required <= config.keys() <= required | {"group_members"}
            or config["account"] != account
        ):
            return {}
        group_members = config.get("group_members", {})
        if not isinstance(group_members, dict) or len(group_members) > 20:
            return {}
        for items, limit in (
            (config["groups"], 20),
            (config["members"], 30),
            *((members, 30) for members in group_members.values()),
        ):
            if (
                not isinstance(items, list)
                or not 1 <= len(items) <= limit
                or any(
                    not isinstance(item, str)
                    or not item.isascii()
                    or not item.isdecimal()
                    or len(item) > 20
                    or not 0 < int(item) < 1 << 63
                    for item in items
                )
                or len(set(items)) != len(items)
            ):
                return {}
        if not group_members.keys() <= set(config["groups"]):
            return {}
        report = SpeechActivity.report_config(instance, account)
        if report is None:
            return {}
        groups = {row["id"] for row in report["groups"]}
        members = {row["id"] for row in report["members"]}
        return {
            group: [
                uid
                for uid in dict.fromkeys(
                    config["members"] + group_members.get(group, [])
                )
                if uid in members
            ]
            for group in config["groups"]
            if group in groups
        }
    except (OSError, ValueError, TypeError):
        return {}


class DelegatedMutes:
    """Authorize only explicit, scoped, real-mention member mutes."""

    def __init__(self, service):
        self.service = service
        self.grants = {}

    async def refresh(self, adapter):
        """Refresh cheap transport admission without granting mutation authority.

        Args:
            adapter: Original receiving native adapter.
        """
        self.grants[str(adapter.account)] = await asyncio.to_thread(
            read_grants, adapter.config["id"], str(adapter.account)
        )

    async def command(self, event, command):
        """Mute one proven ordinary member using a durable native operation.

        Args:
            event: Original authenticated group event, never an AI request.
            command: Canonical mute command containing one mention and minutes.

        Returns:
            Explicit acceptance, rejection or unknown-result feedback.

        Raises:
            OpenError: If scope, grant, identity or protection checks fail.
        """
        if event.is_private_chat():
            raise OpenError("private_messages_retired")
        service, adapter = self.service, event.platform
        account, group = str(adapter.account), event.get_group_id()
        actor = event.actor_identity
        grants = await asyncio.to_thread(read_grants, adapter.config["id"], account)
        if actor.claimed_uid not in grants.get(group, ()):
            return (
                "未执行：你没有本群专属禁言授权。"
                if command.startswith("禁言 @")
                else RETIRED_CHAT_REPLY
            )
        if not command.startswith("禁言 @"):
            raise OpenError("delegated_mute_target")
        payload = event.get_extra("wangshangliao_payload") or {}
        mentions, spans = payload.get("mentions"), payload.get("mention_spans")
        if not isinstance(mentions, list) or not isinstance(spans, list):
            raise OpenError("delegated_mute_target")
        peers = {str(uid) for uid in mentions if str(uid) != str(adapter.nim_account)}
        if len(peers) != 1:
            raise OpenError("delegated_mute_target")
        peer = next(iter(peers))
        matches = [
            span
            for span in spans
            if isinstance(span, dict) and str(span.get("uid")) == peer
        ]
        if len(matches) != 1 or not isinstance(matches[0].get("nick"), str):
            raise OpenError("delegated_mute_target")
        target_mention = "@" + matches[0]["nick"]
        max_minutes = DELEGATED_MUTE_MAX_MINUTES
        if command.rstrip() == f"禁言 {target_mention}":
            return (
                f"未执行。缺少禁言时长，请填写1至{max_minutes}分钟，"
                "例如「@成员 禁言128」。"
            )
        match = re.fullmatch(
            r"禁言 (@[^\r\n]{1,256}?)\s+([0-9]{1,5})(?:分钟|分)?[。.!！]?", command
        )
        if not match:
            return (
                f"未执行。禁言时长须为1至{max_minutes}整分钟，例如「@成员 禁言128」。"
            )
        if match[1] != target_mention:
            raise OpenError("delegated_mute_target")
        minutes = int(match[2])
        if not 1 <= minutes <= max_minutes:
            return f"未执行。禁言时长超出范围，请填写1至{max_minutes}分钟（最多3天）。"
        tenant = service.tenants.get((account, group))
        if tenant is None:
            raise OpenError("delegated_mute_revoked")
        version = (tenant["version"], tenant["epoch"])
        frozen = service.write_guard(adapter, event)

        def guard():
            frozen()
            current = service.tenants.get((account, group), {})
            if (
                not service.integrated
                or service.settings["paused"]
                or not current.get("active")
                or not current.get("present")
                or current.get("paused")
                or (current.get("version"), current.get("epoch")) != version
                or current.get("admission", "legacy") not in {"legacy", "verified"}
                or current.get("cleanup_epoch", 0) > current.get("cleanup_done", 0)
                or (account, group) in service.suspended_groups
                or service.membership_receiving.get((account, group))
                or actor.account != account
                or actor.claimed_uid != str(event.get_sender_id())
                or actor.verified_uid != actor.claimed_uid
                or not actor.peer
                or adapter.members.get(group, {}).get(actor.claimed_uid) != actor.peer
            ):
                raise OpenError("delegated_mute_revoked")
            authorize_action(adapter.config, group, "mute")

        guard()
        try:
            roster = await service.roster(adapter, group, recovery_guard=guard)
        except BusinessError as exc:
            if str(exc) == "transport_timeout":
                raise OpenError("moderation_lookup_timeout") from None
            raise
        guard()
        try:
            member, verified_peer = await service.member_blacklist.target(event, roster)
        except OpenError as exc:
            raise OpenError(
                {
                    "blacklist_member_unavailable": "delegated_mute_departed",
                    "blacklist_identity_changed": "delegated_mute_revoked",
                    "blacklist_target_conflict": "delegated_mute_conflict",
                }.get(str(exc), "delegated_mute_target")
            ) from None
        if verified_peer != peer:
            raise OpenError("delegated_mute_target")
        if str(member) == actor.claimed_uid:
            raise OpenError("delegated_mute_self")
        operation = (
            f"delegate-mute/{actor.claimed_uid}/"
            + hashlib.sha256(
                f"{account}/{group}/{actor.claimed_uid}/{event.message_obj.message_id}".encode()
            ).hexdigest()
        )
        checked = False
        whitelist_removed = False

        async def authorize(*, recalling=False, preflight=False):
            nonlocal checked, whitelist_removed
            # Re-read grants and native evidence even under the final HTTP lock.
            guard()
            current_grants = await asyncio.to_thread(
                read_grants, adapter.config["id"], account
            )
            if current_grants != grants:
                raise OpenError("delegated_mute_revoked")
            if (
                not recalling
                and checked
                and isinstance(getattr(adapter, "business", None), BusinessClient)
                and getattr(adapter.business, "_authorization_task", None)
                is not asyncio.current_task()
            ):
                # Intermediate action fences are local; the final HTTP fence
                # always reads native evidence again without reversing locks.
                guard()
                return
            if recalling:
                current = service.member_evidence.get((account, group), {})
            elif preflight:
                current = roster
            else:
                current = await service.roster(adapter, group)
            guard()
            caller = current.get(actor.claimed_uid, {})
            target = current.get(member, {})
            if (
                str(caller.get("nimId", "")) != actor.peer
                or str(target.get("nimId", "")) != peer
                or adapter.members.get(group, {}).get(member) != peer
            ):
                raise OpenError("delegated_mute_revoked")
            if target.get("groupRole") in {"GROUP_ROLE_ADMIN", "GROUP_ROLE_OWNER"}:
                raise OpenError("delegated_mute_target_admin")
            if str(member) == account or is_managed_account(str(member)):
                raise OpenError("delegated_mute_target_bot")
            if current.get(account, {}).get("groupRole") not in {
                "GROUP_ROLE_ADMIN",
                "GROUP_ROLE_OWNER",
            }:
                raise OpenError("moderation_permission")
            if target.get("groupRole") != "GROUP_ROLE_MEMBER":
                raise OpenError("delegated_mute_protected")
            # The native client always authorizes under its HTTP lock before
            # submission. Only that live mute list can safely authorize a write.
            if preflight and isinstance(
                getattr(adapter, "business", None), BusinessClient
            ):
                checked = True
                return
            if not recalling and member in await muted_member_ids(
                adapter,
                group,
                authorize=guard,
                expected_member=(member, peer),
                directory={"complete": True, "groupMemberInfo": list(current.values())},
            ):
                raise OpenError("delegated_mute_existing")
            exempt = await asyncio.to_thread(
                is_exempt, adapter.config["id"], account, group, member, peer
            )
            if exempt and (recalling or whitelist_removed):
                raise OpenError("delegated_mute_exempt")
            # Enrollment is not a live mute: a fresh delegated command may
            # mute an unmuted target without changing its blacklist policy.
            if (
                await asyncio.to_thread(read_grants, adapter.config["id"], account)
                != grants
            ):
                raise OpenError("delegated_mute_revoked")
            guard()
            if (
                exempt
                and not preflight
                and (
                    not isinstance(getattr(adapter, "business", None), BusinessClient)
                    or getattr(adapter.business, "_authorization_task", None)
                    is asyncio.current_task()
                )
            ):
                # Revoke once at submission, not while waiting for the HTTP lane.
                # The disabled row also suppresses the current automatic grant.
                whitelist_version, exemptions = await asyncio.to_thread(
                    read_exemptions,
                    adapter.config["id"],
                    account,
                    group,
                    include_automatic=True,
                )
                guard()
                if exemptions.get(member) != peer:
                    raise OpenError("delegated_mute_exempt")

                def removal_guard():
                    """Recheck local authority inside the whitelist transaction.

                    Raises:
                        OpenError: If grants, roles or native identity changed.
                    """
                    guard()
                    if read_grants(adapter.config["id"], account) != grants:
                        raise OpenError("delegated_mute_revoked")
                    latest = service.member_evidence.get((account, group), current)
                    live = latest.get(member, {})
                    if live.get("groupRole") in {
                        "GROUP_ROLE_ADMIN",
                        "GROUP_ROLE_OWNER",
                    }:
                        raise OpenError("delegated_mute_target_admin")
                    if (
                        str(live.get("nimId", "")) != peer
                        or live.get("groupRole") != "GROUP_ROLE_MEMBER"
                        or adapter.members.get(group, {}).get(member) != peer
                    ):
                        raise OpenError("delegated_mute_revoked")

                try:
                    await asyncio.to_thread(
                        set_exemption,
                        adapter.config["id"],
                        account,
                        group,
                        member,
                        peer,
                        enabled=False,
                        actor="server/" + operation,
                        reason="Explicit delegated mute revokes speech exemption",
                        guard=removal_guard,
                        expected_version=whitelist_version,
                    )
                except ProtocolError as exc:
                    if str(exc) == "member_whitelist_changed":
                        raise OpenError("delegated_mute_exempt") from None
                    raise
                whitelist_removed = True
                if await asyncio.to_thread(
                    is_exempt, adapter.config["id"], account, group, member, peer
                ):
                    raise OpenError("delegated_mute_exempt")
                if (
                    await asyncio.to_thread(read_grants, adapter.config["id"], account)
                    != grants
                ):
                    raise OpenError("delegated_mute_revoked")
                guard()
            checked = True

        await authorize(preflight=True)
        try:
            result = await adapter.execute_action(
                ActionRequest.bind(
                    adapter,
                    operation,
                    "mute",
                    int(group),
                    member=int(member),
                    minutes=minutes,
                    expected_nim=peer,
                    delegated_mute=True,
                ),
                authorize=authorize,
            )
        except Exception as exc:
            if not whitelist_removed:
                if (
                    isinstance(exc, BusinessError)
                    and str(exc) == "transport_timeout"
                    and getattr(exc, "submitted", None) is False
                ):
                    raise OpenError("moderation_lookup_timeout") from None
                raise
            logger.warning("Delegated mute interrupted after whitelist removal")
            return "已移出白名单。禁言未获成功回执，未启动撤回，不自动重试。"
        reply = {
            "accepted": f"禁言已受理：{minutes}分钟。",
            "verified": f"禁言已核验：{minutes}分钟。",
            "rejected": (
                "未提交禁言：提交前核验未通过。"
                if result.get("submitted") is False
                else "旺商聊拒绝本次禁言。"
            ),
            "unknown": "禁言结果待核对，未自动重试。",
        }.get(result.get("status"), "禁言结果待核对，未自动重试。")
        if whitelist_removed:
            reply = "已移出白名单。" + reply
        if result.get("status") not in {"accepted", "verified"}:
            return reply

        async def recall_authorize():
            guard()
            authorize_action(adapter.config, group, "recall")
            await authorize(recalling=True)

        try:
            stamp = payload.get("created_at")
            if type(stamp) not in {int, float}:
                raise OpenError("recall_time_range_invalid")
            job = await service.message_recalls.delegate(
                adapter,
                group,
                member,
                peer,
                operation,
                actor.claimed_uid,
                stamp / 1000,
                recall_authorize,
            )
        except Exception as exc:
            logger.warning("Delegated recall was not scheduled after accepted mute")
            reason = {
                "recall_job_busy": "另一批撤回正在执行，请稍后再试",
                "recall_selection_limit": "超过安全批量上限，请在后台分批处理",
                "recall_time_range_invalid": "无法核实命令时间",
                "delegated_mute_self": "不能处理自己",
                "delegated_mute_target_admin": "成员已成为群主或管理员",
                "delegated_mute_target_bot": "目标是机器人账号",
                "delegated_mute_exempt": "目标白名单已变化",
                "delegated_mute_protected": "无法核实目标身份",
                "delegated_mute_revoked": "授权或成员身份已变化",
            }.get(str(exc), "暂无法核实权限或消息，请在后台核对")
            return f"{reply}撤回未启动：{reason}。"
        if job is None:
            return reply + "近30分钟没有可撤回的消息。"
        if job["state"] not in {"queued", "running"}:
            return reply + "已有撤回任务，未重复提交。"
        return f"{reply}近30分钟的{job['total']}条消息待撤回。"
