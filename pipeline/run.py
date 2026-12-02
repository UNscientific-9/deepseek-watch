"""巡检入口：按来源跑一轮比对，产出每轮对比报告，并串起整条流水线。

用法：
    python -m pipeline.run --data-dir .tmp/pipeline-data          # 正式跑：判读 → 上站 → 通知（会外发）
    python -m pipeline.run --dry-run --data-dir .tmp/pipeline-data # 影子运行：判读并记录，不推站点/不发通知
    python -m pipeline.run --source docs --force
    python -m pipeline.run --full        # 每日全量对账（D26）
    python -m pipeline.run --list        # 只看有哪些任务
    python -m pipeline.run --no-judge --no-publish --no-notify    # 只采集比对

这一层做五件事：判断哪些任务到点、跑比对、写对比报告、把变化交给 AI 终审、
把已判读事件发布并通知。判级归 rules，终审归 judge，抓取归 fetch/compare，
站点写入归 publish，通知归 notify——这里只负责按顺序接线。

硬规则：
- 每一个任务都必须留下一份对比报告（D23），报告里有每个对象的逐条结果；
- 只要有一个任务没比完，本轮就不许出现「没有变化」的结论（D24）；
- 时间预算到点就停，游标留给下一轮（D25）；
- 事件与判读证据包必须先于基线落盘：基线一旦抢在前面，这次变化就再也报不出来了；
- 影子运行（--dry-run）照常判读并写本地库，但不推站点、不发通知（D22）；
- 任一条事件判读 / 发布 / 通知失败都不许带崩整轮（D30）。

落盘顺序固定为「事件 / 判读材料 → 报告 → 基线 → 游标」。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

from . import compare, config, evidence, fetch, judge, notify, publish, rules, store

logger = logging.getLogger(__name__)

JUDGE_INPUT_PREFIX = "judge_input:"
JUDGE_ERROR_PREFIX = "judge_error:"
JUDGE_ALERTED_PREFIX = "judge_alerted:"
JUDGE_ATTEMPTS_PREFIX = "judge_attempts:"
JUDGE_EXHAUSTED_PREFIX = "judge_exhausted_alerted:"
DELIVERY_ALERT_PREFIX = "delivery_alert:"
DELIVERY_STATE_KEY = "delivery:last"
DELIVERY_LABELS = {"publish": "发布", "notify": "通知", "judge": "判读"}


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m pipeline.run", description="巡检一轮")
    parser.add_argument("--data-dir", default=None, help="数据目录（本地必须显式传）")
    parser.add_argument("--source", action="append", default=None,
                        help="只跑指定来源，可重复：--source docs --source chat")
    parser.add_argument("--force", action="store_true", help="忽略间隔，强制跑")
    parser.add_argument("--full", action="store_true",
                        help="每日全量对账（D26）：所有任务全部重比，不吃 304、不看游标")
    parser.add_argument("--dry-run", action="store_true",
                        help="影子运行：照常判读并写本地库，但不推站点、不发通知")
    parser.add_argument("--no-judge", action="store_true",
                        help="跳过 AI 终审（影子采集模式），事件留在待解读队列")
    parser.add_argument("--no-publish", action="store_true",
                        help="不推送站点（不调用 publish）")
    parser.add_argument("--no-notify", action="store_true",
                        help="不发邮件 / QQ（不调用 notify）")
    parser.add_argument("--list", action="store_true", help="列出所有任务后退出")
    parser.add_argument("--budget", type=int, default=None, help="本轮抓取时间预算（秒）")
    return parser.parse_args(argv)


def _due_tasks(conn, *, only_sources: list[str] | None, force: bool) -> list[tuple[str, dict]]:
    """到点的任务。到点判断依据是上一次真的跑过的时间。"""
    now = datetime.now().astimezone()
    due: list[tuple[str, dict]] = []
    for source_id, task in config.ALL_TASKS:
        if only_sources and source_id not in only_sources:
            continue
        if force:
            due.append((source_id, task))
            continue
        last_raw = store.state_get(conn, "last_run:" + task["id"], "")
        try:
            last = datetime.fromisoformat(last_raw) if last_raw else None
        except ValueError:
            last = None
        if last is None or now - last >= timedelta(seconds=int(task["interval_seconds"])):
            due.append((source_id, task))
    return due


# 每轮报告里存哪些信号字段：kind/detail 这些是轻的；before/after 是整段正文，
# 属于证据，绝不写进每轮报告（那会把库撑爆，而且报告要能反复查）。
_REPORT_SIGNAL_KEYS = ("kind", "page", "asset", "action", "ref_kind", "refs_only",
                       "detail", "text_changed_chars")
_MAX_SIGNALS_IN_REPORT = 40
_MAX_PRINTED_SIGNALS = 80


def _signal_view(signal: dict) -> dict:
    """单条信号 → 可入库的轻量视图（附它自己的初判级别）。"""
    view = {key: signal[key] for key in _REPORT_SIGNAL_KEYS if key in signal}
    view["level"] = int(rules.signal_level(signal)[0])
    return view


def _decision(outcome: compare.Outcome) -> dict:
    """把本轮信号接进统一规则引擎（第 2 批的接线点：全项目只有 rules 一处判级）。

    只做初判——级别 + 理由 + 每条信号的行级判级；终审归 judge。
    """
    signals = outcome.signals
    decided = rules.decide(signals)
    return {
        "level": int(decided["level"]),
        "reasons": list(decided["reasons"]),
        "by_level": {str(level): num for level, num in sorted(decided["by_level"].items())},
        "signals": [_signal_view(signal) for signal in signals[:_MAX_SIGNALS_IN_REPORT]],
        "signals_total": len(signals),
    }


# ---------------------------------------------------------------- 事件与判读队列


def _parse_cycle_time(cycle_at: str) -> datetime:
    try:
        value = datetime.fromisoformat(str(cycle_at).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        value = datetime.now().astimezone()
    if value.tzinfo is None:
        value = value.astimezone()
    return value


def _content_signature(signals: list[dict]) -> str:
    """同来源同内容的稳定指纹（D38）。先把每条信号规范化再排序，避免顺序影响 id。"""
    items = sorted(
        json.dumps(signal, ensure_ascii=False, sort_keys=True, default=str,
                   separators=(",", ":"))
        for signal in signals
    )
    return hashlib.sha256("\n".join(items).encode("utf-8")).hexdigest()[:16]


def _event_prefix(outcome: compare.Outcome, signature: str | None = None) -> str:
    if signature is None:
        signature = _content_signature(outcome.signals)
    return ("pipeline:" + str(outcome.source) + ":" + str(outcome.task_id)
            + ":" + signature + ":")


def _event_id(outcome: compare.Outcome, cycle_at: str,
              signature: str | None = None) -> str:
    """内容指纹 + 日期：同一天同内容落到同一条事件，跨天再出现可重新成条。"""
    return (_event_prefix(outcome, signature)
            + _parse_cycle_time(cycle_at).strftime("%Y%m%d"))


def _since_iso(cycle_at: str) -> str:
    return (_parse_cycle_time(cycle_at) - timedelta(hours=24)).isoformat(timespec="seconds")


def _event_row(event_id: str, outcome: compare.Outcome, decision: dict,
               task: dict) -> dict:
    label = str(task.get("label") or task.get("id") or outcome.task_id)
    return {
        "id": event_id,
        "source": str(outcome.source),
        "kind": str(task.get("compare") or "page"),
        # 规则直出的 title / summary 只供本地排查；publish 只使用 AI 终审内容（D1/D5）。
        "title": label + "：检测到变化",
        "summary": "",
        "level": int(decision.get("level") or 0),
    }


def _judge_input(package: dict) -> dict:
    """落进 state 的判读材料：完整 signals + 规则摘要，不含重复的 texts。

    `finalize` 会用同一份 signals 重建 texts；保留 signals 才能让判读失败的事件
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
    }


