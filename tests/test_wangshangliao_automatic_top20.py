"""Automatic grants use yesterday's first thirty ranks without backfilling."""

import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from astrbot.builtin_stars.wangshangliao_moderation import automatic_whitelist
from astrbot.builtin_stars.wangshangliao_moderation.automatic_whitelist import (
    AutomaticWhitelist,
    read_automatic,
)


@pytest.mark.parametrize("thirtieth_count,expected", [(101, 30), (100, 29)])
@pytest.mark.parametrize("blocked", ["none", "blacklist", "removed"])
def test_yesterday_top_thirty_requires_over_one_hundred_without_backfill(
    tmp_path, monkeypatch, thirtieth_count, expected, blocked
):
    monkeypatch.setattr(automatic_whitelist, "instance_dir", lambda _: tmp_path)
    today = datetime.now(ZoneInfo("Asia/Shanghai")).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    monkeypatch.setattr(time, "time", lambda: today.timestamp() + 3600)
    mapping = {str(uid): str(uid + 1000) for uid in range(10, 45)}
    adapter = SimpleNamespace(
        account="1",
        config={
            "id": "top30",
            "enable": True,
            "enabled_groups": ["5"],
            "moderation": {"automation_enabled": True},
        },
        members={"5": mapping},
    )
    ranked = [
        (str(uid), f"Member {uid}", 200 - uid, today.timestamp() - 3600)
        for uid in range(10, 45)
    ]
    ranked[29] = ("39", "Member 39", thirtieth_count, today.timestamp() - 3600)
    if blocked == "blacklist":
        with closing(sqlite3.connect(tmp_path / "member_blacklist.sqlite3")) as db, db:
            db.execute("CREATE TABLE blacklist_entries(account,group_id,member,status)")
            db.execute("INSERT INTO blacklist_entries VALUES('1','5','38','active')")
    elif blocked == "removed":
        with closing(sqlite3.connect(tmp_path / "member_exemptions.sqlite3")) as db, db:
            db.execute(
                "CREATE TABLE speech_exemptions(account,group_id,member,enabled,created)"
            )
            db.execute(
                "INSERT INTO speech_exemptions VALUES('1','5','38',0,?)",
                (today.timestamp() + 1,),
            )
    expected -= int(blocked != "none")
    runtime = AutomaticWhitelist(None, None)
    assert (
        runtime.publish(
            adapter,
            "5",
            "1",
            mapping,
            (today - timedelta(days=1)).strftime("%Y-%m-%d"),
            today.timestamp(),
            ranked,
        )
        == expected
    )
    entries = read_automatic("top30", "1", "5")
    assert len(entries) == expected
    assert "29" in entries
    assert ("38" in entries) is (blocked == "none")
    assert ("39" in entries) is (thirtieth_count > 100)
    assert "40" not in entries
    assert "41" not in entries
