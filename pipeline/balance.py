"""余额采样与日消耗计算。

旧链路（`webwatch/balance.py`）每 10 分钟采一次 `/user/balance`，按北京时间把
相邻两次余额的负向变化记到**前一次采样**那天，当天开始监控后的消耗超过 0.01 就
发一封邮件。新流水线只把余额写进基线、不做任何计算，所以「异常消耗」这条告警
在切换后会直接消失。

这里只搬计算部分（纯函数，不碰网络、不碰磁盘、不发信）：
存储由 compare 写进 `fingerprint.balance` 基线，发信由 run.py 负责。

几条不能丢的旧口径：
  - 相邻两点币种不同不能相减：CNY/USD 切换、赠送额度到期、退款冲正都会被误算成消耗；
  - 余额上升（充值 / 退款）不产生消耗，只有下降才记；
  - 消耗记在**前一次**采样那天：跨零点的那一段算到前一天，避免整段记到今天；
  - 同一金额的连续读数只保留最后一个时间，避免 10 分钟一个点把历史撑爆。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from . import store

# 旧链路阈值：项目自身指纹探测（常态 10 分钟、变化后 2 小时 5 分钟）约 0.01 元/天，超过 0.01 元就要提醒。
THRESHOLD = 0.01
KEEP_DAYS = 90
MAX_POINTS = 8000
# 北京时间：旧链路的「今天」按 UTC+8 切日，服务器在 UTC 时不能用本地时区。
BJ = timezone(timedelta(hours=8))


def parse_at(value: object) -> datetime | None:
    """解析 ISO 时间；没有时区按 UTC 处理，坏值返回 None。"""
    text = str(value or "").strip()
    if not text:
        return None
    parsed = store.parse_iso(text)
    if parsed is None:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _amount(value: object) -> float | None:
    try:
        number = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def add_point(points: list[dict[str, Any]], at: str, amount: float,
              currency: str) -> list[dict[str, Any]]:
    """追加一次读数；同一金额的连续读数只更新最后时间。"""
    if points:
        last = points[-1]
        last_at = parse_at(last.get("at"))
        last_amount = _amount(last.get("amount"))
        if (last_amount is not None and abs(last_amount - amount) < 1e-9
                and str(last.get("currency") or "") == str(currency or "")
                and last_at is not None):
            points[-1] = {**last, "at": at}
            return points
    points.append({"at": at, "amount": amount, "currency": str(currency or "")})
    return points


def ordered_points(points: list[dict[str, Any]]) -> list[tuple[datetime, dict[str, Any]]]:
    """按时间排序；解析不出时间的点直接丢掉。"""
    ordered: list[tuple[datetime, dict[str, Any]]] = []
    for point in points:
        if not isinstance(point, dict):
            continue
        point_at = parse_at(point.get("at"))
        if point_at is not None:
            ordered.append((point_at, point))
    ordered.sort(key=lambda item: item[0])
    return ordered


def daily_spend(points: list[dict[str, Any]], *,
                since: datetime | None = None,
                ordered: list[tuple[datetime, dict[str, Any]]] | None = None,
                ) -> dict[str, float]:
    """按北京时间把相邻两次余额的下降记到前一次采样那天。"""
    days: dict[str, float] = {}
    if ordered is None:
        ordered = ordered_points(points)
    for (first_at, first), (_second_at, second) in zip(ordered, ordered[1:]):
        if since is not None and first_at < since:
            continue
        # 币种不一致的相邻点不能相减；缺币种的老数据按同一币种处理。
        first_currency = str(first.get("currency") or "").strip().upper()
        second_currency = str(second.get("currency") or "").strip().upper()
        if first_currency and second_currency and first_currency != second_currency:
            continue
        first_amount = _amount(first.get("amount"))
        second_amount = _amount(second.get("amount"))
        if first_amount is None or second_amount is None:
            continue
        delta = second_amount - first_amount
        if delta < 0:
            day = first_at.astimezone(BJ).date().isoformat()
            days[day] = round(days.get(day, 0.0) + (-delta), 6)
    return days


def prune(points: list[dict[str, Any]], *, now: datetime,
          keep_days: int = KEEP_DAYS, max_points: int = MAX_POINTS) -> list[dict[str, Any]]:
    """只留最近 N 天的点；超过上限再截尾，避免历史无限增长。"""
    cutoff = now - timedelta(days=keep_days)
    kept: list[dict[str, Any]] = []
    for point in points:
        if not isinstance(point, dict):
            continue
        point_at = parse_at(point.get("at"))
        if point_at is not None and point_at >= cutoff:
            kept.append(point)
    if len(kept) > max_points:
        kept = kept[-max_points:]
    return kept


def summarize(points: list[dict[str, Any]], *, now: datetime, started_at: object,
              currency: str = "", amount: float | None = None) -> dict[str, Any]:
    """今天的消耗 / 开始监控后的消耗 / 昨天 / 近 7 天。

    与旧链路同口径：`today_spend` 是整天的下降合计，`today_spend_since_watch`
    只算开始监控之后的那一段——后者才是告警依据，否则接上第一天会把历史消耗全算进来。
    """
    ordered = ordered_points(points)
    days = daily_spend(points, ordered=ordered)
    started = parse_at(started_at)
    since_days = daily_spend(points, since=started, ordered=ordered) if started else {}
    today_date = now.astimezone(BJ).date()
    today = today_date.isoformat()
    yesterday = (today_date - timedelta(days=1)).isoformat()
    last7 = [(today_date - timedelta(days=index)).isoformat() for index in range(6, -1, -1)]
    return {
        "currency": currency,
        "amount": amount if amount is not None else 0.0,
        "today": today,
        "today_spend": round(days.get(today, 0.0), 6),
        "today_spend_since_watch": round(since_days.get(today, 0.0), 6),
        "yesterday": yesterday,
        "yesterday_spend": round(days.get(yesterday, 0.0), 6),
        "last7_spend": round(sum(days.get(day, 0.0) for day in last7), 6),
        "points": len(ordered),
    }


def alert_wanted(summary: dict[str, Any], last_alert_day: object) -> bool:
    """今天开始监控后的消耗超过阈值，且今天还没告过。"""
    try:
        spend = float(summary.get("today_spend_since_watch") or 0.0)
    except (TypeError, ValueError):
        return False
    return spend > THRESHOLD and str(last_alert_day or "") != str(summary.get("today") or "")