def _judge_input_key(event_id: str) -> str:
    return JUDGE_INPUT_PREFIX + event_id


def _load_judge_input(conn, event_id: str) -> dict | None:
    raw = store.state_get(conn, _judge_input_key(event_id), "")
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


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
    }


def _store_events(conn, outcome: compare.Outcome, decision: dict, task: dict,
                  cycle_at: str) -> None:
    """把本轮变化写成事件 + 判读材料；先于基线落盘（D0-1）。

    D38：同来源、同任务、同内容的事件在 24 小时内复用同一条，
    不会每轮重复建事件；不同任务 / 不同内容各自独立成条。
    """
    signature = _content_signature(outcome.signals)
    prefix = _event_prefix(outcome, signature)
    existing = store.find_recent_event(conn, prefix, _since_iso(cycle_at))
    if existing is not None:
        event_id = str(existing["id"])
    else:
        event_id = _event_id(outcome, cycle_at, signature)
        existing = store.get_event(conn, event_id)
        if existing is None:
            store.upsert_event(conn, _event_row(event_id, outcome, decision, task))

    if existing is None or not existing.get("judged_at"):
        # 判读材料即使写失败，事件也已经在库里；下一轮会重新写材料并重试判读。
        package = judge.build_package(outcome, decision)
        store.state_set(conn, _judge_input_key(event_id),
                        json.dumps(_judge_input(package),
                                   ensure_ascii=False, default=str))


