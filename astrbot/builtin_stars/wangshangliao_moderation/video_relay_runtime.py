"""Group-scoped keyword requests and local video housekeeping."""

import asyncio
import logging
import re
import shutil
import sqlite3
import time
from collections import deque

from astrbot.core.platform.sources.wangshangliao.database import (
    AsyncDatabase,
    account_guard,
)
from astrbot.core.platform.sources.wangshangliao.event import is_managed_account
from astrbot.core.platform.sources.wangshangliao.storage import instance_dir
from astrbot.core.platform.sources.wangshangliao.wire import ProtocolError

from .settings import business_revision
from .video_relay import database, saved_config
from .video_relay_delivery import (
    CANDIDATE_SKIP_ERRORS,
    VIDEO_DATABASE_BUSY,
    delivery_control,
    expire_previews,
    recover_buffer,
    refresh_native_evidence,
)

RECONNECT_ERROR = "video_transport_reconnecting"
AUTHORITY_RETRY_ERRORS = {
    "video_authority_rejected",
    "business_native_permission",
    "video_permission_timeout",
}
AUTHORITY_RETRY_SECONDS = 300
logger = logging.getLogger(__name__)
TRIGGER_COOLDOWN_SECONDS = 10
BUFFER_TARGET = 5
CACHE_LIMIT = 30_000_000_000


def _error_site(exc):
    tb = exc.__traceback__
    if tb is None:
        return "unknown"
    while tb.tb_next:
        tb = tb.tb_next
    return f"{tb.tb_frame.f_code.co_name}:{tb.tb_lineno}"


