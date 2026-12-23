"""Shared acceptance helpers for legacy transport fixtures."""

import asyncio
import json
import time
import uuid

from astrbot.core.platform.sources.wangshangliao.storage import Vault
from astrbot.core.platform.sources.wangshangliao.wire import b64
from scripts.check_wsl_account_names import PREFIX
from scripts.check_wsl_authorization_live import rows

SENDER = "wangshangliao_0acde7ec"
RECEIVER = "wangshangliao_f79c5b81"
USER = "31846829"
BOT = "43506527"
REGISTRATION = "/api/v1/bot-types/wangshangliao/registration"


class MenuCheck:
    """Record bounded native sends and restore their single-recipient send grant."""

    def __init__(self, client, output):
        self.client = client
        self.output = output
        self.results = []
        self.remaining = 0
        self.window = False
        self.changed = False
        self.original = None
        self.proposed = None
        peer = str(Vault(RECEIVER).load()["nim_id"])
        self.target = f"private/{BOT}/{b64(peer.encode())}"

    async def api(self, method, path, body=None):
        """Call the local dashboard without disclosing authentication material.

        Args:
            method: HTTP verb.
            path: Authenticated local API path.
            body: Optional structured request.

        Returns:
            Successful response data.

        Raises:
            RuntimeError: If the API rejects the request.
        """
        response = await self.client.request(method, path, json=body)
        response.raise_for_status()
        value = response.json()
        if value.get("status") != "ok":
            raise RuntimeError(f"Dashboard rejected {path}: {value.get('message')}")
        return value.get("data")

    async def settings(self):
        """Read the sending account's effective policy and optimistic revision.

        Returns:
            Current sending account settings.
        """
        data = await self.api("GET", PREFIX + "settings")
        return next(bot for bot in data["bots"] if bot["id"] == SENDER)

    async def send(self, text, expected):
        """Send one menu input and verify its reply on the receiving account.

        Args:
            text: Exact fixed menu command or numeric selection.
            expected: Required reply substring, or accepted scope-denial alternatives.

        Raises:
            AssertionError: If delivery or the numbered screen is incorrect.
        """
        if not self.remaining:
            if self.window:
                await self.api(
                    "POST",
                    REGISTRATION,
                    {"action": "test_close", "instance_id": RECEIVER},
                )
                self.window = False
            await self.api(
                "POST",
                REGISTRATION,
                {
                    "action": "test_open",
                    "instance_id": RECEIVER,
                    "sender_instance": SENDER,
                    "groups": [],
                    "scopes": ["private_commands"],
                    "keywords": [],
                    "seconds": 300,
                    "budget": 10,
                },
            )
            self.window = True
            self.remaining = 10
        self.remaining -= 1
        baseline = rows(
            RECEIVER,
            "messages.sqlite3",
            "SELECT COALESCE(MAX(rowid),0) AS n FROM inbox",
        )[0]["n"]
        started = time.monotonic()
        receipt = await self.api(
            "POST",
            "/api/v1/im/messages",
            {
                "umo": f"{SENDER}:FriendMessage:{USER}/{self.target}",
                "message": [{"type": "plain", "text": text}],
                "operation_id": "wsl-tree-read-" + uuid.uuid4().hex,
            },
        )
        assert receipt.get("status") == "accepted", receipt
        incoming, outgoing, delivered = None, [], []
        for _ in range(80):
            candidates = rows(
                RECEIVER,
                "messages.sqlite3",
                "SELECT rowid,* FROM inbox WHERE rowid>? AND account=? ORDER BY rowid",
                (baseline, BOT),
            )
            incoming = next(
                (
                    row
                    for row in candidates
                    if row["team"].startswith(f"private/{USER}/")
                    and str(json.loads(row["payload"]).get("sender")) == USER
                    and json.loads(row["payload"]).get("text") == text
                ),
                None,
            )
            if incoming:
                prefix = f"{BOT}/{incoming['team']}/{incoming['message']}/0"
                outgoing = rows(
                    RECEIVER,
                    "messages.sqlite3",
                    "SELECT key,state,server_id FROM outbox WHERE key LIKE ? "
                    "ORDER BY rowid",
                    (prefix + "/part/%",),
                )
                if outgoing and all(row["state"] == "accepted" for row in outgoing):
                    delivered = [
                        rows(
                            SENDER,
                            "messages.sqlite3",
                            "SELECT payload FROM inbox WHERE account=? AND message=?",
                            (USER, row["server_id"]),
                        )
                        for row in outgoing
                    ]
                    if incoming["state"] == "processed" and all(delivered):
                        break
            await asyncio.sleep(0.25)
        reply = "\n".join(
            json.loads(part[0]["payload"]).get("text", "") for part in delivered if part
        )
        result = {
            "input": text,
            "expected": expected,
            "incoming": incoming["message"] if incoming else "",
            "state": incoming["state"] if incoming else "",
            "receipt": receipt,
            "outgoing": outgoing,
            "reply": reply,
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "passed": bool(incoming and incoming["state"] == "processed")
            and bool(outgoing)
            and bool(delivered)
            and all(delivered)
            and any(
                part in reply
                for part in ((expected,) if isinstance(expected, str) else expected)
            ),
        }
        if "即将执行：" in reply:
            result["passed"] = (
                result["passed"]
                and "0. 放弃并返回" in reply
                and "2. 放弃并返回" not in reply
            )
        self.results.append(result)
        self.output.joinpath("messages.json").write_text(
            json.dumps(self.results, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.output.joinpath("messages.json").chmod(0o600)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        assert result["passed"], "Native menu did not return the expected screen"
        await asyncio.sleep(3.2)

    async def restore(self):
        """Close the test window and restore only the temporary private send grant.

        Raises:
            AssertionError: If another writer changed the grant during this check.
        """
        if self.window:
            await self.api(
                "POST", REGISTRATION, {"action": "test_close", "instance_id": RECEIVER}
            )
            self.window = False
        if self.changed:
            current = await self.settings()
            assert current["proactive_send"] == self.proposed, "Send grant changed"
            await self.api(
                "POST",
                PREFIX + "settings",
                {
                    "bot_id": SENDER,
                    "revision": current["revision"],
                    "proactive_send": self.original,
                },
            )
            assert (await self.settings())["proactive_send"] == self.original
            self.changed = False