def _judge_attempts(conn, event_id: str) -> int:
    raw = store.state_get(conn, JUDGE_ATTEMPTS_PREFIX + event_id, "0")
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def _bump_judge_attempts(conn, event_id: str) -> int:
    attempts = _judge_attempts(conn, event_id) + 1
    store.state_set(conn, JUDGE_ATTEMPTS_PREFIX + event_id, str(attempts))
    return attempts


def _judge_failure(event_id: str, reason: str, attempts: int) -> dict:
    """构造判读失败项；达到上限时打上 exhausted，告警改走「停止重试」文案。"""
    item = {"id": event_id, "reason": reason}
    if attempts >= config.JUDGE_MAX_ATTEMPTS:
        item["exhausted"] = True
        item["reason"] = (reason + "（已达重试上限 " + str(attempts)
                          + " 次，停止自动重试，等待人工处理）")
    return item


def _judge_pending(conn, *, chat) -> tuple[int, list[dict]]:
    judged = 0
    failures: list[dict] = []
    for event in store.list_unjudged(conn):
        _touch_lock()
        event_id = str(event["id"])
        attempts = _judge_attempts(conn, event_id)
        if (attempts < config.JUDGE_MAX_ATTEMPTS
                and store.state_get(conn, JUDGE_EXHAUSTED_PREFIX + event_id, "")):
            # 上限被调高或人工重置计数后，旧的「已告警」标记不能挡住下一次耗尽。
            store.state_delete(conn, JUDGE_EXHAUSTED_PREFIX + event_id)
        if attempts >= config.JUDGE_MAX_ATTEMPTS:
            # 不再调用付费网关：事件留在库里等待人工处理，但每轮都尝试等于无限烧钱。
            failures.append(_judge_failure(
                event_id, "判读已达重试上限，已停止自动重试", attempts))
            continue
        data = _load_judge_input(conn, event_id)
        if data is None:
            message = "缺少判读证据包（不会用规则结果兜底）"
            store.state_set(conn, JUDGE_ERROR_PREFIX + event_id, message)
            attempts = _bump_judge_attempts(conn, event_id)
            failures.append(_judge_failure(event_id, message, attempts))
            continue
        outcome = _outcome_from_judge_input(data, event_id)
        rule = data.get("rule")
        if not isinstance(rule, dict) or "level" not in rule:
            # 证据包里的规则摘要坏掉时，退回事件行里的规则初判级别，绝不悄悄当 0 级。
            rule = {"level": int(event.get("level") or 0), "reasons": [], "by_level": {}}
        try:
            answer = judge.finalize(conn, outcome, rule, chat=chat, touch=_touch_lock)
        except Exception as exc:  # noqa: BLE001 - 一条事件失败不能带崩整轮
            message = "判读异常：" + type(exc).__name__
            store.state_set(conn, JUDGE_ERROR_PREFIX + event_id, message)
            logger.error("事件 %s 判读异常：%s", event_id, type(exc).__name__)
            answer = None
        if answer is None:
            reason = store.state_get(conn, JUDGE_ERROR_PREFIX + event_id, "") or "判读失败"
            attempts = _bump_judge_attempts(conn, event_id)
            failures.append(_judge_failure(event_id, reason, attempts))
            continue
        store.state_delete(conn, _judge_input_key(event_id))
        store.state_delete(conn, JUDGE_ALERTED_PREFIX + event_id)
        store.state_delete(conn, JUDGE_ATTEMPTS_PREFIX + event_id)
        store.state_delete(conn, JUDGE_EXHAUSTED_PREFIX + event_id)
        judged += 1
    return judged, failures


