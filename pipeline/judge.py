"""AI 终审（唯一路径：agent）。

判读只有一条路（2026-12-10 用户拍板，删掉老的「压缩材料 + 一次 API 调用」）：

    事件 → 材料层把改动前/后的原文整份配对进工作区（old/ new/ full.diff index.md
    导航.md tools/q.py）→ systemd-run 拉起 judge_agent，让模型自己读、自己查、自己写
    初稿 → 独立会话对照原文复核 → 校验终稿 → 落库 → 归档工作区。

老路径为什么删：它先把差异压成 signals 再喂模型，材料在进模型之前就被裁过，
关键代码读不到；而且那套「分批 / 拼提示词 / 抠 JSON / 合并」全部是为「一次调用
装不下」设计的，agent 一次跑完，一行都用不上。留着它只会让「材料不全」时静默
降级成用压缩材料出结论——把故障藏起来，比直接失败更糟。

不调模型的确定性终审只保留四类真结构化来源（judge_answers）：模型指纹、发版、
App 版本、余额——这些数据不在页面 diff 里，模型自己看不到。其余（包括「只有原始
哈希变化」）一律交给模型判断。

对外入口只有两个：run.py 调 build_package 与 finalize。
"""

from __future__ import annotations

import hashlib
import logging
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from . import config, evidence_gaps, judge_material, jsonio, store, validate
from .judge_answers import _fingerprint_answer, _is_fingerprint_package, direct_answer
from .judge_base import get_field
from .judge_evidence import build_package, human_locator, _collect_texts as _collect_texts
from .judge_policy import DIRECT, classify

logger = logging.getLogger(__name__)

# 单条 texts 的逐字引文上限（judge_evidence 在调用时回读本模块，late-bind）。
# agent 路径下 package 里的 texts 已经没有人消费，保留常量只为兼容旧调用点。
TEXT_ENTRY_MAX_CHARS = 600_000

# answer 的固定字段（口径 D34 2026-12-03 版）。缺一个都不合格，不做补默认值的宽容。
# analysis 仍是 {sections: [...]} 的容器：站点 / 邮件按 analysis.sections 渲染
# （publish.py、notify.py 都读这个位置），换名字会让详细分析在页面上整块消失。
ANSWER_FIELDS = (
    "level",
    "title",
    "summary_points",
    "conclusion",
    "analysis",
    "impacts",
    "evidence",
    "no_change_check",
    "major_topic",
)


# ---------------------------------------------------------------- agent 判读


def _agent_ready(agent_pairs: list | None) -> bool:
    """材料齐不齐、这台机器能不能拉起 judge_agent。两个条件都不满足就明确失败，不降级。"""
    if not agent_pairs:
        return False
    return _agent_env_ok()


def _agent_env_ok() -> bool:
    """这台机器能不能跑 agent 版：它靠 systemd-run 拉起 judge_agent 用户单元。

    单独成函数而不是模块级常量：import 时快照会让「装了 systemd-run 之后
    仍判定不可用」，测试也没法在不装 systemd 的机器上覆盖 agent 分支。
    """
    return shutil.which("systemd-run") is not None


def _agent_unit_name(event_id: str) -> str:
    """每次判读一个唯一单元名：同名单元会被 systemd 判成「已经加载」直接拒绝启动。

    后缀不能用秒级时间戳——同一秒内判两条（或同一条重试）会撞名，必须带随机位。
    """
    digest = hashlib.sha1((event_id or "event").encode("utf-8")).hexdigest()[:10]
    return "judge-" + digest + "-" + uuid.uuid4().hex[:8]


