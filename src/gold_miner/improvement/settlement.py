"""到期行情匹配。项目的无时区时间按上海本地时间解释。"""
from __future__ import annotations

from bisect import bisect_left
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta
from math import isfinite
from typing import Any
from zoneinfo import ZoneInfo

_SHANGHAI = ZoneInfo("Asia/Shanghai")
DEFAULT_HORIZON_HOURS = 24


def local_time(value: datetime | date | str) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime):
        value = datetime.combine(value, time.min)
    if value.tzinfo is not None:
        return value.astimezone(_SHANGHAI).replace(tzinfo=None)
    return value


def price_points(history: Any, now: datetime) -> list[tuple[datetime, float]]:
    """支持 timestamp/close 日线、Series、时间价格对和字典行。过滤未来及无效行情。"""
    if history is None:
        return []
    daily = hasattr(history, "columns")
    if daily:
        if "close" not in history:
            return []
        times = history.get("timestamp", history.get("date", history.index))
        history = zip(times, history["close"], strict=True)
    elif hasattr(history, "items"):
        history = history.items()

    points: dict[datetime, float] = {}
    conflicts = set()
    for row in history:
        try:
            if isinstance(row, Mapping):
                stamp = row.get("timestamp", row.get("date"))
                price = row.get("close", row.get("price"))
            else:
                stamp, price = row
            at = local_time(stamp)
            # SGE 日线日期标签为零点，收盘前不能使用当天的收盘价。
            if daily and at.time() == time.min:
                at = at.replace(hour=15, minute=30)
            price = float(price)
            if at <= now and isfinite(price) and price > 0:
                if at in points and points[at] != price:
                    conflicts.add(at)
                points[at] = price
        except (ValueError, TypeError, OverflowError):
            continue
    return sorted((at, price) for at, price in points.items() if at not in conflicts)


def due_quote(
    points: list[tuple[datetime, float]], due: datetime
) -> tuple[datetime, float] | None:
    """取到期起首条可用行情。最多等一个日线间隔，跨周末顺延，缺口过大不补。"""
    index = bisect_left(points, (due,))
    if index == len(points):
        return None
    at, price = points[index]
    deadline = due + timedelta(days=1)
    if deadline.weekday() >= 5:
        deadline += timedelta(days=7 - deadline.weekday())
    if due.weekday() >= 5:
        deadline = max(deadline, deadline.replace(hour=15, minute=30))
    if at > deadline:
        return None
    return at, price