def _deliver_queue(conn, events, *, kind: str, action) -> tuple[int, list[dict]]:
    """逐条执行发布 / 通知：一条失败不影响其它条，成功即清告警标记（D30）。"""
    label = DELIVERY_LABELS[kind]
    done = 0
    failures: list[dict] = []
    for event in events:
        _touch_lock()
        event_id = str(event["id"])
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
            _clear_delivery_alert(conn, kind, event_id)
        else:
            failures.append({"id": event_id, "reason": reason})
    return done, failures


def _publish_pending(conn, *, post) -> tuple[int, list[dict]]:
    return _deliver_queue(
        conn, store.list_publishable(conn), kind="publish",
        action=lambda event_id: publish.publish_event(conn, event_id, post=post))


def _save_evidence(outcome, *, dry_run: bool) -> None:
    """D39：把本轮拿到的前端包等大文件证据落盘（dry-run 不写）。"""
    blobs = getattr(outcome, "evidence_blobs", None) or []
    if dry_run or not blobs:
        return
    for blob in blobs:
        try:
            evidence.save(blob["data"], source=outcome.source,
                          task_id=outcome.task_id, label=blob.get("label") or "asset")
        except Exception as exc:  # noqa: BLE001 - 证据落盘失败不能带崩整轮
            logger.warning("证据落盘失败（不影响本轮结论）：%s", type(exc).__name__)


def _prune_evidence(*, dry_run: bool) -> None:
    """每轮按 30 版 / 2GB 淘汰一次（D39）；失败只记日志。"""
    if dry_run:
        return
    try:
        result = evidence.prune()
    except Exception as exc:  # noqa: BLE001
        logger.warning("证据淘汰失败（不影响本轮结论）：%s", type(exc).__name__)
        return
    if result.get("removed"):
        logger.info("证据淘汰：删除 %s 个旧版本，剩余 %s 字节",
                    result["removed"], result.get("bytes"))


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


def _is_noise_event(event: dict) -> bool:
    """0 级事件照常上站，但不推送；跳过它们，避免每轮重复走通知流程。"""
    try:
        analysis = json.loads(event.get("analysis_json") or "")
    except (TypeError, ValueError):
        return False
    if not isinstance(analysis, dict):
        return False
    level = analysis.get("level")
    return isinstance(level, int) and not isinstance(level, bool) and level == 0


def _notify_pending(conn, *, mailer, qq) -> tuple[int, list[dict]]:
    # 0 级事件照常上站但不推送：直接标 pushed 让它离开待推送队列。
    # 只在列表里过滤而不标记，每轮都会把历史上所有 0 级事件重新查一遍，
    # 队列无界增长（第 16 条）。
    events: list[dict] = []
    archived = 0
    for event in store.list_undelivered(conn):
        if _is_noise_event(event):
            store.mark_pushed(conn, str(event["id"]))
            archived += 1
        else:
            events.append(event)
    if archived:
        logger.info("通知：%d 条 0 级事件只归档不推送，已移出待推送队列", archived)
    return _deliver_queue(
        conn, events, kind="notify",
        action=lambda event_id: notify.notify_event(
            conn, event_id, mailer=mailer, qq=qq))


