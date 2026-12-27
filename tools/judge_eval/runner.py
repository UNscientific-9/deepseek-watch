"""判读质量评测底座的用例加载与回放运行。

只读：不改 pipeline/ 生产代码，不写数据库，不上站不通知。所有产物落 --out 目录。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
for _extra in (ROOT, ROOT / "tools"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

from pipeline import fsutil, judge_agent, judge_review, replay_retention  # noqa: E402
from tools import replay_agent, replay_batch  # noqa: E402
from . import metrics  # noqa: E402

CASES_PATH = Path(__file__).resolve().parent / "cases.json"
DEFAULT_DATA_DIR = Path(os.environ.get("PIPELINE_DATA_DIR") or "/var/lib/deepseek-pipeline")
DEFAULT_MODEL = replay_batch.REPLAY_MODEL
DEFAULT_THINKING = "high"
DEFAULT_TIMEOUT = 900.0

_REQUIRED_CASE_FIELDS = ("id", "source", "old", "new", "points", "reference_level")
_ALLOWED_SOURCES = frozenset(("docs", "chat", "platform", "harness", "app", "fingerprint"))
_REVIEW_OK = frozenset(("pass", "correct"))
_REVIEW_FAILED = frozenset(("rejudge", "incomplete"))
_REVIEW_LABELS = {"rejudge": "需重判", "incomplete": "未完成"}


def load_cases(path: str | Path | None = None) -> list[dict[str, Any]]:
    """读 cases.json 并做最基本的形状校验（错误早说，不带着坏用例去跑模型）。"""
    file_path = Path(path) if path else CASES_PATH
    payload = json.loads(file_path.read_text(encoding="utf-8"))
    raw = payload.get("cases") if isinstance(payload, dict) else None
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"cases 文件没有 cases 列表：{file_path}")

    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"第 {index + 1} 个用例不是对象")
        missing = [name for name in _REQUIRED_CASE_FIELDS if name not in item]
        if missing:
            raise ValueError(f"第 {index + 1} 个用例缺字段：{missing}")
        for field in ("id", "source", "old", "new"):
            if not isinstance(item[field], str) or not item[field].strip():
                raise ValueError(f"第 {index + 1} 个用例的 {field} 必须是非空字符串")
        if item["source"] not in _ALLOWED_SOURCES:
            raise ValueError(f"{item['id']} 的 source 不在允许范围：{item['source']!r}")
        case_id = str(item["id"])
        if case_id in seen:
            raise ValueError(f"用例 id 重复：{case_id}")
        seen.add(case_id)
        points = item["points"]
        if not isinstance(points, list) or not points or len(points) > 3:
            raise ValueError(f"{case_id} 的 points 必须是 1~3 条")
        if any(not isinstance(point, str) or not point.strip() for point in points):
            raise ValueError(f"{case_id} 的 points 有空项")
        if len(set(points)) != len(points):
            raise ValueError(f"{case_id} 的 points 有重复")
        level = item["reference_level"]
        if type(level) is not int or level not in (0, 1, 2, 3):
            raise ValueError(f"{case_id} 的 reference_level 必须是 0~3")
        out.append(item)
    return out


def cases_sha256(path: str | Path | None = None) -> str:
    file_path = Path(path) if path else CASES_PATH
    return hashlib.sha256(file_path.read_bytes()).hexdigest()


def case_to_group(case: dict[str, Any], variant: str = "candidate") -> dict[str, str]:
    """把一条用例转成 replay_batch 的 group 形状（tag 带变体，unit 名唯一）。"""
    return {
        "tag": f"{case['id']}-{variant}",
        "target": str(case["source"]),
        "old": str(case["old"]),
        "new": str(case["new"]),
    }


def _review_metrics(workdir: Path) -> dict[str, Any]:
    try:
        value = judge_review.metrics(workdir)
    except (KeyError, TypeError, ValueError, OSError):
        return {"review_status": "incomplete"}
    return value if isinstance(value, dict) else {"review_status": "incomplete"}


def _review_blocked(workdir: Path) -> str:
    status = _review_metrics(workdir).get("review_status")
    if not status or status in _REVIEW_OK:
        return ""
    return str(status)


def run_qcheck(workdir: Path) -> dict[str, Any]:
    """跑工作区自带的 q.py check（只查形状和引文，不等于质量过关）。"""
    pending = judge_agent.read_pending(workdir)
    if pending is not None:
        return {"ok": False, "code": None,
                "tail": f"存在待补证标记，不校验旁留草稿：{pending}"[:800]}
    blocked = _review_blocked(workdir)
    if blocked:
        label = _REVIEW_LABELS.get(blocked, blocked)
        return {"ok": False, "code": None,
                "tail": f"独立复核未通过：{label}（{blocked}）"}
    tool = workdir / "tools" / "q.py"
    answer = workdir / "analysis.json"
    if not tool.is_file() or not answer.is_file():
        return {"ok": False, "code": None, "tail": "缺少 q.py 或 analysis.json"}
    try:
        proc = subprocess.run(
            [sys.executable, str(tool.resolve()), "check", str(answer.resolve())],
            cwd=str(workdir.resolve()), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
    except Exception as exc:  # noqa: BLE001 - 子进程错误记结果，不中断整批
        return {"ok": False, "code": None, "tail": f"{type(exc).__name__}: {exc}"[:800]}
    lines = ((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()
    return {"ok": proc.returncode == 0, "code": proc.returncode,
            "tail": " | ".join(lines[-3:])[:800]}


def _answer_fields(workdir: Path) -> dict[str, Any]:
    answer = {} if _review_blocked(workdir) else replay_batch.load_answer(workdir)
    analysis = answer.get("analysis") if isinstance(answer.get("analysis"), dict) else {}
    sections = analysis.get("sections") if isinstance(analysis.get("sections"), list) else []
    evidence = answer.get("evidence") if isinstance(answer.get("evidence"), list) else []
    return {
        "level": answer.get("level"),
        "title": answer.get("title") or "",
        "summary_points": answer.get("summary_points") or [],
        "conclusion": answer.get("conclusion") or "",
        "answer_written": bool(answer),
        "conclusion_chars": len(answer.get("conclusion") or ""),
        "evidence_count": len(evidence),
        "analysis_sections": len(sections),
    }


def _new_row(case: dict[str, Any], variant: str) -> dict[str, Any]:
    return {
        "variant": variant,
        "group": case["id"],
        "source": case["source"],
        "old": case["old"],
        "new": case["new"],
        "points": list(case.get("points") or []),
        "reference_level": case.get("reference_level"),
        "wall_seconds": None,
        "error": "",
        "stats": {},
        "inputs": {},
        "qcheck": None,
        "level": None,
        "title": "",
        "summary_points": [],
        "conclusion": "",
        "answer_written": False,
        "evidence_count": 0,
        "analysis_sections": 0,
        "cases_sha256": "",
    }


def _input_fingerprints(case: dict[str, Any], workdir: Path) -> dict[str, str]:
    target = str(case["source"])
    facts, reasons = replay_agent.load_replay_context(workdir)
    task_card: str | None = None
    try:
        task_card = judge_agent.render_task_card(
            f"{target}.page",
            target,
            reasons or [f"回放 {case['old']} → {case['new']}"],
            workdir=workdir,
            facts=facts,
        )
    except (OSError, TypeError, ValueError):
        task_card = None
    return metrics.fingerprint_inputs(workdir, task_card=task_card)


def _run_stats(workdir: Path, pi_stats: dict[str, Any] | None) -> dict[str, Any]:
    stats = dict(pi_stats or {})
    stats["process"] = metrics.stream_pi_process(workdir / judge_agent.LOG_NAME)
    stats.update(_review_metrics(workdir))
    return stats


def _copy_review_fields(row: dict[str, Any]) -> None:
    stats = row.get("stats") if isinstance(row.get("stats"), dict) else {}
    for key in ("review_status", "review_edits"):
        if key in stats:
            row[key] = stats[key]


def run_case(case: dict[str, Any], out_dir: str | Path, *,
             data_dir: str | Path | None = None, variant: str = "candidate",
             model: str = DEFAULT_MODEL, thinking: str = DEFAULT_THINKING,
             timeout: float = DEFAULT_TIMEOUT, build_only: bool = False,
             force: bool = False, cases_digest: str = "") -> dict[str, Any]:
    """跑一条用例：建工作区；非 build_only 时走 replay_batch.run_group 跑判读。"""
    case_dir = replay_retention.child(Path(out_dir), case["id"])
    dest = replay_retention.child(case_dir, variant)
    source_dir = Path(data_dir or DEFAULT_DATA_DIR)
    replay_agent.prepare_output(Path(out_dir), source_dir)
    try:
        dest.mkdir(parents=True)
    except FileExistsError:
        if not force:
            raise FileExistsError(f"输出已存在：{dest}（要覆盖加 --force）") from None
        if not replay_retention.finished(dest, Path(out_dir)):
            raise FileExistsError(f"已有目录未登记为已结束回放，保留原目录：{dest}") from None

    row = _new_row(case, variant)
    row.update(cases_sha256=cases_digest, requested_model=model)
    group = case_to_group(case, variant)
    with replay_retention.tracking(dest, group, root=Path(out_dir)) as track:
        try:
            built = replay_batch.build_group(group, dest, source_dir, staging_ready=track)
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - 单组建失败记下来，不中断整批
            row["error"] = f"{type(exc).__name__}: {exc}"[:500]
            return row
        row["build"] = built
        row["inputs"] = _input_fingerprints(case, dest)
        if built.get("skipped"):
            row["error"] = str(built["skipped"])
            return row
        if build_only:
            replay_retention.register(dest, group, row, root=Path(out_dir), built_only=True)
            return row

        try:
            got = replay_batch.run_group(group, dest, timeout, model=model, thinking=thinking,
                                         defer_retention=True)
        except Exception as exc:  # noqa: BLE001
            row["error"] = f"{type(exc).__name__}: {exc}"[:500]
            row["stats"] = _run_stats(dest, None)
            _copy_review_fields(row)
            return row
        row["wall_seconds"] = got.get("wall_seconds")
        row["error"] = got.get("error") or ""
        row["stats"] = _run_stats(dest, got.get("judge_agent"))
        _copy_review_fields(row)
        review_status = str(row.get("review_status") or "")
        if review_status in _REVIEW_FAILED and not row["error"]:
            row["error"] = "独立复核未通过：" + _REVIEW_LABELS.get(review_status, review_status)
        review_ok = not review_status or review_status in _REVIEW_OK
        if got.get("answer_written") and not row["error"] and review_ok:
            row.update(_answer_fields(dest))
            if row["answer_written"]:
                row["qcheck"] = run_qcheck(dest)
        replay_retention.register(dest, group, row, root=Path(out_dir))
        return row


def _read_existing_summary(out_dir: Path) -> list[dict[str, Any]]:
    path = out_dir / "summary.json"
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"现有 summary.json 读不了，先修它或换 --out：{path}（{exc}）") from exc
    if not isinstance(payload, list):
        raise ValueError(f"现有 summary.json 不是数组：{path}")
    return payload


def check_case_version(root: Path, digest: str, variants: dict | None = None) -> dict:
    meta_path = root / "run_meta.json"
    old_meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    if not isinstance(old_meta, dict):
        raise ValueError("run_meta.json 格式无效")
    for name, settings in (variants or {}).items():
        saved = (old_meta.get("variants") or {}).get(name, {})
        for field in ("model", "thinking", "timeout_seconds"):
            if field in saved and field in settings and saved[field] != settings[field]:
                raise ValueError(f"变体 {name} 的 {field} 不一致，请更换 --variant 或输出目录")
    old_sha = old_meta.get("cases_sha256")
    if old_sha and digest and old_sha != digest:
        raise ValueError("run_meta 混卷：cases_sha256 不一致，请更换输出目录")
    if digest and any(isinstance(item, dict) and item.get("cases_sha256") not in (None, "", digest)
                      for item in _read_existing_summary(root)):
        raise ValueError("summary 混卷：cases_sha256 不一致，请更换输出目录")
    return old_meta


def write_summary(out_dir: str | Path, rows: list[dict[str, Any]], *,
                  meta: dict[str, Any] | None = None) -> Path:
    """写 summary.json；同 (group, variant) 的旧行被新行顶掉，支持 A/B 先后跑。"""
    root = Path(out_dir)
    root.mkdir(parents=True, exist_ok=True)
    incoming_sha = str((meta or {}).get("cases_sha256") or "")
    old_meta = check_case_version(root, incoming_sha, (meta or {}).get("variants"))
    for row in rows:
        if incoming_sha and not row.get("cases_sha256"):
            row["cases_sha256"] = incoming_sha
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for old in _read_existing_summary(root):
        if isinstance(old, dict):
            merged[(str(old.get("group")), str(old.get("variant")))] = old
    for row in rows:
        metrics = {k: v for k, v in row.items()
                   if k not in {"title", "summary_points", "conclusion", "analysis", "evidence"}}
        if isinstance(metrics.get("qcheck"), dict):
            metrics["qcheck"] = {k: v for k, v in metrics["qcheck"].items() if k in {"ok", "code"}}
        if metrics.get("error"):
            metrics["error"] = "回放失败"
        merged[(str(row.get("group")), str(row.get("variant")))] = metrics
    hashes = {str(item.get("cases_sha256")) for item in merged.values() if item.get("cases_sha256")}
    if len(hashes) > 1:
        raise ValueError("summary 混卷：cases_sha256 不一致：" + "、".join(sorted(h[:12] for h in hashes)))
    ordered = [merged[key] for key in sorted(merged, key=lambda k: (k[0], k[1]))]
    path = root / "summary.json"
    if meta is not None:
        meta_path = root / "run_meta.json"
        variants = old_meta.get("variants")
        if not isinstance(variants, dict):
            variants = {}
        variants.update(meta.get("variants") or {})
        old_meta["variants"] = variants
        for key in ("cases_sha256", "created_at"):
            if key in meta:
                old_meta[key] = meta[key]
        fsutil.write_atomic(meta_path, (json.dumps(old_meta, ensure_ascii=False, indent=2) + "\n").encode())
    fsutil.write_atomic(path, (json.dumps(ordered, ensure_ascii=False, indent=2) + "\n").encode())
    return path


def load_summary(out_dir: str | Path) -> list[dict[str, Any]]:
    path = Path(out_dir) / "summary.json"
    return json.loads(path.read_text(encoding="utf-8"))


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