class VideoRelayRuntime:
    """Dispatch requests independently of message processing."""

    def __init__(self, plugin):
        self.plugin = plugin
        self.active = False
        self.tasks = {}
        self.trigger_tasks = {}
        self.trigger_last = {}
        self.trigger_cache = {}
        self.requests = {}
        self.buffer = {}
        self.retry_after = {}
        self.prepare_lock = asyncio.Lock()
        self.demand_lock = asyncio.Lock()
        self.group_locks = {}
        self.send_locks = {}
        self.last_request = {}
        self.refill_failures = {}
        self.recovered = set()

    async def trigger(self, event):
        """Schedule one keyword-triggered video without waiting on message IO.

        Args:
            event: Fresh authenticated native group message.

        Returns:
            Whether this event matched a configured trigger keyword.
        """
        if event.is_private_chat() or not self.active:
            return False
        payload = event.get_extra("wangshangliao_payload") or {}
        if payload.get("kind", "text") != "text":
            return False
        identity = getattr(event, "actor_identity", None)
        account = str(event.platform.account)
        group = str(event.get_group_id())
        if (
            identity is None
            or identity.account != account
            or identity.claimed_uid != str(event.get_sender_id())
            or not group
            or event.platform.connection_state != "online"
            or not event.platform.config.get("enable", True)
            or group not in event.platform.config.get("enabled_groups", [])
            or is_managed_account(identity.claimed_uid)
        ):
            return False
        service = getattr(self.plugin, "open_service", None)
        if service is None or not service.active:
            return False
        tenant = service.tenants.get((account, group), {})
        if (
            not tenant.get("active")
            or not tenant.get("present")
            or tenant.get("paused")
            or group in service.retired_groups
            or service.settings.get("paused")
            or service.capacity_paused
            or (account, group) in service.suspended_groups
            or service.membership_receiving.get((account, group))
            or service.reconciling_groups.get((account, group))
        ):
            return False
        bot_id = event.platform.meta().id
        path = instance_dir(bot_id) / "video-relay-control.sqlite3"
        if not event.message_str or len(event.message_str.strip()) > 32:
            return False
        key = (bot_id, account, group)
        cached = self.trigger_cache.get(key)
        if (
            cached
            and time.monotonic() < cached[0]
            and event.message_str.strip().casefold() not in cached[1]
        ):
            return False
        if not path.exists():
            return False
        try:
            async with AsyncDatabase(
                lambda: database(path), guard=account_guard(event.platform)
            ) as db:
                row = await db.fetchone(
                    "SELECT version,config FROM relay_configs WHERE account=? AND group_id=?",
                    (account, group),
                )
            config = saved_config(row["config"]) if row else None
        except (OSError, sqlite3.Error, ValueError, ProtocolError):
            return False
        terms = (
            {term.casefold() for term in config.trigger_keywords}
            if config and config.trigger_enabled
            else set()
        )
        self.trigger_cache[key] = (time.monotonic() + 2, terms)
        if (
            config is None
            or not config.cms_url
            or not config.trigger_enabled
            or event.message_str.strip().casefold() not in terms
        ):
            return False
        key = (bot_id, group)
        queue = self.requests.setdefault(key, deque(maxlen=12))
        now = time.monotonic()
        sender = str(event.get_sender_id())
        if any(item[0] == sender for item in queue) or len(queue) >= queue.maxlen:
            return True
        if (
            self.trigger_last.get(key, ("", 0))[0] == sender
            and now - self.trigger_last[key][1] < TRIGGER_COOLDOWN_SECONDS
        ):
            return True
        self.trigger_last[key] = (sender, now)
        self.last_request[key] = now
        queue.append(
            (sender, now, {"account": account, "group_id": group, **dict(row)})
        )
        if key not in self.trigger_tasks:
            self.trigger_tasks[key] = asyncio.create_task(
                self._drain(key, event.platform, path)
            )
        return True

    async def _drain(self, key, adapter, path):
        queue = self.requests[key]
        try:
            while queue and self.active:
                sender, created, row = queue[0]
                if time.monotonic() - created < 900:
                    await self._deliver_trigger(adapter, path, row)
                queue.popleft()
        finally:
            self.trigger_tasks.pop(key, None)
            self.requests.pop(key, None)

    @staticmethod
    def _room(path):
        root = path.parent.parent
        used = sum(
            f.stat().st_size
            for f in root.glob("*/video-relay-cache/**/*")
            if f.is_file() and not f.is_symlink()
        )
        # Allow for source, remux, encoded parts and temporary staging files.
        reserve = 4 * 1024**3
        return (
            used + reserve <= CACHE_LIMIT
            and shutil.disk_usage(path.parent).free > reserve + 2 * 1024**3
        )

    @staticmethod
    def _refill_priority(stock, requested, last_attempt, now):
        # Give active groups one spare, then rotate through all eligible groups.
        active = requested is not None and now - requested < 300
        return (stock > 0, stock - int(active and stock < 2), last_attempt)

    async def _refill(self, adapter, path, row):
        try:
            lock = self.group_locks.setdefault(
                (adapter.meta().id, row["group_id"]), asyncio.Lock()
            )
            async with self.prepare_lock, lock:
                if not self.active or not await asyncio.to_thread(self._room, path):
                    return
                key = (
                    adapter.meta().id,
                    row["group_id"],
                    row["version"],
                    business_revision(adapter.config),
                )
                try:
                    ready = await self._deliver_trigger(
                        adapter, path, row, prefetch=True
                    )
                except Exception as exc:
                    logger.warning(
                        f"WSL video refill failed: group={row['group_id']} exception={type(exc).__name__} site={_error_site(exc)}"
                    )
                    ready = False
                if not ready:
                    attempts = min(4, self.refill_failures.get(key, 0) + 1)
                    self.refill_failures[key] = attempts
                    self.retry_after[key] = time.monotonic() + 15 * 2 ** (attempts - 1)
                else:
                    self.refill_failures.pop(key, None)
        except OSError:
            logger.warning("Video cache size check failed")

    async def _schedule_refill(self, adapter, path):
        bot_id = adapter.meta().id
        if (
            not self.active
            or adapter.connection_state != "online"
            or self.prepare_lock.locked()
        ):
            return
        async with AsyncDatabase(lambda: database(path), write=True) as db:
            rows = await db.fetchall(
                "SELECT account,group_id,version,config FROM relay_configs WHERE account=? ORDER BY group_id",
                (str(adapter.account),),
            )
            await db.execute(
                "UPDATE relay_video_jobs SET state='expired',token_digest='' WHERE account=? AND actor LIKE 'video-buffer:%' AND state='prepared' AND NOT EXISTS (SELECT 1 FROM relay_configs c WHERE c.account=relay_video_jobs.account AND c.group_id=relay_video_jobs.group_id AND c.version=relay_video_jobs.version)",
                (str(adapter.account),),
            )
        choices = []
        for row in rows:
            group = row["group_id"]
            if (bot_id, group) in self.requests or group not in adapter.config.get(
                "enabled_groups", []
            ):
                continue
            try:
                config = saved_config(row["config"])
            except (ValueError, TypeError, ProtocolError) as exc:
                logger.warning(
                    f"WSL video refill skipped invalid config: group={group} version={row['version']} exception={type(exc).__name__}"
                )
                continue
            if not config.trigger_enabled or not config.cms_url:
                continue
            key = (bot_id, group, row["version"], business_revision(adapter.config))
            ready = self.buffer.get(key, deque())
            while ready and ready[0]["expires_at"] <= time.time() + 10:
                ready.popleft()
            if (
                len(ready) < BUFFER_TARGET
                and self.retry_after.get(key, 0) <= time.monotonic()
            ):
                priority = self._refill_priority(
                    len(ready),
                    self.last_request.get((bot_id, group)),
                    self.retry_after.get(key, 0),
                    time.monotonic(),
                )
                choices.append((priority, key, dict(row)))
        if choices:
            _, key, row = min(choices, key=lambda candidate: candidate[0])
            self.retry_after[key] = time.monotonic() + 90
            self.tasks[bot_id] = asyncio.create_task(self._refill(adapter, path, row))

    async def _deliver_trigger(self, adapter, path, row, *, prefetch=False):
        """Prepare and publish one keyword-triggered video through guarded delivery."""
        bot_id, group = adapter.meta().id, row["group_id"]
        account = str(adapter.account)
        revision = business_revision(adapter.config)
        guard_base = account_guard(adapter)
        service = getattr(self.plugin, "open_service", None)
        if service is None or not service.active:
            return

        def guard():
            guard_base()
            if (
                not self.active
                or not self.plugin.dashboard_page.active
                or adapter
                not in tuple(self.plugin.context.platform_manager.platform_insts)
                or str(adapter.account) != account
                or adapter.meta().id != bot_id
                or not adapter.config.get("enable", True)
                or group not in adapter.config.get("enabled_groups", [])
                or business_revision(adapter.config) != revision
            ):
                raise ProtocolError("video_trigger_revoked")
            if adapter.connection_state != "online":
                raise ProtocolError(RECONNECT_ERROR)

        try:
            guard()
            rules = service.rule_replies
            async with asyncio.timeout(15):
                await refresh_native_evidence(service, adapter, group, guard)
            rule = await asyncio.to_thread(rules.read, account, group)
            if not rule.get("version"):
                raise ProtocolError("video_rules_unsaved")

            async def posting_guard():
                guard()
                await asyncio.to_thread(rules.send_guard, adapter, rule, posting=True)
                guard()

            body = {
                "operation": "preview_video",
                "version": row["version"],
                "revision": revision,
            }
            key = (bot_id, group, row["version"], revision)
            ready = self.buffer.setdefault(key, deque())
            actor = "video-buffer:" + bot_id

            async def prepare():
                guard()
                return await delivery_control(
                    path,
                    adapter,
                    group,
                    actor,
                    revision,
                    body,
                    guard,
                    posting_guard,
                    refresh_authority=lambda: refresh_native_evidence(
                        service, adapter, group, guard
                    ),
                )

            if prefetch:
                if len(ready) < BUFFER_TARGET:
                    ready.append(await prepare())
                    self.retry_after[key] = time.monotonic()
                return True
            while ready and ready[0]["expires_at"] <= time.time() + 5:
                ready.popleft()
            if ready:
                preview = ready.popleft()
            else:
                lock = self.group_locks.setdefault((bot_id, group), asyncio.Lock())
                async with lock, self.demand_lock:
                    while ready and ready[0]["expires_at"] <= time.time() + 5:
                        ready.popleft()
                    if ready:
                        preview = ready.popleft()
                    elif await asyncio.to_thread(self._room, path):
                        preview = await prepare()
                    else:
                        raise ProtocolError("video_disk_space")
            async with self.send_locks.setdefault(account, asyncio.Lock()):
                await delivery_control(
                    path,
                    adapter,
                    group,
                    actor,
                    revision,
                    {**body, "operation": "send_video", "token": preview["token"]},
                    guard,
                    posting_guard,
                    refresh_authority=lambda: refresh_native_evidence(
                        service, adapter, group, guard
                    ),
                )
        except asyncio.CancelledError:
            raise
        except Exception as cause:
            value = getattr(cause, "data", None)
            value = value.get("code", "") if isinstance(value, dict) else str(cause)
            if not isinstance(value, str) or not re.fullmatch(r"[a-z_]{1,64}", value):
                value = type(cause).__name__
            logger.info(
                f"WSL video trigger failed: account={account} group={group} error={value} site={_error_site(cause)}"
            )

    async def tick(self):
        """Recover stale jobs and clean up previews without initiating delivery."""
        for bot_id, task in tuple(self.tasks.items()):
            if task.done():
                self.tasks.pop(bot_id, None)
                if not task.cancelled():
                    failure = task.exception()
                    if failure is not None:
                        logger.error(
                            f"WSL video relay delivery task ended; exception={type(failure).__name__} site={_error_site(failure)}"
                        )
        for adapter in tuple(self.plugin.context.platform_manager.platform_insts):
            if adapter.meta().name != "wangshangliao":
                continue
            bot_id = adapter.meta().id
            path = instance_dir(bot_id) / "video-relay-control.sqlite3"
            if (
                bot_id in self.tasks
                or (
                    bot_id not in self.recovered
                    and any(k[0] == bot_id for k in self.trigger_tasks)
                )
                or not path.exists()
            ):
                continue
            await expire_previews(path)
            if bot_id not in self.recovered:
                async with AsyncDatabase(lambda: database(path), write=True) as db:
                    await db.execute(
                        "UPDATE relay_video_jobs SET state='expired',"
                        "token_digest='',updated=? WHERE account=? AND "
                        "state='preparing'",
                        (time.time(), str(adapter.account)),
                    )
                    restored = await recover_buffer(
                        db,
                        str(adapter.account),
                        bot_id,
                        business_revision(adapter.config),
                        adapter.config.get("enabled_groups", []),
                    )
                    await db.execute(
                        "UPDATE relay_schedules SET state='blocked',error='process_interrupted' "
                        "WHERE state='running'"
                    )
                    await db.execute(
                        "UPDATE relay_schedules SET state='stopped',error='' WHERE account=? AND state='scheduled'",
                        (str(adapter.account),),
                    )
                for key, preview in restored:
                    self.buffer.setdefault(key, deque()).append(preview)
                self.recovered.add(bot_id)
            async with AsyncDatabase(lambda: database(path), write=True) as db:
                # Publication keys outlive recent job details and local video bytes.
                await db.execute(
                    "DELETE FROM relay_video_jobs WHERE id IN (SELECT id FROM relay_video_jobs "
                    "WHERE cleanup_state='deleted' AND (updated<? OR id NOT IN "
                    "(SELECT id FROM relay_video_jobs ORDER BY created DESC LIMIT 2048)) AND state NOT IN "
                    "('preparing','prepared','uploading','sending') LIMIT 128)",
                    (time.time() - 7 * 86400,),
                )

            await self._schedule_refill(adapter, path)

    async def deliver(self, adapter, path, row):
        """Prepare and publish one scheduled item through the same durable controls.

        Args:
            adapter: Existing native platform instance.
            path: Private per-instance video database.
            row: Claimed schedule and frozen CMS configuration.
        """
        bot_id, account, group = (
            adapter.meta().id,
            str(adapter.account),
            row["group_id"],
        )
        revision = business_revision(adapter.config)
        native_guard = account_guard(adapter)
        service = getattr(self.plugin, "open_service", None)
        state, error = "scheduled", ""
        preview = None
        config = saved_config(row["config"])
        retry_delay = 5 if config.follow_group_id else config.interval_minutes * 60
        attempt_started = time.time()

        def guard():
            native_guard()
            if (
                not self.active
                or not self.plugin.dashboard_page.active
                or not any(
                    current is adapter
                    for current in self.plugin.context.platform_manager.platform_insts
                )
                or str(adapter.account) != account
                or adapter.meta().id != bot_id
                or not adapter.config.get("enable", True)
                or group not in adapter.config.get("enabled_groups", [])
                or config.follow_group_id
                and config.follow_group_id
                not in adapter.config.get("enabled_groups", [])
                or business_revision(adapter.config) != revision
            ):
                raise ProtocolError("video_schedule_revoked")
            connection_state = adapter.connection_state
            if connection_state in {"reconnecting", "rate_limited"}:
                raise ProtocolError(RECONNECT_ERROR)
            if connection_state != "online":
                raise ProtocolError("video_schedule_revoked")

        try:
            guard()
            if service is None or not service.active:
                raise ProtocolError("video_service_inactive")
            rules = service.rule_replies
            try:
                async with asyncio.timeout(15):
                    await refresh_native_evidence(service, adapter, group, guard)
            except TimeoutError:
                raise ProtocolError("video_permission_timeout") from None
            rule = await asyncio.to_thread(rules.read, account, group)
            if not rule.get("version"):
                raise ProtocolError("video_rules_unsaved")

            async def posting_guard():
                guard()
                await asyncio.to_thread(rules.send_guard, adapter, rule, posting=True)
                guard()

            body = {
                "operation": "preview_video",
                "version": row["version"],
                "revision": revision,
            }
            preview = await delivery_control(
                path,
                adapter,
                group,
                "cms-schedule:" + bot_id,
                revision,
                body,
                guard,
                posting_guard,
                refresh_authority=lambda: refresh_native_evidence(
                    service, adapter, group, guard
                ),
            )
            result = await delivery_control(
                path,
                adapter,
                group,
                "cms-schedule:" + bot_id,
                revision,
                {**body, "operation": "send_video", "token": preview["token"]},
                guard,
                posting_guard,
                refresh_authority=lambda: refresh_native_evidence(
                    service, adapter, group, guard
                ),
            )
            if result["state"] != "accepted":
                reason = result.get("error") or result["state"]
                state, error = "blocked", reason
                if (
                    reason in AUTHORITY_RETRY_ERRORS
                    and result.get("send_started") is False
                    and result["state"] in {"failed", "not_sent"}
                ):
                    state = "scheduled"
                    retry_delay = max(retry_delay, AUTHORITY_RETRY_SECONDS)
                if (
                    result.get("send_started") is False
                    and result["state"] in {"unknown", "not_sent"}
                    and (
                        reason
                        in {
                            "video_readback_failed",
                            "video_readback_mismatch",
                            "video_route_unavailable",
                        }
                        or (reason == RECONNECT_ERROR and result["state"] == "not_sent")
                    )
                    and result.get("id") == preview["id"]
                ):
                    async with AsyncDatabase(lambda: database(path)) as db:
                        job = await db.fetchone(
                            "SELECT state,error FROM relay_video_jobs WHERE id=? "
                            "AND account=? AND group_id=? AND version=? AND actor=? "
                            "AND cleanup_state='deleted'",
                            (
                                preview["id"],
                                account,
                                group,
                                row["version"],
                                "cms-schedule:" + bot_id,
                            ),
                        )
                    if job and (job["state"], job["error"]) == (
                        result["state"],
                        reason,
                    ):
                        # Keep the publication fence and allow a different future
                        # item when the native group send was never called.
                        state = "scheduled"
        except asyncio.CancelledError:
            state, error = "blocked", "process_interrupted"
            raise
        except Exception as cause:
            value = getattr(cause, "data", None)
            value = value.get("code", "") if isinstance(value, dict) else str(cause)
            if isinstance(cause, sqlite3.OperationalError) and getattr(
                cause, "sqlite_errorcode", 0
            ) & 255 in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                value = VIDEO_DATABASE_BUSY
                if preview is not None:
                    state, error = "blocked", value
                    return
            error = (
                value
                if re.fullmatch(r"[a-z_]{1,64}", value)
                else "video_cms_unavailable"
            )
            if error == RECONNECT_ERROR:
                # Delivery raises for unsubmitted work and returns a durable
                # outcome for submitted work. The next tick still requires an
                # online adapter and the next round rechecks all send authority.
                state = "scheduled"
                retry_delay = min(retry_delay, 30)
            elif error in AUTHORITY_RETRY_ERRORS:
                # Permission refresh failures happen before candidate selection.
                # Retry them slowly; the complete posting guard still runs first.
                state = "scheduled"
                retry_delay = max(retry_delay, AUTHORITY_RETRY_SECONDS)
            elif error in CANDIDATE_SKIP_ERRORS | {
                "video_cms_unavailable",
                "video_already_published",
                "video_prepare_timeout",
                "video_pagination_invalid",
                "video_operation_failed",
                "video_compression_busy",
                "video_compression_timeout",
                "video_route_unavailable",
                VIDEO_DATABASE_BUSY,
            }:
                state = "scheduled"
                if (
                    preview is None
                    and not config.follow_group_id
                    and error
                    in {
                        "video_duration_limit",
                        "video_source_size_limit",
                        "video_size_limit",
                        "video_format_unsupported",
                        "video_manifest_invalid",
                        "video_manifest_id_invalid",
                        "video_manifest_structure_invalid",
                        "video_compression_size_limit",
                        "video_compression_timeout",
                        "video_prepare_timeout",
                        "video_cms_unavailable",
                        VIDEO_DATABASE_BUSY,
                    }
                ):
                    async with AsyncDatabase(lambda: database(path)) as db:
                        failed = await db.fetchone(
                            "SELECT 1 FROM relay_video_jobs j WHERE j.account=? "
                            "AND j.group_id=? AND j.version=? AND j.actor=? "
                            "AND j.created>=? AND j.state='failed' AND j.error=? "
                            "AND j.cleanup_state='deleted' AND COALESCE(j.asset,'')='' "
                            "AND NOT EXISTS(SELECT 1 FROM relay_publications p "
                            "WHERE p.job=j.id) LIMIT 1",
                            (
                                account,
                                group,
                                row["version"],
                                "cms-schedule:" + bot_id,
                                attempt_started,
                                error,
                            ),
                        )
                        if failed and error == "video_cms_unavailable":
                            failed = await db.fetchone(
                                "SELECT 1 FROM relay_scan_cursors WHERE account=? "
                                "AND group_id=? AND source=? AND version=? "
                                "AND category_id=? AND updated>=?",
                                (
                                    account,
                                    group,
                                    config.cms_url,
                                    row["version"],
                                    config.category_id,
                                    attempt_started,
                                ),
                            )
                    if failed:
                        # Proven unsubmitted selection failures do not consume a
                        # publication interval. Keep one scan per minute using
                        # the same cursor, cooldowns and work/resource bounds.
                        retry_delay = min(retry_delay, 60)
            else:
                state = "blocked"
        finally:
            next_at = time.time() + retry_delay
            for attempt in range(3):
                try:
                    async with AsyncDatabase(lambda: database(path), write=True) as db:
                        if preview is not None:
                            # Release a still-unsubmitted preview in the same
                            # transaction as the completed schedule claim.
                            await db.execute(
                                "UPDATE relay_video_jobs SET expires=0 WHERE id=? "
                                "AND state='prepared'",
                                (preview["id"],),
                            )
                        await db.execute(
                            "UPDATE relay_schedules SET state=?,error=?,next_at=? WHERE "
                            "account=? AND group_id=? AND version=? AND state='running'",
                            (state, error, next_at, account, group, row["version"]),
                        )
                    break
                except sqlite3.OperationalError as cause:
                    if attempt == 2 or getattr(
                        cause, "sqlite_errorcode", 0
                    ) & 255 not in {
                        sqlite3.SQLITE_BUSY,
                        sqlite3.SQLITE_LOCKED,
                    }:
                        raise
                    # Retry only the SQLite bookkeeping, never the send.
                    await asyncio.sleep(0.25 * (attempt + 1))
            if preview is not None:
                await expire_previews(path)

    async def run(self):
        """Expire unused previews without starting scheduled delivery."""
        self.active = True
        while self.active:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                value = getattr(error, "data", None)
                value = value.get("code", "") if isinstance(value, dict) else ""
                if not isinstance(value, str) or not re.fullmatch(
                    r"[a-z_]{1,64}", value
                ):
                    value = type(error).__name__
                logger.error(
                    f"WSL video relay poll failed; exception={type(error).__name__} code={value} site={_error_site(error)}"
                )
            await asyncio.sleep(10)

    async def close(self):
        """Fence pending actions and await cleanup of this runtime's workers."""
        self.active = False
        tasks = list(self.tasks.values()) + list(self.trigger_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()
        self.trigger_tasks.clear()
        self.buffer.clear()
        self.requests.clear()
        self.retry_after.clear()
        self.refill_failures.clear()
        self.last_request.clear()
        self.send_locks.clear()
        self.group_locks.clear()
        self.trigger_cache.clear()
        self.trigger_last.clear()
