"""耗时观测：判读 / 上站各一条埋点，按时间窗算分布。

2026-12-13 补埋点：之前只有抓取有计时，判读（实测 90~315 秒）和上站（1~2 秒）
全靠翻日志。这里只读 metrics 表，不改任何状态、不发请求。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from . import judge_script_usage, store

KIND_LABELS = {"judge": "判读", "publish": "上站"}
# 判读按「走哪条路」分开统计：直接事件是毫秒级，模型判读是分钟级，
# 混在一起算中位数会掩盖「模型到底慢在哪」。
MODE_LABELS = {
    "model": "模型",
    "direct": "直接事件",
    "direct_agent": "直接事件改走模型",
    "fingerprint": "指纹",
    "raw_only": "仅原始字节",
}


def _percentile(values: list[int], ratio: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * ratio))))
    return ordered[index]


def _seconds(ms: int) -> str:
    if ms >= 1000:
        return "%.1fs" % (ms / 1000.0)
    return "%dms" % ms


def _median(values: list[int]) -> int:
    return _percentile(values, 0.5)


def _detail(row: dict[str, Any]) -> dict[str, Any]:
    try:
        value = json.loads(str(row.get("detail_json") or "{}"))
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _agent_usage(details: list[dict]) -> list[str]:
    lines = []
    samples = [row for row in details if type(row.get("script_total")) is int]
    if samples:
        total = sum(row["script_total"] for row in samples)
        affected = sum(row["script_total"] > 0 for row in samples)
        categories = []
        for key, label in (("search", "定位"), ("diff", "差异"), ("json", "JSON"),
                           ("answer", "成稿"), ("other", "其他")):
            values = [row["script_purposes"].get(key) for row in samples
                      if isinstance(row.get("script_purposes"), dict)]
            categories.append(f"{label} {sum(v for v in values if type(v) is int)}")
        lines.append(f"临时脚本估计 {total} 次，涉及 {affected}/{len(samples)} 次判读"
                     f"（{'、'.join(categories)}）")
        if breakdown := judge_script_usage.search_breakdown(samples):
            lines.append(breakdown)
    reviews = [row for row in details if row.get("review_status")]
    if reviews:
        counts = [f"{label} {sum(row['review_status'] == key for row in reviews)}"
                  for key, label in (("pass", "通过"), ("correct", "更正"),
                                     ("rejudge", "需重判"), ("incomplete", "未完成"))]
        lines.append("独立复核 " + "、".join(counts))
    return lines


def summarize(conn, *, days: int = 7, now: datetime | None = None) -> str:
    """按最近 N 天打印判读 / 上站耗时分布；没有记录时明确说没有。"""
    days = max(1, int(days))
    current = now or datetime.now(timezone.utc)
    since = (current - timedelta(days=days)).astimezone().isoformat(timespec="seconds")
    rows = store.metrics_since(conn, since)
    if not rows:
        return "耗时观测（最近 %d 天）：没有记录（等下一次判读 / 上站）" % days

    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row["kind"]), []).append(row)

    lines = ["耗时观测（最近 %d 天，共 %d 条）" % (days, len(rows)), ""]
    lines.append("类型    条数    中位        p90        最长")
    for kind in ("judge", "publish"):
        items = grouped.get(kind) or []
        if not items:
            continue
        values = [int(item["ms"]) for item in items]
        lines.append("%-6s  %4d    %-10s  %-10s  %s" % (
            KIND_LABELS.get(kind, kind), len(values),
            _seconds(_median(values)), _seconds(_percentile(values, 0.9)),
            _seconds(max(values))))
    for kind, items in grouped.items():
        if kind in ("judge", "publish"):
            continue
        values = [int(item["ms"]) for item in items]
        lines.append("%-6s  %4d    %-10s  %-10s  %s" % (
            kind, len(values), _seconds(_median(values)),
            _seconds(_percentile(values, 0.9)), _seconds(max(values))))

    judge_rows = grouped.get("judge") or []
    if judge_rows:
        modes: dict[str, list[int]] = {}
        for item in judge_rows:
            mode = str(_detail(item).get("mode") or "model")
            modes.setdefault(mode, []).append(int(item["ms"]))
        parts = ["%s %d 条（中位 %s）" % (
            MODE_LABELS.get(mode, mode), len(values), _seconds(_median(values)))
            for mode, values in sorted(modes.items(), key=lambda kv: -len(kv[1]))]
        lines.append("")
        lines.append("判读分路：" + "、".join(parts))

        model_rows = [item for item in judge_rows
                      if str(_detail(item).get("mode") or "model") == "model"]
        turns = [int(_detail(item).get("turns") or 0) for item in model_rows]
        tools = [int(_detail(item).get("tool_calls") or 0) for item in model_rows]
        cache = [int(_detail(item).get("cache_read") or 0) for item in model_rows]
        if model_rows and any(turns):
            lines.append("模型判读：轮次 中位 %d / 平均 %.1f；工具 中位 %d / 平均 %.1f；"
                         "缓存读 %.1fM token" % (
                             _median(turns), sum(turns) / float(len(turns)),
                             _median(tools), sum(tools) / float(len(tools)),
                             sum(cache) / 1000000.0))
        lines.extend(_agent_usage([_detail(item) for item in judge_rows]))
    return "\n".join(lines)
