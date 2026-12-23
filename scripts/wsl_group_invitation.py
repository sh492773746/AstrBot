"""Manually request or accept exact group membership as Xiaoman."""

import argparse
import asyncio
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import aiohttp

from astrbot.core.platform.sources.wangshangliao.business import (
    BusinessClient,
    Deployment,
)
from astrbot.core.platform.sources.wangshangliao.business_http import _exchange_business
from astrbot.core.platform.sources.wangshangliao.invitations import (
    latest_membership_events,
)
from astrbot.core.platform.sources.wangshangliao.storage import Vault
from astrbot.core.platform.sources.wangshangliao.wire import ProtocolError

ACCOUNT = "43506527"
INSTANCE = "wangshangliao_f79c5b81"
ACCEPT = "/v1/group/group-member-invite"
SEARCH = "/v1/friend/search-conversation"
APPLY = "/v1/group/apply-join-group"
AUDIT = (
    Path(__file__).resolve().parents[1]
    / "data/platform_data/wangshangliao/manual-group-join"
)


def select_invitation(response: dict, group_number: str, nim_id: str) -> dict:
    """Resolve the newest self-addressed invitation for an exact display group number.

    Args:
        response: Signed account-visible application log response.
        group_number: User-specified display group number, not a business group ID.
        nim_id: Native identity bound to the saved account session.

    Returns:
        Unambiguous provider invitation, without session credentials.

    Raises:
        ProtocolError: If the recipient, group or newest event cannot be verified.
    """
    if not isinstance(response, dict) or not isinstance(response.get("list"), list):
        raise ProtocolError("join_invitation_records")
    if len(response["list"]) > 4096:
        raise ProtocolError("join_invitation_records")
    rows = [
        row
        for row in response["list"]
        if isinstance(row, dict)
        and str(row.get("groupAccount")) == group_number
        and isinstance(row.get("applicant"), dict)
        and str(row["applicant"].get("userId")) == ACCOUNT
    ]
    groups = {str(row.get("groupId", "")) for row in rows}
    if len(groups) != 1:
        raise ProtocolError("join_invitation_missing_or_ambiguous")
    group = groups.pop()
    if not group.isascii() or not group.isdigit() or int(group) <= 0:
        raise ProtocolError("join_group_identity")
    events = latest_membership_events({"list": rows}, group)
    event = events.get(ACCOUNT)
    if not event or event["ambiguous"]:
        raise ProtocolError("join_invitation_missing_or_ambiguous")
    row = event["row"]
    if (
        row.get("groupApplyType") != "INVITATION"
        or str(row["applicant"].get("nimId")) != nim_id
        or row.get("state") not in {"MEMBER_STATE_INVITED", "MEMBER_STATE_GOOD"}
        or not str(row.get("groupCloudId", "")).isascii()
        or not str(row.get("groupCloudId", "")).isdigit()
        or int(row["groupCloudId"]) <= 0
    ):
        raise ProtocolError("join_invitation_binding")
    return row


