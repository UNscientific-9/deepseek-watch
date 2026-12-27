"""把 judge_eval 的 summary.json 渲染成可读的 report.md。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pipeline import judge_script_usage

from .scorer import (
    _large_outputs,
    _num,
    _process,
    hard_totals,
    level_delta_text,
    review_label,
    score_template,
)

_COL = "| 组 | 变体 | 级别 | 参考级别 | 级别差 | 墙钟(s) | 建工作区(s) | 轮次 | 工具 | 工具错 | 形状校验 | 复核 | 答案 | 错误 |"
_SEP = "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"


def _num_text(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.1f}"
    return str(value)


def _qcheck_text(value: Any) -> str:
    if not isinstance(value, dict):
        return "—"
    return "PASS" if value.get("ok") else "FAIL"


def _build_seconds(row: dict[str, Any]) -> Any:
    build = row.get("build")
    if isinstance(build, dict):
        return build.get("build_seconds")
    return None


def _short_hash(value: Any) -> str:
    if not isinstance(value, str) or not value:
        return "—"
    return value[:12]


def _input_status(rows: list[dict[str, Any]], group: str) -> str:
    items = [row for row in rows if str(row.get("group") or "") == group]
    if len(items) < 2:
        return "—"
    fingerprints = [row.get("inputs") if isinstance(row.get("inputs"), dict) else {} for row in items]

    def same(key: str) -> bool | None:
        values = [item.get(key) for item in fingerprints]
        if any(not isinstance(value, str) or not value for value in values):
            return None
        return len(set(values)) == 1

    materials = same("materials")
    task_card = same("task_card")
    navigation = same("navigation")
    if materials and task_card and navigation:
        return "材料相同，任务卡/导航相同"
    parts = ["材料相同" if materials else "材料有变化" if materials is False else "材料未知"]
    states = (("任务卡", task_card), ("导航", navigation))
    changed = [label for label, state in states if state is False]
    unchanged = [label for label, state in states if state is True]
    unknown = [label for label, state in states if state is None]
    if changed:
        parts.append("/".join(changed) + "有变化")
    if unchanged:
        parts.append("/".join(unchanged) + "相同")
    if unknown:
        parts.append("/".join(unknown) + "未知")
    return "，".join(parts)


def _q_calls_text(row: dict[str, Any]) -> str:
    process = _process(row)
    total = process.get("q_calls_total")
    counts = process.get("q_subcommands")
    if total is None and not isinstance(counts, dict):
        return "—"
    details = ""
    if isinstance(counts, dict) and counts:
        ordered = sorted(counts.items(), key=lambda item: (-int(_num(item[1])), str(item[0])))
        details = " (" + ", ".join(f"{name}:{int(_num(value))}" for name, value in ordered) + ")"
    return f"{int(_num(total))}{details}"


def _large_outputs_text(row: dict[str, Any]) -> str:
    process = _process(row)
    if "tool_large_outputs" in process:
        return _num_text(process.get("tool_large_outputs"))
    if "tool_oversized_outputs" in process:
        return f"旧:{int(_large_outputs(process))}"
    return "—"


def _total_large_outputs(total: dict[str, Any]) -> str:
    value = str(total["tool_large_outputs"])
    return f"{value}（含旧）" if total.get("legacy_large_outputs") else value


def _row_line(row: dict[str, Any]) -> str:
    stats = row.get("stats") if isinstance(row.get("stats"), dict) else {}
    return "| " + " | ".join([
        str(row.get("group") or ""),
        str(row.get("variant") or ""),
        _num_text(row.get("level")),
        _num_text(row.get("reference_level")),
        level_delta_text(row),
        _num_text(row.get("wall_seconds")),
        _num_text(_build_seconds(row)),
        _num_text(stats.get("turns")),
        _num_text(stats.get("tool_calls")),
        _num_text(stats.get("tool_errors")),
        _qcheck_text(row.get("qcheck")),
        review_label(row),
        "是" if row.get("answer_written") else "否",
        str(row.get("error") or "").replace("|", "/")[:120],
    ]) + " |"


def _slowest_lines(rows: list[dict[str, Any]]) -> list[str]:
    items: list[tuple[float, str, str, str, str]] = []
    for row in rows:
        stats = row.get("stats") if isinstance(row.get("stats"), dict) else {}
        for item in stats.get("slowest") or []:
            if not isinstance(item, dict):
                continue
            ms = item.get("ms")
            if not isinstance(ms, (int, float)):
                continue
            kind = item.get("kind") or ("tool" if "tool" in item else "model")
            name = item.get("name") or item.get("tool") or "assistant"
            items.append((float(ms), str(row.get("group") or ""), str(row.get("variant") or ""),
                          str(kind), str(name)))
    items.sort(reverse=True)
    lines = ["| 组 | 变体 | 类型 | 名称 | 毫秒 |", "|---|---|---|---|---|"]
    lines += [f"| {group} | {variant} | {kind} | {name} | {ms:.0f} |"
              for ms, group, variant, kind, name in items[:10]]
    if not items:
        lines.append("| — | — | — | — | — |")
    return lines


def _fingerprint_lines(rows: list[dict[str, Any]]) -> list[str]:
    lines = [
        "## 输入指纹",
        "",
        "| 组 | 变体 | 工具 | 新旧材料 | 任务卡 | 导航 | 同组输入对照 |",
        "|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        inputs = row.get("inputs") if isinstance(row.get("inputs"), dict) else {}
        lines.append("| " + " | ".join([
            str(row.get("group") or ""),
            str(row.get("variant") or ""),
            _short_hash(inputs.get("tool")),
            _short_hash(inputs.get("materials")),
            _short_hash(inputs.get("task_card")),
            _short_hash(inputs.get("navigation")),
            _input_status(rows, str(row.get("group") or "")),
        ]) + " |")
    if not rows:
        lines.append("| — | — | — | — | — | — | — |")
    lines += ["", "> 「同组输入对照」只比较同组变体的新旧材料、任务卡和导航，工具属于待测变量。"]
    return lines


def _case_metric_lines(rows: list[dict[str, Any]]) -> list[str]:
    lines = [
        "## 按用例指标对照",
        "",
        "| 组 | 变体 | 墙钟(s) | 轮次 | 工具 | 输入 | 输出 | 缓存读 | 缓存写 | 重复bash | q.py调用 | head/sed | q+裁剪 | 工具输出字节 | 大输出(≥30KB) | 工具错 | 临时脚本 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        stats = row.get("stats") if isinstance(row.get("stats"), dict) else {}
        process = _process(row)
        lines.append("| " + " | ".join([
            str(row.get("group") or ""),
            str(row.get("variant") or ""),
            _num_text(row.get("wall_seconds")),
            _num_text(stats.get("turns")),
            _num_text(stats.get("tool_calls")),
            _num_text(stats.get("input")),
            _num_text(stats.get("output")),
            _num_text(stats.get("cache_read")),
            _num_text(stats.get("cache_write")),
            _num_text(process.get("bash_repeated")),
            _q_calls_text(row),
            _num_text(process.get("head_sed_calls")),
            _num_text(process.get("q_head_sed_calls")),
            _num_text(process.get("tool_output_bytes")),
            _large_outputs_text(row),
            _num_text(stats.get("tool_errors")),
            _num_text(process.get("script_total")),
        ]) + " |")
    if not rows:
        lines.append("| — | — | — | — | — | — | — | — | — | — | — | — | — | — | — | — | — |")
    lines += [
        "",
        "> 「重复bash」为第 2 次及以后的完全相同命令。q.py 只记录固定子命令计数，不记录命令内容。",
        "> 「临时脚本」按含自写脚本的命令或写入操作计次，包括成稿脚本。按常见写法估算，仅调用 q.py 不计。",
        "> 「大输出」按单次工具输出文本的 UTF-8 字节统计，固定阈值 ≥30KB（30 KiB，30720 字节）；旧 summary 无新字段时按旧值标「旧:」显示。",
    ]
    if breakdown := judge_script_usage.search_breakdown(_process(row) for row in rows):
        lines.extend(["", "> " + breakdown + "。按正则、行、字符截取、字面定位、其他的顺序归类，每次只计一类。"])
    return lines


def render_report(rows: list[dict[str, Any]], meta: dict[str, Any] | None = None,
                  *, current_cases_sha256: str | None = None) -> str:
    lines: list[str] = ["# 判读质量评测报告", ""]
    lines.append("> 注意：「形状校验」只查 JSON 形状和引文合规，不代表判读质量合格；「复核」为独立事实复核状态（通过/更正/需重判/未完成），仅通过或更正的终稿计为答案；「参考级别」来自 12-14 旧 B 答案，非独立复核，可能与当前材料不一致；级别差只作线索，质量结论以原文复核和「质量要点评分」表为准。")
    lines.append("")
    if meta:
        lines.append(f"- 生成时间：{meta.get('created_at', '—')}")
        lines.append(f"- 用例文件 sha256：{meta.get('cases_sha256', '—')}")
        if current_cases_sha256 and meta.get("cases_sha256"):
            same = current_cases_sha256 == meta.get("cases_sha256")
            lines.append(f"- 当前对照用例 sha256：{current_cases_sha256}（{'一致' if same else '⚠ 不一致；如运行时指定了其他用例，请用 report --cases 对照同一文件'}）")
        variants = meta.get("variants")
        if isinstance(variants, dict):
            for name in sorted(variants):
                info = variants[name] if isinstance(variants[name], dict) else {}
                lines.append(f"- 变体 {name}：模型 {info.get('model', '—')}（thinking={info.get('thinking', '—')}，timeout={info.get('timeout_seconds', '—')}s）")
        lines.append("")
    lines += ["## 逐组硬指标", "", _COL, _SEP]
    lines += [_row_line(row) for row in rows]
    row_hashes = {str(row.get("cases_sha256")) for row in rows if row.get("cases_sha256")}
    if len(row_hashes) > 1:
        lines += ["", "> ⚠ 逐行 cases_sha256 不一致：这张表可能混了不同版本的试卷。"]
    lines += [""] + _fingerprint_lines(rows)
    lines += [""] + _case_metric_lines(rows)
    lines += ["", "## 分变体合计", "",
              "| 变体 | 条数 | 判读条数 | 总墙钟(s) | 建工作区(s) | 全流程(s) | 轮次 | 工具调用 | 工具错 | 输入 | 输出 | 缓存读 | 缓存写 | 重复bash | q.py调用 | 二次裁剪 | 工具输出字节 | 大输出(≥30KB) | 花费 | 复核(通过/更正/需重判/未完成) | 更正处数 | 形状校验通过 | 失败 |",
              "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for total in hard_totals(rows):
        cells = [str(total[key]) for key in (
            "variant", "n", "judged", "wall_seconds", "build_seconds", "all_seconds", "turns",
            "tool_calls", "tool_errors", "input", "output", "cache_read", "cache_write",
            "bash_repeated", "q_calls_total", "head_sed_calls", "tool_output_bytes",
        )]
        cells.append(_total_large_outputs(total))
        cells.append(str(total["cost"]))
        cells.append("/".join(str(total[f"review_{status}"])
                              for status in ("pass", "correct", "rejudge", "incomplete")))
        cells.append(str(total["review_edits"]))
        cells.extend(str(total[key]) for key in ("qcheck_ok", "errors"))
        lines.append("| " + " | ".join(cells) + " |")
    lines += ["", "> 总墙钟只算判读；全流程 = 读取快照、配对、建工作区和判读，不含排队、归档、qcheck 或发布。"]
    lines += ["", "## 最慢步骤", ""] + _slowest_lines(rows)
    lines += ["", "## 质量要点评分（人工 / 复核子代理填）", "", score_template(rows), "",
              "> 命中填 hit / partial / missed；误报填 有 / 无；级别差已按 level − reference_level 自动算（same / ±1 / ≥2），参考级别非独立真值。",
              "> 硬指标只是成绩单，质量结论看这张表。", ""]
    return "\n".join(lines) + "\n"


def write_report(out_dir: str | Path, *, cases_path: str | Path | None = None) -> Path:
    root = Path(out_dir)
    rows = json.loads((root / "summary.json").read_text(encoding="utf-8"))
    meta_path = root / "run_meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else None
    path = root / "report.md"
    from . import runner
    path.write_text(render_report(rows, meta, current_cases_sha256=runner.cases_sha256(cases_path)), encoding="utf-8")
    return path