def _round_facts(package: dict, pairs: list) -> dict:
    """本轮「情况」事实：完整性、没比完的项、比对备注、材料是不是只有一边。

    2026-12-10 的误报复盘结论：不要让提示词替模型下判断，但**必须**让它知道
    「这一轮到底抓到了什么」。缺了这些事实，模型只能把「只抓到 425/660 的残页」
    当成真的下线来写。
    """
    incomplete = [dict(item) for item in (package.get("incomplete") or [])
                  if isinstance(item, dict)]
    notes = [str(item) for item in (package.get("notes") or [])]
    old_missing = new_missing = 0
    total_pairs = 0
    for item in pairs or []:
        try:
            old_bytes, new_bytes = item[2], item[3]
        except (IndexError, TypeError):
            continue
        total_pairs += 1
        if old_bytes is None:
            old_missing += 1
        if new_bytes is None:
            new_missing += 1
    return {
        "complete": bool(package.get("complete")),
        "unpaired": (len(pairs.unpaired_old) + len(pairs.unpaired_new)
                     if isinstance(pairs, judge_material.MaterialBundle) else 0),
        "incomplete": incomplete[:5],
        "incomplete_total": len(incomplete),
        "notes": notes[:5],
        "notes_total": len(notes),
        "pairs": total_pairs,
        "old_side_missing": old_missing,
        "new_side_missing": new_missing,
    }


def _process_agent_result(answer: dict | None, *, conn: Any, event_id: str,
                          pending_reason: str = "") -> dict | None:
    """把 agent 结果收口为判读结论或明确失败；待补证原因写进现有错误状态。"""
    if pending_reason:
        reason = pending_reason.strip() or "模型标记全缺证但未写明原因"
        message = reason if reason.startswith("待补证：") else "待补证：" + reason
        _record_error(conn, event_id, message)
        return None
    if answer is None:
        _record_error(conn, event_id, "判读异常：没有拿到 analysis.json")
        return None
    reasons = validate.validate(answer)
    if reasons:
        # 只可能缺字段 / 类型不对（质量要求已写进提示词，不再打分）。
        # 不合格就本轮不上站、下轮重试；不把校验意见回灌给模型重跑——
        # 同材料同模型再来一遍必然犯同一个错，只会白花一次调用。
        _record_error(conn, event_id, "答案格式不合格：" + "；".join(reasons))
        logger.error("事件 %s 判读答案格式不合格：%s", event_id, "；".join(reasons))
        return None
    return answer


def _judge_with_agent(package: dict, pairs: list, *, conn: Any, event_id: str,
                      hints: list[str] | None = None) -> dict | None:
    """把原文整版交给 judge_agent：模型用 导航.md + index.md + q.py 自己按需取。

    初稿与复核共享超时预算。复核未完成时沿用原队列的失败重试。
    """
    from . import judge_agent  # 延迟导入：judge_agent 依赖 config，顶层导入会绕回来

    workdir = Path(str(config.JUDGE_WORK_ROOT)) / _agent_unit_name(event_id)
    task_id = str(package.get("task_id") or "")
    source = str(package.get("source") or "")
    # 任务卡上的线索只有比对层的事实清单（「前端版本 A → B」）：它告诉模型
    # 「大概哪儿动了」，不告诉模型「该判几级」——级别是模型自己的事。
    task_hints = [str(item) for item in (hints or []) if str(item).strip()]
    try:
        judge_agent.build_workspace(
            # level 只落在 metadata.json 里做占位（0 = 尚未判读），不参与判级。
            workdir, task_id=task_id, source=source, level=0,
            reasons=task_hints, pairs=pairs)
    except Exception as exc:  # noqa: BLE001 - 材料建不起来不能带崩整轮
        _record_error(conn, event_id, "判读材料构建失败：" + type(exc).__name__)
        logger.error("事件 %s 判读材料构建失败：%s", event_id, type(exc).__name__)
        return None

    # 工作目录记在证据包上：落库成功后由 finalize 归档，失败则原样保留。
    # 埋点也要读它（judge_agent 日志里有轮次 / 工具次数 / token），所以建完就记，不等成功。
    package["agent_workdir"] = str(workdir)

    # 流程、工具说明、变化索引全部贴进提示词：模型上来就能干活，不用先花几轮读文件。
    # R1：把「本轮情况」当事实一起交给模型（完整不完整、哪些项没比完、材料是不是
    # 只有一边）。只给事实，不给结论——判几级、要不要写「可能不完整」是它自己的事。
    prompt = judge_agent.render_task_card(
        task_id, source, task_hints, workdir=workdir,
        facts=_round_facts(package, pairs))
    try:
        answer = judge_agent.run_pi(
            workdir, unit=_agent_unit_name(event_id), timeout=config.JUDGE_AGENT_TIMEOUT,
            model=config.JUDGE_AGENT_MODEL or None, prompt=prompt, review=True)
    except judge_agent.PendingEvidenceError as exc:
        answer = None
        pending_reason = str(exc)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, judge_agent.AgentProcessError) else type(exc).__name__
        _record_error(conn, event_id, "判读异常：" + reason)
        return None
    else:
        pending_reason = (judge_agent.read_pending(workdir) or "") if answer is not None else ""
        if pending_reason:
            answer = None
    return _process_agent_result(
        answer, conn=conn, event_id=event_id, pending_reason=pending_reason)


