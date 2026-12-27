"""巡检入口：按来源跑一轮比对，产出每轮对比报告，并串起整条流水线。

用法：
    python -m pipeline.run --data-dir .tmp/pipeline-data          # 正式跑：判读 → 上站 → 通知（会外发）
    python -m pipeline.run --dry-run --data-dir .tmp/pipeline-data # 影子运行：判读并记录，不调官方 API、不推站点/不发通知
    python -m pipeline.run --source docs --force
    python -m pipeline.run --full        # 每日全量对账（D26）
    python -m pipeline.run --list        # 只看有哪些任务
    python -m pipeline.run --delivery [事件编号]  # 查事件上站/推送状态；不填编号列出最近 20 条
    python -m pipeline.run --no-judge --no-publish --no-notify    # 只采集比对

这一层做五件事：判断哪些任务到点、跑比对、写对比报告、把变化交给 AI 终审、
把已判读事件发布并通知。判级归判读的模型，抓取归 fetch/compare，
站点写入归 publish，通知归 notify——这里只负责按顺序接线。

硬规则：
- 每一个任务都必须留下一份对比报告（D23），报告里有每个对象的逐条结果；
- 只要有一个任务没比完，本轮就不许出现「没有变化」的结论（D24）；
- 时间预算到点就停，游标留给下一轮（D25）；
- 事件与判读证据包必须先于基线落盘：基线一旦抢在前面，这次变化就再也报不出来了；
- 影子运行（--dry-run）照常判读并写本地库，但不调用官方付费 API、不推站点、不发通知（D22）；
- 任一条事件判读 / 发布 / 通知失败都不许带崩整轮（D30）。

落盘顺序固定为「事件 / 判读材料 → 报告 → 基线 → 游标」。
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import logging
import os
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import closing
from typing import Any
from datetime import datetime, timedelta
from pathlib import Path

from . import (api, balance, compare, config, evidence, evidence_gaps, fetch, fsutil,
               jsonio, judge, judge_material, ledger, mem, metrics, notify, publish,
               store)

logger = logging.getLogger(__name__)

# 余额日消耗告警：今天已经告过就记下日期，同一自然日（北京时间）只发一封。
BALANCE_ALERT_DAY_KEY = "balance:last_alert_day"
# 指纹变化后 2 小时热窗的到期时间（ISO 文本，存 state 表）：窗内按 5 分钟一轮。
FINGERPRINT_HOT_UNTIL_KEY = config.FINGERPRINT_HOT_UNTIL_KEY

JUDGE_INPUT_PREFIX = store.JUDGE_INPUT_PREFIX
JUDGE_ERROR_PREFIX = store.JUDGE_ERROR_PREFIX
JUDGE_ALERTED_PREFIX = store.JUDGE_ALERTED_PREFIX
JUDGE_ATTEMPTS_PREFIX = config.JUDGE_ATTEMPTS_PREFIX
JUDGE_EXHAUSTED_PREFIX = store.JUDGE_EXHAUSTED_PREFIX
# F-07 防护：events 行被库外操作删掉、判读材料还在时，按 event id 记「已告警」，
# 避免每轮重复刷日志；孤儿消失后清掉。
ORPHAN_ALERTED_PREFIX = "orphan_alerted:"
DELIVERY_ALERT_PREFIX = "delivery_alert:"
# 达到重试上限后单独告警一次（不再每轮重复）；人工处理后清掉。
DELIVERY_EXHAUSTED_PREFIX = "delivery_exhausted:"
# 发布跨轮尝试次数与死信标记（D30）：状态页「待重试 / 死信」计数也读这两个前缀。
# 定义收在 store（发布侧统计同一口径），这里保留别名给本模块与测试使用。
PUBLISH_ATTEMPTS_PREFIX = store.PUBLISH_ATTEMPTS_PREFIX
PUBLISH_DEAD_PREFIX = store.PUBLISH_DEAD_PREFIX
# 通知失败也要有跨轮上限（C-05）：永久失败的收件人 / 群不能每 5 分钟重试一次，
# 一天 288 次、没有终点。前缀带 kind，和发布的分开算。
DELIVERY_ATTEMPTS_PREFIX = "delivery_attempts:"
DELIVERY_DEAD_PREFIX = "delivery_dead:"
# 每条事件最近一次发布 / 通知失败的原因：--delivery 查询用；成功时清掉。
DELIVERY_ERROR_PREFIX = store.DELIVERY_ERROR_PREFIX
DELIVERY_STATE_KEY = "delivery:last"
# 站点心跳推送失败（C-01）：同一故障只提醒一次；下一轮成功心跳立刻清标记。
HEARTBEAT_ALERT_KEY = "alert:heartbeat"
DELIVERY_LABELS = {"publish": "发布", "notify": "通知", "judge": "判读"}

# 退出码：systemd 只看非零。整轮硬失败必须非零，否则 systemctl --failed 看不见；
# 「上一轮还没结束」这类正常跳过必须是 0，否则每撞一次车就被记成 failed（A4）。
EXIT_OK = 0
EXIT_ROUND_FAILED = 1

# 同一故障 6 小时内只发一次告警，与 main 的 webwatch 口径一致
# （main:webwatch/run.py:83 FAILURE_ALERT_COOLDOWN_SECONDS）。
FAILURE_ALERT_COOLDOWN_SECONDS = 6 * 3600
# 单一来源连续多少轮「一项都没比成」才单独告警。5 分钟任务约 15 分钟、30 分钟
# 任务约 90 分钟：比一次网络抖动稳，又比等整轮全挂更早发现「某个来源瞎了」。
FAILURE_ALERT_STREAK_THRESHOLD = 3
# 连续不完整告警（R12）：单轮不完整是常态（预算用完、某个资源 5xx），连着两轮
# 没比完才是「这个任务一直没跑通」。只发一封，恢复后自动清空。
INCOMPLETE_ALERT_STREAK_THRESHOLD = 2


# 「比过」的状态：有任意一条，说明这个任务至少看到了真实内容。
_COMPARED_STATUSES = frozenset({
    compare.STATUS_CHANGED, compare.STATUS_UNCHANGED,
    compare.STATUS_NEW, compare.STATUS_GONE,
})
# 硬失败：抓取 / 解析出错。截断、跳过属于预算或未启用，不算故障。
_HARD_FAILURE_STATUSES = compare.INCOMPLETE_STATUSES - compare.SOFT_INCOMPLETE


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m pipeline.run", description="巡检一轮")
    parser.add_argument("--data-dir", default=None, help="数据目录（本地必须显式传）")
    parser.add_argument("--source", action="append", default=None,
                        help="只跑指定来源，可重复：--source docs --source chat")
    parser.add_argument("--force", action="store_true", help="忽略间隔，强制跑")
    parser.add_argument("--full", action="store_true",
                        help="每日全量对账（D26）：所有任务全部重比，不吃 304、不看游标")
    parser.add_argument("--dry-run", action="store_true",
                        help="影子运行：照常判读并写本地库，但不调官方 API、不推站点、不发通知")
    parser.add_argument("--only-judge", action="store_true",
                        help="只消费待判读队列：不采集、不比对、不发布（判读独立服务用）")
    parser.add_argument("--no-judge", action="store_true",
                        help="跳过 AI 终审（影子采集模式），事件留在待解读队列")
    parser.add_argument("--no-publish", action="store_true", help="不推送站点（不调用 publish）")
    parser.add_argument("--no-notify", action="store_true", help="不发邮件 / QQ（不调用 notify）")
    parser.add_argument("--list", action="store_true", help="列出所有任务后退出")
    parser.add_argument("--budget", type=int, default=None, help="本轮抓取时间预算（秒）")
    parser.add_argument("--check-channels", action="store_true",
                        help="检查站点 / 邮件 / QQ / 判读网关是否已就绪（只读环境变量）")
    parser.add_argument("--ledger", default=None, metavar="YYYY-MM-DD",
                        help="打印某一天的「被过滤清单」（差异总账）后退出")
    parser.add_argument("--delivery", nargs="?", const="", default=None,
                        metavar="EVENT_ID",
                        help="查事件上站/推送状态；不填事件编号则列出最近 20 条后退出")
    parser.add_argument("--metrics", nargs="?", type=int, const=7, default=None,
                        metavar="DAYS",
                        help="打印最近 N 天判读/上站耗时分布（只读，默认 7 天）后退出")
    parser.add_argument("--evidence", default=None, metavar="EVENT_ID",
                        help="查一条事件当时对应的原件与事件包（只读）后退出")
    parser.add_argument("--backup-evidence", action="store_true",
                        help="立刻给证据目录拍一份当天快照并清理过期快照后退出")
    return parser.parse_args(argv)


def _slot(moment: datetime, interval_seconds: int) -> int:
    """时间点所在的墙钟 interval 槽位（自 epoch 起按 interval 切块）。"""
    return int(moment.timestamp() // int(interval_seconds))


def _task_interval_seconds(conn, task: dict, now: datetime) -> int:
    """这一轮到点判断用的间隔：指纹热窗内用 5 分钟，其余读任务自己的 interval。"""
    interval = int(task["interval_seconds"])
    if str(task.get("id") or "") != "fingerprint.fp":
        return interval
    until = store.parse_iso(store.state_get(conn, FINGERPRINT_HOT_UNTIL_KEY, ""))
    if until is None:
        return interval
    if until.tzinfo is None:
        until = until.astimezone()
    if now < until:
        return config.FINGERPRINT_HOT_INTERVAL_SECONDS
    return interval


def _note_fingerprint_hot(conn, outcome, task: dict, cycle_at: str) -> None:
    """指纹真的变了 → 热窗从这一轮起续满 2 小时（窗内 5 分钟一轮）。"""
    if str(task.get("id") or "") != "fingerprint.fp":
        return
    signals = getattr(outcome, "signals", [])
    changed = any(isinstance(signal, dict)
                  and str(signal.get("kind") or "") == "fingerprint_change"
                  for signal in signals)
    if not changed:
        return
    base = store.parse_iso(cycle_at)
    if base is None:
        return
    if base.tzinfo is None:
        base = base.astimezone()
    until = base + timedelta(seconds=config.FINGERPRINT_HOT_WINDOW_SECONDS)
    store.state_set(conn, FINGERPRINT_HOT_UNTIL_KEY, until.isoformat(timespec="seconds"))


def _due_tasks(conn, *, only_sources: list[str] | None, force: bool,
               now: datetime | None = None) -> list[tuple[str, dict]]:
    """到点的任务：按墙钟 interval 槽位判断，同一窗口最多跑一次。

    不能用「now - last >= interval」：systemd 相邻两次启动常只差 295 秒左右，
    严格比较会把整轮 5 分钟任务跳过，实际间隔变成 9~10 分钟。槽位只比较
    「上次和这次是否落在同一个 interval 窗口」：秒级早晚不会造成跳轮，也不会
    在同一窗口内提前重复跑。
    """
    if now is None:
        now = datetime.now().astimezone()
    due: list[tuple[str, dict]] = []
    # 开关只拦「没人点名」的常规巡检：命令行 --source 是运维的显式操作，优先于配置。
    explicit = set(only_sources or ())
    for source_id, task in config.ALL_TASKS:
        if only_sources and source_id not in only_sources:
            continue
        if not explicit and not config.source_enabled(source_id):
            continue
        if force:
            due.append((source_id, task))
            continue
        interval = _task_interval_seconds(conn, task, now)
        last_raw = store.state_get(conn, "last_run:" + task["id"], "")
        try:
            last = datetime.fromisoformat(last_raw) if last_raw else None
        except ValueError:
            last = None
        if last is None:
            due.append((source_id, task))
            continue
        if last.tzinfo is None:
            last = last.astimezone()
        if _slot(now, interval) != _slot(last, interval):
            due.append((source_id, task))
    return due


# 每轮报告里存哪些信号字段：kind/detail 这些是轻的；before/after 是整段正文，
# 属于证据，绝不写进每轮报告（那会把库撑爆，而且报告要能反复查）。
_REPORT_SIGNAL_KEYS = ("kind", "page", "asset", "action", "ref_kind", "refs_only",
                       "detail", "text_changed_chars")
_MAX_SIGNALS_IN_REPORT = 40
_MAX_PRINTED_SIGNALS = 80


def _signal_view(signal: dict) -> dict:
    """单条信号 → 可入库的轻量视图（只有事实字段，不含级别）。"""
    return {key: signal[key] for key in _REPORT_SIGNAL_KEYS if key in signal}


def _decision(outcome: compare.Outcome) -> dict:
    """本轮信号的轻量视图 + 一个「尚未判读」的占位。

    代码不再给级别：level / reasons / by_level 恒为 0 与空，只是占位，真正级别由
    judge 落库时写入（模型看着原文 diff 定）。保留这三个键是为了事件行、每轮报告和
    证据包的结构不变，读历史数据的人也不必区分两套形状。
    """
    signals = outcome.signals
    return {
        "level": 0,
        "reasons": [],
        "by_level": {},
        "signals": [_signal_view(signal)
                    for signal in signals[:_MAX_SIGNALS_IN_REPORT]],
        "signals_total": len(signals),
    }


# ---------------------------------------------------------------- 事件与判读队列


def _parse_cycle_time(cycle_at: str) -> datetime:
    value = store.parse_iso(cycle_at) or datetime.now().astimezone()
    if value.tzinfo is None:
        value = value.astimezone()
    return value


def _content_signature(signals: list[dict]) -> str:
    """同来源同内容的稳定指纹（D38）。先把每条信号规范化再排序，避免顺序影响 id。

    semantic 是判读用的附加线索（i18n / class / 代码片段），旧正文缓存缺失时
    它不会出现；technical_note / code_added 也是从 semantic 派生的展示字段。
    它们不能参与事件身份，否则同一次变化在重试时会生成两条事件。
    """
    items = sorted(
        json.dumps(
            {key: value for key, value in signal.items()
             if key not in ("semantic", "technical_note", "code_added", "code_removed")}
            if isinstance(signal, dict) else signal,
            ensure_ascii=False, sort_keys=True, default=str,
            separators=(",", ":"))
        for signal in signals
    )
    return hashlib.sha256("\n".join(items).encode("utf-8")).hexdigest()[:16]


def _event_family_prefix(outcome: compare.Outcome) -> str:
    """同来源同任务的事件 id 前缀（不含内容指纹），回填查询按它圈定范围。"""
    return "pipeline:" + str(outcome.source) + ":" + str(outcome.task_id) + ":"


# 参与「同一版本只出一条事件」的跨来源闸门：只有 GitHub release 与 npm。
# 桌面端不参与：它的结构化字段（desktop_channels / desktop_files /
# desktop_release_dates）是站点下载区块的唯一来源，被合并掉就整块丢失；
# 版本号又常与 GitHub tag 同号（dsh-v0.2.2 / 0.2.2），只能独立成条。
# 页面类任务即使结构化里出现 version 也不在此列（手机 App 的 version 是
# 平台自己的版本，不能和 DSH 发版混为一谈）。
_RELEASE_COMPARE_KINDS = frozenset({"release", "npm"})
_RELEASE_TASK_IDS = frozenset({"harness.release", "harness.npm"})


def _structured_dict(raw: object) -> dict:
    """structured_json 字符串 -> 字典；坏数据 / 非对象一律当空对象。"""
    return jsonio.parse_json_object(raw, {})


def _iso_before(cycle_at: str, delta: timedelta) -> str:
    """轮次时间减去一个窗口，ISO 秒级文本（查询窗口边界用）。"""
    return (_parse_cycle_time(cycle_at) - delta).isoformat(timespec="seconds")


def _version_since_iso(cycle_at: str) -> str:
    """跨来源同版本去重的窗口起点（默认 30 天，见 store.VERSION_DEDUPE_WINDOW_DAYS）。"""
    return _iso_before(cycle_at, timedelta(days=store.VERSION_DEDUPE_WINDOW_DAYS))


def _release_version(row: dict, task: dict) -> str:
    """本轮事件的版本号（归一化）：只有发版类任务才有，取 structured 的 tag / version。"""
    if str(task.get("compare") or "") not in _RELEASE_COMPARE_KINDS:
        return ""
    structured = _structured_dict(row.get("structured_json"))
    return (store.normalize_version(structured.get("tag"))
            or store.normalize_version(structured.get("version")))


def _dedupe_version_event(conn, row: dict, outcome: compare.Outcome,
                          task: dict, cycle_at: str) -> str | None:
    """跨来源同版本闸门：None = 照常新建；空串 = 抑制；事件 id = 回填后复用。

    只对发版类任务生效（GitHub release / npm 版本 / 桌面端版本）：
      - 窗口内没有同版本事件 → 正常新建；
      - 同版本事件属于本任务 → 交给现有 D2 逻辑（调用点已先跑
        _backfill_release_event），行为不变；
      - 同版本事件来自别的发版任务：本轮带更新日志、旧事件没有 → 合并回填并
        重新上站；其余情况一律不新建事件。
    抑制 / 回填都会写进 outcome.notes，不静默吞掉。
    """
    version = _release_version(row, task)
    if not version:
        return None
    old = store.find_version_event(conn, version, _version_since_iso(cycle_at),
                                   task_ids=_RELEASE_TASK_IDS)
    if old is None:
        return None
    old_id = str(old.get("id") or "")
    old_task = store.event_task_id(old_id)
    task_id = str(task.get("id") or outcome.task_id)
    if old_id.startswith(_event_family_prefix(outcome)):
        return None  # 同一任务：保持现有 D2 行为不变
    old_structured = _structured_dict(old.get("structured_json"))
    old_note = old_structured.get("release_note")
    note = _structured_dict(row.get("structured_json")).get("release_note")
    if (isinstance(note, dict) and note.get("blocks")
            and not (isinstance(old_note, dict) and old_note.get("blocks"))):
        # 先到的那条缺更新日志（npm 就没有）：保留原有全部字段，只补日志，
        # 让事件重新上站；判读结论不动（reopen_event 的语义）。
        merged = dict(old_structured)
        merged["release_note"] = note
        store.reopen_event(conn, old_id, json.dumps(merged, ensure_ascii=False, default=str))
        _clear_delivery_state(conn, "publish", old_id)
        outcome.notes.append(
            "同版本 " + version + " 已由 " + old_task + " 发布，"
            + task_id + " 本次的更新日志已回填到该事件并重新上站")
        return old_id
    outcome.notes.append(
        "同版本 " + version + " 已由 " + old_task + " 发布，"
        + task_id + " 本次不再单独出事件")
    return ""


def _event_prefix(outcome: compare.Outcome, signature: str | None = None) -> str:
    if signature is None:
        signature = _content_signature(outcome.signals)
    return _event_family_prefix(outcome) + signature + ":"


def _event_id(outcome: compare.Outcome, cycle_at: str,
              signature: str | None = None) -> str:
    """内容指纹 + 日期：同一天同内容落到同一条事件，跨天再出现可重新成条。"""
    return (_event_prefix(outcome, signature) + _parse_cycle_time(cycle_at).strftime("%Y%m%d"))


def _since_iso(cycle_at: str) -> str:
    return _iso_before(cycle_at, timedelta(hours=24))


def _page_version(outcome) -> str:
    """本轮页面版本：变化页面的内容哈希（事实）。

    为什么不再读 build_meta：抽取层下线后比对层只产 5 种事实，build_meta 信号已经
    不存在，读它恒返回空串。版本号一空，store 的两道合并闸门就全废——
    find_recent_page_event 只认「带版本的事件」，find_page_version_event 又要求版本
    相等，结果是同一次发布被拆成多轮时出好几条互不相干的事件。

    为什么用「变化页面的内容哈希」而不是「主页面哈希」：版本号必须跟着事件内容走。
    拿一个长期不变的页面当版本号，相隔几周的两次真实改动会撞成同一条事件
    （find_page_version_event 的窗口是 30 天）。反过来，只改了前端文件、页面 HTML
    没变的那一轮返回空串，交给 _store_one_event 里「30 分钟内继承 base_version」
    那一路合并——两条路合起来才覆盖「同一次发布被拆成多轮」的两种形态。

    多页任务（文档站）一次改了多页时，把各页哈希按地址排序后再取摘要：只要变化
    集合不同就是不同版本，不会被误并。
    """
    pairs: list[list[str]] = []
    for result in getattr(outcome, "results", None) or []:
        after = str(getattr(result, "norm_sha", "") or getattr(result, "raw_sha", "") or "")
        before = str(getattr(result, "before_norm_sha", "") or
                     getattr(result, "before_raw_sha", "") or "")
        if not after or not before or after == before:
            # 只有「这一轮真的变了」的页面才进版本号：没变的页面哈希在轮次之间
            # 恒等，拿它当版本号等于没有版本号。
            continue
        pairs.append([str(getattr(result, "key", "") or ""), after])
    if not pairs:
        return ""
    pairs.sort()
    if len(pairs) == 1:
        # 单页变化：直接就是这一页的内容哈希，库里看得懂、也对得上证据里的文件。
        return pairs[0][1]
    digest = hashlib.sha256(json.dumps(pairs, ensure_ascii=False).encode("utf-8")).hexdigest()
    return digest[:16]


def _event_compare_kind(task: dict, signals: list[dict]) -> str:
    """事件种类：公告变化优先于任务默认种类（站点有独立的平台公告标签）。"""
    for signal in signals:
        if isinstance(signal, dict) and signal.get("kind") == "banner":
            return "banner"
    return str(task.get("compare") or "page")


def _event_row(event_id: str, outcome: compare.Outcome, decision: dict,
               task: dict) -> dict:
    label = str(task.get("label") or task.get("id") or outcome.task_id)
    level = int(decision.get("level") or 0)
    # 技术变化组随事件一起落库：站点 /changes 页的逐行 diff 靠它，不能在发布时
    # 只剩 AI 的 claim/quote（那样「查看完整对比」会退化成纯摘要）。
    changes = publish.build_signal_changes(outcome.signals, level=level, event_id=event_id)
    # 事件种类按本轮信号内容决定：平台公告不能被任务默认的 asset 盖成「前端资源」。
    compare_kind = _event_compare_kind(task, outcome.signals)
    # D31 / D32：站点详情页要读的结构化字段（App 平台/版本、DSH 桌面下载链接）。
    # 从同一批信号里整理，事件入库时一次写清，发布时直接合并进 payload。
    structured = publish.build_structured(outcome.signals, kind=compare_kind)
    # D39 补口：这条事件当时对应哪份原件 + 事件包在哪。
    # 事件包要等判读成功才落盘，这里先记路径（只由事件 id 决定，不会变）。
    # 指针为空（没写证据 / 证据落盘失败）时留空对象，表示「这条事件没有登记」，
    # 不能拿它去猜文件位置。
    refs = dict(getattr(outcome, "evidence_refs", None) or {})
    if refs:
        refs["bundle"] = evidence.bundle_rel(event_id)
        changes = publish.fill_change_diffs_from_evidence(
            changes, refs=refs, signals=outcome.signals)
    return {
        "id": event_id,
        "source": str(outcome.source),
        "kind": compare_kind,
        # 规则直出的 title / summary 只供本地排查；publish 只使用 AI 终审内容（D1/D5）。
        "title": label + "：检测到变化",
        "summary": "",
        "level": level,
        "changes_json": json.dumps(changes, ensure_ascii=False, default=str),
        "structured_json": json.dumps(structured, ensure_ascii=False, default=str),
        # 站点详情页「变化处」沿用旧链路的信号数口径；变化组会被截到 48 组，
        # 组数不能反推信号数，所以在事件行上单独记一份原始条数。
        "signal_count": len(outcome.signals),
        "evidence_json": json.dumps(refs, ensure_ascii=False, default=str),
    }


def _judge_input(package: dict) -> dict:
    """落进 state 的判读材料：完整 signals + 规则摘要，不含重复的 texts。

    直出文案按需重建引文；保留 signals 才能让判读失败的事件
    在下一轮继续重试，而不是把变化永远留在「待解读」里（D5 / D0-1）。
    """
    return {
        "task_id": str(package.get("task_id") or ""),
        "source": str(package.get("source") or ""),
        "complete": bool(package.get("complete")),
        "signals": package.get("signals") or [],
        "rule": package.get("rule") or {"level": 0, "reasons": [], "by_level": {}},
        "notes": package.get("notes") or [],
        "incomplete": package.get("incomplete") or [],
        # 判读材料的版本：判读期间采集合并新一轮会换掉整份材料，旧结论必须作废。
        "rev": uuid.uuid4().hex,
    }


def _judge_input_key(event_id: str) -> str:
    return JUDGE_INPUT_PREFIX + event_id


def _load_judge_input(conn, event_id: str) -> dict | None:
    return jsonio.parse_json_object(store.state_get(conn, _judge_input_key(event_id), ""), None)


def _outcome_from_judge_input(data: dict, event_id: str) -> dict:
    # results 用 dict 即可：judge.build_package 只按字段读取，不依赖 ObjectResult。
    return {
        "event_id": event_id,
        "task_id": str(data.get("task_id") or ""),
        "source": str(data.get("source") or ""),
        "complete": bool(data.get("complete")),
        "signals": data.get("signals") or [],
        "results": [item for item in data.get("incomplete") or []
                    if isinstance(item, dict)],
        "notes": data.get("notes") or [],
        "judge_rev": str(data.get("rev") or ""),
    }


def _split_outcome_by_platform(outcome: compare.Outcome, task: dict) -> list[compare.Outcome]:
    """D31：App 的 iOS / Android 必须分开成条。

    同一个任务里两个平台同一轮都变了时，合成一条事件会让站点只能按单平台渲染
    （payload.platform 只有一个值）。这里按信号里的 platform 把 results 分组，
    每组复制成独立 outcome；事件 id 仍由各自信号内容决定，所以分开后不会互相覆盖。
    其它任务、或只有一个平台时原样返回，不做任何拆分。
    """
    if str(task.get("compare") or "") != "app":
        return [outcome]
    platforms = {str(signal.get("platform") or "") for signal in outcome.signals}
    platforms.discard("")
    if len(platforms) <= 1:
        return [outcome]
    groups: dict[str, list[compare.ObjectResult]] = {name: [] for name in sorted(platforms)}
    leftovers: list[compare.ObjectResult] = []
    for result in outcome.results:
        own = {str(signal.get("platform") or "") for signal in result.signals}
        own.discard("")
        if len(own) == 1:
            groups.setdefault(next(iter(own)), []).append(result)
        elif own:
            # 一条结果里混了多个平台：按平台拆成多份，保证每条只带自己的信号。
            for platform in sorted(own):
                groups.setdefault(platform, []).append(compare.ObjectResult(
                    key=result.key, status=result.status, detail=result.detail,
                    signals=[signal for signal in result.signals
                             if str(signal.get("platform") or "") == platform]))
        else:
            leftovers.append(result)
    parts: list[compare.Outcome] = []
    for platform in sorted(groups):
        if not groups[platform]:
            continue
        part = copy.copy(outcome)
        # 与平台无关的结果（汇总 / 未变化）两条事件都带上：判读材料里的失败项不丢。
        part.results = list(groups[platform]) + leftovers
        parts.append(part)
    return parts or [outcome]


def _store_events(conn, outcome: compare.Outcome, decision: dict, task: dict,
                  cycle_at: str) -> list[str]:
    """把本轮变化写成事件 + 判读材料；先于基线落盘（D0-1）。

    D38：同来源、同任务、同内容的事件在 24 小时内复用同一条，
    不会每轮重复建事件；不同任务 / 不同内容各自独立成条。
    D31：App 的 iOS / Android 同一轮都变化时分别成条，不合并成一条。
    D2：官方先发版本、后补说明时，内容指纹变了也回填同 tag 的旧事件（见
    _backfill_release_event），不新建同版本事件。
    跨来源：GitHub release / npm / 桌面端同一个版本只出一条事件（见
    _dedupe_version_event）；晚到的来源不建事件，先到的那条缺更新日志时回填。
    """
    event_ids: list[str] = []
    for part in _split_outcome_by_platform(outcome, task):
        event_id = _store_one_event(conn, part, decision, task, cycle_at)
        if event_id:
            event_ids.append(event_id)
    return event_ids


def _backfill_release_event(conn, row: dict, outcome: compare.Outcome,
                            cycle_at: str) -> dict | None:
    """D2：说明晚到的发版事件要回填到同 tag 的旧事件，而不是新建一条同版本事件。

    只在「本轮信号带 release_note、但库里 24 小时内同来源同任务同 tag 的事件
    还没有说明」时命中；命中后由调用方复用旧 id 重发，不重写判读材料。
    """
    structured = jsonio.parse_json_object(row.get("structured_json"))
    if not isinstance(structured, dict):
        return None
    tag = str(structured.get("tag") or "").strip()
    note = structured.get("release_note")
    if not tag or not isinstance(note, dict) or not note.get("blocks"):
        return None
    return store.find_pending_release_event(
        conn, _event_family_prefix(outcome), _since_iso(cycle_at), tag,
        source=str(outcome.source))


def _append_unique(existing, incoming) -> list:
    """保留原顺序和全部历史项；按稳定的 JSON 形状去重本轮条目。"""
    def key(item):
        return json.dumps(item, sort_keys=True, ensure_ascii=False, default=str)

    merged = list(existing or ())
    seen = {key(item) for item in merged}
    for item in incoming or ():
        value = key(item)
        if value not in seen:
            merged.append(item)
            seen.add(value)
    return merged


def _merge_page_round(conn, event_id: str, outcome: compare.Outcome,
                      decision: dict) -> str:
    """同一次页面发布的后续轮次：并进已有事件、重新判读，不新建第二条。"""
    existing = store.get_event(conn, event_id)
    if existing is None:
        return event_id
    old_changes = jsonio.parse_json_array(existing.get("changes_json"), [])
    new_changes = publish.build_signal_changes(
        outcome.signals, level=int(decision.get("level") or 0), event_id=event_id)
    publish.fill_change_diffs_from_evidence(
        new_changes, refs=outcome.evidence_refs, signals=outcome.signals)
    merged_changes = publish.merge_changes(old_changes, new_changes)
    piece = _judge_input(judge.build_package(outcome, decision, include_texts=False))
    # 判读成功后 state 里的材料会被删，而事件包存的是原文、不再存信号清单
    # （2026-12-10 口径），所以合并只能并入本轮信号。重判不会漏看前几轮：
    # 判读材料是按 refs["rounds"] 从证据原文重建的，模型看到的是全部轮次。
    old_input = _load_judge_input(conn, event_id) or {}
    signals = _append_unique(old_input.get("signals"), piece.get("signals"))
    rule = dict(old_input.get("rule") or {})
    new_rule = dict(piece.get("rule") or {})
    if int(new_rule.get("level") or 0) > int(rule.get("level") or 0):
        rule = new_rule
    merged_input = {
        "task_id": str(old_input.get("task_id") or piece.get("task_id") or ""),
        "source": str(old_input.get("source") or piece.get("source") or ""),
        "complete": bool(old_input.get("complete", True) and piece.get("complete", True)),
        "signals": signals,
        "rule": rule,
        "notes": _append_unique(old_input.get("notes"), piece.get("notes")),
        "incomplete": _append_unique(old_input.get("incomplete"), piece.get("incomplete")),
        # 换一份新材料就换 rev：正在跑的判读结论必须作废，不能覆盖合并后的内容。
        "rev": uuid.uuid4().hex,
    }
    refs = dict(getattr(outcome, "evidence_refs", None) or {})
    old_refs = jsonio.parse_json_object(existing.get("evidence_json") or "{}", {})
    if refs:
        rounds = list(old_refs.get("rounds") or [])
        if old_refs.get("round"):
            rounds.append(str(old_refs["round"]))
        if refs.get("round"):
            rounds.append(str(refs["round"]))
        refs["rounds"] = list(dict.fromkeys(rounds))
        history = dict(old_refs.get("round_files") or {})
        if old_refs.get("round") and old_refs.get("files"):
            history[old_refs["round"]] = old_refs["files"]
        if history:
            refs["round_files"] = history
        refs["bundle"] = evidence.bundle_rel(event_id)
        # 版本号只在「这一轮页面内容也变了」时才有。合并进来的补抓轮没有版本，
        # 直接拿空串覆盖会把事件原有的版本冲掉——第三轮就再也合并不上
        # （find_recent_page_event 只认带版本的事件）。所以空值一律继承旧事件。
        if not str(refs.get("version") or "") and old_refs.get("version"):
            refs["version"] = str(old_refs["version"])
        # 补抓前可能刚转正过一次全量快照，用它当旧版会吞掉首轮的变化。
        if old_refs.get("base_version"):
            refs["base_version"] = str(old_refs["base_version"])
    else:
        # 证据写盘失败（磁盘满 / 权限异常）的轮次没有 refs：不能拿空对象覆盖
        # 已有事件的 base_version / rounds，否则之后永远配不出判读材料。
        refs = old_refs
    # 信号明细只留本轮（见上），但条数是已经上过站的展示口径：合并后不能让
    # 一条老事件的「变化处」计数反而变少。
    merged_changes = publish.fill_change_diffs_from_evidence(
        merged_changes, refs=refs, signals=outcome.signals)
    signal_count = max(int(existing.get("signal_count") or 0), len(signals))
    store.merge_event_round(
        conn, event_id,
        judge_input=json.dumps(merged_input, ensure_ascii=False, default=str),
        changes_json=json.dumps(merged_changes, ensure_ascii=False, default=str),
        evidence_json=json.dumps(refs, ensure_ascii=False, default=str),
        signal_count=signal_count,
    )
    # 内容变了，旧的发布失败计数 / 死信标记 / 通知失败原因都不再成立。
    _clear_delivery_state(conn, "publish", event_id)
    logger.info("事件 %s 合并同版本新一轮（round=%s），重新判读", event_id, refs.get("round") or "")
    return event_id


def _store_one_event(conn, outcome: compare.Outcome, decision: dict, task: dict,
                     cycle_at: str) -> str:
    signature = _content_signature(outcome.signals)
    prefix = _event_prefix(outcome, signature)
    existing = store.find_recent_event(
        conn, prefix, _since_iso(cycle_at), source=str(outcome.source))
    if existing is not None:
        event_id = str(existing["id"])
        existing_full = store.get_event(conn, event_id) or existing
        old_refs = jsonio.parse_json_object(existing_full.get("evidence_json") or "{}", {})
        new_refs = dict(getattr(outcome, "evidence_refs", None) or {})
        gap = evidence_gaps.load(conn, event_id)
        # 同签名复用不能漏补：老事件没有原件指针、还没判完、或判完标了「待核实」，
        # 只要本轮真的带来了新原件（新轮次 / 新文件 / 新 base），就并进原事件重判。
        # 普通完整事件（已判读且无缺件记录）保持原行为，不从无关新轮次推断重判。
        if (gap is not None or not old_refs or not existing_full.get("judged_at")) \
                and evidence_gaps.has_new_evidence(old_refs, new_refs):
            return _merge_page_round(conn, event_id, outcome, decision)
    else:
        # 同一次页面发布被拆成多轮（例如首轮抓取不完整、下一轮补抓）：
        # 同 source / task / 页面版本只保留一条事件，后续轮次并进已有事件重判。
        page_version = _page_version(outcome)
        task_id = str(getattr(outcome, "task_id", "") or "")
        refs = dict(getattr(outcome, "evidence_refs", None) or {})
        base_version = str(refs.get("base_version") or "")
        # 补抓轮次可能没有 build_meta 信号：继承最近 30 分钟内、同 base 的页面
        # 版本（同一次发布的后续轮次）；有 build_meta 时只允许同版本合并。
        recent = store.find_recent_page_event(
            conn, str(outcome.source), task_id,
            _iso_before(cycle_at, timedelta(minutes=30)), base_version)
        if recent is not None and (not page_version
                                   or page_version == recent["version"]):
            return _merge_page_round(conn, str(recent["id"]), outcome, decision)
        if page_version:
            version_event = store.find_page_version_event(
                conn, str(outcome.source), task_id, page_version, _since_iso(cycle_at))
            if version_event is not None:
                return _merge_page_round(conn, str(version_event["id"]), outcome, decision)
        event_id = _event_id(outcome, cycle_at, signature)
        existing = store.get_event(conn, event_id)
        if existing is None:
            row = _event_row(event_id, outcome, decision, task)
            backfilled = _backfill_release_event(conn, row, outcome, cycle_at)
            if backfilled is not None:
                # 同版本事件的补充说明：复用旧 id 重发，事件总数不增加。
                # 判读材料与 judged_at 都不动——判读结论对这条事件仍然成立。
                store.reopen_event(conn, str(backfilled["id"]), str(row["structured_json"]))
                _clear_delivery_state(conn, "publish", str(backfilled["id"]))
                return str(backfilled["id"])
            # 同一版本可能已经由另一个发版任务（npm / GitHub / 桌面端）发过：
            # 晚到的来源不再单独出事件；先到的那条缺更新日志时回填并重新上站。
            deduped = _dedupe_version_event(conn, row, outcome, task, cycle_at)
            if deduped is not None:
                return deduped
            store.upsert_event(conn, row)

    if existing is None or not existing.get("judged_at"):
        # 判读材料即使写失败，事件也已经在库里；下一轮会重新写材料并重试判读。
        # 材料已经存在且可解析时不再重建：事件 id 是内容指纹，同一 id 的材料不会变。
        # 事件包不在这里写：它要的是判读工作目录原文，判读成功后才存在
        # （judge.finalize → judge_archive → evidence.save_bundle）。
        if _load_judge_input(conn, event_id) is None:
            package = judge.build_package(outcome, decision, include_texts=False)
            material = _judge_input(package)
            store.state_set(conn, _judge_input_key(event_id),
                            json.dumps(material, ensure_ascii=False, default=str))
    return event_id


# 通知死信冷却（C-05）：到上限后停止自动重试，但过了冷却期自动再给一次机会。
# 不要求人工改库：坏收件人修好之后，最多等一个冷却期就会自己恢复。
NOTIFY_DEAD_COOLDOWN = timedelta(hours=6)


def _dead_cooldown_over(marked: str) -> bool:
    """死信标记是否已过冷却期；标记读不出来按「过了」处理，宁可多试一次。"""
    if not marked:
        return False
    moment = store.parse_iso(marked)
    if moment is None:
        return True
    return datetime.now().astimezone() - moment >= NOTIFY_DEAD_COOLDOWN


def _attempts(conn, prefix: str, event_id: str) -> int:
    return store.nonnegative_int(store.state_get(conn, prefix + event_id, "0"))


def _bump_attempts(conn, prefix: str, event_id: str) -> int:
    attempts = _attempts(conn, prefix, event_id) + 1
    store.state_set(conn, prefix + event_id, str(attempts))
    return attempts


def _failure_item(event_id: str, reason: str, attempts: int, limit: int) -> dict:
    """构造失败项；达到上限时打上 exhausted，告警改走「停止重试」文案。"""
    if attempts < limit:
        return {"id": event_id, "reason": reason}
    return {"id": event_id, "exhausted": True,
            "reason": f"{reason}（已达重试上限 {attempts} 次，停止自动重试，等待人工处理）"}


def _judge_failure(event_id: str, reason: str, attempts: int) -> dict:
    """构造判读失败项；沿用既有签名给判读调用方。"""
    return _failure_item(event_id, reason, attempts, config.JUDGE_MAX_ATTEMPTS)


def _scan_orphan_judge_inputs(conn) -> list[str]:
    """找出「判读材料还在、events 行却没了」的事件 id（F-07 防护）。

    代码里没有删除 events 的路径；历史上出现过库外人工清理把事件行删掉，
    判读材料变成孤儿、此后再也不会被处理。这里每轮扫一遍，只发现不重建。
    """
    prefix = JUDGE_INPUT_PREFIX
    # 固定前缀用 GLOB：LIKE 会把下划线当通配符、忽略大小写。仅查主键，不取事件正文。
    # BLOB 截取保留 NUL；由 SQLite 按当前库编码计算前缀字节数，不能假定 UTF-8。
    rows = conn.execute(
        "SELECT s.key FROM state s WHERE s.key GLOB ? AND s.key != ? "
        "AND NOT EXISTS (SELECT 1 FROM events e "
        "WHERE e.id = CAST(substr(CAST(s.key AS BLOB), length(CAST(? AS BLOB)) + 1) AS TEXT))",
        (prefix + "*", prefix, prefix))
    return sorted(key[len(prefix):] for (key,) in rows)


def _report_orphan_judge_inputs(conn, *, cycle_at: str) -> int:
    """孤儿判读材料告警：每个孤儿只告警一次；孤儿恢复后清掉告警标记。

    刻意不自动重建事件：没有 events 行时重建只能靠猜事件来源/级别，宁可让人
    看到告警后按备份恢复，也不制造一条假事件（D0-1）。
    """
    orphans = _scan_orphan_judge_inputs(conn)
    current = set(orphans)
    prefix = ORPHAN_ALERTED_PREFIX
    alerted = dict(conn.execute(
        "SELECT key, value != '' FROM state WHERE key GLOB ?", (prefix + "*",)))
    for key in alerted:
        if key[len(prefix):] not in current:
            store.state_delete(conn, key)
    for event_id in orphans:
        if alerted.get(prefix + event_id):
            continue
        logger.warning(
            "发现孤儿判读材料：事件 %s 的 events 行不存在（疑似库外删除/迁移）；"
            "本轮只告警、不自动重建", event_id)
        store.state_set(conn, prefix + event_id, cycle_at)
    return len(orphans)


def _agent_material_for_event(event: dict, data: dict | None = None):
    """只给原件和事实线索，不给级别意见。读取失败交由单事件异常处理。"""
    refs = jsonio.parse_json_object(event.get("evidence_json"))
    if refs is None:
        return [], []
    changes = jsonio.parse_json_array(event.get("changes_json"), [])
    signals = (data or {}).get("signals")
    bundle = judge_material.bundle_for_refs(refs, changes, signals if isinstance(signals, list) else [])
    hints = [text for change in changes if isinstance(change, dict)
             for bullet in change.get("bullets") or [] if (text := str(bullet).strip())]
    return bundle, list(dict.fromkeys(hints + bundle.notes))


def _judge_candidates(conn):
    ids = [event["id"] for event in store.list_unjudged(conn, queue=True)]
    return dict.fromkeys(ids + store.evidence_gap_ids(conn))


def _recovered_material(conn, event, data, gap, refs, token):
    """只给已经登记缺件的事件做恢复检查。"""
    retry = gap.get("retry_network") and evidence_gaps.retry_due(gap)
    legacy = "available" not in gap
    if not legacy and not retry and token == gap.get("evidence_token"):
        return None
    pairs, hints = _agent_material_for_event(event, data)
    if not isinstance(pairs, judge_material.MaterialBundle):
        raise ValueError("补证材料解析失败")
    current = evidence_gaps.describe(pairs, refs)
    if pairs and evidence_gaps.recovered(gap, current):
        return pairs, hints
    if legacy:
        if gap.get("pending") and not evidence_gaps.waiting(current):
            return pairs, hints
        gap = {**gap, **current}
    evidence_gaps.touch(conn, event["id"], expected_rev=str(data.get("rev") or ""),
                        gap=gap, token=token)
    return None


def _judge_pending(conn, *, skip_ids=None) -> tuple[list[str], list[dict]]:
    """返回 (本轮判完的事件 id, 失败项)：调用方只推刚判完的，不重扫整个上站队列。

    skip_ids 是本进程已经试过的事件：判读期间新进来的要接着判，但同一轮里
    不能把刚失败的那条反复重试（那等于绕过 JUDGE_MAX_ATTEMPTS 的退避）。
    """
    skip = {str(item) for item in (skip_ids or ())}
    judged: list[str] = []
    failures: list[dict] = []
    for event_id in _judge_candidates(conn):
        if event_id in skip:
            continue
        event, data = store.judge_snapshot(conn, event_id)
        if event is None:
            store.state_delete(conn, evidence_gaps.PREFIX + event_id)
            continue
        attempts = _attempts(conn, JUDGE_ATTEMPTS_PREFIX, event_id)
        gap = evidence_gaps.load(conn, event_id)
        partial = bool(event.get("judged_at"))
        if partial and gap is None:
            continue
        if attempts >= config.JUDGE_MAX_ATTEMPTS:
            failures.append(_judge_failure(event_id, "判读失败", attempts))
            continue
        if store.state_get(conn, JUDGE_EXHAUSTED_PREFIX + event_id, ""):
            store.state_delete(conn, JUDGE_EXHAUSTED_PREFIX + event_id)
        if not partial and gap and (not gap.get("pending") or not evidence_gaps.waiting(gap)):
            gap = None
        if data is None:
            message = "缺少判读证据包（不会用规则结果兜底）"
            store.state_set(conn, JUDGE_ERROR_PREFIX + event_id, message)
            attempts = _bump_attempts(conn, JUDGE_ATTEMPTS_PREFIX, event_id)
            failures.append(_judge_failure(event_id, message, attempts))
            continue
        outcome = _outcome_from_judge_input(data, event_id)
        rule = data.get("rule") if isinstance(data.get("rule"), dict) else {}
        refs = jsonio.parse_json_object(event.get("evidence_json") or "{}", {})
        material = None
        read_key = store.READ_FAILURE_PREFIX + event_id

        def load_material():
            # 正常直出不扫证据目录；若校验失败转模型，仍然读取完整原件。
            nonlocal material
            if material is None:
                outcome["evidence_token"] = evidence_gaps.evidence_token(refs)
                material = _agent_material_for_event(event, data)
                if store.state_get(conn, read_key, ""):
                    store.state_delete(conn, read_key)
            return material

        try:
            if gap:
                token = outcome["evidence_token"] = evidence_gaps.evidence_token(refs, gap)
                material = _recovered_material(conn, event, data, gap, refs, token)
                if store.state_get(conn, read_key, ""):
                    store.state_delete(conn, read_key)
                if material is None:
                    if not partial:
                        reason = "待补证：" + str(gap.get("reason") or "缺件未恢复")
                        failures.append(_judge_failure(event_id, reason, attempts))
                    continue
            answer = judge.finalize(conn, outcome, rule, load_material=load_material)
        except store.JudgeInputChanged:
            # 判读期间采集把同一事件的新一轮变化并了进来：旧结论作废，材料留着，
            # 下一轮按新材料重判。不算失败，不能消耗重试次数。
            logger.info("事件 %s 判读期间合并了新一轮，本轮结论作废，按新材料重判", event_id)
            continue
        except Exception as exc:  # noqa: BLE001 - 一条事件失败不能带崩整轮
            if material is None and isinstance(exc, OSError):
                # 短暂读故障不扣模型重试预算。持续失败沿用死信流程，保留原件引用。
                reason = "证据暂时不可读：" + type(exc).__name__
                if exc.errno is not None:
                    reason += " (errno " + str(exc.errno) + ")"
                try:
                    attempts = store.record_read_failure(conn, event_id, outcome["judge_rev"], reason)
                except store.JudgeInputChanged:
                    continue
                logger.warning("事件 %s %s", event_id, reason)
                failures.append(_judge_failure(event_id, reason, attempts))
                continue
            message = "判读异常：" + type(exc).__name__
            store.state_set(conn, JUDGE_ERROR_PREFIX + event_id, message)
            logger.error("事件 %s 判读异常：%s", event_id, type(exc).__name__)
            answer = None
        if answer is None:
            reason = store.state_get(conn, JUDGE_ERROR_PREFIX + event_id, "") or "判读失败"
            payload = None
            if reason.startswith("待补证") and material is not None:
                current = evidence_gaps.describe(material[0], refs)
                if evidence_gaps.waiting(current):
                    payload = evidence_gaps.serialize(
                        pending=not partial, reason=reason.removeprefix("待补证："),
                        token=outcome["evidence_token"], **current)
            if payload is None:
                attempts += 1
            try:
                store.record_judge_failure(
                    conn, event_id, outcome["judge_rev"], gap=payload, partial=partial,
                    attempts=attempts)
            except store.JudgeInputChanged:
                continue
            failures.append(_judge_failure(event_id, reason, attempts))
            continue
        if not evidence_gaps.answer_is_partial(answer):
            store.delete_judge_input_if_rev(conn, event_id, outcome["judge_rev"])
        judged.append(event_id)
    return judged, failures


# 判读积压告警的冷却：判读服务每 1 分钟跑一次，不能每分钟发一封信。
JUDGE_BACKLOG_STATE = "judge_backlog_alerted"
JUDGE_BACKLOG_COOLDOWN = 3600.0


def _judge_backlog(conn) -> int:
    """待判读条数：events 里 judged_at 为空、且还没到重试上限的那些，不另建表。

    判读死信（judge_attempts 到上限）是设计内的终态，等人工处理；把它算进队列会让
    判读服务永远不空闲——每轮都跑一遍发布重试，站点故障 5 分钟就能把所有待上站事件
    打成发布死信（发布死信没有冷却）。证据淘汰也按同一口径把死信排除在外。
    """
    return sum(event["attempts"] < config.JUDGE_MAX_ATTEMPTS
               for event in store.list_unjudged(conn, queue=True))


def _alert_judge_backlog(conn, *, pending: int, cycle_at: str, mailer) -> None:
    """积压超过阈值时告警（每小时最多一次）。

    判读拆出去之后它挂了流水线是看不出来的——采集一切正常、站点一切正常，
    只有事件静静地堆在库里不上站。所以必须有人在队列这头盯着。
    """
    # mailer=None 不能当「没有邮件通道」：生产路径（main → run_judge_only）就是
    # 不传 mailer，由 notify.alert 内部回落默认 mailer。这里只看阈值。
    if pending < config.JUDGE_BACKLOG_ALERT:
        # 恢复分支故意什么都不清：冷却时间戳必须留着。积压常在阈值上下抖动
        # （判读完几条掉到阈值下、下一轮采集又涨回去），清掉冷却就会每穿越一次
        # 发一封信，最密一分钟一封。宁可晚一小时再提醒，也不发邮件风暴。
        # 另外「已告警」标记是按事件存键的（judge_alerted:<事件 id>），跟积压告警
        # 不是一回事，不在这里扫。
        return
    try:
        last = store.parse_iso(store.state_get(conn, JUDGE_BACKLOG_STATE, ""))
        now = store.parse_iso(cycle_at)
        if (last is not None and now is not None
                and (now - last).total_seconds() < JUDGE_BACKLOG_COOLDOWN):
            return
        store.state_set(conn, JUDGE_BACKLOG_STATE, cycle_at)
    except Exception as exc:  # noqa: BLE001 - 标记读写失败不能带崩判读
        logger.error("判读积压告警标记读写异常：%s", type(exc).__name__)
        return
    _try_alert(conn, "judge", [_judge_failure(
        "-", "待判读积压 " + str(pending) + " 条（阈值 "
        + str(config.JUDGE_BACKLOG_ALERT) + "）：判读跟不上采集，这些事件不会上站", 0)],
        cycle_at=cycle_at, mailer=mailer)


def run_judge_only(args: argparse.Namespace, *, mailer=None,
                   post=None, qq=None) -> int:
    """只消费待判读队列：不采集、不比对；判完立刻上站并通知本轮事件。

    为什么单独一个入口（2026-12-10 用户拍板）：
      判读一条实测 36~210 秒。串在 5 分钟一轮里，一轮只要有 2 条待判读就会把下一次
      采集检查堵死——systemd 是 oneshot 不并发，堵住时下一轮根本起不来。
      拆开之后判读慢只影响判读自己的队列，采集照常 5 分钟一轮。

    队列就是库里 judged_at IS NULL 的事件，不另建表：判读成功由 judge.finalize
    写 judged_at 自然出队；失败保持为空、下一轮重试（D5），重试上限仍由
    JUDGE_MAX_ATTEMPTS 控制。

    并发：用自己的 judge.lock，同一时刻只允许一个判读进程——否则两个进程会同时
    判同一条事件，重复付费调用。
    """
    data_dir = config.resolve_data_dir(args.data_dir)
    if args.dry_run:
        _guard_dry_run(args, data_dir)
    evidence.configure(data_dir)
    conn = store.open_db(config.data_paths(data_dir).db)
    try:
        _acquire_lock(data_dir, name=JUDGE_LOCK_NAME)
    except SystemExit as exc:
        conn.close()
        if exc.code in (None, EXIT_OK):
            # 上一次判读还没跑完：正常跳过，退出码 0，不能记成 failed（A4）。
            return EXIT_OK
        raise
    try:
        cycle_at = compare.now_iso()
        pending = _judge_backlog(conn)
        if not pending and not store.evidence_gap_ids(conn):
            return EXIT_OK
        judged_ids, failures = _judge_pending(conn)
        # 判读期间新进来的事件：本进程接着判完，不再等下一次 tick（2026-12-13）。
        # 原来一次只判开头那一批，判 A 时到的 B 要空等最多 60 秒；现在 A 一结束
        # 就看见 B。同一轮不重试刚失败的，避免绕过 JUDGE_MAX_ATTEMPTS 的退避。
        attempted = set(judged_ids) | {str(item["id"]) for item in failures}
        for _ in range(JUDGE_DRAIN_BATCHES - 1):
            more_ids, more_failures = _judge_pending(conn, skip_ids=attempted)
            if not more_ids and not more_failures:
                break
            judged_ids.extend(more_ids)
            failures.extend(more_failures)
            attempted.update(more_ids)
            attempted.update(str(item["id"]) for item in more_failures)
        judged = len(judged_ids)
        if failures and not (args.dry_run or args.no_notify):
            _try_alert(conn, "judge", failures, cycle_at=cycle_at, mailer=mailer)
        print("判读队列：待判 " + str(pending) + " 条 → 成功 " + str(judged)
              + " 条 / 失败 " + str(len(failures)) + " 条")
        # 判完立刻推站：判读已经拆出流水线，等下一轮 5 分钟再推等于白等一轮，
        # 用户看到的延迟反而比拆分前更长。推站是 HTTP 调用，不占模型时间。
        if args.dry_run or args.no_publish:
            print("上站：跳过（" + ("--dry-run" if args.dry_run else "--no-publish") + "）")
        elif not judged_ids:
            # 只推本轮判完的：判读服务每分钟一轮，重扫整个上站队列会把 5 次发布
            # 重试从 5 分钟一轮压缩到 1 分钟一轮，站点抖动几分钟就全员发布死信。
            # 上一轮没推成的交给 5 分钟一轮的流水线继续重试。
            print("上站：跳过（本轮没有判读完的事件）")
        else:
            published, publish_failed, _failed_now = _publish_pending(
                conn, post=post, event_ids=judged_ids)
            print("上站：" + str(published) + " 条 / 失败 " + str(len(publish_failed)) + " 条")
            if publish_failed and not args.no_notify:
                _try_alert(conn, "publish", publish_failed, cycle_at=cycle_at, mailer=mailer)
            # 通知同样不等下一轮（2026-12-13）：上站已经是 1~2 秒的事，通知却要
            # 等 5 分钟一轮的流水线，用户看到 QQ 比站点晚 4 分钟。
            # 只发本轮判完的 id：每分钟一轮的服务顺手重发整条队列，会把通知的
            # 5 次重试上限在 5 分钟内烧完（同上站，见 _publish_pending）。
            if not args.no_notify:
                notified, notify_failed = _notify_pending(
                    conn, mailer=mailer, qq=qq, event_ids=judged_ids)
                print("通知：" + str(notified) + " 条 / 失败 " + str(len(notify_failed)) + " 条")
                if notify_failed:
                    _try_alert(conn, "notify", notify_failed, cycle_at=cycle_at, mailer=mailer)
        if not (args.dry_run or args.no_notify):
            _alert_judge_backlog(conn, pending=max(0, pending - judged),
                                 cycle_at=cycle_at, mailer=mailer)
        return EXIT_OK
    finally:
        _release_lock()
        conn.close()


def _deliver_queue(conn, events, *, kind: str, action) -> tuple[int, list[dict]]:
    """逐条执行通知：一条失败不影响其它条，成功即清告警标记（D30）。

    失败次数跨轮累计在 state 表里，达到 config.NOTIFY_MAX_ATTEMPTS 后转死信、
    不再自动重试（C-05）：坏收件人 / 群不会每 5 分钟被重试一次。
    """
    label = DELIVERY_LABELS[kind]
    attempts_prefix = DELIVERY_ATTEMPTS_PREFIX + kind + ":"
    dead_prefix = DELIVERY_DEAD_PREFIX + kind + ":"
    done = 0
    failures: list[dict] = []
    for event in events:
        event_id = str(event["id"])
        attempts = _attempts(conn, attempts_prefix, event_id)
        if attempts >= config.NOTIFY_MAX_ATTEMPTS:
            marked = store.state_get(conn, dead_prefix + event_id, "")
            if not _dead_cooldown_over(marked):
                # 死信：事件还在库里等人工处理，冷却期内不再重试。
                if not marked:
                    try:
                        store.state_set(conn, dead_prefix + event_id, store.now_iso())
                    except Exception:  # noqa: BLE001 - 记死信失败不影响主流程
                        logger.debug("记录 %s 死信失败：%s", kind, event_id)
                failures.append({
                    "id": event_id, "exhausted": True,
                    "reason": (f"已达重试上限 {attempts} 次，冷却期内不再自动重试"),
                })
                continue
            # 冷却结束：重新给一次机会，计数从 0 开始，不需要人工改库。
            try:
                store.state_delete(conn, attempts_prefix + event_id)
                store.state_delete(conn, dead_prefix + event_id)
            except Exception:  # noqa: BLE001
                logger.debug("重置 %s 死信失败：%s", kind, event_id)
            attempts = 0
        try:
            ok = bool(action(event_id))
        except Exception as exc:  # noqa: BLE001 - 一条事件失败不能带崩整轮
            logger.error("事件 %s %s异常：%s", event_id, label, type(exc).__name__)
            ok = False
            reason = label + "异常：" + type(exc).__name__
        else:
            reason = "" if ok else label + "失败（详见日志）"
        if ok:
            done += 1
            _clear_delivery_state(conn, kind, event_id)
        else:
            try:
                store.state_set(conn, DELIVERY_ERROR_PREFIX + kind + ":" + event_id, reason)
            except Exception:  # noqa: BLE001 - 记失败原因失败不影响主流程
                logger.debug("记录 %s 失败原因时出错", kind)
            attempts = _bump_attempts(conn, attempts_prefix, event_id)
            if attempts >= config.NOTIFY_MAX_ATTEMPTS:
                try:
                    store.state_set(conn, dead_prefix + event_id, store.now_iso())
                except Exception:  # noqa: BLE001
                    logger.debug("记录 %s 死信失败：%s", kind, event_id)
            failures.append(_failure_item(event_id, reason, attempts, config.NOTIFY_MAX_ATTEMPTS))
    return done, failures


def _clear_delivery_state(conn, kind: str, event_id: str) -> None:
    """成功上站 / 通知后一次清掉重试、死信与告警标记，状态页计数随之回落。

    清理失败不影响本轮送达，但必须留痕：否则旧告警标记会一直压住下次告警。
    """
    prefix = kind + ":"
    attempts, dead = ((PUBLISH_ATTEMPTS_PREFIX, PUBLISH_DEAD_PREFIX) if kind == "publish"
                      else (DELIVERY_ATTEMPTS_PREFIX + prefix, DELIVERY_DEAD_PREFIX + prefix))
    keys = tuple(item + event_id for item in (
        attempts, dead, DELIVERY_EXHAUSTED_PREFIX + prefix,
        DELIVERY_ALERT_PREFIX + prefix, DELIVERY_ERROR_PREFIX + prefix))
    try:
        store.state_delete_many(conn, keys)
        return
    except Exception as exc:  # noqa: BLE001 - 清状态失败不影响主流程
        logger.debug("批量清理 %s 状态失败（%s）：%s", kind, type(exc).__name__, event_id)
    for key in keys:
        try:
            store.state_delete(conn, key)
        except Exception as exc:  # noqa: BLE001 - 清状态失败不影响主流程
            logger.debug("清理 %s 状态失败（%s）：%s", kind, type(exc).__name__, key)


def _publish_pending(conn, *, post,
                    event_ids: list[str] | None = None) -> tuple[int, list[dict], bool]:
    """D30：上站失败要重试、要告警；达到上限转死信，不再无限重试。

    与 _deliver_queue 的差别是「跨轮记忆」：尝试次数写在 state 表里，
    超过 config.PUBLISH_MAX_ATTEMPTS 后事件留在库里等人工处理，不再每轮
    打一次站点。返回值第三项表示「本轮确实发生了一次新的发布失败」，
    只有它为真才让整轮退出码非零——死信已经告警过一次，不该让 systemd
    每 5 分钟都报 failed。

    event_ids 限定只推这些事件（判读服务传本轮判完的 id）：每分钟一轮的服务
    不能顺手把整条上站队列重试一遍，否则 5 次上限只够站点抖动 5 分钟。
    """
    wanted = None if event_ids is None else set(event_ids)
    done = 0
    failures: list[dict] = []
    failed_now = False
    for event in store.list_publishable(conn):
        event_id = str(event["id"])
        if wanted is not None and event_id not in wanted:
            continue
        attempts = _attempts(conn, PUBLISH_ATTEMPTS_PREFIX, event_id)
        if attempts >= config.PUBLISH_MAX_ATTEMPTS:
            store.state_set(conn, PUBLISH_DEAD_PREFIX + event_id, "1")
            failures.append({"id": event_id, "exhausted": True,
                             "reason": f"已达重试上限 {attempts} 次，停止自动重试，等待人工处理"})
            continue
        reason = ""
        try:
            ok = bool(publish.publish_event(conn, event_id, post=post))
        except Exception as exc:  # noqa: BLE001 - 一条事件失败不能带崩整轮
            logger.error("事件 %s 发布异常：%s", event_id, type(exc).__name__)
            ok = False
            reason = "发布异常：" + type(exc).__name__
        if ok:
            done += 1
            _clear_delivery_state(conn, "publish", event_id)
            continue
        failed_now = True
        if not reason:
            reason = "发布失败（详见日志）"
        attempts = _bump_attempts(conn, PUBLISH_ATTEMPTS_PREFIX, event_id)
        try:
            store.state_set(conn, DELIVERY_ERROR_PREFIX + "publish:" + event_id, reason)
        except Exception:  # noqa: BLE001 - 记失败原因失败不影响主流程
            logger.debug("记录发布失败原因失败：%s", event_id)
        if attempts >= config.PUBLISH_MAX_ATTEMPTS:
            store.state_set(conn, PUBLISH_DEAD_PREFIX + event_id, "1")
        failures.append(_failure_item(event_id, reason, attempts, config.PUBLISH_MAX_ATTEMPTS))
    return done, failures, failed_now


def _evidence_files(outcome) -> list[tuple[str, bytes]]:
    """旧格式用类目/标签；路径规整、类型校验和哈希统一由写盘层负责。"""
    files = []
    for blob in outcome.evidence_blobs:
        path = blob.get("path") or f"{blob.get('category') or 'other'}/{blob.get('label') or 'evidence'}"
        files.append((path, blob["data"]))
    return files


def _save_evidence(outcome, *, full: bool = False, cycle_at: str = "") -> bool:
    """在事件入库前固定旧版，登记本轮实际落盘的路径、哈希和大小。"""
    round_at = cycle_at or str(getattr(outcome, "cycle_at", "") or "")
    try:
        # 判读异步执行，届时 latest 可能已转正。读取异常不等于首次运行。
        base_version = evidence.latest_version(str(outcome.source))
        files = _evidence_files(outcome)
        if files:
            save = evidence.stage_candidate if full else evidence.stage_pending_unique
            staged = save(outcome.source, round_at, files)
            stage = "candidate" if full else "pending"
            name, saved = staged["round"], staged["files"]
        else:
            # raw_only / gone_page 等没有新原件，但仍需要旧版与轮次。
            stage, name, saved = "none", evidence._stamp(round_at), []
        staged_index = {(item["path"], item["sha256"], item["size"]) for item in saved}
        if full and any((row["path"], row["sha256"], row["size"]) not in staged_index
                        for row in outcome.full_assets.values() if row["reason"] == "saved"):
            raise ValueError("实际落盘批次缺少本轮已抓取的文件")
    except Exception as exc:  # noqa: BLE001 - 由调用方阻止入库和基线推进
        outcome.observations["evidence_local_retry"] = True
        logger.warning("任务 %s 证据落盘失败：%s %s", outcome.task_id,
                       type(exc).__name__, fetch.sanitize_text(exc, limit=200))
        return False
    outcome.evidence_refs = {
        "source": str(outcome.source), "round": name, "base_version": base_version,
        "version": _page_version(outcome), "stage": stage,
        "task": str(getattr(outcome, "task_id", "") or ""), "files": saved,
    }
    return True


def _prune_evidence(conn) -> None:
    """每轮按「来源额度 × 最近 30 版」淘汰一次（D39）；失败只记日志。

    dry-run 同样不跳过淘汰：影子证据也会一直增长，必须同步清理。
    """
    try:
        rounds, versions = evidence.referenced_names(conn)
        results = evidence.prune_all(keep_rounds=rounds, protected_versions=versions)
    except Exception as exc:  # noqa: BLE001
        logger.warning("证据淘汰失败（不影响本轮结论）：%s", type(exc).__name__)
        return
    removed = 0
    for source_id, item in results.items():
        if not isinstance(item, dict):
            continue
        if item.get("error"):
            # prune_all 把「单个来源 / blob 清理失败」收进返回值而不是抛出：
            # 不在这里报出来，淘汰失败会永远无声，证据目录一直涨到磁盘满。
            logger.warning("证据淘汰失败：%s（%s）", source_id, item["error"])
            continue
        removed += int(item.get("removed_versions") or 0)
    if removed:
        logger.info("证据淘汰：删除 %s 个旧版本", removed)
    # 事件包同样会一直涨：和证据一起每轮清一次（180 天 / 200MB 双上限）。
    try:
        bundles = evidence.prune_bundles()
    except Exception as exc:  # noqa: BLE001 - 清理失败不影响本轮结论
        logger.warning("事件包清理失败（不影响本轮结论）：%s", type(exc).__name__)
        return
    if bundles.get("error"):
        logger.warning("事件包清理失败：%s", bundles["error"])
    elif bundles.get("removed"):
        logger.info("事件包清理：删除 %s 份，释放 %s KB",
                    bundles["removed"], int(bundles.get("bytes") or 0) // 1024)


def _snapshot_evidence_backup() -> None:
    """每天给证据目录拍一份硬链接快照（2026-12-09 用户拍板：存服务器、留 30 天）。

    一天一份：同一天重复调用直接跳过，5 分钟一轮不会反复重建。硬链接不复制数据，
    被淘汰 / 误删的原件因为快照里还有引用，保留期内都能翻回来。失败只记日志——
    备份不能反过来把整轮搞挂。
    """
    if not config.EVIDENCE_BACKUP_ENABLED:
        return
    try:
        result = evidence.snapshot()
    except Exception as exc:  # noqa: BLE001 - 备份失败不影响本轮结论
        logger.warning("证据备份快照失败（不影响本轮结论）：%s", type(exc).__name__)
        return
    if result.get("status") == "created":
        logger.info("证据备份快照：%s（%s 个文件，%s MB，清理 %s 份过期）",
                    result.get("day"), result.get("files"),
                    int(result.get("bytes") or 0) // (1024 * 1024),
                    result.get("removed_days"))
    elif result.get("error"):
        logger.warning("证据备份快照失败：%s", result["error"])


def _prune_cycle_reports(conn) -> None:
    """每轮删一次过期巡检记录（第 6 条）；失败只记日志，不影响本轮结论。"""
    try:
        removed = store.prune_cycle_reports(conn, config.CYCLE_RETENTION_DAYS)
    except Exception as exc:  # noqa: BLE001
        logger.warning("巡检记录清理失败（不影响本轮结论）：%s", type(exc).__name__)
        return
    if removed:
        logger.info("巡检记录清理：删除 %s 条超过 %s 天的记录",
                    removed, config.CYCLE_RETENTION_DAYS)
    # 埋点跟巡检记录同一条保留策略：一天几十条，但没必要永久留着。
    try:
        store.prune_metrics(conn, config.CYCLE_RETENTION_DAYS)
    except Exception as exc:  # noqa: BLE001
        logger.warning("耗时埋点清理失败（不影响本轮结论）：%s", type(exc).__name__)


# 抓取覆盖率和阻断状态只由 Outcome.finalize 判定。后续落盘失败也会撤销 complete，
# 全量收尾不能只凭抓取结果把失败任务重新算成完整。
def _evidence_complete_by_source(outcomes,
                                failed_sources: set[str] | None = None) -> dict[str, bool]:
    """按来源汇总「这轮全量能不能转正」：所有任务都要跑到、都完整、证据都落盘。

    failed_sources 是证据写盘失败的来源：缺文件的候选不是完整快照，不能转正。
    """
    failed = failed_sources or set()
    complete: dict[str, bool] = {}
    for source_id, items in _by_source(outcomes).items():
        expected = {task["id"] for task in config.SOURCES.get(source_id, {}).get("tasks", ())}
        seen = {outcome.task_id for outcome in items}
        complete[source_id] = (source_id not in failed
                               and expected <= seen
                               and all(outcome.complete for outcome in items))
    return complete


def _reconcile_full_round(conn, outcomes, cycle_at: str, *, mailer, dry_run=False) -> list[dict]:
    """D26 对账：全量说变了、当天轻量轮却一次没报过 → 判定漏报并告警。

    全量轮发现的变化已经按正常流程入队、判读、上站、推送，这里不重复发事件，
    只把「可能漏报」明确告出来，绝不能静默。
    """
    try:
        moment = datetime.fromisoformat(str(cycle_at))
    except (TypeError, ValueError):
        moment = datetime.now().astimezone()
    since = (moment - timedelta(hours=24)).isoformat(timespec="seconds")
    misses: list[dict] = []
    for outcome in outcomes:
        changed = int(outcome.counters["changed"])
        if changed <= 0:
            continue
        earlier = store.cycle_changed_since(conn, outcome.source, since=since, before=str(cycle_at))
        if earlier > 0:
            continue
        misses.append({"source": outcome.source, "task": outcome.task_id, "changed": changed})
    if not misses:
        return []
    logger.warning("每日全量对账发现 %s 项可能漏报", len(misses))
    if dry_run:
        return misses
    lines = ["- " + item["source"] + " / " + item["task"] + "：全量发现 "
             + str(item["changed"]) + " 处变化，当天巡检一次都没报过"
             for item in misses]
    try:
        notify.alert(
            "【" + config.SITE_NAME + "】每日全量对账发现可能漏报",
            "以下来源在每日全量轮发现了变化，但当天 5 分钟巡检没有报过（D26）：\n"
            + "\n".join(lines)
            + "\n\n本次全量发现的变化已按正常流程判读、上站、推送；"
            "请检查这些来源的轻量轮是否漏报。",
            mailer=mailer,
        )
    except Exception as exc:  # noqa: BLE001 - 告警失败不能带崩整轮
        logger.error("漏报告警发送异常：%s", type(exc).__name__)
    return misses


def _finalize_full_evidence(conn, outcomes, cycle_at: str, *, mailer,
                            failed_sources: set[str] | None = None,
                            deferred=(), dry_run: bool = False) -> None:
    """全量轮收尾：按来源判定证据候选，再做 D26 对账。"""
    complete = _evidence_complete_by_source(outcomes, failed_sources)
    # 不完整来源里已经出了事件的，候选不能删：事件的 evidence_refs 正指着
    # candidate-<轮次>/，删掉后判读进程取不到材料，事件会重试到上限成死信。
    # 只在「这一轮确实有事件落在该来源」时保留，避免给没事件的失败轮白占磁盘。
    keep_incomplete = {
        outcome.source: True for outcome in outcomes
        if (getattr(outcome, "evidence_refs", None) or {}).get("stage") == "candidate"
        and outcome.signals
    }
    expected: dict[str, dict] = {}
    for outcome in outcomes:
        refs = getattr(outcome, "evidence_refs", None) or {}
        if refs.get("stage") != "candidate":
            continue
        paths = expected.setdefault(outcome.source, {})
        for info in refs["files"]:
            paths[info["path"]] = {"sha256": info["sha256"], "size": info["size"]}
    try:
        # 入库失败的候选可作为故障现场，但不加入用于计算之后旧侧的观测历史。
        uncommitted = {o.source for o in outcomes if o.observations.get("event_local_retry")}
        for source in uncommitted:
            keep_incomplete[source] = True
            expected.pop(source, None)
        results = evidence.finalize_sources(cycle_at, complete, keep_incomplete, conn=conn,
                                            expected_by_source=expected)
    except Exception as exc:  # noqa: BLE001
        reason = type(exc).__name__ + " " + fetch.sanitize_text(exc, limit=200)
        logger.warning("证据候选判定失败（%s）：%s", ",".join(sorted(complete)), reason)
        results = {source: {"status": "error", "error": reason} for source in complete}
    for outcome, task, decision, cycle_id, event_ids in deferred:
        result = results.get(outcome.source, {})
        status = result.get("status", "missing")
        ok = status in ("promoted", "unchanged", "observed")
        if status == "observed":
            # 单任务完成状态与来源的整份快照状态分别记录。
            outcome.observations["snapshot_complete"] = False
        refs = outcome.evidence_refs
        if status == "promoted" and refs["round"] != result["version"]:
            try:
                store.retarget_candidate(conn, event_ids, refs, result["version"])
                refs["round"] = result["version"]
            except Exception as exc:
                ok = False
                status = "引用更新失败 " + type(exc).__name__
        if not ok:
            outcome.complete = False
            if status != "incomplete_kept":
                outcome.observations["evidence_local_retry"] = True
            outcome.notes.insert(0, f"证据写盘未提交（全量快照 {status}，下轮重比）")
        elif result.get("previous_damaged"):
            outcome.notes.insert(0, "上一完整快照原件缺失或损坏，本轮保留新校验通过的快照")
        _finish_task(conn, outcome, task, cycle_at, True, decision, ok, cycle_id)
    for source_id, result in sorted(results.items()):
        status = str(result.get("status") or "")
        if status == "promoted":
            print("  证据 " + source_id + "：转正新版本 " + str(result.get("version"))
                  + "（" + str(result.get("file_count")) + " 个文件）")
        elif status == "observed":
            print("  证据 " + source_id + "：本轮不完整，只保存已校验的增量原件")
        elif status == "mismatch":
            print("  证据 " + source_id + "：落盘清单不符（缺 "
                  + str(result["missing"]) + "，多 " + str(result["extra"])
                  + "，哈希或体积错 " + str(result["corrupt"]) + "），不转正")
        elif status == "incomplete_kept":
            print("  证据 " + source_id + "：本轮不完整，候选保留供判读取材料"
                  "（24 小时后清理，不参与基线）")
        elif status == "unchanged":
            print("  证据 " + source_id + "：完整且零变化，候选已删除，保留 "
                  + str(result.get("version")))
        elif status == "error":
            print("  证据 " + source_id + "：转正失败（"
                  + str(result.get("error") or "error") + "），候选保留，老快照不动")
        elif status == "missing" and not any(
                (getattr(outcome, "evidence_refs", None) or {}).get("files")
                for outcome in outcomes if outcome.source == source_id):
            # 这个来源本轮一个证据文件都没写（例如付费探针全部未启用）：没有可留的
            # 内容，不是「不完整」，也不该每轮刷一行看起来像故障的提示。
            print("  证据 " + source_id + "：本轮没有可留证据的内容（任务未启用），跳过")
        else:
            print("  证据 " + source_id + "：本轮不完整（" + status + "），候选已删除，老快照不动")
    _reconcile_full_round(conn, outcomes, cycle_at, mailer=mailer, dry_run=dry_run)


def _notify_pending(conn, *, mailer, qq, event_ids=None) -> tuple[int, list[dict]]:
    # 0 级事件不在这里提前过滤：它要不要推 QQ 由「群门槛」决定（某个群可以配成
    # 收 0 级，口径 2026-12-06）。不需要推的 0 级事件由 notify_event 自己标 pushed
    # 离开队列，不会每轮重新查出来，队列不会无界增长（第 16 条）。
    events = store.list_undelivered(conn)
    # 判读服务每分钟一轮：它只能发本轮判完的那几条，顺手重发整条队列会把
    # NOTIFY_MAX_ATTEMPTS 的 5 次上限在 5 分钟内烧完（同上站，见 _publish_pending）。
    if event_ids is not None:
        wanted = set(event_ids)
        events = [event for event in events if str(event["id"]) in wanted]
    # QQ 先按轮合成合并转发卡片（旧链路体验）：只写「哪个群已收到」的渠道记录，
    # 不写 pushed；随后逐条 notify_event 补邮件并按需标记 pushed。注入 qq 的测试
    # 仍走原来的逐条路径，不经过真实 OneBot。
    if qq is None and events:
        try:
            cards = notify.notify_qq_cards(conn, events)
            if cards:
                logger.info("QQ 合并卡片：本轮成功发送 %d 张", cards)
        except Exception as exc:  # noqa: BLE001 - 批量卡片失败不能带崩通知
            logger.error("QQ 合并卡片异常：%s", type(exc).__name__)
    return _deliver_queue(
        conn, events, kind="notify",
        action=lambda event_id: notify.notify_event(
            conn, event_id, mailer=mailer, qq=qq))


def _alert_once(conn, failures: list[dict], *, prefix: str, subject: str,
                intro: str, cycle_at: str, mailer) -> None:
    """同一前缀下每条事件只提醒一次；发送成功才记标记（D5 / D30）。"""
    pending = [item for item in failures if not store.state_get(conn, prefix + item["id"], "")]
    if not pending:
        return
    lines = ["- " + item["id"] + "：" + item["reason"] for item in pending]
    if notify.alert(subject, intro + "\n" + "\n".join(lines), mailer=mailer):
        for item in pending:
            store.state_set(conn, prefix + item["id"], cycle_at)


def _alert_judge_failures(conn, failures: list[dict], *, cycle_at: str, mailer) -> None:
    """D5：AI 没产出要邮件提醒；达到重试上限的另发一封「需人工处理」。"""
    retrying = [item for item in failures if not item.get("exhausted")]
    exhausted = [item for item in failures if item.get("exhausted")]
    _alert_once(
        conn, retrying, prefix=JUDGE_ALERTED_PREFIX,
        subject="【" + config.SITE_NAME + "】AI 判读失败，事件待解读",
        intro="以下事件没有通过 AI 终审，按 D5 不上站、不推送，会继续重试：",
        cycle_at=cycle_at, mailer=mailer,
    )
    _alert_once(
        conn, exhausted, prefix=JUDGE_EXHAUSTED_PREFIX,
        subject="【" + config.SITE_NAME + "】AI 判读已达重试上限，需人工处理",
        intro="以下事件已停止自动重试（不再产生付费调用），按 D5 不上站、不推送：",
        cycle_at=cycle_at, mailer=mailer,
    )


def _alert_failures_once(conn, kind: str, failures: list[dict], *, cycle_at: str,
                         mailer) -> None:
    """D30：发布 / 通知失败要告警，恢复后清标记；达到上限另发一封「需人工处理」。"""
    label = DELIVERY_LABELS[kind]
    retrying = [item for item in failures if not item.get("exhausted")]
    exhausted = [item for item in failures if item.get("exhausted")]
    _alert_once(
        conn, retrying, prefix=DELIVERY_ALERT_PREFIX + kind + ":",
        subject="【" + config.SITE_NAME + "】事件" + label + "失败，正在重试",
        intro="以下事件的" + label + "没有成功，会继续重试：",
        cycle_at=cycle_at, mailer=mailer,
    )
    if exhausted:
        _alert_once(
            conn, exhausted, prefix=DELIVERY_EXHAUSTED_PREFIX + kind + ":",
            subject="【" + config.SITE_NAME + "】事件" + label + "已达重试上限，需人工处理",
            intro="以下事件的" + label + "已停止自动重试，事件仍在库里等待人工处理：",
            cycle_at=cycle_at, mailer=mailer,
        )


def _try_alert(conn, kind: str, failures: list[dict], *, cycle_at: str,
               mailer) -> None:
    """发告警；告警本身失败只记日志，不能带崩整轮。"""
    if not failures:
        return
    try:
        if kind == "judge":
            _alert_judge_failures(conn, failures, cycle_at=cycle_at, mailer=mailer)
        else:
            _alert_failures_once(conn, kind, failures, cycle_at=cycle_at, mailer=mailer)
    except Exception as exc:  # noqa: BLE001 - 告警失败不能带崩整轮
        logger.error("%s失败告警发送异常：%s", DELIVERY_LABELS[kind], type(exc).__name__)


def _alert_heartbeat_failure(conn, *, cycle_at: str, mailer) -> None:
    """站点心跳推送失败要告警一次（C-01）。

    以前只打印「状态页可能过期」：心跳失败不影响事件上站，但站点状态页会一直
    停在旧值，而本地没有任何告警。同一故障只提醒一次，成功心跳后清标记；
    恢复后再坏会重新提醒，不会因为标记留在库里就永久沉默。
    """
    if store.state_get(conn, HEARTBEAT_ALERT_KEY, ""):
        return
    subject = "【" + config.SITE_NAME + "】站点心跳推送失败，状态页可能过期"
    body = (
        "时间：" + cycle_at + "\n\n"
        "每轮把来源状态 / 模型目录快照推给站点的心跳请求失败了。事件仍会正常"
        "上站，但站点状态页上的来源状态与「最后更新」会停在旧值。\n\n"
        "本地巡检没有停；下一轮心跳成功后这个提醒会自动清掉，不再重复发送。\n"
        "排查方向：网络 / Cloudflare 可用性 / " + publish.INGEST_TOKEN_ENV + " 是否被替换。"
    )
    try:
        sent = notify.alert(subject, body, mailer=mailer)
    except Exception as exc:  # noqa: BLE001 - 告警失败不能带崩整轮
        logger.error("心跳失败告警发送异常：%s", type(exc).__name__)
        return
    if sent:
        store.state_set(conn, HEARTBEAT_ALERT_KEY, cycle_at)
        logger.warning("站点心跳推送失败，已发一次告警")


def _clear_heartbeat_alert(conn) -> None:
    """心跳恢复正常：清掉告警标记，下次再失败会重新提醒。"""
    try:
        store.state_delete(conn, HEARTBEAT_ALERT_KEY)
    except Exception as exc:  # noqa: BLE001 - 清标记失败最多多提醒一次
        logger.debug("清理心跳告警标记失败（%s）", type(exc).__name__)


JUDGE_WAKE_UNIT = "deepseek-judge.service"
JUDGE_WAKE_ENV = "PIPELINE_JUDGE_WAKE"
# 判读进程一次最多判几批：一批判完再看一眼队列，把「判读期间新进来的事件」
# 接着判完，不用等下一次 tick。上限防止一条永远失败的事件把服务钉在这里。
JUDGE_DRAIN_BATCHES = 3


def _wake_judge_service() -> None:
    """有新事件时立刻叫判读服务，不等 1 分钟 tick（2026-12-13）。

    判读是独立 oneshot（--only-judge），原来只靠 timer 每分钟轮询。事件入库后直接
    start 一次，正常情况判读 1~2 秒内开始。唤醒只是加速：失败不影响本轮，timer
    仍是兜底；PIPELINE_JUDGE_WAKE=0 可整体关掉。
    """
    if os.environ.get(JUDGE_WAKE_ENV, "1").strip() == "0":
        return
    try:
        subprocess.run(["systemctl", "start", "--no-block", JUDGE_WAKE_UNIT],
                       check=False, timeout=10,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:  # noqa: BLE001 - 唤醒失败不能带崩本轮
        logger.debug("唤醒判读服务失败：%s", type(exc).__name__)


def _run_delivery(conn, cycle_at: str, args: argparse.Namespace, *, data_dir,
                  post, mailer, qq) -> dict:
    stats: dict[str, object] = {
        "judged": 0, "judge_failed": [],
        "published": 0, "publish_failed": [], "publish_failed_now": False,
        "heartbeat": None,
        "notified": 0, "notify_failed": [],
        "skipped": [],
    }
    try:
        stats["orphans"] = _report_orphan_judge_inputs(conn, cycle_at=cycle_at)
    except Exception as exc:  # noqa: BLE001 - 扫描失败不能带崩整轮
        stats["orphans"] = None
        logger.error("孤儿判读材料扫描失败：%s", type(exc).__name__)
    if args.no_judge:
        stats["skipped"].append("判读（--no-judge）")
    else:
        judged_ids, stats["judge_failed"] = _judge_pending(conn)
        stats["judged"] = len(judged_ids)
        if not (args.dry_run or args.no_notify):
            _try_alert(conn, "judge", stats["judge_failed"], cycle_at=cycle_at, mailer=mailer)

    if args.dry_run or args.no_publish:
        stats["skipped"].append("发布（" + ("--dry-run" if args.dry_run else "--no-publish") + "）")
    else:
        (stats["published"], stats["publish_failed"],
         stats["publish_failed_now"]) = _publish_pending(conn, post=post)
        # 第 4 条：即使没有新事件，也要把来源状态 / 模型目录快照推给站点，
        # 否则状态页只能靠事件推送顺带更新，长时间无事件就永远显示旧状态。
        stats["heartbeat"] = publish.publish_heartbeat(conn, data_dir=data_dir, post=post)
        # C-01：心跳失败以前只打印一行，状态页可能无限期过期也没人知道。
        if stats["heartbeat"]:
            _clear_heartbeat_alert(conn)
        else:
            _alert_heartbeat_failure(conn, cycle_at=cycle_at, mailer=mailer)
        if not args.no_notify:
            _try_alert(conn, "publish", stats["publish_failed"], cycle_at=cycle_at, mailer=mailer)

    if args.dry_run or args.no_notify:
        stats["skipped"].append("通知（" + ("--dry-run" if args.dry_run else "--no-notify") + "）")
    else:
        stats["notified"], stats["notify_failed"] = _notify_pending(conn, mailer=mailer, qq=qq)
        _try_alert(conn, "notify", stats["notify_failed"], cycle_at=cycle_at, mailer=mailer)
    return stats


def _record_delivery(conn, cycle_at: str, stats: dict) -> None:
    """D30：判读 / 发布 / 通知失败必须可查，不能只留在日志里。"""
    payload = {"cycle_at": cycle_at}
    payload.update(stats)
    store.state_set(conn, DELIVERY_STATE_KEY, json.dumps(payload, ensure_ascii=False))


def _record_ledger(conn, outcomes: list[compare.Outcome], events: dict,
                   cycle_at: str, data_dir) -> None:
    """写差异总账（task-24）：每轮每个对象一行，回答「这轮为什么没出事件 / 没上站」。

    放在判读 / 发布 / 通知之后：只有那时才知道事件到底上没上站。
    写失败只记日志——账本是解释性材料，绝不能因为它带崩整轮（D30）。
    """
    published: dict[str, bool] = {}
    for task_id, event_ids in events.items():
        flags: list[bool] = []
        for event_id in event_ids:
            try:
                row = store.get_event(conn, event_id)
            except Exception:  # noqa: BLE001 - 查一条失败按「没上站」记，不影响写账
                row = None
            flags.append(bool(row and row.get("published")))
        published[task_id] = bool(flags) and all(flags)
    try:
        path = ledger.record_round(data_dir, outcomes, events=events,
                                   published=published, cycle_at=cycle_at)
    except OSError as exc:
        logger.warning("差异总账写入失败（不影响本轮结论）：%s", type(exc).__name__)
        return
    if path is not None:
        logger.info("差异总账已追加：%s", path)


def _human_bytes(value: int) -> str:
    size = float(max(0, int(value)))
    for unit in ("B", "KB", "MB"):
        if size < 1024 or unit == "MB":
            return (f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}")
        size /= 1024
    return f"{size:.1f} MB"


def _print_cost(outcomes: list, started: float) -> None:
    """本轮开销：墙钟耗时、抓取次数、304 比例、下载量。

    只报数不做判断：哪一轮突然变慢、某个来源请求数暴涨，靠这行与日报里的
    昨日汇总一眼看出来（2026-12-08 之前完全没有这类数字）。
    """
    totals = {"requests": 0, "not_modified": 0, "failed": 0, "bytes": 0}
    for outcome in outcomes:
        cost = getattr(outcome, "cost", None) or {}
        for key in totals:
            totals[key] += int(cost.get(key) or 0)
    parts = ["本轮 " + f"{time.monotonic() - started:.1f}" + " 秒"]
    if totals["requests"]:
        share = int(round(100.0 * totals["not_modified"] / totals["requests"]))
        parts.append("抓取 " + str(totals["requests"]) + " 次（304 "
                     + str(totals["not_modified"]) + " 次 / " + str(share) + "%）")
        parts.append("下载 " + _human_bytes(totals["bytes"]))
    if totals["failed"]:
        parts.append("失败 " + str(totals["failed"]) + " 次")
    print("  开销：" + "，".join(parts))


def _print_delivery(stats: dict) -> None:
    print()
    print("== 判读 / 发布 / 通知 ==")
    print("  判读：成功 " + str(stats["judged"]) + "，失败 " + str(len(stats["judge_failed"])))
    print("  发布：成功 " + str(stats["published"]) + "，失败 " + str(len(stats["publish_failed"])))
    if stats.get("heartbeat") is not None:
        print("  心跳：" + ("成功" if stats["heartbeat"] else "失败（状态页可能过期）"))
    print("  通知：成功 " + str(stats["notified"]) + "，失败 " + str(len(stats["notify_failed"])))
    dead = [item for item in (stats["publish_failed"] + stats["notify_failed"])
            if item.get("exhausted")]
    if dead:
        print("  死信：" + str(len(dead)) + " 条（已达重试上限，停止自动重试）")
    if stats.get("orphans"):
        print(f'  孤儿判读材料：{stats["orphans"]} 条（events 行不存在，疑似库外删除/迁移）')
    for item in stats["skipped"]:
        print("  跳过：" + str(item))
    for kind in ("judge", "publish", "notify"):
        for item in stats[kind + "_failed"][:5]:
            print("  " + DELIVERY_LABELS[kind] + "失败："
                  + str(item["id"]) + " — " + str(item["reason"]))


def _delivery_error(event: dict, kind: str) -> str:
    """读「最近一次发布 / 通知失败」的原因；没有返回空串。"""
    return str(event.get(kind + "_error") or "").strip()


def _delivery_status_text(event: dict) -> tuple[str, str]:
    """事件行 -> (上站状态, 推送状态) 两段人话。"""
    published = bool(event.get("published"))
    pushed = bool(event.get("pushed"))
    if pushed:
        return "已上站", "已推送"
    if published:
        return "已上站", "未推送"
    return "未上站", "未推送"


def _print_delivery_event(conn, event_id: str) -> int:
    """--delivery <事件编号>：查一条事件的上站 / 推送状态与最近失败原因。"""
    event = store.get_delivery_event(conn, event_id)
    if event is None:
        print("未找到事件：" + event_id)
        return 2
    up, push = _delivery_status_text(event)
    print("事件：" + str(event.get("id") or event_id))
    print("标题：" + str(event.get("title") or ""))
    source = str(event.get("source") or "")
    print("来源：" + config.source_label(source))
    print("级别：" + str(event.get("level")))
    print("创建：" + str(event.get("created_at") or ""))
    judged_at = str(event.get("judged_at") or "").strip()
    print("上站：" + up + ("（判读时间 " + judged_at + "）" if judged_at else "（尚未判读）"))
    print("推送：" + push)
    attempts = store.nonnegative_int(event.get("publish_attempts"))
    if event.get("publish_dead"):
        print("发布重试：已达上限 " + str(attempts) + " 次，转死信（不再自动重试，等人工处理）")
    elif attempts:
        print("发布重试：已失败 " + str(attempts) + " 次，下一轮继续重试")
    for kind, label in (("publish", "发布"), ("notify", "通知")):
        error = _delivery_error(event, kind)
        if error:
            print("最近一次" + label + "失败：" + error)
    if not judged_at:
        print("说明：还没 AI 判读，按 D5 不上站、不推送。")
    elif not event.get("published"):
        print("说明：已判读但未上站；下一轮会重试，失败原因见上。")
    elif not event.get("pushed"):
        print("说明：已上站但未推送；邮件 / QQ 会按渠道重试，失败原因见上。")
    return 0


def _print_backup(result: dict) -> int:
    """--backup-evidence：打印这次快照的结果（人工核对用）。"""
    status = result.get("status")
    if status == "skipped":
        print("证据目录不存在，没有可备份的内容：" + str(result.get("reason") or ""))
        return EXIT_OK
    if status == "exists":
        print("今天已经拍过一份快照（" + str(result.get("day")) + "），跳过")
        print("要重拍就先删掉备份目录里的那一天：" + str(evidence.backup_root()))
        return EXIT_OK
    if status == "error":
        print("快照失败：" + str(result.get("error") or "未知原因"))
        return EXIT_ROUND_FAILED
    print("证据快照已生成：" + str(result.get("day")))
    print("  文件 " + str(result.get("files")) + " 个，共 "
          + str(int(result.get("bytes") or 0) // 1024) + " KB")
    print("  硬链接 " + str(result.get("hardlinked")) + " 个（不占额外空间）")
    print("  清理过期快照 " + str(result.get("removed_days")) + " 份")
    print("  位置：" + str(evidence.backup_root() / str(result.get("day"))))
    return EXIT_OK


def _print_evidence_event(conn, event_id: str) -> int:
    """--evidence <事件编号>：查这条事件当时对应的原件与事件包（只读）。

    指针只记来源 / 轮次目录名 / 相对路径 / sha256，不记绝对路径；这里把它解析成
    现在还能不能读到。证据按「最近 30 版 + 来源额度」淘汰，被淘汰的原件会显示
    「已淘汰」，这属于正常结果，不代表数据出错——判读时用到的原文在事件包里
    还留着一份（事件包存的是工作区原样，不随证据淘汰消失）。
    """
    event = store.get_event(conn, event_id)
    if event is None:
        print("未找到事件：" + event_id)
        return 2
    print("事件：" + str(event.get("id") or event_id))
    print("标题：" + str(event.get("title") or ""))
    source = str(event.get("source") or "")
    print("来源：" + config.source_label(source))
    print("创建：" + str(event.get("created_at") or ""))
    ref = jsonio.parse_json_object(event.get("evidence_json"), {})
    if not isinstance(ref, dict) or not ref:
        print("原件指针：这条事件没有登记（早于 2026-12-09 的事件都没有）。")
    else:
        files = ref.get("files") if isinstance(ref.get("files"), list) else []
        print("原件轮次：" + str(ref.get("source") or "") + " / "
              + str(ref.get("round") or "") + "（"
              + ("全量快照" if ref.get("stage") == "candidate" else "轻量轮增量")
              + "，" + str(len(files)) + " 个文件）")
        resolved = evidence.resolve_ref(ref)
        # 一份全量快照动辄上百个文件：可读的只列前几个，找不到的全部列出来。
        missing = [item for item in resolved if not item.get("found")]
        shown = 0
        for item in resolved:
            if item.get("found"):
                if shown < 8:
                    print("  ✓ " + item["path"])
                    shown += 1
            else:
                print("  ✗ " + item["path"] + "（原件已淘汰）")
        rest = len(resolved) - len(missing) - shown
        if rest > 0:
            print("  …另有 " + str(rest) + " 个原件也都在")
        if missing:
            print("说明：" + str(len(missing)) + " 个原件已被证据淘汰删掉，"
                  "判读时用到的原文在事件包里还留着一份。")
    info = evidence.bundle_info(event_id)
    if info.get("exists"):
        print("事件包：" + str(info["path"]) + "（" + str(info["files"]) + " 个文件，"
              + str(info["bytes"] // 1024) + " KB，建包时硬链接 "
              + str(info["hardlinked"]) + " 个 / 复制 " + str(info["copied"]) + " 个）")
        print("  全文：" + str(evidence.bundle_path(event_id)))
    else:
        print("事件包：没有（判读成功后才生成；早于 2026-12-10 的事件是旧格式，"
              "或者这条事件还没判读）")
    return 0

def _print_recent_delivery(conn, limit: int = 20) -> int:
    """--delivery（不填编号）：列出最近事件的上站 / 推送状态。"""
    rows = store.list_recent_events(conn, limit)
    if not rows:
        print("还没有事件。")
        return 0
    print("最近 " + str(len(rows)) + " 条事件（上站 / 推送状态）：")
    for event in rows:
        up, push = _delivery_status_text(event)
        error = _delivery_error(event, "publish") or _delivery_error(event, "notify")
        flag = "  最近失败：" + error if error else ""
        print("  " + str(event["id"]) + "  [" + up + " / " + push + "]  "
              + str(event.get("created_at") or "") + "  "
              + str(event.get("title") or "") + flag)
    return 0


def _format_report(outcome: compare.Outcome, decision: dict) -> str:
    counters = outcome.counters
    parts = [
        "比了 " + str(counters["checked"]) + " 项",
        "变了 " + str(counters["changed"]),
        "没变 " + str(counters["unchanged"]),
        "抓失败 " + str(counters["failed_hard"]),
        "跳过 " + str(counters["skipped"]),
        "解析失败 " + str(counters["parse_failed"]),
    ]
    if counters["budget"]:
        # 预算用完 = 这一轮没比完（下一轮按游标接着比），和「抓失败」是两回事。
        parts.append("预算用完 " + str(counters["budget"]))
    if counters["disabled"]:
        parts.append("未启用 " + str(counters["disabled"]))
    if outcome.total:
        parts.append("覆盖 " + str(outcome.covered) + "/" + str(outcome.total))
    if not outcome.complete:
        # 没比完就不许说「没有变化」（D24）。但如果已经发现了变化信号，这些变化
        # 必须照常入库 / 判读 / 发布——否则基线前进后它们会永久消失（D0-1）。
        if outcome.signals:
            verdict = ("**不完整** → 不许说「没有变化」；已发现的变化照常判读、发布，" "下一轮续跑")
        else:
            verdict = "**不完整** → 本轮不许说「没有变化」，也不判级、不发布，下一轮续跑"
    elif counters["changed"] == 0:
        verdict = "完整 → 确实没有变化（不产生事件）"
    else:
        # 级别由判读写入，这里只说「有变化、等着判」：报 0 级会被当成噪音，
        # 报任何数字都是代码在替模型下结论。
        verdict = "完整 → 有变化，待判读"
    line = "  " + outcome.task_id + "：" + " / ".join(parts) + " —— " + verdict
    for note in outcome.notes[:3]:
        line += "\n      · " + note
    return line


LOCK_NAME = "run.lock"
# 判读拆成独立服务后（2026-12-10），它必须有自己的锁：用主流水线的 run.lock 会
# 变成「只有流水线不跑的时候才能判读」，5 分钟一轮几乎永远抢不到。
JUDGE_LOCK_NAME = "judge.lock"
# 全量轮撞上轻量轮持锁时最多等这么久。轻量轮正常 20 秒级，但慢轮可能跑到
# unit 的 TimeoutStartSec（900 秒）；等 600 秒覆盖绝大多数慢轮，等不到就记失败，
# 交给 unit 的 Restart=on-failure 两分钟后补跑（F-02 / F-03）。
_FULL_LOCK_WAIT_SECONDS = 600.0
_LOCK_WAIT_STEP = 5.0


def _guard_dry_run(args: argparse.Namespace, data_dir: Path) -> None:
    """影子运行和正式跑一样要写本地基线，所以必须点名数据目录。"""
    if args.data_dir is None:
        raise SystemExit(
            "--dry-run 必须同时给 --data-dir：它照常写本地基线与游标（不写就永远测不出变化），"
            "绝不会落进默认数据目录。")
    try:
        if data_dir.resolve() == config.DEFAULT_DATA_DIR.resolve():
            raise SystemExit("--dry-run 不能直接用默认（生产）数据目录：" + str(data_dir))
    except OSError:
        pass


_LOCK_HANDLE = None


_lock_is_contention = fsutil.lock_is_contention
_try_lock = fsutil.try_lock


def _unlock(handle) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


def _acquire_lock(data_dir: Path, *, name: str = LOCK_NAME,
                  wait_seconds: float = 0.0) -> Path:
    """一轮只许一个进程跑：用操作系统文件锁，进程退出/崩溃时自动释放。

    旧实现靠「锁文件 mtime + token」判断过期，抢占不是原子操作：两个进程可能
    同时认为自己持锁，或者旧进程被接管后仍继续跑。操作系统的 advisory lock
    没有这些问题，也不需要手删锁文件。

    wait_seconds > 0 时先等一会儿再放弃（F-03）：轻量轮 22:59 开跑、慢到 23:00
    仍持锁，全量轮直接退出就等于当天全量没了。轻量轮之间撞车属于正常重叠，
    仍然立刻退出 0；只有全量轮值得等。
    """
    global _LOCK_HANDLE
    path = data_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    while True:
        handle = open(path, "a+", encoding="utf-8")
        try:
            # msvcrt 不能锁空文件的零长度区域，先保证文件至少 1 字节（同 webwatch）。
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write("0")
                handle.flush()
        except OSError:
            pass
        try:
            locked = _try_lock(handle)
        except OSError as exc:
            logger.error("运行锁获取失败：%s", type(exc).__name__)
            # 锁机制不可用（不是争用）：关掉句柄，按整轮失败退出，不能静默跳过。
            handle.close()
            raise SystemExit(EXIT_ROUND_FAILED)
        if locked:
            break
        handle.close()
        if time.monotonic() >= deadline:
            # 上一轮还没结束是正常的调度重叠，不是故障：日志说清 + 退出码 0。
            # 用 SystemExit("字符串") 会变成退出码 1，systemd 会把撞车记成 failed
            # （main:webwatch/run.py:590-596 也是打印后 return 0 跳过）。
            # 调用方按 --full 决定要不要把这次放弃记成失败。
            logger.warning("上一轮还没结束（运行锁 %s 被另一个进程持有），本轮跳过", path)
            raise SystemExit(EXIT_OK)
        logger.info("运行锁 %s 仍被占用，%s 秒后再试", path, int(_LOCK_WAIT_STEP))
        time.sleep(_LOCK_WAIT_STEP)
    try:
        # 只留当前 PID：旧实现每轮追加，锁文件会无限增长。
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
    except OSError:
        pass
    _LOCK_HANDLE = handle
    return path


def _release_lock() -> None:
    global _LOCK_HANDLE
    handle = _LOCK_HANDLE
    _LOCK_HANDLE = None
    if handle is None:
        return
    _unlock(handle)
    try:
        handle.close()
    except OSError:
        pass


def _by_source(outcomes: list[compare.Outcome]) -> dict[str, list[compare.Outcome]]:
    by_source: dict[str, list[compare.Outcome]] = {}
    for outcome in outcomes:
        by_source.setdefault(outcome.source, []).append(outcome)
    return by_source


def _task_state(outcome: compare.Outcome, persist_state_ok: bool) -> dict:
    """单个任务最后一次结果的持久化视图（来源状态按它聚合，见 _report_source_status）。"""
    hard = [r.detail for r in outcome.results
            if r.status in compare.INCOMPLETE_STATUSES
            and r.status not in compare.SOFT_INCOMPLETE]
    disabled = [r.detail for r in outcome.results if r.status == compare.STATUS_DISABLED]
    storage_errors = [note for note in outcome.notes
                      if note.startswith(("事件入库失败", "证据写盘失败", "证据写盘未提交"))]
    errors = hard or storage_errors
    if not persist_state_ok and not errors:
        errors = ["任务结果未提交"]
    if errors:
        status = "error"
    elif not outcome.complete or disabled:
        status = "warn"
    else:
        status = "ok"
    return {
        "status": status,
        "error": errors[0] if errors else "",
        "detail": {
            "task": outcome.task_id,
            "complete": outcome.complete,
            "disabled": disabled[:3],
            "notes": outcome.notes[:3],
        },
    }


def _reset_task_stats() -> dict:
    """把抓取计数器清零，返回全零起点。

    `stats_snapshot(reset=True)` 返回的是**清零前**的值；直接拿它当 before，
    本任务的计数要先减掉上一个任务的累计值，后面的任务会一直显示 0。
    """
    fetch.stats_snapshot(reset=True)
    return fetch.stats_snapshot()


def _task_cost(started: float, before: dict, after: dict) -> dict:
    """一个任务的开销：墙钟耗时 + 抓取次数 / 304 次数 / 下载字节 / 抓取耗时之和。

    duration_ms 是墙钟（含等网络），fetch_ms 是所有请求耗时之和；两者差得远
    说明时间花在本地处理上，挨得很近说明纯粹在等网络。
    """
    def delta(key: str) -> int:
        return max(0, int(after.get(key, 0)) - int(before.get(key, 0)))

    return {
        "duration_ms": int((time.monotonic() - started) * 1000),
        "requests": delta("requests"),
        "not_modified": delta("not_modified"),
        "failed": delta("failed"),
        "bytes": delta("bytes"),
        "fetch_ms": delta("elapsed_ms"),
    }


def _persist(conn, outcome: compare.Outcome, source_id: str, task: dict,
             cycle_at: str, *, full: bool, decision: dict,
             persist_state_ok: bool = True,
             cycle_id: int | None = None) -> None:
    """写本轮对比报告，并在事件 / 判读材料已经落盘后前进基线（D23 / D0-1）。

    调用前必须先把事件与判读材料写进库；基线一旦先走一步，这次变化就再也不会
    被报出来。`persist_state_ok=False` 表示事件没写进库（例如 SQLite 出错）：
    本轮不前进基线 / 游标，下一轮重新比，绝不能让变化在基线前进后消失。
    """
    counters = outcome.counters
    detail = {
        "task": task["id"], "notes": outcome.notes[:5],
        "cursor": outcome.cursor, "total": outcome.total,
        "covered": outcome.covered, "skipped": counters["skipped"],
        "disabled": counters["disabled"], "decision": decision,
        # 预算用完的项数：和「抓失败」分开记，事后能一眼看出这轮是没比完
        # （下一轮按游标接着比）还是对方挂了。
        "budget": counters["budget"],
        # D23：每个对象一行，谁变了 / 谁没变 / 谁失败、为什么失败都能查。
        "objects": [{"key": result.key, "status": result.status,
                     "detail": result.detail}
                    for result in outcome.results],
    }
    # 本轮开销：哪个任务慢、发了多少请求、多少是 304，日报按天汇总。
    cost = getattr(outcome, "cost", None)
    if cost:
        detail["cost"] = cost
    # F-15：比对阶段记下的实际观测值（如每轮指纹探针）一并入库。
    # 稳定轮也能查到「探测到了什么」，不再只有 unchanged 两个字。
    detail.update(outcome.observations)
    store.record_cycle(
        conn, cycle_at=cycle_at, source=source_id, checked=counters["checked"],
        changed=counters["changed"], unchanged=counters["unchanged"],
        failed=counters["failed"], parse_failed=counters["parse_failed"],
        complete=outcome.complete,
        detail=detail,
        cycle_id=cycle_id,
    )
    if persist_state_ok and not outcome.observations.get("budget_unstarted"):
        compare.persist_state(conn, task["id"], outcome, full=full)
        store.state_set(conn, "last_run:" + task["id"], cycle_at)
        _note_fingerprint_hot(conn, outcome, task, cycle_at)
    task_state = _task_state(outcome, persist_state_ok)
    store.set_task_status(conn, task["id"], task_state["status"],
                          error=task_state["error"], detail=task_state["detail"])


def _report_source_status(conn, outcomes: list[compare.Outcome]) -> None:
    """D8 / D15：来源状态按「该来源所有任务最后一次结果」聚合。

    只看本轮到点的任务会让 30 分钟任务失败后，被下一轮 5 分钟任务的成功
    覆盖成 ok（假绿）。所以每个任务的结果先落进 task_status，这里再聚合：
    error > warn > ok；从未跑过的任务按 unknown（warn）处理，不许显示正常。
    """
    # 一次取全再按任务索引：来源下十几个任务不必逐个点查 state 表。
    known = {item["task_id"]: item for item in store.list_task_status(conn)}
    for source_id, items in _by_source(outcomes).items():
        source = config.SOURCES.get(source_id)
        task_ids = [task["id"] for task in (source or {}).get("tasks", ())]
        if not task_ids:
            task_ids = [o.task_id for o in items]
        rows: list[tuple[str, dict]] = [
            (task_id, known.get(task_id)
             or {"status": "unknown", "error": "", "detail": {}})
            for task_id in task_ids
        ]
        errors = [str(row.get("error") or "") for _task_id, row in rows
                  if row.get("status") == "error"]
        errors = [error for error in errors if error]
        disabled: list[str] = []
        for _task_id, row in rows:
            detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
            for item in detail.get("disabled") or []:
                disabled.append(str(item))
        statuses = [str(row.get("status") or "unknown") for _task_id, row in rows]
        complete = all(item == "ok" for item in statuses)
        if "error" in statuses:
            status = "error"
        elif any(item in ("warn", "unknown", "disabled") for item in statuses):
            status = "warn"
        else:
            status = "ok"
        store.set_source_status(
            conn, source_id, status,
            error=errors[0] if errors else "",
            detail={"tasks": task_ids, "complete": complete,
                    "task_statuses": {task_id: row.get("status")
                                      for task_id, row in rows},
                    "disabled": disabled[:3],
                    "notes": [n for o in items for n in o.notes][:3]},
            ok=(status == "ok"),
        )


def _task_hard_failed(outcome: compare.Outcome) -> bool:
    """这个任务本轮是不是「一项都没比成」。

    只有「有硬错」且「没有任何一项真的比过」才算整个任务瞎了。部分对象失败属于
    单点故障：状态已经落库，不该让 systemd 把整轮记成 failed（A4）。
    """
    statuses = [result.status for result in outcome.results]
    if any(status in _COMPARED_STATUSES for status in statuses):
        return False
    return any(status in _HARD_FAILURE_STATUSES for status in statuses)


def _failed_sources(outcomes: list[compare.Outcome]) -> set[str]:
    """本轮整个来源都没比成的来源（它名下本轮跑到的任务全部硬失败）。"""
    return {source for source, items in _by_source(outcomes).items()
            if all(_task_hard_failed(outcome) for outcome in items)}


def _round_hard_failure(outcomes: list[compare.Outcome]) -> bool:
    """整轮硬失败 = 本轮到点的任务全部一项没比成（A4 的非零退出条件之一）。"""
    return bool(outcomes) and all(_task_hard_failed(outcome) for outcome in outcomes)


def _failure_detail(outcome: compare.Outcome) -> str:
    """任务硬失败的第一条原因；进邮件前先脱敏（错误文本可能带 URL 参数）。"""
    for result in outcome.results:
        if result.status in _HARD_FAILURE_STATUSES and result.detail:
            return fetch.sanitize_text(result.detail, limit=200)
    for note in outcome.notes:
        if note:
            return fetch.sanitize_text(note, limit=200)
    return "失败"


def _source_label(source: str) -> str:
    """来源的中文名（带 id，方便按日志 / 状态页搜索）。"""
    return config.source_label(source, with_id=True)


def _failure_lines(outcomes: list[compare.Outcome], sources: set[str]) -> list[str]:
    """按来源各取一条原因给告警正文；同一来源只列一次，避免刷屏。"""
    lines: list[str] = []
    seen: set[str] = set()
    for outcome in outcomes:
        if outcome.source in seen or outcome.source not in sources:
            continue
        if not _task_hard_failed(outcome):
            continue
        seen.add(outcome.source)
        lines.append("- " + _source_label(outcome.source) + "：" + _failure_detail(outcome))
    return lines


def _health_path(data_dir: Path) -> Path:
    """告警冷却 / 连败计数的落盘位置（文件名见 config.HEALTH_FILENAME）。

    它们只描述「告警发过没有」，不是比对基线，也不该混进 state 表（那里放业务
    状态）。删掉这个文件只会多收一封告警。
    """
    return config.data_paths(data_dir).health


def _health_section(health: dict[str, object], key: str) -> dict[str, float]:
    """取 health 里的一个子字典（streak / cooldown）。坏数据当空：宁可多告警一次。"""
    raw = health.get(key)
    if not isinstance(raw, dict):
        return {}
    section: dict[str, float] = {}
    for name, value in raw.items():
        try:
            section[str(name)] = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
    return section


def _save_health(path: Path, health: dict[str, object]) -> None:
    """写冷却状态。写失败只记日志：告警已经发出去了，状态丢了顶多多发一封。

    必须原子写：直接 write_text 被 SIGTERM 等进程中断打断会留半截 JSON，下一轮
    读坏当空 → 冷却丢失 → 同一故障重复发信（本函数后半句「顶多多发一封」
    就是这么来的，改成原子写后这类重复才真的只多一封）。本函数不做 fsync，
    断电级持久性不在保证范围内。
    """
    try:
        fsutil.write_atomic(
            path, json.dumps(health, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    except OSError as exc:
        logger.warning("故障告警状态写盘失败（下一轮可能重复告警）：%s", type(exc).__name__)


def _refresh_streaks(health: dict[str, object],
                     outcomes: list[compare.Outcome]) -> dict[str, int]:
    """刷新「来源连续失败轮数」：只算本轮真跑到的来源，没跑到的不许凭空加减。"""
    streaks = {name: int(value) for name, value in _health_section(health, "streak").items()}
    failed = _failed_sources(outcomes)
    for source in _by_source(outcomes):
        if source in failed:
            streaks[source] = streaks.get(source, 0) + 1
        else:
            streaks.pop(source, None)
    health["streak"] = streaks
    return streaks


def _refresh_cooldowns(health: dict[str, object],
                       outcomes: list[compare.Outcome]) -> dict[str, float]:
    """恢复后立刻清冷却：下一次故障必须马上告警，不能白等满 6 小时。"""
    cooldowns = _health_section(health, "cooldown")
    failed = _failed_sources(outcomes)
    for source in _by_source(outcomes):
        if source not in failed:
            cooldowns.pop("source:" + source, None)
    if not _round_hard_failure(outcomes):
        cooldowns.pop("round", None)
    health["cooldown"] = cooldowns
    return cooldowns


def _pending_alerts(outcomes: list[compare.Outcome], *, streaks: dict[str, int],
                    cooldowns: dict[str, float], cycle_at: str,
                    now_ts: float) -> list[dict[str, str]]:
    """按冷却窗口算出这一轮该发哪些告警（同一故障 6 小时内只发一次）。"""
    failed = _failed_sources(outcomes)
    alerts: list[dict[str, str]] = []
    if _round_hard_failure(outcomes):
        # 全挂只发一封总告警：再逐来源发就是 6 封同义邮件。
        alerts.append({
            "scope": "round",
            "subject": "【" + config.SITE_NAME + "】巡检整轮失败：所有到点任务都没抓到",
            "body": ("时间：" + cycle_at + "\n\n"
                     "本轮到点来源全部失败，没有任何任务比成，监控可能已经瞎了。\n\n"
                     + "\n".join(_failure_lines(outcomes, failed))),
        })
    else:
        for source in sorted(failed):
            if streaks.get(source, 0) < FAILURE_ALERT_STREAK_THRESHOLD:
                continue
            label = _source_label(source)
            alerts.append({
                "scope": "source:" + source,
                "subject": ("【" + config.SITE_NAME + "】来源 " + label + " 连续 "
                            + str(streaks[source]) + " 轮没抓到"),
                "body": ("时间：" + cycle_at + "\n\n来源 " + label + " 已连续 "
                         + str(streaks[source]) + " 轮一项都没比成，"
                         "这个来源可能已经瞎了。\n\n"
                         + "\n".join(_failure_lines(outcomes, {source}))),
            })
    return [alert for alert in alerts
            if now_ts - cooldowns.get(alert["scope"], 0.0)
            >= FAILURE_ALERT_COOLDOWN_SECONDS]


def _alert_round_health(outcomes: list[compare.Outcome], *, data_dir: Path,
                        cycle_at: str, mailer, dry_run: bool,
                        now_ts: float | None = None) -> bool:
    """D18：整体故障告警，返回整轮是否硬失败（run_once 用它决定退出码）。

    - 本轮所有任务一项都没比成 → 发一封「整轮失败」；
    - 某个来源连续 FAILURE_ALERT_STREAK_THRESHOLD 轮全灭 → 单独发一封；
    - 同一故障 FAILURE_ALERT_COOLDOWN_SECONDS 内只发一次，恢复后清冷却；
    - 影子运行只记日志：不发信、也不写冷却，否则影子跑会压掉正式跑的第一封；
    - 这是运维出口，不受 --no-notify 影响（那只关事件通知，不能把「全瞎了」也关掉）。
    """
    if not outcomes:
        return False
    hard_failure = _round_hard_failure(outcomes)
    now = time.time() if now_ts is None else now_ts
    path = _health_path(data_dir)
    # 读告警冷却 / 连败计数；文件坏了当空处理，不能因为一个状态文件带崩整轮。
    health = jsonio.read_json_object(path, {})
    streaks = _refresh_streaks(health, outcomes)
    cooldowns = _refresh_cooldowns(health, outcomes)
    alerts = _pending_alerts(outcomes, streaks=streaks, cooldowns=cooldowns,
                             cycle_at=cycle_at, now_ts=now)
    if dry_run:
        for alert in alerts:
            logger.info("影子运行不发故障告警（本应发：%s）", alert["subject"])
        return hard_failure
    for alert in alerts:
        try:
            sent = notify.alert(alert["subject"], alert["body"], mailer=mailer)
        except Exception as exc:  # noqa: BLE001 - 告警失败不能带崩整轮
            logger.error("整体故障告警发送异常：%s", type(exc).__name__)
            sent = False
        if sent:
            # 只有真发出去才记冷却：没发成功还沉默 6 小时等于二次故障。
            cooldowns[alert["scope"]] = now
            logger.warning("整体故障告警已发送：%s", alert["scope"])
        else:
            logger.warning("整体故障告警未发出（检查邮件配置）：%s", alert["scope"])
    health["cooldown"] = cooldowns
    _save_health(path, health)
    return hard_failure


def _incomplete_streak_alerts(outcomes: list[compare.Outcome], *, data_dir: Path,
                              cycle_at: str, mailer, dry_run: bool) -> None:
    """R12：同一个任务连续两轮「不完整」发一封告警，恢复后自动停。

    为什么要单独告这一条：不完整的轮次不会产生事件，状态页只显示「完整 / 不完整」，
    没人会一直盯着看。连续两轮不完整基本就是「这个任务一直没比完」，不告就是静默瞎掉。
    只发一封（同一个连续段内不重复），恢复后计数与已告标记一起清掉。
    """
    if not outcomes:
        return
    path = _health_path(data_dir)
    health = jsonio.read_json_object(path, {})
    streaks = {name: int(value)
               for name, value in _health_section(health, "incomplete_streak").items()}
    alerted = {str(item) for item in (health.get("incomplete_alerted") or ())}
    alerts: list[tuple[str, compare.Outcome, int]] = []
    for outcome in outcomes:
        task_id = str(outcome.task_id or "")
        if not task_id:
            continue
        if outcome.complete:
            streaks.pop(task_id, None)
            alerted.discard(task_id)
            continue
        streaks[task_id] = streaks.get(task_id, 0) + 1
        if (streaks[task_id] >= INCOMPLETE_ALERT_STREAK_THRESHOLD
                and task_id not in alerted):
            alerts.append((task_id, outcome, streaks[task_id]))
    if dry_run:
        for task_id, _outcome, _streak in alerts:
            logger.info("影子运行不发不完整告警（本应发：%s）", task_id)
        return
    for task_id, outcome, streak in alerts:
        lines = ["任务：" + task_id, "连续不完整轮数：" + str(streak), "本轮时间：" + str(cycle_at)]
        for result in outcome.results:
            if result.status in compare.INCOMPLETE_STATUSES:
                lines.append("  - " + str(result.key) + "（" + str(result.status)
                             + "）：" + str(result.detail))
        for note in list(outcome.notes)[:5]:
            lines.append("  · " + str(note))
        try:
            sent = notify.alert(
                "【" + config.SITE_NAME + "】任务连续两轮没比完：" + task_id,
                "\n".join(lines), mailer=mailer)
        except Exception as exc:  # noqa: BLE001 - 告警失败不能带崩整轮
            logger.error("不完整告警发送异常：%s", type(exc).__name__)
            continue
        if sent:
            alerted.add(task_id)
            logger.warning("不完整告警已发送：%s", task_id)
        else:
            logger.warning("不完整告警未发出（检查邮件配置）：%s", task_id)
    health["incomplete_streak"] = streaks
    health["incomplete_alerted"] = sorted(alerted)
    _save_health(path, health)


def _maybe_balance_alert(outcomes: list[compare.Outcome], *, conn, cycle_at: str,
                         mailer, dry_run: bool) -> None:
    """余额日消耗告警（旧链路 webwatch 的能力，切换后不能丢）。

    判定与旧链路同口径：**今天开始监控之后**的消耗超过 0.01，且今天还没告过。
    与故障告警一样属于运维出口，不受 --no-notify 影响（那只关事件通知）；
    影子运行（--dry-run）只记日志、不发信、也不写「今天已告」，否则影子跑会压掉
    正式跑当天的第一封。
    """
    summary: dict[str, Any] | None = None
    for outcome in outcomes:
        candidate = outcome.observations.get("balance")
        if isinstance(candidate, dict):
            summary = candidate
            break
    if summary is None:
        return
    today = str(summary.get("today") or "")
    last_day = store.state_get(conn, BALANCE_ALERT_DAY_KEY, "")
    if not balance.alert_wanted(summary, last_day):
        return
    try:
        spend = float(summary.get("today_spend_since_watch") or 0.0)
    except (TypeError, ValueError):
        return
    currency = str(summary.get("currency") or "CNY")
    subject = ("【" + config.SITE_NAME + "】DeepSeek 余额消耗超过 "
               + format(balance.THRESHOLD, ".2f") + " " + currency + "/天")
    body = (
        "DeepSeek 官方账户余额采样发现异常消耗。\n\n"
        "日期：" + today + "（北京时间）\n"
        "开始监控后今日消耗：" + format(spend, ".4f") + " " + currency + "\n"
        "今日全部消耗：" + format(float(summary.get("today_spend") or 0.0), ".4f")
        + " " + currency + "\n"
        "最新余额：" + currency + " " + format(float(summary.get("amount") or 0.0), ".4f") + "\n"
        "告警线：" + format(balance.THRESHOLD, ".2f") + " " + currency + "/天\n\n"
        "项目自身指纹探测（常态 10 分钟、变化后 2 小时 5 分钟）正常约 0.01 元/天。超过 0.01 元可能是真实调用增加，"
        "也可能是赠送额度到期、退款冲正或币种切换；请先核对调用记录，不要直接断定 key 被盗。"
    )
    if dry_run:
        logger.info("影子运行不发余额告警（本应发：%s）", subject)
        return
    try:
        sent = notify.alert(subject, body, mailer=mailer)
    except Exception as exc:  # noqa: BLE001 - 告警失败不能带崩整轮
        logger.error("余额告警发送异常：%s", type(exc).__name__)
        sent = False
    if sent:
        store.state_set(conn, BALANCE_ALERT_DAY_KEY, today)
        logger.warning("余额告警已发送：%s，开始监控后消耗 %.4f %s", today, spend, currency)
    else:
        logger.warning("余额告警未发出（检查邮件配置）：%s", today)


def _begin_cycle_row(conn, source_id: str, task: dict,
                     cycle_at: str) -> int | None:
    """任务开跑前先落一行「已开始」，返回行 id（C-09）。

    报告行写不进去不该带崩本轮：返回 None，后面 record_cycle 会退化成一条
    普通 INSERT，行为和以前一样。
    """
    try:
        return store.begin_cycle(conn, cycle_at=cycle_at, source=source_id,
                                 detail={"task": task["id"]})
    except Exception as exc:  # noqa: BLE001 - 报告行失败不能带崩整轮
        logger.error("任务 %s 巡检开始行写入失败：%s", task["id"], type(exc).__name__)
        return None


def _persist_failed(conn, outcome: compare.Outcome, task: dict,
                    exc: BaseException, *, cycle_id: int | None = None) -> None:
    """报告 / 基线落盘失败：必须把任务状态改成 error（C-02）。

    以前只打一行日志：task_status / source_status 保留上一轮的 ok，状态页照旧
    全绿，看库和看 systemd 都像正常。基线没有前进，下一轮会重比，所以这里只
    负责让失败可见，不改落盘顺序；连状态都写不进去时只能留日志（库已经坏了）。
    """
    error = "报告落库失败：" + type(exc).__name__
    outcome.complete = False
    outcome.notes.insert(0, error + "（本轮不计完整，下一轮重比）")
    logger.error("任务 %s 报告落盘失败：%s", task["id"], type(exc).__name__)
    try:
        store.set_task_status(
            conn, task["id"], "error", error=error,
            detail={"task": task["id"], "complete": False,
                    "notes": outcome.notes[:3]})
    except Exception as inner:  # noqa: BLE001 - 状态写不进去时只能留日志
        logger.error("任务 %s 报告落盘失败，且任务状态写入失败：%s",
                     task["id"], type(inner).__name__)
    try:
        store.mark_cycle_incomplete(conn, cycle_id, error + "（本轮不计完整，下一轮重比）")
    except Exception as inner:  # noqa: BLE001 - 报告改不回时只能留日志
        logger.error("任务 %s 巡检报告改回不完整失败：%s",
                     task["id"], type(inner).__name__)


def _run_task(conn, source_id: str, task: dict, *, data_dir: Path,
              cycle_at: str, full: bool, dry_run: bool = False,
              deferred: list | None = None
              ) -> tuple[compare.Outcome, dict, list[str] | None, bool]:
    """单个任务从比对到落盘（P-08：run_once 只编排，这一层能单独测）。

    本函数保证的顺序是「比对 → 证据 → 事件入库 → 报告 / 基线」，一步都不能提前
    （基线先走，这次变化就再也报不出来）。返回
    ``(本轮结果, 信号摘要, 入库的事件 id, 证据是否落盘成功)``；事件 id 为 ``None``
    表示这一轮没往差异总账写（没信号或入库失败），和「写了但空列表」是两回事。
    比对入口自身出错不外抛，而是造一份「本轮不完整」的结果，让整轮照常往下跑
    （第 5 条：不能因为一个任务带崩后面的任务与推送阶段）。

    前置条件由 run_once 负责，本函数不重复做：``evidence.configure(data_dir)``
    已把证据根切到本轮数据目录、运行锁已持有、本轮抓取预算已设好。这里只比对与
    落盘，不取锁、不设 / 清预算、不切全局证据根。
    """
    # 开销统计：这个任务花了多久、发了几次请求、多少次是 304（2026-12-08 新增）。
    # 以前只能看到「比了几项」，某个来源突然变慢或请求暴涨时没有数字可查。
    started = time.monotonic()
    stats_before = _reset_task_stats()
    # C-09：先落一行「已开始」，跑完再用 record_cycle 原地更新。进程被 SIGKILL
    # 或落盘前抛异常时，这一行会留着 complete=0，事后能看出「这轮跑过但没结果」。
    cycle_id = _begin_cycle_row(conn, source_id, task, cycle_at)
    # write=False：本地状态一律由这里按固定顺序落盘，比对函数不自己动手。
    try:
        remaining = fetch.round_remaining()
        if full and remaining is not None and remaining <= 0:
            outcome = compare.Outcome(task["id"], source_id, cycle_at)
            outcome.results.append(compare.ObjectResult(
                key=task["id"], status=compare.STATUS_TRUNCATED,
                detail=fetch.BUDGET_DETAIL_PREFIX + "尚未开始，下轮先安排"))
            outcome.observations["budget_unstarted"] = True
            outcome.finalize()
        else:
            outcome = compare.compare_task(
                conn, task, data_dir=data_dir, full=full, now=cycle_at, write=False,
                dry_run=dry_run, allow_contract_mismatch=bool(full and dry_run))
    except Exception as exc:  # noqa: BLE001 - 一个任务炸了不能带崩整轮
        # 比对入口自身出错（例如基线结构异常）也要留一份「本轮不完整」的
        # 报告，不能直接终止整轮、让后面的任务和推送阶段都不跑（第 5 条）。
        logger.error("任务 %s 比对异常：%s", task["id"], type(exc).__name__)
        outcome = compare.Outcome(task_id=task["id"], source=source_id, cycle_at=cycle_at)
        detail = fetch.sanitize_text(type(exc).__name__ + ": " + str(exc), limit=400)
        outcome.notes.append("比对异常：" + detail)
        outcome.results.append(compare.ObjectResult(
            key=task["id"], status=compare.STATUS_PARSE_FAILED, detail=detail))
        outcome.finalize()
    evidence_ok = _save_evidence(outcome, full=full, cycle_at=cycle_at)
    decision = _decision(outcome)

    if not evidence_ok:
        outcome.complete = False
        outcome.notes.insert(0, "证据写盘失败（本轮不前进基线，下一轮重比）")

    # 事件与判读材料必须先于基线落盘：否则基线前进后这次变化就再也报不出来。
    storage_ok = True
    event_ids: list[str] | None = None
    if outcome.signals and evidence_ok:
        try:
            event_ids = _store_events(conn, outcome, decision, task, cycle_at)
        except Exception as exc:  # noqa: BLE001 - 一条失败不能带崩整轮
            storage_ok = False
            outcome.observations["event_local_retry"] = True
            outcome.notes.insert(
                0, "事件入库失败（本轮不前进基线，下一轮重比）：" + type(exc).__name__)
            outcome.complete = False
            logger.error("任务 %s 事件入库失败：%s", task["id"], type(exc).__name__)

    outcome.cost = _task_cost(started, stats_before, fetch.stats_snapshot())
    ready = storage_ok and evidence_ok
    if (deferred is not None and full and ready
            and (outcome.evidence_refs or {}).get("stage") == "candidate"):
        deferred.append((outcome, task, decision, cycle_id, event_ids or []))
    else:
        _finish_task(conn, outcome, task, cycle_at, full, decision, ready, cycle_id)
    return outcome, decision, event_ids, evidence_ok


def _finish_task(conn, outcome, task, cycle_at, full, decision, ready, cycle_id):
    try:
        _persist(conn, outcome, outcome.source, task, cycle_at, full=full,
                 decision=decision, persist_state_ok=ready,
                 cycle_id=cycle_id)
    except Exception as exc:  # noqa: BLE001 - 报告入库失败不能带崩整轮
        # 报告 / 基线落盘失败：事件已经在库里，下一轮会重比；本轮照常
        # 继续跑后面的任务与推送阶段（第 6 条），但失败必须写进任务状态。
        outcome.observations["state_local_retry"] = True
        _persist_failed(conn, outcome, task, exc, cycle_id=cycle_id)


# 任务级预算下限：整轮只剩几秒时也让当前任务抓一下（一个 304 就够），
# 而不是立刻判「预算用完」。真正的硬上限仍是整轮截止时间。
TASK_BUDGET_FLOOR_SECONDS = 20.0


def _task_budget_share(tasks_after: int, task: dict | None = None) -> float:
    """当前任务能分到多少秒：整轮剩余时间按「还剩几个任务」均分。

    均分是关键：前面的快任务早早结束，剩下的时间会滚给后面的任务；只有真的
    慢到超过自己份额的任务才会被截断，而截断只影响它自己（R15）。

    均分对「重任务」不公平：docs 要抓 73 个页面，npm 只要一个请求，两者平分同样
    的时间，上游一慢先掐的就是重任务。任务可以用 budget_seconds 声明一个更高的
    下限，只在它比均分结果大时生效——快任务永远用不到这个字段。
    """
    left = fetch.round_remaining()
    if left is None:
        return 0.0
    share = left / max(1, tasks_after + 1)
    own_floor = float((task or {}).get("budget_seconds") or 0)
    return max(TASK_BUDGET_FLOOR_SECONDS, share, own_floor)


def run_once(args: argparse.Namespace, *, post=None, mailer=None,
             qq=None) -> int:
    data_dir = config.resolve_data_dir(args.data_dir)
    if args.dry_run:
        _guard_dry_run(args, data_dir)
    # 证据根跟着本轮数据目录走（模块级 ROOT 是 import 时快照，不切就会写生产目录）。
    evidence.configure(data_dir)
    print(("影子运行（照常判读并写本地，不调官方 API、不推站点、不发通知）" if args.dry_run
           else "正式运行（判读 → 推站点 → 发通知；--no-* 可逐项关闭）")
          + "；数据目录：" + str(data_dir))
    conn = store.open_db(config.data_paths(data_dir).db)
    # 全量轮要全量重抓（不吃 304、不看游标），预算必须比 5 分钟轻量轮大得多。
    default_budget = (config.FULL_ROUND_BUDGET_SECONDS if args.full
                      else config.ROUND_BUDGET_SECONDS)
    budget = args.budget or default_budget
    cycle_at = compare.now_iso()
    outcomes: list[compare.Outcome] = []
    decisions: dict[str, dict] = {}
    sources_done: list[str] = []
    # 每个任务这一轮产出的事件 id：差异总账要用它回答「有没有出事件 / 有没有上站」。
    ledger_events: dict[str, list[str]] = {}
    # 证据写盘失败的来源：全量轮里这些来源的候选不完整，禁止转正（D39）。
    evidence_failed_sources: set[str] = set()
    deferred = []
    if config.DISABLED_SOURCES:
        print("已按配置关闭：" + "、".join(
            config.source_label(source_id, with_id=True)
            for source_id in config.DISABLED_SOURCES)
            + "；开关：" + config.SOURCE_SWITCH_ENV)
    for source_id in (args.source or ()):
        if not config.source_enabled(source_id):
            print("注意：" + source_id + " 在配置里是关闭的，本次按 --source 强制运行")
    if args.full:
        print("每日全量对账（D26）：所有任务重比，不吃 304、不看游标")
    lock_wait = _FULL_LOCK_WAIT_SECONDS if args.full else 0.0
    try:
        _acquire_lock(data_dir, wait_seconds=lock_wait)
    except SystemExit as exc:
        # 锁被占用时进程马上退出；先把 SQLite 连接关掉，别留下 Windows 删不掉的句柄。
        conn.close()
        if exc.code in (None, EXIT_OK):
            # 上一轮还没结束：正常跳过、退出码 0，不能让 systemd 记成 failed（A4）。
            fetch.clear_round_deadline()
            if args.full:
                # 全量轮一天只有一次：等不到锁不能悄悄跳过，记失败交给 Restart 补跑。
                logger.error("全量轮等待 %s 秒仍拿不到运行锁，本轮记为失败，等 systemd 重试",
                             int(lock_wait))
                return EXIT_ROUND_FAILED
            return EXIT_OK
        raise
    # 抓取预算从拿到锁之后才开始算：全量轮等锁最多 600 秒，不能白吃预算。
    fetch.set_round_deadline(budget)
    try:
        # --full 就是「不看间隔、全部重比」，所以它天然带着 --force。
        due = _due_tasks(conn, only_sources=args.source, force=args.force or args.full)
        round_started = time.monotonic()
        if args.full:
            pending = jsonio.parse_json_array(store.state_get(conn, "full:deferred", ""), [])
            order = {task_id: index for index, task_id in enumerate(pending)}
            tail = store.state_get(conn, "full:tail", "")
            # 唯一反复欠额的领跑者下一轮退到尾位，尝试借足余量。
            due = sorted(due, key=lambda item: (item[1]["id"] == tail,
                                                order.get(item[1]["id"], len(order)),
                                                item[1].get("budget_seconds") or 0))
        tasks_left = len(due)
        for source_id, task in due:
            # 每个任务一份自己的时间份额（R15）：用完只记「预算用完」、下一轮按
            # 游标接着比，不再让一个慢任务把整轮预算吃光、把后面的任务全饿死。
            share = _task_budget_share(tasks_left - 1, task)
            remaining = fetch.round_remaining()
            if args.full and remaining is not None:
                # 保留给后续任务的份额是硬上界，配置下限不得把它吞掉。
                reserve = min(TASK_BUDGET_FLOOR_SECONDS, max(0.0, remaining) / tasks_left)
                share = max(0.0, remaining - reserve * (tasks_left - 1))
            fetch.set_task_deadline(share)
            tasks_left -= 1
            # 单个任务的比对 / 证据 / 事件 / 报告 / 基线都在 _run_task 里按固定
            # 顺序做完；这里只记账并打印，不让编排层碰落盘细节。
            try:
                outcome, decision, event_ids, evidence_ok = _run_task(
                    conn, source_id, task, data_dir=data_dir, cycle_at=cycle_at,
                    full=args.full, dry_run=args.dry_run, deferred=deferred)
            finally:
                fetch.clear_task_deadline()
            if not evidence_ok:
                evidence_failed_sources.add(source_id)
            decisions[outcome.task_id] = decision
            # 后续只读证据指针；不要把所有来源的原件一直持有到判读结束。
            outcome.evidence_blobs.clear()
            outcomes.append(outcome)
            # 同一 task_id 一轮出现两次：第二次无信号 / 入库失败时保留第一次记下的事件 id；
            # 两次都有信号时仍以第二次为准——与拆分前行为一致，不是 first-wins。
            ledger_events.setdefault(outcome.task_id, [])
            if event_ids is not None:
                ledger_events[outcome.task_id] = event_ids
            if source_id not in sources_done:
                sources_done.append(source_id)
            print(_format_report(outcome, decision))
            # 一个来源跑完就把已释放的堆还给系统：几百个响应体释放之后 pymalloc /
            # glibc 并不还给内核，全量轮峰值会一直停在最后一个来源的高水位上。
            mem.release()

        if args.full and outcomes:
            _finalize_full_evidence(conn, outcomes, cycle_at, mailer=mailer,
                                    failed_sources=evidence_failed_sources, deferred=deferred,
                                    dry_run=args.dry_run)
            budget_ids = [o.task_id for o in outcomes if o.counters["budget"]]
            if len(budget_ids) > 1 and pending and budget_ids[0] == pending[0]:
                budget_ids.append(budget_ids.pop(0))
            unstarted = {o.task_id for o in outcomes if o.observations.get("budget_unstarted")}
            budget_ids.sort(key=lambda task_id: task_id not in unstarted)
            ran = {o.task_id for o in outcomes}
            untouched = [task_id for task_id in pending if task_id not in ran]
            store.state_set(conn, "full:deferred", json.dumps(untouched + budget_ids))
            if tail in ran or not tail:
                next_tail = (budget_ids[0] if len(budget_ids) == 1 and len(due) > 1
                             and budget_ids[0] not in unstarted
                             and budget_ids[0] == due[0][1]["id"] else "")
                store.state_set(conn, "full:tail", next_tail)

        round_failed = False
        if not outcomes:
            if not config.enabled_sources():
                print("六个检查功能全部关闭（" + config.SOURCE_SWITCH_ENV + "），本轮没有可跑的任务")
            else:
                print("没有到点的任务（加 --force 强制跑一轮）")
        else:
            _report_source_status(conn, outcomes)
            print()
            print("== 本轮汇总 ==" + " " + cycle_at)
            # 关掉的来源不在「应该到点」的名单里，否则整轮会被判成「没到齐」。
            expected = (tuple(config.enabled_sources()) if args.source is None
                        else tuple(sources_done))
            _print_verdicts(conn, outcomes, cycle_at, expected=expected)
            _print_signals(outcomes, decisions)
            _print_cost(outcomes, round_started)
            # D18：整体故障要发信，同时把「整轮全挂」变成非零退出码（A4）。
            # 告警层自己出错也不能带崩整轮（D30）：退出码按判定结果给，不按告警结果。
            try:
                round_failed = _alert_round_health(
                    outcomes, data_dir=data_dir, cycle_at=cycle_at,
                    mailer=mailer, dry_run=args.dry_run)
            except Exception as exc:  # noqa: BLE001 - 告警失败不能带崩整轮
                logger.error("整体故障告警异常：%s", type(exc).__name__)
                round_failed = _round_hard_failure(outcomes)

            # 余额日消耗告警：与故障告警独立，失败同样不能带崩整轮。
            try:
                _maybe_balance_alert(outcomes, conn=conn, cycle_at=cycle_at,
                                     mailer=mailer, dry_run=args.dry_run)
            except Exception as exc:  # noqa: BLE001 - 告警失败不能带崩整轮
                logger.error("余额告警异常：%s", type(exc).__name__)

            # 连续不完整告警（R12）：与故障告警独立，失败同样不能带崩整轮。
            try:
                _incomplete_streak_alerts(outcomes, data_dir=data_dir,
                                          cycle_at=cycle_at, mailer=mailer,
                                          dry_run=args.dry_run)
            except Exception as exc:  # noqa: BLE001 - 告警失败不能带崩整轮
                logger.error("不完整告警异常：%s", type(exc).__name__)

        # 判读 / 发布 / 通知是独立阶段：即使本轮没有到点的任务，也要处理积压队列（D30）。
        stats = _run_delivery(conn, cycle_at, args, data_dir=data_dir,
                              post=post, mailer=mailer, qq=qq)
        _record_delivery(conn, cycle_at, stats)
        _print_delivery(stats)
        # 本轮自己判读时不唤醒（同进程已经判完）；只在「只采集」的轮次里，
        # 等交付阶段收尾后再叫判读服务——先让本轮自己的发布 / 通知跑完，
        # 避免两个进程同时发同一条事件。
        if args.no_judge and not args.dry_run and any(ledger_events.values()):
            _wake_judge_service()
        if outcomes:
            _record_ledger(conn, outcomes, ledger_events, cycle_at, data_dir)
        _prune_evidence(conn)
        _snapshot_evidence_backup()
        _prune_cycle_reports(conn)
        # 整轮硬失败必须非零：否则 systemd 永远 success，systemctl --failed 看不见（A4）。
        # 单个任务 / 单个对象的失败不算（状态已经落库，不该让 systemd 报警）。
        # 上站失败同样必须非零（D30：不许静默失败）；死信已告警过一次，
        # 不再每轮把 systemd 标红，靠状态页计数与 --delivery 查询跟进。
        if stats.get("publish_failed_now") or (args.full and any(
                o.counters["budget"] or any(o.observations.get(key) for key in (
                    "evidence_local_retry", "event_local_retry", "state_local_retry"))
                for o in outcomes)):
            # 本机预算/落盘错误沿用现有 StartLimit 重试。HTTP/DNS 故障不冒充本机问题。
            return EXIT_ROUND_FAILED
        return EXIT_ROUND_FAILED if round_failed else EXIT_OK
    finally:
        fetch.clear_round_deadline()
        # 锁必须罩住「比对 + 判读 + 发布 + 通知」整轮：只锁比对的话，一轮超过
        # 10 分钟时下一轮就能进来，两边同时判读同一批事件（重复调 AI、重复上站、
        # 重复发通知）。释放放在最后，和 conn.close 一起兜底。
        _release_lock()
        # 每轮都是一次性进程，但连接必须显式关：Windows 上没关的 SQLite 文件
        # 会让数据目录删不掉（测试里就是 WinError 32）。
        conn.close()


def _print_verdicts(conn, outcomes, cycle_at: str, *,
                    expected: tuple[str, ...]) -> None:
    """D24：逐来源给结论；只有全部任务都完整，才允许说「没有变化」。"""
    by_source = _by_source(outcomes)
    for source_id in config.SOURCE_ORDER:
        items = by_source.get(source_id)
        if not items:
            continue
        complete = all(o.complete for o in items)
        changed = sum(o.counters["changed"] for o in items)
        disabled = sum(o.counters["disabled"] for o in items)
        scope = ""
        if disabled:
            scope = "（" + str(disabled) + " 项未启用：缺 key 或开关关闭，不采集也不假装正常）"
        if not complete:
            print("  " + source_id + "：不完整（有项目没比成）→ 不许判定「没有变化」" + scope)
        elif changed == 0:
            print("  " + source_id + "：完整且确实没变化（无事件）" + scope)
        else:
            print("  " + source_id + "：完整，发现 " + str(changed) + " 处变化，待判读" + scope)

    # D24 的整轮口径：同一个 cycle 内所有应该出报告的来源都完整才算整轮完整。
    complete_all = all(o.complete for o in outcomes)
    arrived = [source_id for source_id in expected if source_id in by_source]
    missing = [source_id for source_id in expected if source_id not in by_source]
    # F-09：直接给出「本轮到点 N/M」，不用读者自己数。
    progress = str(len(arrived)) + "/" + str(len(expected)) + " 个到点来源"
    if complete_all:
        if store.cycle_is_complete(conn, cycle_at, sources=expected):
            print("  整轮：" + progress + "全部完整且已入库")
        else:
            # 没跑到的来源只是没到自己的巡检周期（如 App 30 分钟一次），属正常；
            # 只有「跑了但报告没入库」才是需要排查的问题。
            if missing:
                print("  整轮：" + progress + "均完整；"
                      + "、".join(missing)
                      + " 未到点，按各自周期继续巡检（整轮对账以全量轮为准）")
            else:
                print("  整轮：" + progress + "均完整，但有报告未入库（检查 cycle_reports）")
    else:
        print("  整轮：不完整 → 本轮不许说「没有变化」")


def _print_signals(outcomes, decisions: dict[str, dict]) -> None:
    """逐条打印本轮信号：只有事实（类型 / 位置 / 摘要），级别要等判读落库后才有。

    复用每轮报告里存的那份视图，不再对全文重跑一次差异算法。
    """
    lines: list[str] = []
    hidden = 0
    for outcome in outcomes:
        decision = decisions[outcome.task_id]
        hidden += decision["signals_total"] - len(decision["signals"])
        for signal in decision["signals"]:
            page = signal.get("page") or signal.get("asset") or ""
            lines.append("  " + outcome.source + " "
                         + str(signal.get("kind") or "") + " "
                         + (page.split("//")[-1] if page else "") + " — "
                         + str(signal.get("detail") or "")[:120])
    if not lines:
        print("  本轮没有信号")
        return
    print()
    print("== 信号（事实，级别由判读写入）==")
    for line in lines[:_MAX_PRINTED_SIGNALS]:
        print(line)
    rest = len(lines) - _MAX_PRINTED_SIGNALS + hidden
    if rest > 0:
        print("  …… 还有 " + str(rest) + " 条")


LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"


def _channel_report() -> list[tuple[str, bool, str]]:
    """上线前自检：每条对外通道是否已就绪。只读环境变量，不发任何请求。

    返回 (通道名, 是否就绪, 说明)。「未配置」不是错误——按设计该通道不启用；
    但上线前必须一眼看清哪些没配，否则会以为在发、其实什么都没发。
    """
    report: list[tuple[str, bool, str]] = []

    # 站点 ingest
    url, token = publish.ingest_settings()
    if not token:
        report.append(("站点发布", False,
                       "缺少 " + publish.INGEST_TOKEN_ENV + "：事件只会入本地库，不会上站"))
    else:
        try:
            publish._validate_ingest_url(url)
        except ValueError as exc:
            report.append(("站点发布", False, "地址不合法：" + str(exc)))
        else:
            report.append(("站点发布", True, "目标 " + url))

    # 邮件
    settings, error = notify.read_mail_settings()
    if settings is None:
        report.append(("邮件", False, error or "未配置 SMTP（该通道不启用）"))
    else:
        report.append(("邮件", True, "smtp " + str(settings["host"]) + ":" + str(settings["port"])
                       + "，收件人 " + str(len(settings["to"])) + " 个"))

    # QQ
    sender, why = notify.describe_qq_channel()
    report.append(("QQ 播报", sender, why))

    # 判读网关
    group = config.JUDGE_GATEWAY_JUDGE_GROUP
    report.append(("判读网关", bool(group), "模型 " + (group or "（未配置）")
                   + " @ " + config.JUDGE_GATEWAY_BASE_URL
                   + ("（未配 token，按免鉴权处理）"
                      if not api.api_key(config.JUDGE_GATEWAY_TOKEN_ENV) else "")))

    # 指纹付费探针：开关 + key 两个条件同时满足才会真的调用官方 API。
    # 这里只判断“会不会发”，不打印 key 本身。
    key_ready = bool(api.api_key())
    if not config.fingerprint_probe_enabled():
        report.append(("指纹付费探针", False,
                       "总开关关闭（" + config.FINGERPRINT_SWITCH_ENV
                       + " 未开启）；价格页 versions 不受影响"))
    elif not key_ready:
        report.append(("指纹付费探针", False,
                       "开关已开启，但缺少 " + config.API_KEY_ENV
                       + "：三项仍会记「未启用」"))
    else:
        report.append(("指纹付费探针", True,
                       "开关已开启，API key 已配置（单轮最多 12 次付费请求）"))
    try:
        observer_mode = config.fingerprint_observer_mode()
    except ValueError as exc:
        report.append(("指纹观测点模式", False, str(exc)))
    else:
        report.append(("指纹观测点模式", True, {
            config.FINGERPRINT_OBSERVER_MODE_AUTO: "auto（默认：平时轮流，热窗并发）",
            config.FINGERPRINT_OBSERVER_MODE_CONCURRENT: "concurrent（全程并发）",
            config.FINGERPRINT_OBSERVER_MODE_ROTATE: "rotate（全程轮流）",
        }.get(observer_mode, observer_mode)))
    return report


def _print_channels() -> int:
    """--check-channels：上线前看一眼「谁会真的发出去」。"""
    print("对外通道自检（只读环境变量，不发任何请求）")
    problems = 0
    for name, ready, detail in _channel_report():
        mark = "就绪" if ready else "未就绪"
        if not ready:
            problems += 1
        print("  [" + mark + "] " + name + "：" + detail)
    if problems:
        print()
        print("有 " + str(problems) + " 条通道未就绪。按设计未配置即该通道不启用，"
              "不会报错也不会重发；要真的发出去，先补齐对应环境变量。")
    return EXIT_OK


def _configure_logging() -> None:
    """进程入口初始化日志：INFO 级、带时间、写 stderr（systemd journal 原样收）。

    不初始化时 root 停在 WARNING，publish / notify 里 INFO 级的「发布成功」
    「心跳成功」全部丢失（审计 P1#14）。只配置级别与格式，不打印任何环境变量
    值，避免把 token / 密钥 / 完整 URL 查询串带进日志。
    """
    level = logging.INFO
    unknown = ""
    raw = os.environ.get("PIPELINE_LOG_LEVEL", "").strip().upper()
    if raw:
        candidate = getattr(logging, raw, None)
        if isinstance(candidate, int):
            level = candidate
        else:
            unknown = raw
    logging.basicConfig(level=level, format=LOG_FORMAT, datefmt=LOG_DATEFMT, stream=sys.stderr)
    if unknown:
        logger.warning("PIPELINE_LOG_LEVEL=%r 无法识别，仍用 INFO", unknown)


def main(argv: list[str] | None = None) -> int:
    _configure_logging()
    args = _parse_args(argv)
    if args.list:
        for source_id in config.SOURCE_ORDER:
            mark = ("" if config.source_enabled(source_id)
                    else "  【已关闭：" + config.SOURCE_SWITCH_ENV + "】")
            print("[" + source_id + "] " + config.SOURCE_LABEL[source_id] + mark)
            for task in config.tasks_for(source_id):
                print("  " + task["id"] + "  每 " + str(task["interval_seconds"])
                      + " 秒  " + str(task["compare"]) + "  " + str(task["label"]))
        return EXIT_OK
    if args.check_channels:
        return _print_channels()
    if args.ledger:
        # 「被过滤清单」：只读当天的差异总账，不改任何状态、不发任何请求。
        print(ledger.summarize_day(config.resolve_data_dir(args.data_dir), args.ledger))
        return EXIT_OK
    if args.backup_evidence:
        # 手动拍快照：只碰证据目录与备份目录，不发请求、不改事件状态。
        data_dir = config.resolve_data_dir(args.data_dir)
        evidence.configure(data_dir)
        return _print_backup(evidence.snapshot())
    if args.evidence is not None or args.delivery is not None or args.metrics is not None:
        if args.evidence is not None and not args.evidence.strip():
            print("事件编号不能为空。", file=sys.stderr)
            return 2
        data_dir = config.resolve_data_dir(args.data_dir)
        db_path = config.data_paths(data_dir).db
        try:
            with closing(store.open_db_readonly(db_path)) as conn:
                if args.evidence is not None:
                    evidence.configure(data_dir)
                    return _print_evidence_event(conn, args.evidence)
                if args.delivery is not None:
                    if args.delivery:
                        return _print_delivery_event(conn, args.delivery)
                    return _print_recent_delivery(conn)
                print(metrics.summarize(conn, days=args.metrics))
                return EXIT_OK
        except store.ReadOnlyDatabaseError as exc:
            problem = str(exc)
        except (OSError, sqlite3.Error):
            problem = "巡检数据库损坏或无法读取"
        print(f"{problem}：{db_path}，请核对数据目录或恢复是否完成。", file=sys.stderr)
        return 2
    # SystemExit（参数校验 / 抢锁跳过）不是 Exception，会原样穿透，退出码由抛出方决定。
    try:
        if args.only_judge:
            return run_judge_only(args)
        return run_once(args)
    except Exception as exc:  # noqa: BLE001 - 未捕获异常必须变成非零退出码
        logger.error("本轮未捕获异常退出：%s: %s", type(exc).__name__,
                     fetch.sanitize_text(str(exc), limit=300))
        return EXIT_ROUND_FAILED


if __name__ == "__main__":
    sys.exit(main())
