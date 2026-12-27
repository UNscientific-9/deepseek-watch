"""每日日报：把当天轮次、事件、来源状态与疑似噪音汇总成一页 markdown / 一封 HTML 邮件。

用途：影子观察期每天看一页就够，不用翻 journal。默认读 data_dir 下的
pipeline.sqlite3 与 ledger/<日期>.jsonl，写到 data_dir/reports/<日期>.md。

`--email` 额外把同一份数据渲染成 HTML 邮件发出去（E-04）。邮件走
`notify.send_report`，与告警邮件共用同一套 SMTP 配置和失败重试口径。
markdown 是原始记录（发给文件），HTML 是给人读的（发给邮箱），两者同源同数据。
"""

from __future__ import annotations

import argparse
import datetime
import html
import json
import os
import re
import sqlite3
from typing import Any

from . import config, ledger, levels, notify

SITE_URL = config.SITE_URL

# 标题 / 摘要里出现这些词、且当天没有逐字变化的事件，先单独列出来人工核对：
# 它们多半是「构建产物换名 / 只差 commit_id」这类技术噪音（D50 监控层要求）。
_NOISE_WORDS = ("重新构建", "重建", "仅有技术变化", "正文无变化", "仅构建版本",
                "前端构建", "文件改名")

# 级别 / 来源状态的文案与颜色。文案必须与站点 watchcloud/src/constants.js 一致：
# 邮件里说「值得看」，站点上看到的是同一个词，不能各说各的。级别词直接复用
# levels.LEVEL_LABEL（全项目唯一来源）；状态词的跨语言一致性由
# pipeline/tests/test_contract_crosslang.py 的 DisplayLabelContractTests 守护。
_LEVEL_LABELS = dict(levels.LEVEL_LABEL)
_LEVEL_COLORS = {3: "#c2410c", 2: "#1d4ed8", 1: "#6b7280", 0: "#9ca3af"}
_LEVEL_BG = {3: "#fff7ed", 2: "#eff6ff", 1: "#f3f4f6", 0: "#f9fafb"}
_STATUS_LABELS = {"ok": "正常", "warn": "延迟", "error": "异常", "unknown": "待采集"}
_STATUS_COLORS = {"ok": "#15803d", "warn": "#b45309", "error": "#b91c1c",
                  "unknown": "#6b7280"}
_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_FONT = ('-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",'
         '"PingFang SC",sans-serif')


def _safe(value: Any) -> str:
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\n", " ")


def _events(conn: sqlite3.Connection, day: str) -> list[sqlite3.Row]:
    conn.row_factory = sqlite3.Row
    return conn.execute(
        "SELECT id, created_at, source, level, title, summary, judged_at, published, "
        "changes_json FROM events WHERE created_at LIKE ? ORDER BY created_at",
        (day + "%",)).fetchall()


def _cycles(conn: sqlite3.Connection, day: str) -> list[sqlite3.Row]:
    conn.row_factory = sqlite3.Row
    # 数字日期前缀不涉及大小写。GLOB 能在现有 BINARY 时间索引按范围定位；
    # 其他输入仍沿用旧 LIKE 语义（包括调用方历史使用的通配符）。
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
        match_sql, pattern = "GLOB ?", day + "*"
    else:
        match_sql, pattern = "LIKE ?", day + "%"
    return conn.execute(
        "SELECT cycle_at, source, checked, changed, failed, parse_failed, complete, "
        "detail_json AS detail FROM cycle_reports WHERE cycle_at " + match_sql
        + " ORDER BY cycle_at", (pattern,)).fetchall()


