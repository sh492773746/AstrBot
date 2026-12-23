"""Native Wangshangliao moderation commands and automation."""

import asyncio
import re
import time
from sys import maxsize

from astrbot.api import star
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.core.platform.sources.wangshangliao.wire import ProtocolError
from astrbot.core.star.filter.command import GreedyStr

from .activities import GroupActivities
from .automatic_whitelist import AutomaticWhitelist
from .cards import CardJobs
from .cashback_runtime import CashbackRuntime
from .commands import Commands
from .dashboard import DashboardPage
from .flood import FloodRuntime
from .group_management import GroupManagement
from .media_moderation import MediaModeration
from .observability import record_event
from .open_service import OpenService
from .open_service import enabled as open_enabled
from .policy import GROUP_NON_TEXT_KINDS, handle, is_fresh_message
from .review_maintenance import ReviewMaintenance
from .schedules import GroupSchedules
from .settings import BusinessSettings
from .speech_activity import SpeechActivity
from .syntax import is_removed_group_command, recognize_command
from .text import (
    format_group_command_reply,
    redact_reply,
)
from .video_relay_runtime import VideoRelayRuntime


class Main(star.Star):
    def __init__(self, context):
        self.context = context
        self.media_moderation = MediaModeration()
        self.flood_runtime = FloodRuntime(context, media_runtime=self.media_moderation)
        self.flood_poller = None
        self.review_maintenance = ReviewMaintenance(context)
        self.review_poller = None
        self.business_settings = BusinessSettings(context)
        self.schedules = GroupSchedules(context)
        self.activities = GroupActivities(context)
        self.commands = Commands(self.schedules, self.activities)
        self.automatic_whitelist = AutomaticWhitelist(context, self.commands.rankings)
        self.whitelist_poller = None
        self.speech_activity = SpeechActivity(context)
        self.speech_poller = None
        self.group_management = GroupManagement(context)
        self.legacy_management = self.group_management
        self.commands.management = self.group_management
        self.schedules.management = self.group_management
        self.dashboard_page = DashboardPage(context)
        self.dashboard_page.management = self.group_management
        self.cards = CardJobs(context)
        self.card_poller = None
        self.schedule_poller = None
        self.activity_poller = None
        self.cashback = CashbackRuntime(context)
        self.activities.cashback = self.cashback
        self.dashboard_page.cashback = self.cashback
        self.dashboard_page.business_settings = self.business_settings
        self.dashboard_page.plugin = self
        self.open_service = (
            OpenService(
                self,
                integrated=True,
            )
            if open_enabled(context)
            else None
        )
        self.open_poller = None
        self.video_relay = VideoRelayRuntime(self)
        self.video_relay_poller = None
        if self.open_service:
            self.schedules.governance = getattr(self.open_service, "governance", None)
            self.activities.governance = getattr(self.open_service, "governance", None)
            self.group_management = self.open_service.management
            self.commands.management = self.group_management
            self.schedules.management = self.group_management
            self.dashboard_page.management = self.group_management

    async def initialize(self):
        """Start the opt-in card worker when the plugin is active."""
        try:
            await self.review_maintenance.initialize()
            if self.open_service and self.open_service.integrated:
                await self.legacy_management.load()
            await self.group_management.load()
            await self.business_settings.start(recognize_command)
            if self.open_service:
                from astrbot.core.platform.sources.wangshangliao.runtime_policy import (
                    runtime,
                )

                from .open_rpc import OpenRPC
                from .open_service import recognize_integrated

                runtime.open_service = self.open_service
                runtime.classifier = recognize_integrated
                self.open_service.rpc = OpenRPC(self.open_service)
                await self.open_service.refresh()
                self.open_poller = asyncio.create_task(self.open_service.poll())
            self.flood_poller = asyncio.create_task(self.flood_runtime.run())
            self.review_poller = asyncio.create_task(self.review_maintenance.run())
            self.whitelist_poller = asyncio.create_task(self.automatic_whitelist.run())
            self.speech_poller = asyncio.create_task(self.speech_activity.run())
            self.dashboard_page.register()
            self.video_relay_poller = asyncio.create_task(self.video_relay.run())
            self.schedule_poller = asyncio.create_task(self.schedules.poll())
            if not self.open_service or self.open_service.integrated:
                self.card_poller = asyncio.create_task(self.cards.poll(self.context))
                self.activity_poller = asyncio.create_task(self.activities.poll())
                await self.cashback.start()
        except BaseException:
            await self.terminate()
            raise

    async def terminate(self):
        """Stop card processing before the plugin is unloaded."""
        self.video_relay.active = False
        if self.video_relay_poller:
            self.video_relay_poller.cancel()
            await asyncio.gather(self.video_relay_poller, return_exceptions=True)
        await self.video_relay.close()
        await self.review_maintenance.close()
        if self.review_poller:
            self.review_poller.cancel()
            await asyncio.gather(self.review_poller, return_exceptions=True)
        await self.media_moderation.close()
        self.dashboard_page.active = False
        self.speech_activity.active = False
        if self.speech_poller:
            self.speech_poller.cancel()
            await asyncio.gather(self.speech_poller, return_exceptions=True)
        self.automatic_whitelist.active = False
        if self.whitelist_poller:
            self.whitelist_poller.cancel()
            await asyncio.gather(self.whitelist_poller, return_exceptions=True)
        if self.open_service:
            from astrbot.core.platform.sources.wangshangliao.runtime_policy import (
                runtime,
            )

            self.open_service.active = False
            runtime.open_service = None
            if self.open_poller:
                self.open_poller.cancel()
                await asyncio.gather(self.open_poller, return_exceptions=True)
            await self.open_service.close()
        self.flood_runtime.active = False
        await self.business_settings.close()
        if self.flood_poller:
            self.flood_poller.cancel()
            await asyncio.gather(self.flood_poller, return_exceptions=True)
        await self.flood_runtime.close()
        await self.cashback.close()
        if self.card_poller:
            self.card_poller.cancel()
            await asyncio.gather(self.card_poller, return_exceptions=True)
        await self.cards.close()
        if self.schedule_poller:
            self.schedule_poller.cancel()
            await asyncio.gather(self.schedule_poller, return_exceptions=True)
        if self.activity_poller:
            self.activity_poller.cancel()
            await asyncio.gather(self.activity_poller, return_exceptions=True)

    @filter.platform_adapter_type("wangshangliao")
    @filter.command("群管")
    async def moderation_command(self, event: AstrMessageEvent, command: GreedyStr):
        """Run a native moderation command without invoking the language model.

        Args:
            event: Authenticated platform event.
            command: Subcommand and arguments.
        """
        if event.get_platform_name() != "wangshangliao":
            return
        if event.is_private_chat():
            event.stop_event()
            return
        if is_removed_group_command(command):
            event.stop_event()
            return
        if getattr(self, "open_service", None):
            await self.open_service.on_event(event)
            return

        try:
            response = await self.commands.run(event, command)
        except (ValueError, ProtocolError) as exc:
            record_event(event, "command", "rejected", error="validation_failed")
            response = (
                "请先在机器人页面为此群开启主动发送授权和群回复。"
                if str(exc) == "activity_proactive_not_authorized"
                else "今日排行暂时无法读取，不提供估算结果。"
                if command.split(maxsplit=1)[:1] == ["排名"]
                else "拒绝：参数、身份或授权校验失败，请查看旺商聊管理页面的使用帮助。"
            )
        except Exception:
            record_event(
                event,
                "command",
                "failed",
                failed=True,
                error="operation_failed",
                aggregate=False,
            )
            response = (
                "处理失败，请检查日志；若已提交管理操作，请先查询结果，不要重复处罚。"
            )
        if response is None:
            record_event(event, "command", "silent")
            event.stop_event()
            return
        if response == "无权限":
            record_event(
                event, "command", "permission_denied", error="permission_denied"
            )
        event.set_extra("wsl_command_result", bool(event.get_extra("wsl_test_scope")))
        event.set_extra(
            "wsl_ranking_result",
            not event.is_private_chat() and command.split(maxsplit=1)[:1] == ["排名"],
        )
        event.set_extra(
            "wsl_keep_reply",
            command.split(maxsplit=1)[:1]
            in (["参加抽奖"], ["抽奖状态"], ["中奖名单"], ["抽奖记录"]),
        )
        if not event.is_private_chat() and not isinstance(response, MessageChain):
            response = format_group_command_reply(command, response)
        try:
            delivery_guard = event.get_extra("_wsl_invitation_delivery_guard")
            if callable(delivery_guard):
                try:
                    delivery_guard()
                except ProtocolError:
                    response = "查询权限或范围已变化，请重新发送“我的邀请”。"
            await event.send(
                response
                if isinstance(response, MessageChain)
                else event.plain_result(redact_reply(response))
            )
            record_event(event, "command_reply", "send_returned")
        except Exception:
            record_event(
                event,
                "command_reply",
                "failed_or_unknown",
                failed=True,
                error="result_unknown",
                aggregate=False,
            )
            raise
        finally:
            event.stop_event()

    @filter.event_message_type(
        filter.EventMessageType.ALL, priority=maxsize, context_only=True
    )
    async def moderate(self, event: AstrMessageEvent) -> None:
        """Keep native group traffic out of the framework chat pipeline."""
        if event.get_platform_name() != "wangshangliao":
            return
        await Main._moderate(self, event)
        if not event.is_stopped():
            event.stop_event()

    async def _recall_gate(self, event: AstrMessageEvent) -> bool:
        """Stop a group message already recalled while another lane was waiting.

        Args:
            event: Native event whose original message owns the recall receipt.

        Returns:
            Whether accepted or unresolved recall evidence stops further processing.
        """
        ledger = getattr(getattr(event, "platform", None), "ledger", None)
        if ledger is None or event.is_private_chat():
            return False
        receipt = await ledger.receipt(
            f"recall/{event.platform.account}/{event.get_group_id()}/{event.message_obj.message_id}"
        )
        store = getattr(event.platform, "_review_store", None)
        queued = store is not None and await asyncio.to_thread(
            store.has_flood_recall,
            event.platform.account,
            event.get_group_id(),
            str(event.message_obj.message_id),
        )
        if (
            queued
            or receipt
            and receipt.get("status")
            in {
                "accepted",
                "verified",
                "unknown",
                "sending",
            }
        ):
            record_event(event, "dispatch_gate", "already_recalled_or_unknown")
            event.stop_event()
            return True
        return False

    async def _moderate(self, event: AstrMessageEvent) -> None:
        """Audit groups independently of ordinary chatbot mention eligibility.

        Args:
            event: AstrBot event produced by the native adapter.
        """
        if event.get_platform_name() != "wangshangliao":
            return
        if event.is_private_chat():
            event.stop_event()
            return
        if is_removed_group_command(getattr(event, "message_str", "")):
            event.stop_event()
            return
        if getattr(self, "open_service", None):
            await self.open_service.on_event(event)
            return
        config = getattr(getattr(event, "platform", None), "config", {})
        if config.get("_business_active") is False or getattr(
            event, "policy_epoch", config.get("_business_epoch")
        ) != config.get("_business_epoch"):
            record_event(event, "dispatch_gate", "business_suspended")
            event.stop_event()
            return
        from astrbot.core.platform.sources.wangshangliao.event import is_managed_account

        payload = event.get_extra("wangshangliao_payload")
        if not payload:
            return
        command = recognize_command(getattr(event, "message_str", ""))
        activities = getattr(self, "activities", None)
        if (
            not command
            and activities is not None
            and not event.is_private_chat()
            and payload.get("kind", "text") == "text"
        ):
            command = await activities.entry_command(event)
        if (
            command or getattr(event, "is_at_or_wake_command", False)
        ) and not is_fresh_message(payload, time.time()):
            record_event(event, "dispatch_gate", "stale_or_unknown_time")
            event.stop_event()
            return
        confirmation = re.fullmatch(
            r"确认设置\s+[A-Za-z0-9_-]{16}",
            getattr(event, "message_str", "").strip(),
        )
        if confirmation:
            record_event(
                event, "dispatch_gate", "confirmation_denied", error="permission_denied"
            )
            # Old confirmations never enter the model or recreate management drafts.
            event.stop_event()
            return
        from .content_rules import flood_category

        if await Main._recall_gate(self, event):
            return
        worker = getattr(self, "flood_runtime", None)
        poller = getattr(self, "flood_poller", None)
        if (
            not command
            and not event.is_admin()
            and worker is not None
            and isinstance(poller, asyncio.Task)
            and not poller.done()
            and await worker.handoff(
                event.platform,
                event.get_group_id(),
                str(event.message_obj.message_id),
                payload,
            )
        ):
            event.set_extra("_component_claimed", True)
            event.stop_event()
            return
        flood = ""
        if (
            not event.is_private_chat()
            and not event.is_admin()
            and getattr(event.platform, "config", {})
            .get("moderation", {})
            .get("automation_enabled")
        ):
            flood = flood_category(
                event.platform,
                event.get_group_id(),
                event.message_obj.message_id,
                payload,
            )
        if flood:
            if await handle(
                event.platform,
                event.get_group_id(),
                event.message_obj.message_id,
                payload,
                assessment={
                    "decision": "violation",
                    "category": flood,
                    "message_id": str(event.message_obj.message_id),
                },
            ):
                event.stop_event()
                return
        if payload.get("kind") in GROUP_NON_TEXT_KINDS:
            if not event.is_private_chat() and not event.is_admin():
                await handle(
                    event.platform,
                    event.get_group_id(),
                    event.message_obj.message_id,
                    payload,
                    media_runtime=getattr(self, "media_moderation", None),
                )
            event.set_extra("_component_claimed", True)
            event.stop_event()
            return
        if command and event.get_extra("wsl_test_scope") != "group_rules":
            config = event.platform.config
            replies = config.get("reply_groups", {}).get(event.get_group_id(), True)
            if not event.is_private_chat():
                from astrbot.core.platform.sources.wangshangliao.event import (
                    managed_group_control,
                )

                replies = replies or bool(
                    managed_group_control(event.platform, event.get_group_id(), payload)
                )
            if not config.get("enable", True) or not replies:
                record_event(event, "dispatch_gate", "reply_disabled")
                event.stop_event()
                return
            event.set_extra("wsl_plain_command", True)
            from .activities import prepare_command_recall

            await prepare_command_recall(event, command)
            await self.moderation_command(event, command)
            return
        handlers = event.get_extra("activated_handlers") or []
        params = event.get_extra("handlers_parsed_params") or {}
        if event.is_admin():
            for handler in handlers:
                callback = getattr(handler.handler, "__func__", handler.handler)
                if callback is Main.moderation_command:
                    command = params.get(handler.handler_full_name, {}).get(
                        "command", ""
                    )
                    action = command.strip().split(" ", 1)[0]
                    if action in {
                        "禁言",
                        "解禁",
                        "踢出",
                        "公告",
                        "全员禁言",
                        "解除全员禁言",
                    }:
                        return
        if (
            is_managed_account(event.get_sender_id())
            and event.get_extra("wsl_test_scope") != "group_rules"
        ):
            return
        if await handle(
            event.platform, event.get_group_id(), event.message_obj.message_id, payload
        ):
            event.stop_event()
