"""判读质量评测的硬指标汇总与质量要点评分模板。

硬指标自动算；质量要点只出空表，由人 / 复核子代理填（第一版不自动打分）。
"""

from __future__ import annotations

from typing import Any

_REVIEW_STATUSES = frozenset(("pass", "correct", "rejudge", "incomplete"))
_REVIEW_LABELS = {
    "pass": "通过",
    "correct": "更正",
    "rejudge": "需重判",
    "incomplete": "未完成",
}


def _num(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _build_seconds(item: dict[str, Any]) -> float:
    build = item.get("build")
    if isinstance(build, dict):
        return _num(build.get("build_seconds"))
    return _num(item.get("build_seconds"))


def _process(item: dict[str, Any]) -> dict[str, Any]:
    stats = item.get("stats") if isinstance(item.get("stats"), dict) else {}
    process = stats.get("process")
    return process if isinstance(process, dict) else {}


def _large_outputs(process: dict[str, Any]) -> float:
    if "tool_large_outputs" in process:
        return _num(process.get("tool_large_outputs"))
    return _num(process.get("tool_oversized_outputs"))


def review_status(row: dict[str, Any]) -> str:
    for source in (row.get("stats"), row):
        if isinstance(source, dict):
            value = source.get("review_status")
            if isinstance(value, str) and value in _REVIEW_STATUSES:
                return value
    return ""


def review_edits(row: dict[str, Any]) -> int | None:
    for source in (row.get("stats"), row):
        if isinstance(source, dict):
            value = source.get("review_edits")
            if type(value) in (int, float) and value >= 0:
                return int(value)
    return None


def review_label(row: dict[str, Any]) -> str:
    status = review_status(row)
    if not status:
        return "—"
    label = _REVIEW_LABELS.get(status, status)
    edits = review_edits(row)
    if status == "correct" and edits is not None:
        return f"{label}({edits})"
    return label


def review_failed(row: dict[str, Any]) -> bool:
    return review_status(row) in {"rejudge", "incomplete"}


def level_delta_text(row: dict[str, Any]) -> str:
    """按实际 level 和 reference_level 给出可读的级别差。"""
    level = row.get("level")
    reference = row.get("reference_level")
    if type(level) is not int or type(reference) is not int:
        return "—"
    delta = level - reference
    if delta == 0:
        return "same"
    if delta == 1:
        return "+1"
    if delta == -1:
        return "-1"
    return "≥2" if delta > 0 else "≤-2"


def hard_totals(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按变体汇总硬指标：总数 + qcheck 通过 + 失败数。"""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row.get("variant") or ""), []).append(row)

    out: list[dict[str, Any]] = []
    for variant, items in grouped.items():
        stats = [item.get("stats") if isinstance(item.get("stats"), dict) else {} for item in items]
        judged = [item for item in items if item.get("wall_seconds") is not None]
        build_seconds = round(sum(_build_seconds(item) for item in items), 1)
        wall_seconds = round(sum(_num(item.get("wall_seconds")) for item in judged), 1)
        total: dict[str, Any] = {
            "variant": variant,
            "n": len(items),
            "judged": len(judged),
            "wall_seconds": wall_seconds,
            "build_seconds": build_seconds,
            "all_seconds": round(wall_seconds + build_seconds, 1),
            "qcheck_ok": sum(1 for item in items if (item.get("qcheck") or {}).get("ok")),
            "errors": sum(1 for item in items if item.get("error") or review_failed(item)),
        }
        for field in ("turns", "tool_calls", "tool_errors", "input", "output", "cache_read"):
            total[field] = int(sum(_num(s.get(field)) for s in stats))
        total["cache_write"] = int(sum(_num(s.get("cache_write")) for s in stats))
        processes = [_process(item) for item in items]
        for field in (
            "bash_commands", "bash_repeated", "q_calls_total", "head_sed_calls",
            "q_head_sed_calls", "tool_output_bytes", "script_total",
        ):
            total[field] = int(sum(_num(process.get(field)) for process in processes))
        total["tool_large_outputs"] = int(sum(_large_outputs(process) for process in processes))
        total["legacy_large_outputs"] = sum(
            1 for process in processes
            if "tool_large_outputs" not in process and "tool_oversized_outputs" in process
        )
        q_subcommands: dict[str, int] = {}
        for process in processes:
            counts = process.get("q_subcommands")
            if not isinstance(counts, dict):
                continue
            for name, value in counts.items():
                q_subcommands[str(name)] = q_subcommands.get(str(name), 0) + int(_num(value))
        total["q_subcommands"] = dict(sorted(q_subcommands.items()))
        total["cost"] = round(sum(_num(s.get("cost")) for s in stats), 4)
        for status in ("pass", "correct", "rejudge", "incomplete"):
            total[f"review_{status}"] = sum(1 for item in items if review_status(item) == status)
        total["review_edits"] = sum(review_edits(item) or 0 for item in items)
        out.append(total)
    return out


def score_template(rows: list[dict[str, Any]]) -> str:
    """生成质量要点评分表：级别差按 level 自动算，命中 / 误报 / 备注由人填。"""
    lines = [
        "| 组 | 变体 | 参考级别 | 必中要点 | 命中 | 级别差 | 误报 | 备注 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        points = row.get("points") or []
        text = "<br>".join(str(point) for point in points) if points else "（待补）"
        delta = level_delta_text(row)
        if delta == "—":
            delta = "待人工填"
        reference = row.get("reference_level")
        reference_text = "—" if reference is None else str(reference)
        lines.append(
            f"| {row.get('group', '')} | {row.get('variant', '')} | {reference_text} | "
            f"{text} | 待人工填 | {delta} | 待人工填 |  |"
        )
    return "\n".join(lines)
