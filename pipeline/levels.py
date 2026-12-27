"""统一的级别定义。全项目只有这一处。"""

from __future__ import annotations

LEVEL_NOISE = 0
LEVEL_MINOR = 1
LEVEL_NOTABLE = 2
LEVEL_IMPORTANT = 3

LEVEL_LABEL = {
    LEVEL_NOISE: "噪音",
    LEVEL_MINOR: "轻微",
    LEVEL_NOTABLE: "值得看",
    LEVEL_IMPORTANT: "重要",
}


def event_level(event: dict) -> int | None:
    """事件行自带的级别；缺失 / 非法返回 None。"""
    raw = event.get("level") if isinstance(event, dict) else None
    if isinstance(raw, bool):
        return None
    try:
        level = int(raw)
    except (TypeError, ValueError):
        return None
    return level if 0 <= level <= 3 else None


def resolve_level(analysis: dict, event: dict) -> int | None:
    """最终级别：AI 终审优先，非法时回退事件行；两处都非法返回 None。

    上站（publish）与推送（notify）共用这一处口径，避免两条闸门各写一份。
    """
    raw = analysis.get("level") if isinstance(analysis, dict) else None
    if isinstance(raw, int) and not isinstance(raw, bool) and 0 <= raw <= 3:
        return raw
    return event_level(event)