def _prune_failed_workspaces() -> None:
    """失败判读现场保留上限清理：默认最近 200 份 / 2GB，失败只记日志。"""
    from . import judge_archive

    try:
        removed = judge_archive.prune_failed_workspaces(
            Path(str(config.JUDGE_WORK_ROOT)),
            max_count=config.JUDGE_FAILED_WORK_MAX_COUNT,
            max_bytes=config.JUDGE_FAILED_WORK_MAX_MIB * 1024 * 1024)
        if removed:
            logger.info("失败判读工作区清理：删除 %s 份", removed)
    except Exception as exc:  # noqa: BLE001 - 清理失败不影响判读结论
        logger.warning("失败判读工作区清理失败（%s）", type(exc).__name__)


def _archive_agent_workspace(package: dict, event_id: str) -> None:
    """答案已校验通过且落库成功后，归档 agent 工作区。"""
    raw = package.pop("agent_workdir", None)
    if not raw:
        return
    _archive_workspace(Path(str(raw)), event_id)


def _archive_workspace(workdir: Path, event_id: str) -> None:
    """归档工作区并顺带按保留策略清理旧归档；失败只记日志。"""
    from . import judge_archive  # 延迟导入：与 judge_agent 同一条依赖边界

    try:
        archived = judge_archive.archive_workspace(
            workdir, event_id=event_id or workdir.name)
    except Exception as exc:  # noqa: BLE001 - 归档失败只记日志，不影响判读
        logger.warning("事件 %s 判读工作区归档失败（%s），原工作区保留：%s",
                       event_id or "(未落库)", type(exc).__name__, workdir)
        return
    if archived is None:
        return
    try:
        judge_archive.prune_archives(
            config.JUDGE_ARCHIVE_ROOT,
            max_age_days=config.JUDGE_ARCHIVE_MAX_AGE_DAYS,
            max_count=config.JUDGE_ARCHIVE_MAX_COUNT)
    except Exception as exc:  # noqa: BLE001 - 清理失败不影响已完成的归档
        logger.warning("事件 %s 判读归档清理失败（%s）",
                       event_id or "(未落库)", type(exc).__name__)


# ---------------------------------------------------------------- 终审落库


