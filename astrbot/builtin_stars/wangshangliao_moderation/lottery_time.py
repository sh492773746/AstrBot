"""Validate explicit Beijing lottery publication times independently of host time."""

import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

BEIJING = ZoneInfo("Asia/Shanghai")
MAX_SCHEDULE_DAYS = 30
START_GRACE_SECONDS = 60


def settlement_text(deadline, completed=None):
    """Describe the ledger marker, not a transfer of funds."""
    if completed is not None:
        actual = datetime.fromtimestamp(completed, BEIJING)
        return f"本期领奖登记已结束（北京时间 {actual:%m月%d日 %H:%M:%S}）。"
    expected = datetime.fromtimestamp(deadline, BEIJING)
    return f"领奖登记截止时间：北京时间 {expected:%m月%d日 %H:%M:%S}。"


def parse_start_at(value, *, future=False):
    """Parse an optional exact Beijing calendar minute.

    Args:
        value: Empty text for immediate publication or YYYY-MM-DDTHH:mm.
        future: Require a future instant within thirty days.

    Returns:
        A Unix timestamp, or zero for immediate publication.

    Raises:
        ValueError: If the input is invalid, past, or too far in the future.
    """
    if type(value) is not str:
        raise ValueError("开始时间须为北京时间日期和时刻，留空表示立即发送")
    if not value:
        return 0.0
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}", value):
        raise ValueError("开始时间格式：YYYY-MM-DD HH:mm（北京时间）")
    try:
        stamp = datetime.strptime(value.replace("T", " "), "%Y-%m-%d %H:%M")
        result = stamp.replace(tzinfo=BEIJING).timestamp()
    except (ValueError, OverflowError, OSError):
        raise ValueError("开始时间不是有效的北京时间日期和时刻") from None
    now = time.time()
    if future and not now < result <= now + MAX_SCHEDULE_DAYS * 86400:
        raise ValueError("开始时间须晚于现在，且在未来30天内（北京时间）")
    return result


def parse_draw_at(value):
    """Read a Beijing calendar deadline without interpreting the host timezone.

    Args:
        value: YYYY-MM-DDTHH:mm[:ss], or empty for a non-calendar draw.

    Returns:
        Exact Unix seconds or zero for a non-calendar draw.

    Raises:
        ValueError: For a malformed or nonexistent date or time.
    """
    if value == "":
        return 0
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}(:[0-9]{2})?", value
    ):
        raise ValueError("请选择开奖日期和时间（北京时间，精确到秒）")
    try:
        stamp = datetime.fromisoformat(value).replace(tzinfo=BEIJING)
        return int(stamp.timestamp())
    except (ValueError, OverflowError, OSError):
        raise ValueError("开奖日期或时间无效") from None


def validate_draw_time(deadline, starts, draw_on_full):
    """Check a calendar deadline both when saving and when publishing.

    Args:
        deadline: Calendar draw timestamp, or zero for a non-calendar draw.
        starts: Scheduled start timestamp, or zero for immediate publication.
        draw_on_full: Whether enrollment capacity triggers the draw.

    Raises:
        ValueError: For conflicting triggers or an invalid registration window.
    """
    if not deadline:
        return
    if draw_on_full:
        raise ValueError("报满开奖不能同时设置固定开奖时间")
    now = time.time()
    if deadline <= now:
        raise ValueError("开奖时间已过，请重新选择开奖日期和时间")
    if deadline <= starts:
        raise ValueError("开奖时间须晚于开始时间（北京时间）")
    if deadline > (starts or now) + 7 * 86400:
        raise ValueError("开奖时间须在报名开始后7天内")


def beijing_time(stamp):
    """Format a frozen instant explicitly in Beijing time.

    Args:
        stamp: Unix timestamp from the frozen lottery record.

    Returns:
        Calendar date, time and the explicit Beijing timezone label.
    """
    return (
        datetime.fromtimestamp(stamp, BEIJING).strftime("%Y-%m-%d %H:%M:%S")
        + "（北京时间）"
    )
