"""离线盲评与人工复核。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from . import runner
from pipeline import judge_agent, replay_retention, validate
from tools import replay_batch

PACKET_NAME = "blind-review.md"
TEMPLATE_NAME = "blind-review.json"
REPORT_NAME = "review-report.md"
_FIELDS = ("facts", "missed_changes", "over_inference", "evidence", "level_reason")
_BLANK = frozenset(("", "待填", "todo", "tbd"))


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _inside(root: Path, path: Path) -> bool:
    try:
        return path.resolve(strict=True).is_relative_to(root.resolve(strict=True))
    except OSError:
        return False


def _read_inside(root: Path, path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace") if _inside(root, path) else None
    except OSError:
        return None


def _valid_case(root: Path, row: dict[str, Any]) -> dict[str, Any] | None:
    group = _text(row.get("group"))
    variant = _text(row.get("variant"))
    if row.get("error") or not group or not variant:
        return None
    try:
        workdir = replay_retention.child(replay_retention.child(root, group), variant)
    except ValueError:
        return None
    answer_path = workdir / judge_agent.ANSWER_NAME
    pending_path = workdir / judge_agent.PENDING_NAME
    q_path = workdir / "tools" / "q.py"
    if pending_path.exists():
        return None
    if not _inside(workdir, answer_path) or not _inside(workdir, q_path):
        return None
    answer = replay_batch.load_answer(workdir)
    if not answer or validate.validate(answer):
        return None
    if not runner.run_qcheck(workdir).get("ok"):
        return None
    warnings: list[str] = []
    diff_path = workdir / "full.diff"
    full_diff = ""
    if diff_path.exists():
        full_diff = _read_inside(workdir, diff_path)
        if full_diff is None:
            return None
    else:
        warnings.append("缺 full.diff，不能视为全量复核")
    unpaired_path = workdir / "unpaired.txt"
    unpaired = _read_inside(workdir, unpaired_path) if unpaired_path.exists() else ""
    if unpaired is None:
        return None
    if unpaired.strip():
        warnings.append("存在未配对原文（unpaired.txt），不能视为全量复核")
    evidence = answer.get("evidence") if isinstance(answer.get("evidence"), list) else []
    if not evidence:
        warnings.append("候选答案没有 evidence 条目，属于缺证，不能视为全量复核")
    for index, item in enumerate(evidence, 1):
        if not isinstance(item, dict) or not _text(item.get("quote")) or not _text(item.get("locator")):
            warnings.append(f"第 {index} 条证据缺 quote 或 locator，属于缺证，不能视为全量复核")
    return {
        "group": group, "variant": variant, "source": _text(row.get("source")),
        "old": _text(row.get("old")), "new": _text(row.get("new")),
        "candidate_level": answer.get("level"), "answer": answer,
        "full_diff": full_diff, "unpaired": unpaired, "warnings": warnings,
    }


def _answer_view(answer: dict[str, Any]) -> dict[str, Any]:
    view = {key: value for key, value in answer.items() if key != "level"}
    topic = view.get("major_topic")
    if isinstance(topic, dict):
        view["major_topic"] = {key: value for key, value in topic.items() if key != "why"}
    return view


def _content_hash(case: dict[str, Any]) -> str:
    payload = {key: case[key] for key in ("source", "old", "new", "full_diff", "unpaired")}
    payload["answer"] = _answer_view(case["answer"])
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def build_review_model(out_dir: str | Path) -> dict[str, Any]:
    root = Path(out_dir).resolve()
    summary_path = root / "summary.json"
    if not _inside(root, summary_path):
        raise ValueError("summary.json 不存在或不在运行目录内")
    rows = runner.load_summary(root)
    if not isinstance(rows, list):
        raise ValueError("summary.json 不是数组")
    cases: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        case = _valid_case(root, row)
        if case is None:
            continue
        cases.append(case)
    if not cases:
        raise ValueError("没有通过现有校验的可复核答案")
    cases.sort(key=lambda case: (
        _content_hash(case),
        hashlib.sha256(f"{case['group']}\0{case['variant']}".encode("utf-8")).hexdigest(),
    ))
    for index, case in enumerate(cases, 1):
        case["blind_id"] = f"盲评-{index:02d}"
    digest = hashlib.sha256(summary_path.read_bytes())
    for case in cases:
        payload = [
            case["group"], case["variant"], case["answer"], case["full_diff"],
            case["unpaired"], case["warnings"],
        ]
        digest.update(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    return {"run_digest": digest.hexdigest(), "cases": cases,
            "included": len(cases), "excluded": len(rows) - len(cases)}


def render_blind_packet(model: dict[str, Any]) -> str:
    lines = [
        "# 判读离线盲评包", "",
        "> 仅含通过现有格式、引文校验的完整答案。已隐藏变体名、候选级别、旧参考级别和必中要点。",
        "", "请填写 `blind-review.json` 后执行 `review --submit`。", "",
    ]
    for case in model["cases"]:
        lines.extend([
            f"## {case['blind_id']}",
            "",
            f"- 来源：{case['source'] or '—'}",
            f"- 版本：{case['old'] or '—'} → {case['new'] or '—'}",
            *[f"- ⚠ {warning}" for warning in case["warnings"]],
            "",
            "### 候选答案（已去级别）",
            "```json",
            json.dumps(_answer_view(case["answer"]), ensure_ascii=False, indent=2),
            "```",
            "",
            "### 完整差异 full.diff",
            "~~~~diff",
            case["full_diff"] or "（无）",
            "~~~~",
            "",
        ])
        if case["unpaired"]:
            lines.extend(["### 未配对原文", "~~~~text", case["unpaired"], "~~~~", ""])
    return "\n".join(lines).rstrip() + "\n"


def review_template(model: dict[str, Any]) -> dict[str, Any]:
    return {
        "run_digest": model["run_digest"],
        "reviewer": "",
        "items": [{
            "blind_id": case["blind_id"], "independent_level": None,
            "facts": "", "missed_changes": "", "over_inference": "",
            "evidence": "", "level_reason": "",
        } for case in model["cases"]],
    }


def prepare_review(out_dir: str | Path) -> tuple[Path, Path]:
    root = Path(out_dir).resolve()
    packet_path = root / PACKET_NAME
    template_path = root / TEMPLATE_NAME
    if (packet_path.is_symlink() or template_path.is_symlink()
            or packet_path.exists() or template_path.exists()):
        raise FileExistsError("盲评包或复核表已存在，拒绝覆盖")
    model = build_review_model(root)
    packet_path.write_text(render_blind_packet(model), encoding="utf-8")
    template_path.write_text(json.dumps(review_template(model), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return packet_path, template_path


def validate_review(payload: Any, model: dict[str, Any]) -> list[str]:
    if not isinstance(payload, dict):
        return ["复核文件必须是 JSON 对象"]
    errors: list[str] = []
    if payload.get("run_digest") != model["run_digest"]:
        errors.append("运行产物已变化或复核文件不匹配，请重新生成盲评包")
    if _text(payload.get("reviewer")).casefold() in _BLANK:
        errors.append("reviewer 未填写")
    items = payload.get("items")
    if not isinstance(items, list):
        return errors + ["items 必须是列表"]
    expected = {case["blind_id"] for case in model["cases"]}
    seen: dict[str, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            errors.append("items 含非对象项")
            continue
        blind_id = _text(item.get("blind_id"))
        if blind_id not in expected:
            errors.append("items 含未知盲评编号")
            continue
        if blind_id in seen:
            errors.append(f"{blind_id} 重复出现")
            continue
        seen[blind_id] = item
        level = item.get("independent_level")
        if type(level) is not int or level not in (0, 1, 2, 3):
            errors.append(f"{blind_id} independent_level 必须是 0~3 的整数")
        for field in _FIELDS:
            if _text(item.get(field)).casefold() in _BLANK:
                errors.append(f"{blind_id} {field} 未填写")
    missing = sorted(expected - set(seen))
    if missing:
        errors.append("缺少盲评项：" + "、".join(missing))
    return errors


def _cell(value: Any) -> str:
    text = value.strip() if isinstance(value, str) else "—" if value is None else str(value)
    return text.replace("|", "/").replace("\r", " ").replace("\n", " ") or "—"


def render_review_report(payload: dict[str, Any], model: dict[str, Any]) -> str:
    by_id = {str(item.get("blind_id")): item for item in payload["items"] if isinstance(item, dict)}
    alerts = sum(bool(case["warnings"]) for case in model["cases"])
    lines = [
        "# 判读人工复核报告",
        "",
        "> 盲评完成后才揭示用例、变体与候选级别。本报告不使用旧参考级别或必中要点，不做自动判分。",
        "",
        f"- 复核人：{_text(payload.get('reviewer'))}",
        f"- 运行摘要指纹：{model['run_digest'][:16]}",
        f"- 纳入复核：{model['included']} 条；未纳入：{model['excluded']} 条（失败、待补证、坏答案或校验未通过）",
        f"- 材料告警：{alerts} 条" + ("（不能视为全量复核）" if alerts else ""),
        "",
        "| 盲评编号 | 用例 | 变体 | 候选级别 | 独立级别 | 级别分歧 |",
        "|---|---|---|---|---|---|",
    ]
    for case in model["cases"]:
        item = by_id[case["blind_id"]]
        independent = item["independent_level"]
        candidate = case["candidate_level"]
        lines.append("| " + " | ".join([
            _cell(case["blind_id"]),
            _cell(case["group"]),
            _cell(case["variant"]),
            _cell(candidate),
            _cell(independent),
            "是" if independent != candidate else "否",
        ]) + " |")
    lines.extend(["", "## 复核记录", ""])
    for case in model["cases"]:
        item = by_id[case["blind_id"]]
        independent = item["independent_level"]
        candidate = case["candidate_level"]
        lines.extend([
            f"### {case['blind_id']}（{case['group']} / {case['variant']}）", "",
            f"- 候选级别：{candidate}，独立级别：{independent}，级别分歧：{'是' if independent != candidate else '否'}",
            f"- 事实核查：{_text(item.get('facts'))}",
            f"- 独立改动遗漏：{_text(item.get('missed_changes'))}",
            f"- 过度推断：{_text(item.get('over_inference'))}",
            f"- 证据复核：{_text(item.get('evidence'))}",
            f"- 级别理由：{_text(item.get('level_reason'))}", "",
        ])
        if case["warnings"]:
            lines.extend(f"- ⚠ {warning}" for warning in case["warnings"])
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def submit_review(out_dir: str | Path, review_path: str | Path) -> Path:
    root = Path(out_dir).resolve()
    review_file = Path(review_path)
    if not _inside(root, review_file):
        raise ValueError("复核文件不存在或不在运行目录内")
    try:
        payload = json.loads(review_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"复核文件无法读取：{exc}") from exc
    model = build_review_model(root)
    errors = validate_review(payload, model)
    if errors:
        raise ValueError("复核未通过校验：\n- " + "\n- ".join(errors))
    report_path = root / REPORT_NAME
    if report_path.is_symlink():
        raise ValueError("复核报告路径不能是符号链接")
    report_path.write_text(render_review_report(payload, model), encoding="utf-8")
    return report_path
