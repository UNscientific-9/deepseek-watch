from __future__ import annotations

import json
import os
import shutil
import time
from collections.abc import Callable
from pathlib import Path

from tools import judge_query

from . import judge_agent as agent, jsonio, validate
from .judge_review_prompt import REVIEW_INSTRUCTIONS, render_review_card

DRAFT_NAME = "draft.json"
REPORT_NAME = "review.json"
INSTRUCTIONS_NAME = "review-instructions.md"
_REQUIRED = ("old", "new", "full.diff", "metadata.json", "index.md", "tools")
_OPTIONAL = ("derived", "derived.diff", agent.MANIFEST_DIFF_NAME, "unpaired.txt")


def _remaining(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise agent.AgentProcessError("独立复核未完成：判读时间已用尽")
    return seconds


def metrics(workdir: Path) -> dict:
    if not (workdir / DRAFT_NAME).is_file():
        return {}
    report = jsonio.read_json_object(workdir / REPORT_NAME, {})
    status = report.get("status")
    edits = report.get("edits")
    if not isinstance(edits, list) or not isinstance(report.get("proof"), list) or not report["proof"]:
        return {"review_status": "incomplete"}
    if status == "rejudge" and not edits:
        return {"review_status": "rejudge"}
    if (status in ("pass", "correct") and bool(edits) == (status == "correct")
            and (workdir / agent.ANSWER_NAME).is_file()):
        return {"review_status": status, "review_edits": len(edits)}
    return {"review_status": "incomplete"}


def _save(path: Path, data: dict) -> None:
    if os.path.lexists(path):
        raise agent.AgentProcessError("工作区已有判读结果，不能覆盖")
    staged = path.with_suffix(".tmp")
    with staged.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
    staged.replace(path)


def _require_regular(path: Path) -> None:
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise agent.AgentProcessError("判读单元未返回独立的结果文件")


def _read_draft(workdir: Path) -> dict:
    if os.path.lexists(workdir / agent.PENDING_NAME):
        _require_regular(workdir / agent.PENDING_NAME)
        raise agent.PendingEvidenceError(agent.read_pending(workdir))
    _require_regular(workdir / DRAFT_NAME)
    draft = jsonio.read_json_object(workdir / DRAFT_NAME)
    if not draft or judge_query.analysis_errors(draft) or validate.secret_leaks(draft):
        raise agent.AgentProcessError("初稿未通过格式或敏感信息检查")
    return draft


def finalize_review(workdir: Path) -> dict:
    draft = _read_draft(workdir)
    _require_regular(workdir / REPORT_NAME)
    report = jsonio.read_json_object(workdir / REPORT_NAME)
    if not report:
        raise agent.AgentProcessError("独立复核缺少有效报告")
    try:
        result = judge_query.apply_fact_review(draft, report, root=workdir)
    except (ValueError, OSError) as exc:
        raise agent.AgentProcessError("独立复核报告格式、引文或更正位置有误") from exc
    if report["status"] == "rejudge":
        raise agent.AgentProcessError("独立复核要求重新判读，未发布初稿")
    if (result["level"] != draft["level"] or result["evidence"] != draft["evidence"]
            or judge_query.analysis_errors(result) or validate.secret_leaks(result)):
        raise agent.AgentProcessError("复核后文稿未通过等级、证据、格式或敏感信息检查")
    quotes = judge_query.check_evidence_quotes(draft["evidence"], root=workdir)
    if any(not item["ok"] for item in quotes):
        raise agent.AgentProcessError("初稿引文与原文不符，需重新判读")
    _save(workdir / agent.ANSWER_NAME, result)
    return result


def _inputs(workdir: Path, *extra: str) -> tuple[Path, ...]:
    paths = [workdir / name for name in (*_REQUIRED, *extra)]
    paths.extend(workdir / name for name in _OPTIONAL if os.path.lexists(workdir / name))
    if (not (workdir / "tools/q.py").is_file()
            or any(path.is_symlink() or not path.exists() for path in paths)):
        raise agent.AgentProcessError("判读材料缺失或路径异常")
    return tuple(paths)


def review_draft(workdir: Path, *, unit: str, deadline: float | None, task_card: str,
                 launch: Callable[..., None]) -> dict:
    _remaining(deadline)
    _read_draft(workdir)
    if any(os.path.lexists(workdir / name) for name in
           (agent.ANSWER_NAME, REPORT_NAME, INSTRUCTIONS_NAME, "reviewer")):
        raise agent.AgentProcessError("工作区已有前次复核记录，请重建工作区后再运行")
    instructions = (agent._BATCH_RULES + "\n\n" + REVIEW_INSTRUCTIONS + agent._QUERY_EXTRA)
    with (workdir / INSTRUCTIONS_NAME).open("x", encoding="utf-8") as stream:
        stream.write(instructions.replace("@@BASH_TIMEOUT@@", str(agent.BASH_TIMEOUT_SECONDS)))
    reviewer = workdir / "reviewer"
    reviewer.mkdir()
    try:
        launch(reviewer, unit=unit + "-review", timeout=_remaining(deadline),
               prompt=render_review_card(task_card), navigation=INSTRUCTIONS_NAME,
               read_only=_inputs(workdir, DRAFT_NAME, INSTRUCTIONS_NAME))
    except agent.AgentProcessError as exc:
        raise agent.AgentProcessError("独立复核失败：" + str(exc)) from exc
    if any(os.path.lexists(reviewer / name) for name in (agent.ANSWER_NAME, agent.PENDING_NAME)):
        raise agent.AgentProcessError("独立复核返回冲突的结果文件")
    report = reviewer / REPORT_NAME
    _require_regular(report)
    report.rename(workdir / REPORT_NAME)
    shutil.rmtree(reviewer)
    _remaining(deadline)
    return finalize_review(workdir)


def run(workdir: Path, *, unit: str, timeout: float | None, task_card: str,
        launch: Callable[..., None]) -> dict:
    if any(os.path.lexists(workdir / name) for name in
           (DRAFT_NAME, REPORT_NAME, INSTRUCTIONS_NAME, "author", "reviewer",
            agent.PENDING_NAME, agent.ANSWER_NAME)):
        raise agent.AgentProcessError("工作区已有前次复核记录，请重建工作区后再运行")
    deadline = time.monotonic() + timeout if timeout and timeout > 0 else None
    author = workdir / "author"
    author.mkdir()
    launch(author, unit=unit, timeout=timeout, prompt=task_card, navigation=agent.NAV_NAME,
           read_only=_inputs(workdir, agent.NAV_NAME))
    pending = author / agent.PENDING_NAME
    if os.path.lexists(pending):
        _require_regular(pending)
        pending.rename(workdir / agent.PENDING_NAME)
        raise agent.PendingEvidenceError(agent.read_pending(workdir))
    _require_regular(author / agent.ANSWER_NAME)
    _save(workdir / DRAFT_NAME, agent.read_answer(author))
    shutil.rmtree(author)
    return review_draft(workdir, unit=unit, deadline=deadline, task_card=task_card, launch=launch)
