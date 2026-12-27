"""Durable, group-scoped reply keyboards and non-game navigation."""

import asyncio
import hashlib
from pathlib import Path

from telegram import KeyboardButton, ReplyKeyboardMarkup, ReplyKeyboardRemove
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter

from .command_router import classify
from .store import Rejected, encode

QUERIES = {
    "💰 积分": "points",
    "🎁 签到": "checkin",
    "📜 历史": "history",
    "🧾 流水": "flow",
    "📊 输赢": "profit",
}
OTHER = {
    "🎨 制作头像",
    "💬 客服",
    "❓ 帮助",
    "帮助",
    "客服",
    "/help",
    "我的",
    "👤 我的",
    "/my",
}
BUTTON_STYLES = {
    "🎮 玩法大全": "primary",
    "💰 积分": "success",
    "🎁 签到": "success",
    "📜 历史": "danger",
    "🧾 流水": "danger",
    "📊 输赢": "danger",
    "🎨 制作头像": "primary",
    "客服": "danger",
    "帮助": "primary",
}


class GroupKeyboard:
    """Publish keyboards only to enrolled groups and persist uncertain sends."""

    def __init__(self, runtime):
        self.runtime, self.store = runtime, runtime.store
        self.lock = asyncio.Lock()
        self.store.db.executescript("""
            CREATE TABLE IF NOT EXISTS group_keyboard_settings(
                chat TEXT PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 0,
                version INTEGER NOT NULL DEFAULT 1,
                updated REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS group_keyboards(
                chat TEXT PRIMARY KEY,signature TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',message INTEGER,
                next REAL NOT NULL DEFAULT 0,request INTEGER NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '');
            UPDATE group_keyboards SET status='review',error='InterruptedSend'
                WHERE status='sending';
        """)
        columns = {
            row["name"]
            for row in self.store.db.execute("PRAGMA table_info(group_keyboards)")
        }
        for name, definition in (
            ("attempts", "INTEGER NOT NULL DEFAULT 0"),
            ("applied_enabled", "INTEGER"),
        ):
            if name not in columns:
                self.store.db.execute(
                    f"ALTER TABLE group_keyboards ADD COLUMN {name} {definition}"
                )

    def render(self, chat):
        """Build shared navigation without user balances or private admin entries.

        Args:
            chat: Registered group identifier.

        Returns:
            Keyboard markup, content labels and public explanatory text.
        """
        group = self.store.db.execute(
            "SELECT g.enabled,g.title,COALESCE(s.enabled,0) AS keyboard_enabled "
            "FROM mod_groups g LEFT JOIN group_keyboard_settings s ON s.chat=g.chat "
            "WHERE g.chat=?",
            (str(chat),),
        ).fetchone()
        if not group or not group["enabled"] or not group["keyboard_enabled"]:
            return ReplyKeyboardRemove(), [], "群键盘已收起。"
        from .availability import snapshot

        available = snapshot(self.runtime, chat)
        rows = []
        games = any(
            available[key]
            for key in ("wheel", "slots", "mines", "k3", "activate", "duel")
        )
        if games:
            rows.append(["🎮 玩法大全"])
        activities = getattr(self.runtime, "activities", None)
        if activities and activities.config(chat)["enabled"]:
            rows.extend([["积分排名", "活跃统计"], ["群活动"]])
        if available["points"]:
            rows.append(["💰 积分", "🎁 签到"])
        if available["activate"] or available["k3"]:
            rows.extend([["📜 历史"], ["🧾 流水", "📊 输赢"]])
        if self.store.get("modules", {}).get("moderation"):
            if available["avatar"]:
                rows.append(["🎨 制作头像"])
        rows.append(["客服", "帮助"])
        rows.append(["👤 我的"])
        title = " ".join(str(group["title"] or chat).split())[:60]
        # Keep the keyboard anchor short; rules and command details live in /help.
        text = f"🎛 {title} · 群专属键盘"
        return (
            ReplyKeyboardMarkup(
                [
                    [
                        KeyboardButton(
                            label,
                            api_kwargs={"style": BUTTON_STYLES.get(label, "primary")},
                        )
                        for label in row
                    ]
                    for row in rows
                ],
                resize_keyboard=True,
                is_persistent=False,
                one_time_keyboard=False,
                selective=False,
            ),
            [label for row in rows for label in row],
            text,
        )

    async def help(self, update):
        """Render the same folded player help used by the visible help button."""
        message = getattr(update, "message", None)
        user = getattr(update, "effective_user", None)
        chat = getattr(update, "effective_chat", None)
        if (
            not message
            or not user
            or not chat
            or chat.type != "supergroup"
            or user.is_bot
        ):
            return False
        await self.runtime.community.member(
            str(user.id), str(chat.id), require_moderation=False
        )
        from .availability import refresh

        await refresh(self.runtime, chat.id)
        if not self.store.db.execute(
            "SELECT 1 FROM mod_groups WHERE chat=? AND enabled=1",
            (str(chat.id),),
        ).fetchone():
            raise Rejected("本群功能已停用，暂时无法查看帮助。")
        await self.runtime.group_game.render(
            update,
            (Path(__file__).parent / "docs/player-help.md").read_text(),
            fold_sections=True,
            category="help",
        )
        return True

    async def sync(self, chat=None):
        """Publish changed keyboards once without user-triggered resend commands.

        Args:
            chat: Optional single group to refresh.
        """
        async with self.lock:
            groups = self.store.db.execute(
                "SELECT g.chat,g.enabled,COALESCE(s.enabled,0) AS keyboard_enabled,"
                "k.status,k.signature,k.next "
                "FROM mod_groups g "
                "LEFT JOIN group_keyboard_settings s ON s.chat=g.chat "
                "LEFT JOIN group_keyboards k ON k.chat=g.chat "
                "WHERE ((g.enabled=1 AND COALESCE(s.enabled,0)=1) "
                "OR k.status IN ('sent','pending')) AND (? IS NULL OR g.chat=?) "
                "ORDER BY coalesce(k.next,0),g.chat",
                (
                    str(chat) if chat is not None else None,
                    str(chat) if chat is not None else None,
                ),
            ).fetchall()
            sent_count = 0
            for group in groups:
                from .availability import refresh

                now = self.store.clock()
                if group["next"] and group["next"] > now:
                    continue
                if group["status"] in {"sending", "review", "blocked"}:
                    continue
                desired = bool(group["enabled"] and group["keyboard_enabled"])
                if desired:
                    access = await refresh(self.runtime, group["chat"])
                    if not access.get("ready"):
                        continue
                markup, _, text = self.render(group["chat"])
                signature = hashlib.sha256(
                    encode([text, markup.to_dict()]).encode()
                ).hexdigest()
                if group["status"] == "sent" and group["signature"] == signature:
                    continue
                claimed = False
                try:
                    info = await self.runtime.bot.get_chat(group["chat"])
                    if info.type != "supergroup":
                        continue
                    # Re-render after the network await so disabled groups get removal.
                    markup, _, text = self.render(group["chat"])
                    signature = hashlib.sha256(
                        encode([text, markup.to_dict()]).encode()
                    ).hexdigest()
                    self.store.db.execute(
                        "INSERT INTO group_keyboards(chat,status) VALUES(?,'sending') "
                        "ON CONFLICT(chat) DO UPDATE SET status='sending',error='',attempts=attempts+1",
                        (group["chat"],),
                    )
                    claimed = True
                    message = await self.runtime.bot.send_message(
                        chat_id=group["chat"],
                        text=text,
                        reply_markup=markup,
                        disable_notification=True,
                        read_timeout=10,
                        write_timeout=10,
                        connect_timeout=5,
                    )
                    if type(message.message_id) is not int or message.message_id <= 0:
                        raise ValueError("MissingMessageId")
                    self.store.db.execute(
                        "UPDATE group_keyboards SET status='sent',signature=?,applied_enabled=?,"
                        "message=?,next=0,error='',attempts=0 WHERE chat=?",
                        (
                            signature,
                            int(not isinstance(markup, ReplyKeyboardRemove)),
                            message.message_id,
                            group["chat"],
                        ),
                    )
                except RetryAfter as exc:
                    delay = (
                        exc.retry_after.total_seconds()
                        if hasattr(exc.retry_after, "total_seconds")
                        else exc.retry_after
                    )
                    self.store.db.execute(
                        "UPDATE group_keyboards SET status='pending',next=?,error='RateLimit' WHERE chat=?",
                        (self.store.clock() + delay, group["chat"]),
                    )
                except (Forbidden, BadRequest) as exc:
                    self.store.db.execute(
                        "UPDATE group_keyboards SET status='blocked',next=?,error=? WHERE chat=?",
                        (self.store.clock() + 600, type(exc).__name__, group["chat"]),
                    )
                except (NetworkError, TimeoutError, ConnectionError, ValueError) as exc:
                    self.store.db.execute(
                        "UPDATE group_keyboards SET status=?,next=?,error=? WHERE chat=?",
                        (
                            "review" if claimed else "pending",
                            0 if claimed else self.store.clock() + 30,
                            type(exc).__name__,
                            group["chat"],
                        ),
                    )
                sent_count += 1
                if sent_count >= 4:
                    break

    async def set_for_chat(
        self, chat_id, user_id, enabled, *, manual=False, expected=None
    ):
        """Save desired state without rewriting the last confirmed receipt.

        Args:
            chat_id: Exact registered group.
            user_id: Verified actor.
            enabled: Desired keyboard visibility.
            manual: Administrator verified the client before requesting a new send.
            expected: Group setting revision from the management button, if present.
        """
        from .group_authority import GroupAuthority, require

        chat_id = str(chat_id)
        if type(enabled) is not bool:
            raise Rejected("无效的键盘设置。")
        async with GroupAuthority(self.runtime).session(
            user_id, chat_id, allow_paused=True
        ) as proof:
            with self.store.tx() as db:
                require(self.store, user_id, chat_id, db=db)
                if expected is not None and proof.versions[0] != expected:
                    raise Rejected("本群设置已变化，请刷新虚拟键盘页。")
                if (
                    manual
                    and not db.execute(
                        "UPDATE group_keyboards SET status='pending',next=0,error='',signature='' "
                        "WHERE chat=? AND status IN ('review','blocked')",
                        (chat_id,),
                    ).rowcount
                ):
                    raise Rejected("没有待核查的键盘操作，请刷新状态。")
                db.execute(
                    "INSERT INTO group_keyboard_settings(chat,enabled,version,updated) "
                    "VALUES(?,?,1,?) ON CONFLICT(chat) DO UPDATE SET enabled=excluded.enabled,"
                    "version=version+1,updated=excluded.updated",
                    (chat_id, int(enabled), self.store.clock()),
                )
                db.execute(
                    "INSERT OR IGNORE INTO group_keyboards(chat) VALUES(?)", (chat_id,)
                )
                db.execute(
                    "UPDATE mod_groups SET version=version+1 WHERE chat=?", (chat_id,)
                )
                self.store.audit(
                    db,
                    user_id,
                    "group_keyboard_resync" if manual else "group_keyboard_switch",
                    {"chat": chat_id, "enabled": enabled},
                )
        await self.sync(chat_id)
        return True

    async def set_enabled(self, update, enabled):
        """Enable or disable this group's keyboard from a group message."""
        chat = getattr(update, "effective_chat", None)
        user = getattr(update, "effective_user", None)
        if not chat or not user or chat.type != "supergroup":
            raise Rejected("群键盘只能在超级群中设置。")
        return await self.set_for_chat(chat.id, user.id, enabled)

    async def message(self, update):
        """Route keyboard labels using the real sender and original message ID.

        Args:
            update: New non-forwarded supergroup user text.

        Returns:
            Whether the keyboard consumed the message.
        """
        message = getattr(update, "message", None)
        user = getattr(update, "effective_user", None)
        if (
            not message
            or not user
            or user.is_bot
            or update.effective_chat.type != "supergroup"
            or getattr(message, "sender_chat", None)
            or getattr(message, "forward_origin", None)
            or getattr(message, "forward_date", None)
            or getattr(message, "is_automatic_forward", False)
        ):
            return False
        word = (message.text or "").strip()
        if word in {"键盘开启", "开启键盘"}:
            return await self.set_enabled(update, True)
        if word in {"键盘关闭", "关闭键盘"}:
            return await self.set_enabled(update, False)
        canonical = QUERIES.get(word) or classify(word, self.runtime.bot.username)
        if (
            word not in QUERIES
            and word not in OTHER
            and canonical
            not in {
                "help",
                "account",
                "history",
                "flow",
                "profit",
                "service",
            }
        ):
            return False
        chat, uid = str(update.effective_chat.id), str(user.id)
        if not 0 <= self.store.clock() - message.date.timestamp() <= 60:
            return True
        await self.runtime.community.member(uid, chat, require_moderation=False)
        from .availability import refresh

        await refresh(self.runtime, chat)
        _, labels, _ = self.render(chat)
        if canonical == "help" or word == "❓ 帮助":
            return await self.help(update)
        if canonical == "account" or word == "👤 我的":
            await self.runtime.group_game.action(update, {"action": "account"})
            return True
        if canonical == "service" or word == "💬 客服":
            await self.runtime.ui.action(update, {"action": "support"})
            return True
        if canonical in {"history", "flow", "profit"}:
            await self.runtime.group_game.text_game.query_points(update, canonical)
            return True
        if word not in labels:
            # Query/help text remains available while the optional keyboard is
            # disabled; only old keyboard labels are ignored in that state.
            if classify(word, self.runtime.bot.username) in {
                "points",
                "checkin",
                "history",
                "flow",
                "profit",
                "service",
            }:
                return False
            raise Rejected("本群此功能已停用，键盘会自动更新。")
        if word in QUERIES:
            await self.runtime.group_game.text_game.query_points(update, QUERIES[word])
        elif word == "🎨 制作头像":
            await self.runtime.avatar.message(update, "/avatar")
        else:
            await self.runtime.group_game.render(
                update,
                "💬 客服\n"
                f"请私聊 @{self.runtime.bot.username}，发送 /start 后点击「客服」。\n"
                "使用说明与玩法请在本群发送「帮助」。客服只解答，不代操作。",
                fold_sections=True,
            )
        return True
