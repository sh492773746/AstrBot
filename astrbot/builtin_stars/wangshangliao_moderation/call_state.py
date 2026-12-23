"""Private, single-host control channel for a bounded server browser."""

from __future__ import annotations

import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from astrbot.core.utils.astrbot_path import get_astrbot_data_path


def call_directory() -> Path:
    """Return the private control directory, never a web-served path."""
    return Path(get_astrbot_data_path()) / "plugin_data/wangshangliao_moderation/calls"


class CallLease:
    """Hold the account lock and publish sanitized progress for one run."""

    def __init__(
        self, group: str, seconds: int, screen: str, *, run_id: str | None = None
    ):
        self.directory = call_directory()
        self.run_id = run_id or uuid4().hex
        if not re.fullmatch(r"[a-f0-9]{32}", self.run_id):
            raise ValueError("Invalid call lease")
        self.group = group
        self.seconds = seconds
        self.screen = screen

    @contextmanager
    def claim(self):
        """Prevent concurrent hosts even across an AstrBot restart."""
        import fcntl

        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.directory / "host.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.publish({"status": "starting"})
            try:
                yield self
            except BaseException:
                self.publish({"status": "failed", "cleanup": "unconfirmed"})
                raise
            finally:
                (self.directory / "stop").unlink(missing_ok=True)

    def stopping(self) -> bool:
        """Ignore stop requests for a different run."""
        try:
            return (self.directory / "stop").read_text() == self.run_id
        except FileNotFoundError:
            return False

    def publish(self, report: dict) -> None:
        """Atomically publish only UI-safe fields; never save room access data."""
        data = {
            "run_id": self.run_id,
            "group": self.group,
            "seconds": self.seconds,
            "screen": self.screen,
            "updated_at": int(time.time()),
        }
        for key in (
            "status",
            "started_at",
            "ends_at",
            "cleanup",
            "peer_observed",
            "provider_code",
            "reason",
            "sharing",
            "screen_stats",
        ):
            if key in report:
                data[key] = report[key]
        temp = self.directory / "status.tmp"
        temp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(temp, self.directory / "status.json")
