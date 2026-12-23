"""Fixed moderation operations for explicit human requests, not AI tools."""

import asyncio
import hashlib
import inspect
import json
import sqlite3
import time
from collections.abc import Awaitable, Callable

from .blacklist import BLACKLIST_MUTE_MINUTES, BlacklistIntent, authorize_intent
from .business import BusinessClient, BusinessError
from .database import AsyncDatabase
from .diagnostics import Diagnostics, failure_evidence
from .directory import member_card, member_directory
from .event import is_managed_account
from .policy import (
    DELEGATED_MUTE_MAX_MINUTES,
    validate_delegated_mute,
)
from .storage import instance_dir
from .wire import ProtocolError


def operation_database(instance):
    """Open the existing action ledger on its owning worker.

    Args:
        instance: Saved platform instance ID.

    Returns:
        SQLite connection with additive schema initialization.
    """
    root = instance_dir(instance)
    root.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(root / "moderation.sqlite3")
    db.execute(
        "CREATE TABLE IF NOT EXISTS operations "
        "(id TEXT PRIMARY KEY, digest TEXT NOT NULL, result TEXT NOT NULL)"
    )
    return db


async def execute(
    client: BusinessClient,
    instance: str,
    account: str,
    operation: str,
    action: str,
    group: int,
    member: int = 0,
    text: str = "",
    *,
    minutes: int = 1,
    authorize: Callable[[], Awaitable[None] | None] | None = None,
    expected_card: str | None = None,
    expected_nim: str | None = None,
    blacklist_intent: BlacklistIntent | None = None,
    blacklist_fixture=None,
    rule_fixture=None,
    submission_guard: Callable[[], None] | None = None,
    blacklist_command_check: Callable[[dict], Awaitable[None]] | None = None,
    raid_intent=None,
    delegated_mute: bool = False,
    delegated_members: Callable[..., Awaitable[dict]] | None = None,
) -> dict:
    """Execute a human-confirmed action once and retain ambiguous outcomes.

    Args:
        client: Authenticated business client.
        instance: Saved bot instance ID.
        account: Expected business account ID.
        operation: Stable operation ID; reuse it when querying a previous attempt.
        action: Fixed moderation action name.
        group: Positive business group ID.
        member: Member ID for member actions.
        text: Announcement content or new group card.
        minutes: Mute duration; one day normally, three days for explicit delegation.
        expected_card: Exact previewed group card, required for rename.
        expected_nim: Frozen transport identity for automatic mutes or rename.
        authorize: Revalidate current local authorization after remote lookups.
        blacklist_intent: Stored canonical-join capability, not a callback grant.
        submission_guard: Synchronous adapter generation fence after the last DB wait.
        blacklist_command_check: Verify the direct command using the final native roster.
        raid_intent: Exact stored short-mute capability with independent native checks.
        delegated_mute: Trusted callback-backed mute-only delegation, never a prefix grant.
        delegated_members: Adapter reader for preliminary checks only.

    Returns:
        Persisted operation result, without authentication material.

    Raises:
        ProtocolError: If identity, role, arguments or operation ID conflict.
    """
    if not operation or len(operation) > 128 or type(group) is not int or group <= 0:
        raise ProtocolError("moderation_arguments")
    validate_delegated_mute(
        operation, action, minutes, delegated_mute, expected_nim, authorize
    )
    if delegated_mute and (blacklist_intent is not None or raid_intent is not None):
        raise ProtocolError("delegated_mute_authority_invalid")
    raid_action = operation.startswith("raid/") or raid_intent is not None
    if raid_action:
        from .raid import authorize_raid

        if not callable(authorize):
            raise ProtocolError("raid_authorization_required")
        await asyncio.to_thread(
            authorize_raid,
            instance,
            raid_intent,
            account,
            operation,
            action,
            group,
            member,
            minutes,
        )
        if expected_nim != raid_intent.peer:
            raise ProtocolError("raid_identity_changed")
    if str(client.fields[3]) != account:
        raise ProtocolError("moderation_identity")
    blacklist_action = (
        operation.startswith("blacklist/") or blacklist_intent is not None
    )
    blacklist_command = (
        type(blacklist_intent) is BlacklistIntent
        and blacklist_intent.trigger == "command"
    )
    if (
        blacklist_command
        and (
            not callable(blacklist_command_check)
            or not callable(submission_guard)
            or not callable(authorize)
        )
        or not blacklist_command
        and blacklist_command_check is not None
    ):
        raise ProtocolError("blacklist_command_authority_required")
    progressive_mute = action == "mute" and operation.startswith(
        ("progressive/", "flood/")
    )
    numeric_mute = (
        action == "mute"
        and operation.startswith("numeric/")
        and callable(authorize)
        and minutes == 1
    )

    async def managed_protected():
        if not is_managed_account(str(member)):
            return False
        if rule_fixture is not None:
            from .test_rules import FloodFixture

            if (
                type(rule_fixture) is not FloodFixture
                or rule_fixture.window.receiver.business is not client
                or rule_fixture.window.receiver.config["id"] != instance
                or str(rule_fixture.window.receiver.account) != account
            ):
                return True
            rule_fixture.check(
                rule_fixture.window.receiver,
                str(group),
                str(member),
                operation,
                action,
                minutes,
            )
            return False
        from .blacklist import protected_target
        from .test_blacklist import BlacklistFixture

        if (
            type(blacklist_fixture) is not BlacklistFixture
            or not (blacklist_action or action == "unmute")
            or blacklist_fixture.receiver.business is not client
            or blacklist_fixture.receiver.config["id"] != instance
            or str(blacklist_fixture.receiver.account) != account
        ):
            return True
        return await asyncio.to_thread(
            protected_target,
            blacklist_fixture.receiver,
            str(group),
            str(member),
            expected_nim,
            fixture=blacklist_fixture,
            intent=blacklist_intent,
        )

    if blacklist_action:
        await asyncio.to_thread(
            authorize_intent,
            instance,
            account,
            operation,
            action,
            group,
            member,
            minutes,
            blacklist_intent,
        )
        if expected_nim != blacklist_intent.peer:
            raise ProtocolError("blacklist_identity_required")
    if action == "mute" and (
        type(minutes) is not int
        or not (
            1 <= minutes <= 1440
            or blacklist_action
            and 1 <= minutes <= BLACKLIST_MUTE_MINUTES
            or delegated_mute
            and 1 <= minutes <= DELEGATED_MUTE_MAX_MINUTES
        )
    ):
        raise ProtocolError("moderation_minutes")
    routes = {
        "cleanup": ("/v1/group/remove-group-member", {"groupMemberIds": [member]}),
        "rename": ("/v1/group/set-member-nickname", {"userId": member, "nick": text}),
        "kick": ("/v1/group/remove-group-member", {"groupMemberIds": [member]}),
        "mute": ("/v1/group/set-member-mute", {"userId": member, "min": minutes}),
        "unmute": ("/v1/group/member-mute-cancel", {"userId": member}),
        "mute_all": ("/v1/group/set-group-mute", {"muteMode": "MUTE_MEMBER"}),
        "unmute_all": ("/v1/group/set-group-mute", {"muteMode": "MUTE_NO"}),
        "announce": (
            "/v1/group/add-notice",
            {"noticeContent": text, "noticeMode": "COMMON_NOTICE"},
        ),
    }
    if action not in routes or (
        action in {"mute", "unmute", "kick", "rename", "cleanup"}
        and (type(member) is not int or member <= 0)
    ):
        raise ProtocolError("moderation_arguments")
    if action == "announce" and (not text.strip() or len(text) > 2000):
        raise ProtocolError("moderation_arguments")
    if action == "rename" and (
        not text.strip()
        or len(text.encode()) > 256
        or expected_card is None
        or not expected_nim
        or str(member) == account
        or is_managed_account(str(member))
    ):
        raise ProtocolError("moderation_target")
    route, params = routes[action]
    params = {"groupId": group, **params}
    digest = hashlib.sha256(
        json.dumps(
            [account, route, params, expected_card, expected_nim], sort_keys=True
        ).encode()
    ).hexdigest()
    async with AsyncDatabase(lambda: operation_database(instance)) as db:
        row = await db.fetchone(
            "SELECT digest,result FROM operations WHERE id=?", (operation,)
        )
        if row:
            if row[0] != digest:
                raise ProtocolError("moderation_operation_conflict")
            return json.loads(row[1])
    if not blacklist_command:
        groups = await client.request("/v1/group/get-group-list", {"v": "0"})
        target = next(
            (
                g
                for g in groups.get("owner", []) + groups.get("member", [])
                if str(g.get("groupId")) == str(group)
            ),
            None,
        )
        role = (target or {}).get("me", {}).get("role")
        if role not in {"GROUP_ROLE_OWNER", "GROUP_ROLE_ADMIN"}:
            raise ProtocolError("moderation_permission")
    if not blacklist_command and action in {
        "mute",
        "unmute",
        "kick",
        "rename",
        "cleanup",
    }:
        # A delegate just resolved the mention. Only the intermediate check
        # may reuse that snapshot; HTTP authorization still reads live state.
        if (
            delegated_mute
            and delegated_members is not None
            and isinstance(client, BusinessClient)
        ):
            page = await delegated_members(str(group), max_age=1)
        else:
            page = await member_directory(client, str(group))
        matches = [
            m
            for m in page.get("groupMemberInfo", [])
            if str(m.get("userId")) == str(member)
        ]
        if (
            page.get("complete")
            and not matches
            and str(member) != account
            and (action == "cleanup" or not await managed_protected())
        ):
            raise ProtocolError(
                "blacklist_member_unavailable"
                if blacklist_action
                else "moderation_member_absent"
            )
        if (
            (
                blacklist_action
                or blacklist_fixture is not None
                or rule_fixture is not None
                or raid_action
                or delegated_mute
                or progressive_mute
                or numeric_mute
            )
            and not page.get("complete")
            or len(matches) != 1
            or str(member) == account
            or action != "cleanup"
            and await managed_protected()
            or (
                blacklist_action
                or rule_fixture is not None
                or raid_action
                or delegated_mute
                or progressive_mute
                or numeric_mute
            )
            and str(matches[0].get("nimId")) != expected_nim
            or matches[0].get("groupRole") != "GROUP_ROLE_MEMBER"
            or not matches[0].get("nimId")
        ):
            raise ProtocolError("moderation_target")
        if action == "cleanup" and (
            matches[0].get("accountState")
            not in {"ACCOUNT_STATE_BAN", "ACCOUNT_STATUS_CANCELLED"}
            or str(matches[0]["nimId"]) != expected_nim
            or str(member) == account
            or is_managed_account(str(member))
        ):
            raise ProtocolError("cleanup_target_changed")
        if (
            action == "kick"
            and operation.startswith("automatic-kick/")
            and (not expected_nim or str(matches[0]["nimId"]) != expected_nim)
        ):
            raise ProtocolError("automatic_kick_identity")
        if action == "rename" and matches[0].get("accountState") in {
            "ACCOUNT_STATE_BAN",
            "ACCOUNT_STATUS_CANCELLED",
        }:
            raise ProtocolError("card_account_unavailable")
        if action == "rename" and (
            str(matches[0]["nimId"]) != expected_nim
            or member_card(matches[0]) != expected_card
        ):
            raise ProtocolError("card_preview_stale")
    if authorize is not None:
        validation = authorize()
        if inspect.isawaitable(validation):
            await validation
    native_authorize = authorize
    if (
        blacklist_action
        or blacklist_fixture is not None
        or rule_fixture is not None
        or raid_action
    ):

        async def native_authorize():
            # This callback also runs under BusinessClient's reentrant HTTP lock.
            # Lookup requests do not carry this callback, so they cannot recurse.
            if authorize is not None and not raid_action:
                validation = authorize()
                if inspect.isawaitable(validation):
                    await validation
            groups = await client.request("/v1/group/get-group-list", {"v": "0"})
            group_matches = [
                g
                for g in groups.get("owner", []) + groups.get("member", [])
                if str(g.get("groupId")) == str(group)
            ]
            if blacklist_command and (
                len(group_matches) != 1
                or group_matches[0].get("me", {}).get("role")
                not in {"GROUP_ROLE_OWNER", "GROUP_ROLE_ADMIN"}
            ):
                raise ProtocolError("moderation_permission")
            try:
                roster = await member_directory(client, str(group))
            except BusinessError as exc:
                if blacklist_command and str(exc) in {
                    "business_rejected",
                    "http_rejected",
                }:
                    raise BusinessError(
                        "member_directory_rejected", exc.number
                    ) from None
                raise
            current = [
                row
                for row in roster.get("groupMemberInfo", [])
                if str(row.get("userId")) == str(member)
            ]
            if roster.get("complete") and not current:
                raise ProtocolError(
                    "blacklist_member_unavailable"
                    if blacklist_action
                    else "moderation_member_absent"
                )
            if (
                len(group_matches) != 1
                or group_matches[0].get("me", {}).get("role")
                not in {"GROUP_ROLE_OWNER", "GROUP_ROLE_ADMIN"}
                or not roster.get("complete")
                or len(current) != 1
                or current[0].get("groupRole") != "GROUP_ROLE_MEMBER"
                or str(current[0].get("nimId")) != expected_nim
                or str(member) == account
                or await managed_protected()
                or str(client.fields[3]) != account
            ):
                raise ProtocolError(
                    "raid_protected" if raid_action else "blacklist_target_changed"
                )
            if blacklist_command:
                # Reuse the same complete native evidence for the caller and target.
                await blacklist_command_check(roster)
            if authorize is not None:
                validation = authorize()
                if inspect.isawaitable(validation):
                    await validation
            if blacklist_fixture is not None:
                await blacklist_fixture.authorize_submission(
                    blacklist_fixture.receiver,
                    str(group),
                    str(member),
                    expected_nim,
                    blacklist_intent=blacklist_intent,
                    directory=roster,
                )
            if str(client.fields[3]) != account or await managed_protected():
                raise ProtocolError("blacklist_target_changed")
            if blacklist_action:
                await asyncio.to_thread(
                    authorize_intent,
                    instance,
                    account,
                    operation,
                    action,
                    group,
                    member,
                    minutes,
                    blacklist_intent,
                )
            if raid_action:
                await asyncio.to_thread(
                    authorize_raid,
                    instance,
                    raid_intent,
                    account,
                    operation,
                    action,
                    group,
                    member,
                    minutes,
                )
            if submission_guard is not None:
                submission_guard()

    result = {
        "operation": operation,
        "action": action,
        "group": group,
        "member": member,
        "status": "unknown",
        "started_at": time.time(),
    }
    if action == "mute":
        result["minutes"] = minutes
    if blacklist_action:
        result["expected_nim"] = expected_nim
    # Commit before the network write: interruption must never trigger a blind retry.
    async with AsyncDatabase(lambda: operation_database(instance), write=True) as db:
        try:
            await db.execute(
                "INSERT INTO operations VALUES(?,?,?)",
                (operation, digest, json.dumps(result)),
            )
        except sqlite3.IntegrityError:
            raise ProtocolError("moderation_operation_busy") from None
    submitted = False
    failure = None
    try:
        # Writer and HTTP-lock contention can both outlive a grant.
        if str(client.fields[3]) != account:
            raise ProtocolError("moderation_identity")
        if authorize is not None:
            validation = authorize()
            if inspect.isawaitable(validation):
                await validation
        submitted = True
        receipt = await client.request(route, params, authorize=native_authorize)
        result.update(status="accepted", submitted=True)
        if action == "cleanup" or (
            action == "kick"
            and (operation.startswith("automatic-kick/") or blacklist_action)
        ):
            roster = await member_directory(client, str(group))
            if (not blacklist_action or roster.get("complete")) and not any(
                str(m["userId"]) == str(member)
                or blacklist_action
                and str(m.get("nimId")) == expected_nim
                for m in roster["groupMemberInfo"]
            ):
                result["status"] = "verified"
                if blacklist_action:
                    result.update(absence_verified=True, readback_complete=True)
        if action == "rename":
            roster = await member_directory(client, str(group))
            current = [
                m for m in roster["groupMemberInfo"] if str(m["userId"]) == str(member)
            ]
            if (
                len(current) == 1
                and str(current[0]["nimId"]) == expected_nim
                and member_card(current[0]) == text
            ):
                result["status"] = "verified"
        if action == "announce":
            notice_id = str(receipt.get("noticeId", receipt.get("id", "")))
            notices = await client.request(
                "/v1/group/notice-list", {"groupId": group, "v": "0"}
            )
            if notice_id and any(
                str(n.get("noticeId", n.get("id", ""))) == notice_id
                and n.get("noticeContent", n.get("content")) == text
                for n in notices.get("noticeInfoList", [])
            ):
                result.update(status="verified", notice_id=notice_id)
    except BaseException as exc:
        result.update(
            **failure_evidence(exc),
            error_phase=(
                "readback"
                if result["status"] in {"accepted", "verified"}
                else "submission"
            ),
        )
        # Readback submission evidence belongs to that read, not the mutation.
        if result["status"] not in {"accepted", "verified"}:
            if not submitted or getattr(exc, "submitted", None) is False:
                result.update(status="rejected", submitted=False)
                failure = exc
            elif (
                isinstance(exc, BusinessError)
                and getattr(exc, "provider_rejected", False) is True
            ):
                result.update(
                    status="rejected",
                    submitted=True,
                )
            else:
                result.update(status="unknown", submitted=True)
        if not isinstance(exc, Exception):
            failure = exc
    result["finished_at"] = time.time()
    async with AsyncDatabase(lambda: operation_database(instance), write=True) as db:
        await db.execute(
            "UPDATE operations SET result=? WHERE id=?", (json.dumps(result), operation)
        )
    Diagnostics(instance).emit(
        "moderation",
        result["status"],
        operation,
        failed=result["status"] in {"unknown", "rejected"},
        error=result.get("error", ""),
        provider_code=result.get("provider_code"),
        action=action,
        group=str(group),
        actor=str(member),
    )
    if failure is not None:
        if result.get("submitted") is False:
            failure.submitted = False
        raise failure
    return result
