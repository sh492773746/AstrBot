"""Live Telegram visibility checks for private group selectors."""

import asyncio

from .group_authority import versions


async def visible_groups(runtime, uid, rows, *, concurrency=4, timeout=3):
    async def check(row):
        try:
            before = versions(runtime.store, row["chat"])
            actor, bot = await asyncio.gather(
                runtime.bot.get_chat_member(row["chat"], int(uid)),
                runtime.bot.get_chat_member(row["chat"], runtime.bot.id),
            )
        except Exception:
            return None
        if bot.status in {
            "creator",
            "administrator",
        }:
            try:
                await runtime.tenants.verify_designation(uid, row["chat"], actor.status)
                if versions(runtime.store, row["chat"]) != before:
                    return None
            except Exception:
                return None
            return row
        return None

    async def bounded(row):
        try:
            return await asyncio.wait_for(check(row), timeout)
        except TimeoutError:
            return None

    selected = []
    for start in range(0, len(rows), concurrency):
        selected.extend(
            row
            for row in await asyncio.gather(
                *(bounded(row) for row in rows[start : start + concurrency])
            )
            if row is not None
        )
    return selected