def _alert_once(conn, failures: list[dict], *, prefix: str, subject: str,
                intro: str, cycle_at: str, mailer) -> None:
    """同一前缀下每条事件只提醒一次；发送成功才记标记（D5 / D30）。"""
    pending = [item for item in failures
               if not store.state_get(conn, prefix + item["id"], "")]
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
    """D30：发布 / 通知失败要告警，恢复后清标记。"""
    label = DELIVERY_LABELS[kind]
    _alert_once(
        conn, failures, prefix=DELIVERY_ALERT_PREFIX + kind + ":",
        subject="【" + config.SITE_NAME + "】事件" + label + "失败，正在重试",
        intro="以下事件的" + label + "没有成功，会继续重试：",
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
        logger.error("%s失败告警发送异常：%s", DELIVERY_LABELS[kind],
                     type(exc).__name__)


def _clear_delivery_alert(conn, kind: str, event_id: str) -> None:
    try:
        store.state_delete(conn, DELIVERY_ALERT_PREFIX + kind + ":" + event_id)
    except Exception:  # noqa: BLE001 - 清标记失败不影响主流程
        pass


def _run_delivery(conn, cycle_at: str, args: argparse.Namespace, *, data_dir,
                  chat, post, mailer, qq) -> dict:
    stats: dict[str, object] = {
        "judged": 0, "judge_failed": [],
        "published": 0, "publish_failed": [], "heartbeat": None,
        "notified": 0, "notify_failed": [],
        "skipped": [],
    }
    if args.no_judge:
        stats["skipped"].append("判读（--no-judge）")
    else:
        stats["judged"], stats["judge_failed"] = _judge_pending(conn, chat=chat)
        if not (args.dry_run or args.no_notify):
            _try_alert(conn, "judge", stats["judge_failed"],
                       cycle_at=cycle_at, mailer=mailer)

    if args.dry_run or args.no_publish:
        stats["skipped"].append("发布（" + ("--dry-run" if args.dry_run else "--no-publish") + "）")
    else:
        stats["published"], stats["publish_failed"] = _publish_pending(conn, post=post)
        # 第 4 条：即使没有新事件，也要把来源状态 / 模型目录快照推给站点，
        # 否则状态页只能靠事件推送顺带更新，长时间无事件就永远显示旧状态。
        stats["heartbeat"] = publish.publish_heartbeat(
            conn, data_dir=data_dir, post=post)
        if not args.no_notify:
            _try_alert(conn, "publish", stats["publish_failed"],
                       cycle_at=cycle_at, mailer=mailer)

    if args.dry_run or args.no_notify:
        stats["skipped"].append("通知（" + ("--dry-run" if args.dry_run else "--no-notify") + "）")
    else:
        stats["notified"], stats["notify_failed"] = _notify_pending(
            conn, mailer=mailer, qq=qq)
        _try_alert(conn, "notify", stats["notify_failed"],
                   cycle_at=cycle_at, mailer=mailer)
    return stats


def _record_delivery(conn, cycle_at: str, stats: dict) -> None:
    """D30：判读 / 发布 / 通知失败必须可查，不能只留在日志里。"""
    payload = {"cycle_at": cycle_at}
    payload.update(stats)
    store.state_set(conn, DELIVERY_STATE_KEY, json.dumps(payload, ensure_ascii=False))


def _print_delivery(stats: dict) -> None:
    print()
    print("== 判读 / 发布 / 通知 ==")
    print("  判读：成功 " + str(stats["judged"]) + "，失败 " + str(len(stats["judge_failed"])))
    print("  发布：成功 " + str(stats["published"]) + "，失败 " + str(len(stats["publish_failed"])))
    if stats.get("heartbeat") is not None:
        print("  心跳：" + ("成功" if stats["heartbeat"] else "失败（状态页可能过期）"))
    print("  通知：成功 " + str(stats["notified"]) + "，失败 " + str(len(stats["notify_failed"])))
    for item in stats["skipped"]:
        print("  跳过：" + str(item))
    for kind in ("judge", "publish", "notify"):
        for item in stats[kind + "_failed"][:5]:
            print("  " + DELIVERY_LABELS[kind] + "失败："
                  + str(item["id"]) + " — " + str(item["reason"]))


def _format_report(outcome: compare.Outcome, decision: dict) -> str:
    counters = outcome.counters
    parts = [
        "比了 " + str(counters["checked"]) + " 项",
        "变了 " + str(counters["changed"]),
        "没变 " + str(counters["unchanged"]),
        "抓失败 " + str(counters["failed"]),
        "跳过 " + str(counters["skipped"]),
        "解析失败 " + str(counters["parse_failed"]),
    ]
    if counters["disabled"]:
        parts.append("未启用 " + str(counters["disabled"]))
    if outcome.total:
        parts.append("覆盖 " + str(outcome.covered) + "/" + str(outcome.total))
    if not outcome.complete:
        # 没比完就不许说「没有变化」（D24）。但如果已经发现了变化信号，这些变化
        # 必须照常入库 / 判读 / 发布——否则基线前进后它们会永久消失（D0-1）。
        if outcome.signals:
            verdict = ("**不完整** → 不许说「没有变化」；已发现的变化照常判读、发布，"
                       "下一轮续跑")
        else:
            verdict = "**不完整** → 本轮不许说「没有变化」，也不判级、不发布，下一轮续跑"
    elif counters["changed"] == 0:
        verdict = "完整 → 确实没有变化（0 级，不产生事件）"
    else:
        why = decision["reasons"][0] if decision["reasons"] else ""
        verdict = "完整 → 有变化，初判 " + str(decision["level"]) + " 级" + \
                  ("（" + why + "）" if why else "")
    line = "  " + outcome.task_id + "：" + " / ".join(parts) + " —— " + verdict
    for note in outcome.notes[:3]:
        line += "\n      · " + note
    return line


LOCK_NAME = "run.lock"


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


_LOCK_PATH: Path | None = None
_LOCK_HANDLE = None


def _try_lock(handle) -> bool:
    """尝试拿操作系统的独占文件锁；拿不到说明另一个进程正在跑。"""
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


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


def _touch_lock() -> None:
    """操作系统文件锁由进程持有，进程活着就不会过期，无需刷新。"""
    return None


def _acquire_lock(data_dir: Path, budget: int) -> Path:
    """一轮只许一个进程跑：用操作系统文件锁，进程退出/崩溃时自动释放。

    旧实现靠「锁文件 mtime + token」判断过期，抢占不是原子操作：两个进程可能
    同时认为自己持锁，或者旧进程被接管后仍继续跑。操作系统的 advisory lock
    没有这些问题，也不需要手删锁文件。
    """
    global _LOCK_PATH, _LOCK_HANDLE
    path = data_dir / LOCK_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+", encoding="utf-8")
    try:
        # msvcrt 不能锁空文件的零长度区域，先保证文件至少 1 字节（同 webwatch）。
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write("0")
            handle.flush()
    except OSError:
        pass
    if not _try_lock(handle):
        handle.close()
        raise SystemExit("上一轮还没结束（运行锁 " + str(path)
                         + " 被另一个进程持有），本轮退出。")
    try:
        # 只留当前 PID：旧实现每轮追加，锁文件会无限增长。
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
    except OSError:
        pass
    _LOCK_PATH = path
    _LOCK_HANDLE = handle
    return path


def _release_lock(path: Path) -> None:
    global _LOCK_PATH, _LOCK_HANDLE
    handle = _LOCK_HANDLE
    _LOCK_PATH = None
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
    disabled = [r.detail for r in outcome.results
                if r.status == compare.STATUS_DISABLED]
    storage_errors = [note for note in outcome.notes
                      if note.startswith("事件入库失败")]
    errors = hard or storage_errors
    if not persist_state_ok and not errors:
        errors = ["事件入库失败"]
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


def _persist(conn, outcome: compare.Outcome, source_id: str, task: dict,
             cycle_at: str, *, full: bool, decision: dict,
             persist_state_ok: bool = True) -> None:
    """写本轮对比报告，并在事件 / 判读材料已经落盘后前进基线（D23 / D0-1）。

    调用前必须先把事件与判读材料写进库；基线一旦先走一步，这次变化就再也不会
    被报出来。`persist_state_ok=False` 表示事件没写进库（例如 SQLite 出错）：
    本轮不前进基线 / 游标，下一轮重新比，绝不能让变化在基线前进后消失。
    """
    counters = outcome.counters
    store.record_cycle(
        conn, cycle_at=cycle_at, source=source_id, checked=counters["checked"],
        changed=counters["changed"], unchanged=counters["unchanged"],
        failed=counters["failed"], parse_failed=counters["parse_failed"],
        complete=outcome.complete,
        detail={"task": task["id"], "notes": outcome.notes[:5],
                "cursor": outcome.cursor, "total": outcome.total,
                "covered": outcome.covered, "skipped": counters["skipped"],
                "disabled": counters["disabled"], "decision": decision,
                # D23：每个对象一行，谁变了 / 谁没变 / 谁失败、为什么失败都能查。
                "objects": [{"key": result.key, "status": result.status,
                             "detail": result.detail}
                            for result in outcome.results]},
    )
    if persist_state_ok:
        compare.persist_state(conn, task["id"], outcome, full=full)
        store.state_set(conn, "last_run:" + task["id"], cycle_at)
    task_state = _task_state(outcome, persist_state_ok)
    store.set_task_status(conn, task["id"], task_state["status"],
                          error=task_state["error"], detail=task_state["detail"])


def _report_source_status(conn, outcomes: list[compare.Outcome]) -> None:
    """D8 / D15：来源状态按「该来源所有任务最后一次结果」聚合。

    只看本轮到点的任务会让 30 分钟任务失败后，被下一轮 5 分钟任务的成功
    覆盖成 ok（假绿）。所以每个任务的结果先落进 task_status，这里再聚合：
    error > warn > ok；从未跑过的任务按 unknown（warn）处理，不许显示正常。
    """
    for source_id, items in _by_source(outcomes).items():
        source = config.SOURCES.get(source_id)
        task_ids = [task["id"] for task in (source or {}).get("tasks", ())]
        if not task_ids:
            task_ids = [o.task_id for o in items]
        rows: list[tuple[str, dict]] = []
        for task_id in task_ids:
            row = store.get_task_status(conn, task_id)
            if not isinstance(row, dict):
                row = {"status": "unknown", "error": "", "detail": {}}
            rows.append((task_id, row))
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


def run_once(args: argparse.Namespace, *, chat=None, post=None, mailer=None,
             qq=None) -> int:
    data_dir = config.resolve_data_dir(args.data_dir)
    if args.dry_run:
        _guard_dry_run(args, data_dir)
    # 证据根跟着本轮数据目录走（模块级 ROOT 是 import 时快照，不切就会写生产目录）。
    evidence.configure(data_dir)
    print(("影子运行（照常判读并写本地，不推站点、不发通知）" if args.dry_run
           else "正式运行（判读 → 推站点 → 发通知；--no-* 可逐项关闭）")
          + "；数据目录：" + str(data_dir))
    conn = store.open_db(data_dir / config.DB_FILENAME)
    budget = args.budget or config.ROUND_BUDGET_SECONDS
    fetch.set_round_deadline(budget)
    cycle_at = compare.now_iso()
    outcomes: list[compare.Outcome] = []
    decisions: dict[str, dict] = {}
    sources_done: list[str] = []
    if args.full:
        print("每日全量对账（D26）：所有任务重比，不吃 304、不看游标")
    try:
        lock = _acquire_lock(data_dir, budget)
    except SystemExit:
        # 锁被占用时进程马上退出；先把 SQLite 连接关掉，别留下 Windows 删不掉的句柄。
        conn.close()
        raise
    try:
        # --full 就是「不看间隔、全部重比」，所以它天然带着 --force。
        due = _due_tasks(conn, only_sources=args.source, force=args.force or args.full)
        for source_id, task in due:
            # write=False：本地状态一律由这里按固定顺序落盘，比对函数不自己动手。
            try:
                outcome = compare.compare_task(
                    conn, task, data_dir=data_dir, full=args.full,
                    now=cycle_at, write=False)
            except Exception as exc:  # noqa: BLE001 - 一个任务炸了不能带崩整轮
                # 比对入口自身出错（例如基线结构异常）也要留一份「本轮不完整」的
                # 报告，不能直接终止整轮、让后面的任务和推送阶段都不跑（第 5 条）。
                logger.error("任务 %s 比对异常：%s", task["id"], type(exc).__name__)
                outcome = compare.Outcome(
                    task_id=task["id"], source=source_id, cycle_at=cycle_at)
                detail = fetch.sanitize_text(
                    type(exc).__name__ + ": " + str(exc), limit=400)
                outcome.notes.append("比对异常：" + detail)
                outcome.results.append(compare.ObjectResult(
                    key=task["id"], status=compare.STATUS_PARSE_FAILED,
                    detail=detail))
                outcome.finalize()
            _save_evidence(outcome, dry_run=args.dry_run)
            decision = _decision(outcome)
            decisions[outcome.task_id] = decision
            outcomes.append(outcome)

            # 事件与判读材料必须先于基线落盘：否则基线前进后这次变化就再也报不出来。
            storage_ok = True
            if outcome.signals:
                try:
                    _store_events(conn, outcome, decision, task, cycle_at)
                except Exception as exc:  # noqa: BLE001 - 一条失败不能带崩整轮
                    storage_ok = False
                    outcome.notes.insert(
                        0, "事件入库失败（本轮不前进基线，下一轮重比）：" + type(exc).__name__)
                    outcome.complete = False
                    logger.error("任务 %s 事件入库失败：%s", task["id"], type(exc).__name__)

            try:
                _persist(conn, outcome, source_id, task, cycle_at, full=args.full,
                         decision=decision, persist_state_ok=storage_ok)
            except Exception as exc:  # noqa: BLE001 - 报告入库失败不能带崩整轮
                # 报告 / 基线落盘失败：事件已经在库里，下一轮会重比；本轮照常
                # 继续跑后面的任务与推送阶段（第 6 条）。
                logger.error("任务 %s 报告落盘失败：%s", task["id"], type(exc).__name__)
            if source_id not in sources_done:
                sources_done.append(source_id)
            _touch_lock()
            print(_format_report(outcome, decision))

        if not outcomes:
            print("没有到点的任务（加 --force 强制跑一轮）")
        else:
            _report_source_status(conn, outcomes)
            print()
            print("== 本轮汇总 ==" + " " + cycle_at)
            expected = tuple(config.SOURCE_ORDER) if args.source is None else tuple(sources_done)
            _print_verdicts(conn, outcomes, cycle_at, expected=expected, decisions=decisions)
            _print_signals(outcomes, decisions)

        # 判读 / 发布 / 通知是独立阶段：即使本轮没有到点的任务，也要处理积压队列（D30）。
        stats = _run_delivery(conn, cycle_at, args, data_dir=data_dir,
                              chat=chat, post=post, mailer=mailer, qq=qq)
        _record_delivery(conn, cycle_at, stats)
        _print_delivery(stats)
        _prune_evidence(dry_run=args.dry_run)
        _prune_cycle_reports(conn)
        return 0
    finally:
        fetch.clear_round_deadline()
        # 锁必须罩住「比对 + 判读 + 发布 + 通知」整轮：只锁比对的话，一轮超过
        # 10 分钟时下一轮就能进来，两边同时判读同一批事件（重复调 AI、重复上站、
        # 重复发通知）。释放放在最后，和 conn.close 一起兜底。
        _release_lock(lock)
        # 每轮都是一次性进程，但连接必须显式关：Windows 上没关的 SQLite 文件
        # 会让数据目录删不掉（测试里就是 WinError 32）。
        conn.close()


def _print_verdicts(conn, outcomes, cycle_at: str, *, expected: tuple[str, ...],
                    decisions: dict[str, dict]) -> None:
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
            scope = "（" + str(disabled) + " 项未启用：没有 key，不采集也不假装正常）"
        if not complete:
            print("  " + source_id + "：不完整（有项目没比成）→ 不许判定「没有变化」" + scope)
        elif changed == 0:
            print("  " + source_id + "：完整且确实没变化（0 级，无事件）" + scope)
        else:
            # 来源级初判 = 它名下各任务里的最高级别（终审仍归 judge）。
            level = max(decisions[o.task_id]["level"] for o in items)
            print("  " + source_id + "：完整，发现 " + str(changed) + " 处变化，初判 "
                  + str(level) + " 级" + scope)

    # D24 的整轮口径：同一个 cycle 内所有应该出报告的来源都完整才算整轮完整。
    complete_all = all(o.complete for o in outcomes)
    if complete_all:
        ok = store.cycle_is_complete(conn, cycle_at, sources=expected)
        print("  整轮：" + ("全部来源完整且已入库" if ok
                            else "报告已写，但整轮仍不完整（有来源这轮没跑到）"))
    else:
        print("  整轮：不完整 → 本轮不许说「没有变化」")


def _print_signals(outcomes, decisions: dict[str, dict]) -> None:
    """逐条打印信号与它的初判级别。

    级别只算一遍：这里复用每轮报告里存的那份视图，不再对全文重跑一次差异算法。
    """
    lines: list[str] = []
    hidden = 0
    for outcome in outcomes:
        decision = decisions[outcome.task_id]
        hidden += decision["signals_total"] - len(decision["signals"])
        for signal in decision["signals"]:
            page = signal.get("page") or signal.get("asset") or ""
            lines.append("  [" + str(signal["level"]) + "] " + outcome.source + " "
                         + str(signal.get("kind") or "") + " "
                         + (page.split("//")[-1] if page else "") + " — "
                         + str(signal.get("detail") or "")[:120])
    if not lines:
        print("  本轮没有信号")
        return
    print()
    print("== 信号（初判级别，最终由 AI 终审）==")
    for line in lines[:_MAX_PRINTED_SIGNALS]:
        print(line)
    rest = len(lines) - _MAX_PRINTED_SIGNALS + hidden
    if rest > 0:
        print("  …… 还有 " + str(rest) + " 条")


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.list:
        for source_id in config.SOURCE_ORDER:
            print("[" + source_id + "] " + config.SOURCE_LABEL[source_id])
            for task in config.tasks_for(source_id):
                print("  " + task["id"] + "  每 " + str(task["interval_seconds"])
                      + " 秒  " + str(task["compare"]) + "  " + str(task["label"]))
        return 0
    return run_once(args)


if __name__ == "__main__":
    sys.exit(main())