def finalize(conn: Any, outcome: Any, decision: Any, *,
             agent_pairs: list | None = None,
             agent_hints: list[str] | None = None, load_material=None) -> dict | None:
    """一条事件的终审：指纹 / 直接事件不调模型，其余交给 agent → 落库。

    - 模型指纹变化不调用模型：按固定级别生成文案，避免最重要的 3 级事件被判 0。
    - direct 类事件：代码直接生成可发布文案；生成失败改走 agent（模型是完整路径，
      不是降级路径）。
    - 材料拿不到 / judge_agent 起不来 / 校验不过：返回 None，事件保持 judged_at IS NULL，
      不上站不推送，下一轮重试；原因写进 state 供告警与排查（D5 / D30）。
    - 校验通过后才把机器 locator 换成人话再落库：上站 / 邮件看到的都是读者能懂的
      「页面 + 地址 + 行号」，而 validate 拿到的仍是能定位原文的内部键。
    - agent 工作区只在答案校验通过、且 store.set_analysis 落库成功后归档；任何一步
      失败都保留原目录（失败现场不压缩，2026-12-10 用户拍板）。
    """
    event_id = str(get_field(outcome, "event_id") or "")
    started = time.monotonic()
    # 这条事件走的哪条路：埋点里分开统计，直接事件和模型判读的耗时不是一个量级。
    mode = "model"
    # 代码不再给级别：0 只是「尚未判读」的占位。指纹 / 直接事件靠 judge_answers
    # 里的 _KIND_FLOOR 抬级，传 0 一样能出正确级别。
    rule_level = 0
    direct = classify(outcome) == DIRECT
    package = build_package(outcome, decision, include_texts=direct)
    if _is_fingerprint_package(package):
        mode = "fingerprint"
        logger.info("事件 %s 为模型指纹变化，跳过 AI 判读，按固定级别直接终审",
                    event_id or "(未落库)")
        answer = _fingerprint_answer(package, rule_level)
    elif direct:
        mode = "direct"
        logger.info("事件 %s 判定为直接事件（%s），跳过 AI 判读，代码生成可发布文案",
                    event_id or "(未落库)", str(package.get("task_id") or ""))
        answer = _direct_answer_and_validate(package, rule_level,
                                             conn=conn, event_id=event_id)
        if answer is None:
            # 直接文案理论上不会校验失败（有专门测试兜底）。真失败时交给 agent：
            # 模型是完整路径，宁可多一次调用也不能让事件卡在待判读（D0-1）。
            logger.warning("直接事件文案未通过校验，改走 agent：事件 %s",
                           event_id or "(未落库)")
            mode = "direct_agent"
    if mode in ("model", "direct_agent"):
        if load_material:
            agent_pairs, agent_hints = load_material()
        answer = _model_answer(package, agent_pairs, conn=conn,
                               event_id=event_id, hints=agent_hints)
    if answer is None:
        _record_judge_metric(conn, event_id, mode, started,
                             workdir=str(package.get("agent_workdir") or ""), ok=False)
        _prune_failed_workspaces()
        return None
    leaks = validate.secret_leaks(answer)
    if leaks:
        _record_error(conn, event_id,
                      "判读结果疑似包含密钥/令牌，已拦截：" + "、".join(leaks))
        _record_judge_metric(conn, event_id, mode, started,
                             workdir=str(package.get("agent_workdir") or ""), ok=False)
        _prune_failed_workspaces()
        return None

    # 校验拿的是内部 locator（agent 的 old/new 路径、直接事件的 signal:N），
    # 但上站 / 邮件 / QQ 给读者看，落库前必须换成人话。
    # 返回值保留内部 locator，方便测试 / 归档 / 排查按原文核对；数据库和站点只收转换后的版本。
    stored_answer = _humanize_answer(answer, package)

    if conn is not None and event_id:
        points = [str(point).strip() for point in stored_answer.get("summary_points") or []
                  if str(point).strip()]
        title = str(stored_answer.get("title") or "").strip() or (points[0] if points else None)
        # 判读材料的版本：判读期间采集合并新一轮会换掉材料，旧结论不能落库。
        # 升级前的存量材料没有 rev：用空串参与比对——只要期间没被合并就照常写，
        # 合并过（新材料一定带 rev）就作废，不能因为老数据就跳过保护。
        raw_rev = get_field(outcome, "judge_rev")
        expected_rev = None if raw_rev is None else str(raw_rev)
        gap = None
        reason = evidence_gaps.partial_reason(answer)
        if reason and expected_rev is not None:
            event = store.get_event(conn, event_id) or {}
            refs = jsonio.parse_json_object(event.get("evidence_json") or "{}", {})
            current = evidence_gaps.describe(agent_pairs, refs)
            gap = evidence_gaps.serialize(
                pending=False, reason=reason, **current,
                token=get_field(outcome, "evidence_token") or evidence_gaps.evidence_token(refs))
        store.set_analysis(
            conn, event_id, stored_answer, int(stored_answer["level"]),
            title=title,
            summary="；".join(points) if points else None,
            expected_rev=expected_rev,
            evidence_gap=gap,
        )
    _record_judge_metric(conn, event_id, mode, started,
                         workdir=str(package.get("agent_workdir") or ""), ok=True)
    _archive_agent_workspace(package, event_id)
    return answer