class ManualInvitation:
    """Use explicit membership actions; retain unknown writes without retry."""

    def __init__(self, client, nim_id: str, audit: Path = AUDIT):
        self.client = client
        self.nim_id = nim_id
        self.audit = audit
        self.last_read = 0.0

    def guard(self):
        """Reject use with any other business account."""
        if str(self.client.fields[3]) != ACCOUNT:
            raise ProtocolError("join_account_binding")

    async def pace(self):
        """Space manual requests without acquiring the production client's lock."""
        await asyncio.sleep(max(0, self.last_read + 3 - time.monotonic()))
        self.last_read = time.monotonic()

    async def read(self, route: str, params: dict):
        """Pace the two reviewed membership reads without opening another IM session."""
        self.guard()
        if route not in {"/v1/group/get-group-list", "/v1/group/get-apply-logs"}:
            raise ProtocolError("join_read_scope")
        await self.pace()
        return await self.client.request(route, params, authorize=self.guard)

    async def membership(self, group_number: str) -> dict | None:
        """Resolve an exact display group number in the account's current roster."""
        if (
            not isinstance(group_number, str)
            or not 1 <= len(group_number) <= 19
            or not group_number.isascii()
            or not group_number.isdigit()
            or not 0 < int(group_number) < 1 << 63
        ):
            raise ProtocolError("join_group_number")
        listed = await self.read("/v1/group/get-group-list", {"v": "0"})
        if not isinstance(listed, dict) or any(
            not isinstance(listed.get(key), list) for key in ("owner", "member")
        ):
            raise ProtocolError("join_membership_shape")
        matches = [
            row
            for row in listed["owner"] + listed["member"]
            if isinstance(row, dict) and str(row.get("groupAccount")) == group_number
        ]
        if len(matches) > 1:
            raise ProtocolError("join_membership_ambiguous")
        return matches[0] if matches else None

    async def inspect(self, group_number: str) -> tuple[dict | None, dict | None]:
        """Read membership first, then resolve an invitation only if not already joined."""
        member = await self.membership(group_number)
        if member:
            return member, None
        logs = await self.read("/v1/group/get-apply-logs", {"lastId": "0"})
        return None, select_invitation(logs, group_number, self.nim_id)

    async def lookup(self, group_number: str) -> dict:
        """Preview an exact searchable group and check for pending membership events.

        Args:
            group_number: The display group number, not the internal group ID.

        Returns:
            The group's identity and whether the account can request membership.

        Raises:
            ProtocolError: If the provider's identity or event evidence is ambiguous.
        """
        member = await self.membership(group_number)
        if member:
            return {
                "state": "already_joined",
                "group_number": group_number,
                "group_id": str(member.get("groupId", "")),
                "group_name": member.get("groupName") or member.get("name", ""),
            }
        await self.pace()
        matches = await _exchange_business(
            self.client,
            SEARCH,
            {"key": group_number, "qrcodeId": "0", "type": "CONVERSATION_TYPE_SEARCH"},
            authorize=self.guard,
        )
        items = matches.get("items", []) if isinstance(matches, dict) else None
        if not isinstance(items, list) or any(
            not isinstance(row, dict) for row in items
        ):
            raise ProtocolError("join_search_response")
        groups = [
            row
            for row in items
            if str(row.get("account")) == group_number
            and row.get("relation")
            in (
                "CONVERSATION_RELATION_STRANGER_GROUP",
                "CONVERSATION_RELATION_GROUP",
            )
        ]
        if not groups:
            return {"state": "not_found", "group_number": group_number}
        if len(groups) != 1:
            raise ProtocolError("join_search_ambiguous")
        group = groups[0]
        group_id, name = str(group.get("id", "")), group.get("name")
        if (
            not 1 <= len(group_id) <= 19
            or not group_id.isascii()
            or not group_id.isdigit()
            or not 0 < int(group_id) < 1 << 63
            or not isinstance(name, str)
            or not name.strip()
        ):
            raise ProtocolError("join_search_identity")
        result = {
            "group_number": group_number,
            "group_id": group_id,
            "group_name": name,
        }
        if group["relation"] == "CONVERSATION_RELATION_GROUP":
            return {**result, "state": "membership_unconfirmed"}
        logs = await self.read("/v1/group/get-apply-logs", {"lastId": "0"})
        event = latest_membership_events(logs, group_id).get(ACCOUNT)
        if event:
            if event["ambiguous"]:
                raise ProtocolError("join_application_ambiguous")
            row = event["row"]
            if row["state"] == "MEMBER_STATE_APPLIED":
                return {**result, "state": "pending_review"}
            if row["state"] == "MEMBER_STATE_INVITED":
                return {**result, "state": "invited", "apply_id": str(row["applyId"])}
        return {**result, "state": "ready"}

    def reserve_attempt(self, apply_id: str, group_number: str, group_id: str):
        """Reserve an attempt before I/O and return its audit update callback."""
        self.audit.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.audit / "attempts.sqlite3"
        if self.audit.is_symlink() or path.is_symlink():
            raise ProtocolError("join_audit_path")
        # The primary key also prevents concurrent tools from submitting the same invitation.
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS attempts ("
                "account TEXT NOT NULL, apply_id TEXT NOT NULL, "
                "group_number TEXT NOT NULL, group_id TEXT NOT NULL, "
                "state TEXT NOT NULL, created REAL NOT NULL, detail TEXT NOT NULL, "
                "PRIMARY KEY(account,apply_id))"
            )
            path.chmod(0o600)
            try:
                db.execute(
                    "INSERT INTO attempts VALUES(?,?,?,?,?,?,?)",
                    (
                        ACCOUNT,
                        apply_id,
                        group_number,
                        group_id,
                        "unknown",
                        time.time(),
                        "",
                    ),
                )
            except sqlite3.IntegrityError:
                raise ProtocolError("join_no_replay_check_membership") from None

        def update(state, detail=""):
            with closing(sqlite3.connect(path)) as db, db:
                db.execute(
                    "UPDATE attempts SET state=?,detail=? WHERE account=? AND apply_id=?",
                    (state, detail, ACCOUNT, apply_id),
                )

        return update

    async def apply(self, group_number: str, confirmed_id: str) -> dict:
        """Submit one explicitly confirmed application through the normal group gate.

        Args:
            group_number: Exact public group number to search again before applying.
            confirmed_id: Internal ID from the operator's lookup, preventing target drift.

        Returns:
            The application receipt state, with separately verified membership when visible.

        Raises:
            ProtocolError: If the target changed, the request failed, or a replay was attempted.
        """
        target = await self.lookup(group_number)
        if target["state"] != "ready":
            return target
        group_id = target["group_id"]
        if group_id != confirmed_id:
            raise ProtocolError("join_application_target_changed")
        update = self.reserve_attempt(f"self:{group_id}", group_number, group_id)
        submission = {"started": False, "rejected": False}
        try:
            await self.pace()
            receipt = await _exchange_business(
                self.client,
                APPLY,
                {
                    "groupId": int(group_id),
                    "remark": target["group_name"],
                    "enterGroupMode": "GROUP_ID",
                },
                authorize=self.guard,
                submission=submission,
            )
        except Exception as exc:
            state = (
                "rejected"
                if submission["rejected"]
                else "unknown"
                if submission["started"]
                else "not_submitted"
            )
            update(state, f"{type(exc).__name__}:{getattr(exc, 'number', 0)}")
            raise
        receipt_state = receipt.get("state") if isinstance(receipt, dict) else None
        if receipt_state == "MEMBER_STATE_APPLIED":
            state = "pending_review"
        elif receipt_state == "MEMBER_STATE_GOOD":
            state = "approved_unverified"
        else:
            state = "accepted_unconfirmed"
        update(state)
        try:
            self.last_read = time.monotonic()
            member = await self.membership(group_number)
            if member:
                if str(member.get("groupId")) != group_id:
                    raise ProtocolError("join_membership_binding")
                state = "verified"
                update(state)
        except ProtocolError as exc:
            return {**target, "state": state, "verification_error": str(exc)}
        return {**target, "state": state}

    async def accept(self, group_number: str, apply_id: str) -> dict:
        """Reserve a durable intent, send once, and verify joined membership separately."""
        member, row = await self.inspect(group_number)
        if member:
            return {"state": "already_joined", "group": member}
        if str(row["applyId"]) != apply_id or row["state"] != "MEMBER_STATE_INVITED":
            raise ProtocolError("join_invitation_changed")
        update = self.reserve_attempt(apply_id, group_number, str(row["groupId"]))
        submission = {"started": False, "rejected": False}
        await self.pace()
        self.guard()
        try:
            # This route is deliberately unavailable to generic production action callers.
            await _exchange_business(
                self.client,
                ACCEPT,
                {"applyId": apply_id, "agree": True},
                authorize=self.guard,
                submission=submission,
            )
        except Exception as exc:
            state = (
                "rejected"
                if submission["rejected"]
                else "unknown"
                if submission["started"]
                else "not_submitted"
            )
            update(state, f"{type(exc).__name__}:{getattr(exc, 'number', 0)}")
            raise
        update("accepted")
        for _ in range(3):
            self.last_read = time.monotonic()
            member, _ = await self.inspect(group_number)
            if member:
                if str(member.get("groupId")) != str(row["groupId"]) or str(
                    member.get("groupCloudId")
                ) != str(row["groupCloudId"]):
                    raise ProtocolError("join_membership_binding")
                update("verified")
                return {"state": "verified", "group": member, "apply_id": apply_id}
        return {"state": "accepted_membership_pending", "apply_id": apply_id}


async def main():
    """Preview by default; require the exact provider ID for either write."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", required=True, help="Exact display group number")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--accept", help="Exact invitation ID from the preview")
    mode.add_argument(
        "--lookup", action="store_true", help="Preview a group application"
    )
    mode.add_argument(
        "--apply", help="Submit once with the internal group ID from --lookup"
    )
    args = parser.parse_args()
    saved = Vault(INSTANCE).load()
    if not saved or not saved.get("nim_id"):
        raise ProtocolError("join_session_missing")
    async with aiohttp.ClientSession() as http:
        client = BusinessClient(Deployment.load(), http)
        client.restore(saved["business"])
        worker = ManualInvitation(client, str(saved["nim_id"]))
        if args.accept:
            result = await worker.accept(args.group, args.accept)
        elif args.apply:
            result = await worker.apply(args.group, args.apply)
        elif args.lookup:
            result = await worker.lookup(args.group)
        else:
            member, row = await worker.inspect(args.group)
            result = (
                {"state": "already_joined", "group": member}
                if member
                else {"state": "invited", "invitation": row}
            )
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