def _status(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    conn.row_factory = sqlite3.Row
    return conn.execute(
        "SELECT source, status, last_ok_at, last_error, updated_at FROM source_status "
        "ORDER BY source").fetchall()


def _ledger_stats(data_dir: str, day: str) -> tuple[int, int]:
    """当天的总账条数与「判定有变化」的条数；明文和 .gz 都认（B-11 之后会压缩）。"""
    return ledger.count_day(data_dir, day)


def collect(data_dir: str, day: str | None = None) -> dict[str, Any]:
    """把一整天要用到的数据一次性读出来，markdown 与邮件共用同一份口径。"""
    day = day or datetime.date.today().isoformat()
    paths = config.data_paths(data_dir)
    conn = sqlite3.connect(str(paths.db))
    try:
        events = _events(conn, day)
        cycles = _cycles(conn, day)
        status = _status(conn)
    finally:
        conn.close()
    ledger_total, ledger_changed = _ledger_stats(data_dir, day)
    incomplete = [row for row in cycles if not int(row["complete"] or 0)]
    suspects = []
    for row in events:
        if int(row["level"] or 0) > 1:
            continue
        text = str(row["title"] or "") + str(row["changes_json"] or "")
        if any(word in text for word in _NOISE_WORDS):
            suspects.append(row)
    return {
        "day": day,
        "events": events,
        "cycles": cycles,
        "status": status,
        "incomplete": incomplete,
        "suspects": suspects,
        "ledger_total": ledger_total,
        "ledger_changed": ledger_changed,
        "failed": sum(int(row["failed"] or 0) for row in cycles),
        "parse_failed": sum(int(row["parse_failed"] or 0) for row in cycles),
        "cost": _cost_stats(cycles),
    }


# ---------------------------------------------------------------- markdown


def render_markdown(data: dict[str, Any]) -> str:
    day = data["day"]
    events = data["events"]
    cycles = data["cycles"]
    status = data["status"]
    incomplete = data["incomplete"]
    suspects = data["suspects"]

    lines = ["# 影子流水线日报 " + day, ""]
    lines.append("生成时间：" + datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    lines.append("")
    # 总览
    overview = ["| 轮次数 | " + str(len(cycles)) + " |",
                "| 不完整轮 | " + str(len(incomplete)) + " |",
                "| 抓取失败 | " + str(data["failed"]) + " |",
                "| 解析失败 | " + str(data["parse_failed"]) + " |",
                "| 新事件 | " + str(len(events)) + " |",
                "| 总账对象 | " + str(data["ledger_total"]) + "（有变化 "
                + str(data["ledger_changed"]) + "） |"]
    cost = data.get("cost") or {}
    if cost.get("rounds"):
        overview.append("| 平均每轮耗时 | " + f"{cost['avg_seconds']:.1f}" + " 秒 |")
        overview.append("| 抓取请求 | " + str(cost["requests"]) + " 次（304 "
                        + str(cost["not_modified"]) + " 次 / " + str(cost["share"]) + "%） |")
        overview.append("| 下载量 | " + _mb(cost["bytes"]) + " |")
        if cost.get("slowest_task"):
            overview.append("| 最慢任务 | " + _safe(cost["slowest_task"]) + "（平均 "
                            + f"{cost['slowest_seconds']:.1f}" + " 秒） |")
    lines += ["## 总览", "", "| 项目 | 数值 |", "|---|---|"] + overview + [""]
    # 来源状态
    lines += ["## 来源状态", "", "| 来源 | 状态 | 最后成功 | 最近错误 |", "|---|---|---|---|"]
    for row in status:
        lines.append("| " + _safe(row["source"]) + " | " + _safe(row["status"]) + " | "
                     + _safe(row["last_ok_at"]) + " | "
                     + _safe((row["last_error"] or "")[:80]) + " |")
    lines.append("")
    # 事件
    lines += ["## 事件", ""]
    if not events:
        lines.append("当天没有新事件。")
    else:
        lines += ["| 时间 | 来源 | 级别 | 标题 | 已判读 | 已发布 |", "|---|---|---|---|---|---|"]
        for row in events:
            lines.append("| " + _safe(row["created_at"]) + " | " + _safe(row["source"])
                         + " | " + str(row["level"]) + " | " + _safe(row["title"])
                         + " | " + ("是" if row["judged_at"] else "否")
                         + " | " + ("是" if row["published"] else "否") + " |")
    lines.append("")
    # 疑似噪音（D50 监控层）
    lines += ["## 疑似噪音（事件含构建 / 重建 / 改名字样且级别 <= 1，需人工核对）", ""]
    if not suspects:
        lines.append("没有命中。")
    else:
        for row in suspects:
            lines.append("- " + _safe(row["created_at"]) + " [" + _safe(row["source"])
                         + " " + str(row["level"]) + " 级] " + _safe(row["title"]))
    lines.append("")
    # 不完整轮
    lines += ["## 不完整轮", ""]
    if not incomplete:
        lines.append("当天所有轮次都完整。")
    else:
        for row in incomplete[:50]:
            lines.append("- " + _safe(row["cycle_at"]) + " " + _safe(row["source"])
                         + "：" + _safe((row["detail"] or "")[:160]))
        if len(incomplete) > 50:
            lines.append("- 另有 " + str(len(incomplete) - 50) + " 轮未列出")
    lines.append("")
    return "\n".join(lines)


def build_report(data_dir: str, day: str | None = None) -> str:
    return render_markdown(collect(data_dir, day))


# ---------------------------------------------------------------- 邮件渲染


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def _short(value: Any, limit: int = 130) -> str:
    text = " ".join(("" if value is None else str(value)).split())
    return text if len(text) <= limit else text[:limit] + "…"


def _stamp(value: Any) -> str:
    """2026-12-07T14:10:00+08:00 → 12-07 14:10；认不出来就原样返回。"""
    text = str(value or "")
    if len(text) >= 16 and text[4] == "-" and text[10] in "T ":
        return text[5:10] + " " + text[11:16]
    return text or "—"


def _detail_json(raw: Any) -> dict[str, Any]:
    """detail_json 解析成字典；坏数据当成空字典，日报不能因为它打不开。"""
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _cost_stats(cycles: list[sqlite3.Row]) -> dict[str, Any]:
    """昨天一天的开销：平均每轮耗时 / 抓取次数 / 304 比例 / 最慢的任务。

    cost 由 run.py 每个任务写进 cycle_reports.detail_json["cost"]（2026-12-08 起）；
    更早的数据没有这一段，跳过即可。以前日报只有「比了几项」，看不出花了多少。
    """
    per_round: dict[str, int] = {}
    per_task: dict[str, list[int]] = {}
    requests = not_modified = failed = downloaded = 0
    for row in cycles:
        detail = _detail_json(row["detail"])
        cost = detail.get("cost")
        if not isinstance(cost, dict):
            continue
        duration = int(cost.get("duration_ms") or 0)
        cycle_at = str(row["cycle_at"] or "")
        per_round[cycle_at] = per_round.get(cycle_at, 0) + duration
        task = str(detail.get("task") or "")
        if task:
            per_task.setdefault(task, []).append(duration)
        requests += int(cost.get("requests") or 0)
        not_modified += int(cost.get("not_modified") or 0)
        failed += int(cost.get("failed") or 0)
        downloaded += int(cost.get("bytes") or 0)
    rounds = len(per_round)
    slowest_task = ""
    slowest_ms = 0
    for task, values in per_task.items():
        average = sum(values) // len(values)
        if average > slowest_ms:
            slowest_task, slowest_ms = task, average
    return {
        "rounds": rounds,
        "avg_seconds": round(sum(per_round.values()) / 1000.0 / rounds, 1) if rounds else 0.0,
        "requests": requests,
        "not_modified": not_modified,
        "failed": failed,
        "bytes": downloaded,
        "share": int(round(100.0 * not_modified / requests)) if requests else 0,
        "slowest_task": slowest_task,
        "slowest_seconds": round(slowest_ms / 1000.0, 1),
    }


def _mb(value: Any) -> str:
    size = float(max(0, int(value or 0))) / 1048576.0
    return f"{size:.1f} MB"


def _detail_text(raw: Any, limit: int = 120) -> str:
    """不完整轮的 detail_json 是结构化记录，直接打印只会给读者看一坨 JSON。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
    except ValueError:
        return _short(text, limit)
    if isinstance(parsed, dict):
        notes = parsed.get("notes")
        if isinstance(notes, list) and notes:
            return _short("；".join(str(note) for note in notes), limit)
        task = parsed.get("task")
        if task:
            return _short(str(task), limit)
    return _short(text, limit)


def _level_of(row: sqlite3.Row) -> int:
    try:
        return int(row["level"] or 0)
    except (TypeError, ValueError):
        return 0


def _h2(text: str) -> str:
    return ('<h2 style="font-size:14px;font-weight:600;color:#374151;margin:26px 0 10px;'
            'padding-bottom:6px;border-bottom:1px solid #eef0f3">' + _esc(text) + "</h2>")


def _badge(level: int) -> str:
    color = _LEVEL_COLORS.get(level, "#9ca3af")
    return ('<span style="display:inline-block;font-size:11px;font-weight:600;'
            'line-height:18px;padding:0 8px;border-radius:9px;'
            'color:' + color + ";background:" + _LEVEL_BG.get(level, "#f9fafb") + '">'
            + _esc(_LEVEL_LABELS.get(level, "未知")) + "</span>")


def _stat_strip(data: dict[str, Any]) -> str:
    """四格数字：先看结论性数字，再往下看细节。"""
    events = data["events"]
    notable = sum(1 for row in events if _level_of(row) >= 2)
    abnormal = [row for row in data["status"]
                if str(row["status"] or "") not in ("ok",)]
    cells = (
        (len(events), "新事件", "#111827"),
        (notable, "值得看及以上", "#1d4ed8"),
        (len(data["incomplete"]), "不完整轮",
         "#b45309" if data["incomplete"] else "#111827"),
        (len(abnormal), "异常来源", "#b91c1c" if abnormal else "#111827"),
    )
    tds = []
    for value, label, color in cells:
        tds.append(
            '<td width="25%" style="padding:0 4px;vertical-align:top">'
            '<div style="background:#f5f6f8;border-radius:8px;padding:12px 6px;'
            'text-align:center">'
            '<div style="font-size:22px;font-weight:700;line-height:1.25;color:'
            + color + '">' + str(value) + "</div>"
            '<div style="font-size:12px;color:#6b7280;margin-top:2px">'
            + _esc(label) + "</div></div></td>")
    return ('<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            'style="border-collapse:collapse;margin:18px 0 6px"><tr>'
            + "".join(tds) + "</tr></table>")


def _event_card(row: sqlite3.Row) -> str:
    level = _level_of(row)
    meta = " · ".join([
        str(row["source"] or ""),
        str(row["created_at"] or "")[11:16] or str(row["created_at"] or ""),
        "已判读" if row["judged_at"] else "待判读",
        "已发布" if row["published"] else "未发布",
    ])
    summary = _short(row["summary"] or "")
    return (
        '<div style="border-left:3px solid ' + _LEVEL_COLORS.get(level, "#9ca3af")
        + ';padding:2px 0 2px 12px;margin:0 0 16px">'
        '<div style="margin-bottom:4px">' + _badge(level)
        + '<span style="font-size:12px;color:#9ca3af;margin-left:8px">'
        + _esc(meta) + "</span></div>"
        '<div style="font-size:15px;font-weight:600;color:#111827;line-height:1.5">'
        + _esc(row["title"]) + "</div>"
        + ('<div style="font-size:13px;color:#4b5563;line-height:1.65;margin-top:4px">'
           + _esc(summary) + "</div>" if summary else "")
        + "</div>")


def _event_table(rows: list[sqlite3.Row]) -> str:
    head = ('<tr>'
            '<th align="left" style="padding:7px 8px;background:#f5f6f8;'
            'font-size:12px;color:#6b7280;font-weight:600;border-bottom:1px solid #e5e7eb">时间</th>'
            '<th align="left" style="padding:7px 8px;background:#f5f6f8;'
            'font-size:12px;color:#6b7280;font-weight:600;border-bottom:1px solid #e5e7eb">来源</th>'
            '<th align="left" style="padding:7px 8px;background:#f5f6f8;'
            'font-size:12px;color:#6b7280;font-weight:600;border-bottom:1px solid #e5e7eb">级别</th>'
            '<th align="left" style="padding:7px 8px;background:#f5f6f8;'
            'font-size:12px;color:#6b7280;font-weight:600;border-bottom:1px solid #e5e7eb">标题</th>'
            "</tr>")
    body = []
    for row in rows:
        level = _level_of(row)
        body.append(
            "<tr>"
            '<td style="padding:7px 8px;font-size:12px;color:#6b7280;'
            'white-space:nowrap;border-bottom:1px solid #f3f4f6">'
            + _esc(str(row["created_at"] or "")[11:16]) + "</td>"
            '<td style="padding:7px 8px;font-size:12px;color:#6b7280;'
            'white-space:nowrap;border-bottom:1px solid #f3f4f6">'
            + _esc(row["source"]) + "</td>"
            '<td style="padding:7px 8px;font-size:12px;'
            'white-space:nowrap;border-bottom:1px solid #f3f4f6">'
            + _badge(level) + "</td>"
            '<td style="padding:7px 8px;font-size:13px;color:#374151;'
            'line-height:1.5;border-bottom:1px solid #f3f4f6">'
            + _esc(row["title"]) + "</td></tr>")
    return ('<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            'style="border-collapse:collapse;margin:0 0 4px">'
            "<thead>" + head + "</thead><tbody>" + "".join(body) + "</tbody></table>")


def _source_block(status: list[sqlite3.Row]) -> str:
    abnormal = [row for row in status if str(row["status"] or "") not in ("ok",)]
    normal = [row for row in status if str(row["status"] or "") == "ok"]
    parts = []
    for row in abnormal:
        state = str(row["status"] or "unknown")
        color = _STATUS_COLORS.get(state, "#6b7280")
        detail = _short(row["last_error"] or "", 100)
        parts.append(
            '<div style="margin:0 0 10px;font-size:13px;line-height:1.6">'
            '<span style="color:' + color + ';font-weight:600">● '
            + _esc(_STATUS_LABELS.get(state, state)) + "</span> "
            '<span style="font-weight:600;color:#111827">' + _esc(row["source"]) + "</span>"
            '<span style="color:#9ca3af"> · 最后成功 '
            + _esc(_stamp(row["last_ok_at"])) + "</span>"
            + ('<div style="color:#6b7280;margin-left:14px">' + _esc(detail) + "</div>"
               if detail else "")
            + "</div>")
    if normal:
        names = " / ".join(str(row["source"]) for row in normal)
        parts.append('<div style="margin:0;font-size:13px;color:#6b7280;line-height:1.6">'
                     '<span style="color:#15803d;font-weight:600">● 正常</span> '
                     + _esc(names) + "</div>")
    if not parts:
        parts.append('<div style="font-size:13px;color:#9ca3af">还没有来源状态记录。</div>')
    return "".join(parts)


def _cost_block(cost: dict[str, Any]) -> str:
    """运行开销：平均每轮多久、抓了多少次、多少是 304、最慢的是哪个任务。"""
    cells = [
        (f"{cost['avg_seconds']:.1f} 秒", "平均每轮"),
        (str(cost["requests"]), "抓取次数"),
        (str(cost["share"]) + "%", "304 命中"),
        (_mb(cost["bytes"]), "下载量"),
    ]
    tds = "".join(
        '<td style="padding:10px 12px;border-top:1px solid #eef0f3">'
        '<div style="font-size:16px;font-weight:600;color:#111827">' + _esc(value) + "</div>"
        '<div style="font-size:11px;color:#9ca3af;margin-top:2px">' + _esc(label) + "</div>"
        "</td>"
        for value, label in cells
    )
    slowest = ""
    if cost.get("slowest_task"):
        slowest = ('<div style="font-size:12px;color:#6b7280;margin-top:8px">最慢的任务：'
                   + _esc(cost["slowest_task"]) + "（平均 "
                   + f"{cost['slowest_seconds']:.1f}" + " 秒）</div>")
    return ('<table role="presentation" cellpadding="0" cellspacing="0" '
            'style="width:100%;border:1px solid #eef0f3;border-radius:8px;'
            'border-collapse:separate;overflow:hidden"><tr>' + tds + "</tr></table>" + slowest)


def _check_block(data: dict[str, Any]) -> str:
    """需要人工核对的部分：默认折在灰底块里，不抢主要信息的视线。"""
    blocks = []
    if data["suspects"]:
        items = "".join(
            '<li style="margin:3px 0">' + _esc(str(row["created_at"] or "")[11:16])
            + " · " + _esc(row["source"]) + " " + str(_level_of(row)) + " 级 · "
            + _esc(row["title"]) + "</li>" for row in data["suspects"])
        blocks.append(
            '<div style="font-size:13px;color:#6b7280;margin:0 0 4px">'
            "疑似噪音（含构建 / 重建 / 改名字样且级别 ≤ 1）</div>"
            '<ul style="margin:0 0 12px;padding-left:18px;font-size:13px;color:#4b5563;'
            'line-height:1.6">' + items + "</ul>")
    if data["incomplete"]:
        rows = data["incomplete"][:20]
        items = "".join(
            '<li style="margin:3px 0">' + _esc(_stamp(row["cycle_at"])) + " · "
            + _esc(row["source"]) + "：" + _esc(_detail_text(row["detail"]))
            + "</li>" for row in rows)
        more = ("" if len(data["incomplete"]) <= 20
                else '<div style="font-size:12px;color:#9ca3af">另有 '
                     + str(len(data["incomplete"]) - 20) + " 轮未列出</div>")
        blocks.append(
            '<div style="font-size:13px;color:#6b7280;margin:0 0 4px">不完整轮</div>'
            '<ul style="margin:0;padding-left:18px;font-size:13px;color:#4b5563;'
            'line-height:1.6">' + items + "</ul>" + more)
    if not blocks:
        return ""
    return ('<div style="background:#f9fafb;border:1px solid #eef0f3;border-radius:8px;'
            'padding:14px 16px;margin-top:8px">' + "".join(blocks) + "</div>")


def build_subject(data: dict[str, Any]) -> str:
    subject = f"[{config.SITE_NAME}] {data['day']} 日报：{len(data['events'])} 条新事件"
    troubles = []
    if data["incomplete"]:
        troubles.append(f"{len(data['incomplete'])} 轮不完整")
    if data["failed"] or data["parse_failed"]:
        # 只写非零项：0 的数字写进主题只会让人以为出事了
        parts = []
        if data["failed"]:
            parts.append(f"抓取失败 {data['failed']}")
        if data["parse_failed"]:
            parts.append(f"解析失败 {data['parse_failed']}")
        troubles.append(" / ".join(parts))
    if troubles:
        subject += "（" + "，".join(troubles) + "）"
    return subject


def _day_title(day: str) -> str:
    try:
        date = datetime.date.fromisoformat(day)
        return day + " " + _WEEKDAYS[date.weekday()]
    except ValueError:
        return day


def render_email(data: dict[str, Any]) -> tuple[str, str, str]:
    """返回 (主题, 纯文本, HTML)。

    纯文本直接用 markdown：不支持 HTML 的阅读器仍然能读到全部信息。
    HTML 重排成「先结论、再细节」：数字 → 重点 → 其他 → 来源 → 待核对。
    """
    subject = build_subject(data)
    markdown = render_markdown(data)
    notable = [row for row in data["events"] if _level_of(row) >= 2]
    others = [row for row in data["events"] if _level_of(row) < 2]

    parts = [
        '<div style="font-size:12px;color:#9ca3af;letter-spacing:.08em">'
        + _esc(config.SITE_NAME) + " · 每日日报</div>",
        '<h1 style="font-size:22px;font-weight:700;color:#111827;margin:6px 0 4px">'
        + _esc(_day_title(data["day"])) + "</h1>",
        '<div style="font-size:12px;color:#9ca3af">生成于 '
        + datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        + " · 轮次 " + str(len(data["cycles"]))
        + " · 抓取失败 " + str(data["failed"])
        + " · 解析失败 " + str(data["parse_failed"]) + "</div>",
        _stat_strip(data),
    ]

    if notable:
        parts.append(_h2("今日重点"))
        parts.extend(_event_card(row) for row in notable)

    if others:
        parts.append(_h2("其他记录"))
        parts.append(_event_table(others))

    if not data["events"]:
        parts.append(
            '<div style="background:#f9fafb;border:1px solid #eef0f3;border-radius:8px;'
            'padding:16px;margin:12px 0 0;font-size:13px;color:#6b7280;line-height:1.7">'
            "当天没有新事件。所有轮次都跑完了，没有检测到需要记录的变化。</div>")

    cost = data.get("cost") or {}
    if cost.get("rounds"):
        parts.append(_h2("运行开销"))
        parts.append(_cost_block(cost))

    parts.append(_h2("来源状态"))
    parts.append(_source_block(data["status"]))

    check = _check_block(data)
    if check:
        parts.append(_h2("需要人工核对"))
        parts.append(check)

    parts.append(
        '<div style="margin:26px 0 0;padding-top:14px;border-top:1px solid #eef0f3;'
        'font-size:12px;color:#9ca3af;line-height:1.7">'
        "本邮件由统一流水线自动生成，数据来自 " + _esc(data["day"]) + " 当天落库记录。<br>"
        + _esc(config.SITE_NAME) + "：<a href=\"" + _esc(SITE_URL)
        + '" style="color:#1d4ed8;text-decoration:none">' + _esc(SITE_URL) + "</a></div>")

    document = (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>" + _esc(subject) + "</title></head>"
        '<body style="margin:0;padding:24px 12px;background:#eef0f3;'
        "font-family:" + _FONT + ';line-height:1.6">'
        '<div style="max-width:640px;margin:0 auto;background:#ffffff;border:1px solid #e5e7eb;'
        'border-radius:12px;padding:28px">' + "".join(parts) + "</div></body></html>")
    return subject, markdown, document


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成影子流水线每日日报")
    parser.add_argument("--data-dir", required=True, help="流水线运行数据目录")
    parser.add_argument("--day", default="", help="日期（YYYY-MM-DD），默认昨天")
    parser.add_argument("--out", default="", help="输出文件路径，默认 <data-dir>/reports/<日期>.md")
    parser.add_argument("--email", action="store_true",
                        help="生成后把同一份内容渲染成 HTML 邮件发出去（E-04）")
    args = parser.parse_args(argv)
    # 这个任务在 07:00 跑，默认报「昨天」：报今天只会得到一份几乎空的半天报告。
    day = args.day or (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
    data = collect(args.data_dir, day)
    report = render_markdown(data)
    out = args.out or os.path.join(
        config.data_paths(args.data_dir).reports, day + ".md")
    # --out 可以只给文件名（不带目录）：dirname 为空时 makedirs("") 会抛
    # FileNotFoundError，日报整份生成不了。空目录就按当前目录处理。
    out_parent = os.path.dirname(out)
    if out_parent:
        os.makedirs(out_parent, exist_ok=True)
    with open(out, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(report)
    print("日报已生成：" + out)
    if args.email:
        subject, text, document = render_email(data)
        if not notify.send_report(subject, text, document):
            print("日报邮件未发出（邮件未配置或发送失败），见日志")
            return 1
        print("日报邮件已发出：" + subject)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