def _humanize_answer(answer: dict, package: dict) -> dict:
    """把答案里的内部 locator 转成读者能看懂的位置。

    validate 必须拿内部 locator 才能核对原文；落库 / 上站前再换。
    兼容 agent 的 `old/...:N` / `new/...:N`、直接事件的 `signal:N ...` 和
    指纹事件的固定词；不认识的形状原样保留，不猜测。
    """
    signals = package.get("signals")
    result = dict(answer)
    evidence = result.get("evidence")
    if isinstance(evidence, list):
        items: list[dict] = []
        for item in evidence:
            if not isinstance(item, dict):
                continue
            row = dict(item)
            locator = str(row.get("locator") or "").strip()
            if locator:
                row["locator"] = human_locator(locator, signals)
            items.append(row)
        result["evidence"] = items
    no_change = result.get("no_change_check")
    if isinstance(no_change, dict):
        check = dict(no_change)
        basis = check.get("basis")
        if isinstance(basis, list):
            check["basis"] = [
                human_locator(str(item), signals) for item in basis
                if str(item).strip()
            ]
        result["no_change_check"] = check
    return result


def _model_answer(package: dict, agent_pairs: list | None, *, conn: Any,
                  event_id: str, hints: list[str] | None) -> dict | None:
    """需模型事件的唯一入口：材料不齐直接失败，不再降级成「用压缩材料凑一条」。"""
    if not _agent_ready(agent_pairs):
        missing = isinstance(agent_pairs, judge_material.MaterialBundle) and not agent_pairs
        _record_error(conn, event_id, "待补证：未找到可判读的证据原件" if missing
                      else "判读材料不可用：证据原件配对失败或本机没有 systemd-run")
        logger.error("事件 %s 没有可用的判读材料，本轮不判读（不降级）", event_id)
        return None
    return _judge_with_agent(package, agent_pairs, conn=conn, event_id=event_id,
                             hints=hints)


def _direct_answer_and_validate(package: dict, rule_level: int, *,
                                conn: Any, event_id: str) -> dict | None:
    """直接事件：代码生成文案，再过同一套纯代码校验；不合格返回 None 交给上层。"""
    try:
        answer = direct_answer(package, rule_level)
    except Exception as exc:  # noqa: BLE001 - 生成失败不能带崩整轮
        _record_error(conn, event_id, "直接事件文案生成失败：" + type(exc).__name__)
        return None
    reasons = validate.validate(answer)
    if not reasons:
        return answer
    _record_error(conn, event_id, "直接事件文案未通过校验：" + "；".join(reasons))
    return None


def _judge_error_key(event_id: str) -> str:
    return store.JUDGE_ERROR_PREFIX + event_id


def _record_error(conn: Any, event_id: str, message: str) -> None:
    """把失败原因写进状态，供 run.py 告警与人工排查（D5 / D30）。"""
    logger.error("AI 终审失败：事件 %s：%s", event_id or "(未落库)", message)
    if conn is not None and event_id:
        store.state_set(conn, _judge_error_key(event_id), message[:1000])


def _record_judge_metric(conn: Any, event_id: str, mode: str, started: float, *,
                         workdir: str = "", ok: bool) -> None:
    """记一条判读耗时（2026-12-13）：模型轮次 / 工具次数 / token 从 judge_agent 日志里读。

    只写 metrics 表，不参与判读与落库；写失败只记 debug，不能把判读带崩。
    """
    if conn is None or not event_id:
        return
    detail: dict[str, Any] = {"mode": mode, "ok": bool(ok)}
    if workdir:
        try:
            from . import judge_agent  # 延迟导入：与 run_pi 同一条依赖边界

            stats = judge_agent.log_stats(Path(workdir) / judge_agent.LOG_NAME)
            detail.update({key: stats[key] for key in
                           ("turns", "tool_calls", "tool_errors", "input", "output",
                            "cache_read", "cache_write", "cost", "script_total",
                            "bash_scripts", "write_scripts", "script_purposes", "search_kinds")})
            from . import judge_review

            detail.update(judge_review.metrics(Path(workdir)))
        except Exception as exc:  # noqa: BLE001 - 日志读不了也要留下耗时记录
            logger.debug("判读日志统计读取失败：%s", type(exc).__name__)
    try:
        store.record_metric(conn, "judge", event_id,
                            int((time.monotonic() - started) * 1000), detail)
    except Exception as exc:  # noqa: BLE001 - 埋点失败不能带崩判读
        logger.debug("判读埋点写入失败：%s", type(exc).__name__)
