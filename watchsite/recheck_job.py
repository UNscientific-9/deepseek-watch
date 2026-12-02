"""构建复核 job 目录：脱敏、精简、确定性、5MB 上限。

agent 只读 job，worker 只写 job；`out/` 是 agent 唯一可写目录。
同一事件 + 同一版本仓库重复生成时，除 `out/` 外所有文件字节一致。
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path

from . import recheck_config as cfg

# 顶层身份字段：复核只读，不改。
TOP_LEVEL_FIELDS = (
    "schema_version", "id", "slug", "source", "kind", "level", "level_label",
    "title", "summary", "impact", "action", "signal_count", "changed_at",
    "page_url", "archive_url", "evidence",
)
# payload 里允许进入 job 的部分；level_decision / recheck / regrade / quality_state
# 等内部记录一律不投喂，避免泄密和判读锚定。
PAYLOAD_FIELDS = (
    "frontend", "changes", "commit_id", "level_rule", "what_changed", "analysis",
    "quality", "degraded", "evidence_unavailable", "frontend_health", "backfill",
)
ANALYSIS_FIELDS = (
    "headline", "tldr", "tldr_points", "overview", "sections", "visible_changes",
    "impact", "action", "evidence_gaps", "model_note", "degraded",
)
FRONTEND_FIELDS = (
    "truncated", "truncation_reasons", "baseline_missing", "totals", "chunk_changes", "css_rule_changes",
    "i18n", "fetched_bytes", "source", "label", "engine", "old_commit", "new_commit",
    "old_snapshot_at", "new_snapshot_at", "old_snapshot_complete", "new_snapshot_complete",
    "old_build", "new_build", "main_js", "main_css", "api_added", "api_removed",
    "cjk_added", "cjk_removed", "upper_added", "css_vars_added",
    "semantic_changes", "string_literals_added", "string_literals_removed",
    "class_tokens", "class_tokens_added", "class_tokens_removed",
    "dom_attrs_added", "dom_attrs_removed",
    "changed_code_snippets", "removed_code_snippets", "removed_i18n_refs",
    "added_i18n_refs", "file_diffs", "changed_files", "added_files",
    "removed_files", "snippets",
)
SECRET_KEY_RE = re.compile(
    r"(token|secret|password|passwd|api[_-]?key|authorization|cookie|credential|"
    r"session|private[_-]?key|auth[_-]?token)",
    re.I,
)
SECRET_TEXT_PATTERNS = (
    # 必须是独立的 sk- token，不能匹配 task-checkbox / mask-gradient / risk-analysis 里的片段。
    re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9]{6,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._\-]+"),
    re.compile(r"(access_token=)[^&\s\"']+", re.I),
    re.compile(r"([?&](?:api[_-]?key|key|token|secret|password)=)[^&\s\"']+", re.I),
    re.compile(r"(?<=//)[^/@\s]{0,300}@"),
)

LIST_CAPS = {
    "api_added": 30,
    "api_removed": 30,
    "cjk_added": 30,
    "cjk_removed": 30,
    "upper_added": 30,
    "css_vars_added": 30,
    "truncation_reasons": 8,
    "changed_code_snippets": 6,
    "removed_code_snippets": 6,
    "removed_i18n_refs": 20,
    "added_i18n_refs": 20,
    "semantic_changes": 40,
    "string_literals_added": 30,
    "string_literals_removed": 30,
    "class_tokens": 80,
    "class_tokens_added": 30,
    "class_tokens_removed": 30,
    "dom_attrs_added": 30,
    "dom_attrs_removed": 30,
    "file_diffs": 8,
    "changed_files": 40,
    "added_files": 20,
    "removed_files": 20,
    "snippets": 12,
}
MAX_CHANGES_DIFF_CHARS = 400_000
# 复核证据只放在 job 目录里；任务完成后 recheck.cleanup_job_evidence() 会删除
# 这些副本，所以可以把预算放宽到能装下完整的关键文件。2026-11-25 的真实案例：
# 1.18MB 的 Platform JS 被旧 400KB 上限截断，导致 Claude 只能给出 partial。
MAX_BLOB_BYTES = 8 * 1024 * 1024
MAX_BLOB_FILE_BYTES = 8 * 1024 * 1024
MAX_RECENT_EVENTS = 10


class JobError(RuntimeError):
    pass


def _scrub_text(value: str) -> str:
    text = str(value)
    for pattern in SECRET_TEXT_PATTERNS:
        text = pattern.sub(lambda match: (match.group(1) + "***") if match.groups() else "***", text)
    return text


def _clean(value, *, key: str = ""):
    """递归脱敏：敏感键整键替换，字符串按密钥模式替换。"""
    if isinstance(value, dict):
        out: dict = {}
        for raw_key, raw_value in value.items():
            name = str(raw_key)
            if SECRET_KEY_RE.search(name):
                out[name] = "[redacted]"
            else:
                out[name] = _clean(raw_value, key=name)
        return out
    if isinstance(value, list):
        return [_clean(item, key=key) for item in value]
    if isinstance(value, tuple):
        return [_clean(item, key=key) for item in value]
    if isinstance(value, str):
        return _scrub_text(value)
    return value


def _limit_list(value, limit: int):
    if not isinstance(value, list):
        return value
    return value[:limit]


def _clean_analysis(analysis) -> dict | None:
    if not isinstance(analysis, dict):
        return None
    out = {}
    for key in ANALYSIS_FIELDS:
        if key not in analysis:
            continue
        value = _clean(analysis[key], key=key)
        if key in ("tldr_points", "visible_changes"):
            value = _limit_list(value, 12)
        elif key == "sections":
            sections = []
            for section in (value if isinstance(value, list) else [])[:12]:
                if not isinstance(section, dict):
                    continue
                paragraphs = _limit_list(section.get("paragraphs"), 8)
                sections.append({"title": section.get("title", ""), "paragraphs": paragraphs})
            value = sections
        out[key] = value
    return out


def _clean_semantic_changes(value) -> list:
    """semantic_changes 里的 token 是 CSS 类名，不是凭据；不能按 secret 键抹掉。"""
    if not isinstance(value, list):
        return []
    out: list = []
    for item in value[:LIST_CAPS["semantic_changes"]]:
        if not isinstance(item, dict):
            continue
        row: dict = {}
        for raw_key, raw_value in item.items():
            name = str(raw_key)
            if name == "token":
                row[name] = _scrub_text(str(raw_value))
            else:
                row[name] = _clean(raw_value, key=name)
        out.append(row)
    return out


def sanitize_frontend(evidence) -> dict | None:
    if not isinstance(evidence, dict):
        return None
    out = {}
    for key in FRONTEND_FIELDS:
        if key not in evidence:
            continue
        if key == "semantic_changes":
            value = _clean_semantic_changes(evidence[key])
        else:
            value = _clean(evidence[key], key=key)
        if key in LIST_CAPS:
            value = _limit_list(value, LIST_CAPS[key])
        if key in ("chunk_changes", "css_rule_changes", "i18n", "totals", "main_js", "main_css"):
            value = _clean(value, key=key)
        out[key] = value
    return out


def sanitize_event(event: dict) -> dict:
    """返回可投喂给 agent 的事件副本；不修改原事件。"""
    if not isinstance(event, dict):
        raise JobError("event 不是对象")
    out: dict = {}
    for key in TOP_LEVEL_FIELDS:
        if key in event:
            out[key] = _clean(copy.deepcopy(event[key]), key=key)
    if isinstance(out.get("evidence"), list):
        out["evidence"] = out["evidence"][:20]

    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    clean_payload: dict = {}
    for key in PAYLOAD_FIELDS:
        if key not in payload:
            continue
        if key == "frontend":
            frontend = sanitize_frontend(payload.get("frontend"))
            if frontend:
                clean_payload["frontend"] = frontend
        elif key == "analysis":
            analysis = _clean_analysis(payload.get("analysis"))
            if analysis:
                clean_payload["analysis"] = analysis
        else:
            clean_payload[key] = _clean(copy.deepcopy(payload[key]), key=key)
    out["payload"] = clean_payload
    return out


def _json_dump(path: Path, value) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    path.write_text(text, encoding="utf-8")
    return len(text.encode("utf-8"))


def _write_text(path: Path, text: str) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return len(text.encode("utf-8"))


def changes_diff(
    event: dict,
    limit: int = MAX_CHANGES_DIFF_CHARS,
    diff_report: dict | None = None,
) -> str:
    """把 diff_report / frontend.file_diffs / changes_detail 拼成人读 diff 文本。

    历史事件的 payload.frontend.file_diffs 可能为空；此时优先使用 job 从
    bundle-vault 重新计算的 diff_report，避免 changes.diff 只剩技术摘要。
    """
    lines: list[str] = []
    seen_files: set[str] = set()
    fence = chr(96) * 3

    def append_file_diff(item: object) -> None:
        if not isinstance(item, dict):
            return
        name = str(item.get("file") or item.get("name") or "前端文件")
        if name in seen_files:
            return
        diff = str(item.get("diff") or "").strip()
        if not diff:
            return
        seen_files.add(name)
        title = f"## 代码对比：{name}"
        added = item.get("added_count")
        removed = item.get("removed_count")
        if added is not None or removed is not None:
            try:
                added_n = int(added or 0)
                removed_n = int(removed or 0)
            except (TypeError, ValueError):
                added_n = removed_n = 0
            title += f"（新增 {added_n} 处 / 删除 {removed_n} 处）"
        lines.append(title)
        lines.append(fence + "diff")
        lines.append(_scrub_text(diff))
        lines.append(fence)
        lines.append("")

    # 1) job 重新计算的 diff_report 优先（历史事件也能补出真实 old→new）
    if isinstance(diff_report, dict):
        for item in diff_report.get("files") or []:
            append_file_diff(item)
    # 2) 事件自带 file_diffs（新版事件已有）
    frontend = _frontend(event)
    for item in frontend.get("file_diffs") or []:
        append_file_diff(item)

    # 3) changes_detail / payload.changes：保留旧格式，并至少输出计数
    detail = event.get("changes_detail")
    if not isinstance(detail, list):
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        detail = payload.get("changes") if isinstance(payload.get("changes"), list) else []
    for index, group in enumerate(detail, start=1):
        if not isinstance(group, dict):
            continue
        page = str(group.get("page") or group.get("kind") or f"变化 {index}")
        lines.append(f"## {index}. {page}")
        counts: list[str] = []
        for key, label in (("added_count", "新增"), ("removed_count", "移除"), ("changed_count", "内容变化")):
            value = group.get(key)
            try:
                number = int(value)
            except (TypeError, ValueError):
                continue
            if number:
                counts.append(f"{label} {number} 个")
        if counts:
            lines.append("- " + "，".join(counts))
        bullets = group.get("bullets")
        if isinstance(bullets, list):
            for bullet in bullets:
                text = str(bullet or "").strip()
                if text:
                    lines.append(f"- {_scrub_text(text)}")
        note = str(group.get("note") or "").strip()
        if note:
            lines.append(f"备注：{_scrub_text(note)}")
        diff = str(group.get("diff") or "").strip()
        if diff:
            lines.append(fence + "diff")
            lines.append(_scrub_text(diff))
            lines.append(fence)
        lines.append("")
    text = "\n".join(lines).strip() + ("\n" if lines else "")
    if len(text) > limit:
        marker = f"\n…（已截断，原文 {len(text)} 字符）\n"
        text = text[: max(1, limit - len(marker))] + marker
    return text


def _frontend(event: dict) -> dict:
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    frontend = payload.get("frontend")
    return frontend if isinstance(frontend, dict) else {}


def _manifest_entries(manifest: dict | None) -> list[dict]:
    files: list[dict] = []
    raw_files = (manifest or {}).get("files")
    if not isinstance(raw_files, list):
        # 兼容 frontend_evidence 旧命名（manifest 字段）。
        raw_files = (manifest or {}).get("manifest")
    for item in raw_files or []:
        if not isinstance(item, dict):
            continue
        files.append(
            {
                "url": _scrub_text(str(item.get("url") or "")),
                "blob": _scrub_text(str(item.get("blob") or "")),
                "hash": _scrub_text(str(item.get("hash") or "")),
                "kind": _scrub_text(str(item.get("kind") or "")),
                "status": _scrub_text(str(item.get("status") or "")),
                "key": _scrub_text(str(item.get("key") or "")),
                "name": _scrub_text(str(item.get("name") or "")),
            }
        )
    return files


def _snapshot_id_time(snapshot: dict | None) -> float:
    """快照目录名里的时间戳（YYYYMMDDTHHMMSSZ）；解析不到返回 0。"""
    snapshot_id = str((snapshot or {}).get("snapshot_id") or (snapshot or {}).get("dir_name") or "")
    match = re.match(r"^(\d{8}T\d{6}Z)", snapshot_id)
    if not match:
        return 0.0
    from datetime import datetime, timezone

    try:
        return datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(
            tzinfo=timezone.utc
        ).timestamp()
    except ValueError:
        return 0.0


def _snapshot_commit(manifest: dict | None, snapshot: dict | None = None) -> str:
    """取快照对应的 commit：优先 build_meta，平台快照没有 build_meta 时用目录名后缀。"""
    build = (manifest or {}).get("build_meta") if isinstance(manifest, dict) else {}
    if isinstance(build, dict):
        commit = str(build.get("commitId") or build.get("commit_id") or "")
        if commit:
            return commit
    ident = str((snapshot or {}).get("dir_name") or (snapshot or {}).get("snapshot_id") or "")
    match = re.match(r"^\d{8}T\d{6}Z-([0-9a-fA-F]{7,40})(?:-\d+)?$", ident)
    return match.group(1) if match else ""


def _evidence_time(value: object) -> float:
    """事件证据包里的 checked_at（ISO 时间）→ 时间戳；没有/非法返回 0。"""
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        from webwatch.events import parse_iso

        parsed = parse_iso(text)
        return parsed.timestamp() if parsed else 0.0
    except Exception:  # noqa: BLE001
        return 0.0


def _pick_snapshot_candidate(
    candidates: list[tuple[int, dict, dict, bool]],
    target_ts: float,
) -> tuple[dict | None, int | None, bool]:
    """在匹配到 commit/main 的候选里优先选时间最接近证据包的快照。"""
    if not candidates:
        return None, None, False
    if target_ts:
        scored = sorted(
            candidates,
            key=lambda item: (abs(_snapshot_id_time(item[1]) - target_ts), -item[0]),
        )
        if scored and scored[0][0] <= 900:  # 允许快照落盘比巡检时间晚几秒
            index, _, manifest, exact = scored[0]
            return manifest, index, exact
    index, _, manifest, exact = candidates[0]
    return manifest, index, exact


def _snapshot_index(vault_dir: Path, source: str, event: dict) -> dict | None:
    """读取版本仓库，返回匹配该事件的新版 manifest，并附带旧版 manifest。

    匹配规则（2026-11-30 复核修复）：commit 匹配时必须 complete=True 且
    main_js 一致；旧快照不满足精确匹配时标记 previous_exact=False，交由
    context_report 降级，而不是把错误版本当成“精确旧版”。
    """
    try:
        from webwatch import bundle_mirror
    except Exception:  # noqa: BLE001
        return None
    root = Path(vault_dir)
    if not root.is_dir():
        return None
    try:
        snapshots = bundle_mirror.list_snapshots(root, source)
    except Exception:  # noqa: BLE001
        return None
    if not snapshots:
        return None
    frontend = _frontend(event)
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    commit = str(frontend.get("new_commit") or payload.get("commit_id") or "")
    old_commit = str(frontend.get("old_commit") or "")
    main_js = str((frontend.get("main_js") or {}).get("new_url") or "")
    old_main_js = str((frontend.get("main_js") or {}).get("old_url") or "")
    new_ts = _evidence_time(frontend.get("new_snapshot_at")) or _evidence_time(
        event.get("changed_at")
    )
    old_ts = _evidence_time(frontend.get("old_snapshot_at"))
    matches: list[tuple[int, dict, dict, bool]] = []
    # snapshots 按目录名升序；同一 commit 可能有多次快照，默认取最新一份完整快照；
    # 证据包带 checked_at 时优先选时间最接近的那份，避免同日多次快照选错版本。
    for index in range(len(snapshots) - 1, -1, -1):
        snapshot = snapshots[index]
        manifest = snapshot.get("manifest") if isinstance(snapshot, dict) else None
        if not isinstance(manifest, dict):
            continue
        if not bool(manifest.get("complete", True)):
            continue
        snap_commit = _snapshot_commit(manifest, snapshot)
        snap_main = str(manifest.get("main_js_url") or "")
        if commit and snap_commit and commit == snap_commit:
            if main_js and snap_main and snap_main != main_js:
                continue
            matches.append((index, snapshot, manifest, True))
            continue
        if main_js and snap_main and main_js == snap_main:
            matches.append((index, snapshot, manifest, True))
    chosen, chosen_index, exact_match = _pick_snapshot_candidate(matches, new_ts)
    if chosen is None and not commit and not main_js:
        # 没有版本标识时才退回最近完整快照。
        for index in range(len(snapshots) - 1, -1, -1):
            manifest = snapshots[index].get("manifest") if isinstance(snapshots[index], dict) else None
            if isinstance(manifest, dict) and bool(manifest.get("complete", True)):
                chosen = manifest
                chosen_index = index
                exact_match = False
                break
    if chosen is None:
        return None

    # 旧版快照：优先按 old_commit + 旧 main_js 精确匹配；否则取新版前一个完整快照并标记非精确。
    previous = None
    previous_exact = False
    candidates = snapshots[:chosen_index] if chosen_index is not None else []
    previous_matches: list[tuple[int, dict, dict, bool]] = []
    for index in range(len(candidates) - 1, -1, -1):
        manifest = candidates[index].get("manifest") if isinstance(candidates[index], dict) else None
        if not isinstance(manifest, dict):
            continue
        if not bool(manifest.get("complete", True)):
            continue
        snap_commit = _snapshot_commit(manifest, candidates[index])
        snap_main = str(manifest.get("main_js_url") or "")
        if old_commit and snap_commit:
            if snap_commit != old_commit:
                continue
            if old_main_js and snap_main and snap_main != old_main_js:
                continue
            previous_matches.append((index, candidates[index], manifest, True))
            continue
        # 平台/Next.js 快照可能没有 build_meta.commitId；此时用旧 main.js URL 精确兜底。
        if old_main_js and snap_main and old_main_js == snap_main:
            previous_matches.append((index, candidates[index], manifest, True))
            continue
    previous, _, previous_exact = _pick_snapshot_candidate(previous_matches, old_ts)
    if previous is None and candidates:
        for index in range(len(candidates) - 1, -1, -1):
            manifest = candidates[index].get("manifest") if isinstance(candidates[index], dict) else None
            if isinstance(manifest, dict) and bool(manifest.get("complete", True)):
                previous = manifest
                previous_exact = False
                break

    page = chosen.get("page") if isinstance(chosen.get("page"), dict) else {}
    previous_page = previous.get("page") if isinstance(previous, dict) and isinstance(previous.get("page"), dict) else {}
    result = {
        "available": True,
        "source": source,
        "snapshot": str(chosen.get("snapshot_id") or chosen.get("id") or ""),
        "complete": bool(chosen.get("complete", True)),
        "exact_match": exact_match,
        "build_meta": _clean(chosen.get("build_meta") or {}, key="build_meta"),
        "main_js_url": _scrub_text(str(chosen.get("main_js_url") or "")),
        "main_css_url": _scrub_text(str(chosen.get("main_css_url") or "")),
        "page": {
            "url": _scrub_text(str(page.get("url") or "")),
            "title": _scrub_text(str(page.get("title") or "")),
            "text_sha256": _scrub_text(str(page.get("text_sha256") or "")),
            "html_sha256": _scrub_text(str(page.get("html_sha256") or "")),
            "page_html_blob": _scrub_text(str(page.get("page_html_blob") or "")),
            "page_text_blob": _scrub_text(str(page.get("page_text_blob") or "")),
        },
        "entries": _manifest_entries(chosen),
        "previous_snapshot": "",
        "previous_entries": [],
        "previous_complete": False,
        "previous_exact": False,
        "previous_main_js_url": "",
        "previous_main_css_url": "",
        "previous_page_text_sha256": "",
    }
    if previous is not None:
        result["previous_snapshot"] = str(previous.get("snapshot_id") or previous.get("id") or "")
        result["previous_entries"] = _manifest_entries(previous)
        result["previous_complete"] = bool(previous.get("complete", True))
        result["previous_exact"] = bool(previous_exact)
        result["previous_main_js_url"] = _scrub_text(str(previous.get("main_js_url") or ""))
        result["previous_main_css_url"] = _scrub_text(str(previous.get("main_css_url") or ""))
        result["previous_page_text_sha256"] = _scrub_text(str(previous_page.get("text_sha256") or ""))
    return result


def _is_main_entry(item: dict) -> bool:
    """识别 main/index 入口文件；生产清单的 name 形如 platform/static/main.js。"""
    if str(item.get("key") or "") in ("main_js", "main_css"):
        return True
    name = str(item.get("name") or item.get("key") or "").rsplit("/", 1)[-1]
    stem, dot, ext = name.rpartition(".")
    return (
        bool(dot)
        and stem.split(".", 1)[0].lower() in ("main", "index")
        and ext.lower() in ("js", "mjs", "css")
    )


def _compact_manifest(manifest: dict, event: dict) -> dict:
    """只保留本条事件需要的 manifest 条目，避免把 399KB 全量清单塞给模型。

    完整版本仓库仍在只读目录里；job 里的清单只用于复制关键旧/新文件，
    因此保留 event 指向的 URL 即可。
    """
    frontend = _frontend(event)
    keep_urls: set[str] = set()
    for key in ("main_js", "main_css"):
        block = frontend.get(key) if isinstance(frontend.get(key), dict) else {}
        for field in ("old_url", "new_url"):
            url = str(block.get(field) or "")
            if url:
                keep_urls.add(url)
    changed = frontend.get("changed_files")
    if isinstance(changed, list):
        for item in changed[:12]:
            if not isinstance(item, dict):
                continue
            for field in ("old_url", "new_url"):
                url = str(item.get(field) or "")
                if url:
                    keep_urls.add(url)

    def pick(items: object) -> list[dict]:
        entries = [item for item in (items or []) if isinstance(item, dict)]
        if keep_urls:
            return [item for item in entries if str(item.get("url") or "") in keep_urls]
        # 没有 URL 锚点（纯 i18n、证据不全的事件）：不能返回全量 399KB 清单，
        # 也不能盲取前 12 条（可能全是碎片而错过主文件）。按 main/index 入口
        # 优先保留，再按原顺序补足到 12 条。
        preferred: list[dict] = []
        rest: list[dict] = []
        for item in entries:
            if _is_main_entry(item):
                preferred.append(item)
            else:
                rest.append(item)
        return (preferred + rest)[:12]

    entries_all = [item for item in (manifest.get("entries") or []) if isinstance(item, dict)]
    previous_all = [
        item for item in (manifest.get("previous_entries") or []) if isinstance(item, dict)
    ]
    entries = pick(entries_all)
    previous_entries = pick(previous_all)
    truncated = len(entries) < len(entries_all) or len(previous_entries) < len(previous_all)
    compact = dict(manifest)
    compact["entries_total"] = len(entries_all)
    compact["previous_entries_total"] = len(previous_all)
    compact["entries"] = entries
    compact["previous_entries"] = previous_entries
    if keep_urls:
        scope = "relevant"
    elif truncated:
        scope = "partial-no-url"
    else:
        scope = "complete-no-url"
    compact["manifest_scope"] = scope
    if scope == "relevant":
        compact["manifest_note"] = (
            "仅保留本条事件涉及的 URL；完整版本清单在 "
            "/run/deepseek-recheck-webwatch/bundle-vault/"
        )
    elif scope == "partial-no-url":
        compact["manifest_note"] = (
            "事件没有 URL 锚点，仅保留最多 12 条主要条目；"
            "完整版本清单在 /run/deepseek-recheck-webwatch/bundle-vault/"
        )
    else:
        compact["manifest_note"] = (
            "事件没有 URL 锚点，已保留全部清单条目；版本仓库仍可在 "
            "/run/deepseek-recheck-webwatch/bundle-vault/ 查阅"
        )
    return compact


def _blob_candidates(event: dict, manifest: dict) -> list[str]:
    frontend = _frontend(event)
    urls: list[str] = []
    for key, old_key, new_key in (
        ("main_js", "old_url", "new_url"),
        ("main_css", "old_url", "new_url"),
    ):
        block = frontend.get(key) if isinstance(frontend.get(key), dict) else {}
        for field in (old_key, new_key):
            url = str(block.get(field) or "")
            if url:
                urls.append(url)
    changed = frontend.get("changed_files")
    if isinstance(changed, list):
        for item in changed[:12]:
            if not isinstance(item, dict):
                continue
            for field in ("old_url", "new_url"):
                url = str(item.get(field) or "")
                if url:
                    urls.append(url)
    # 去重并保持顺序；只要 URL 出现在新版或旧版任一清单里就保留。
    # 以前只用新版 manifest 过滤，旧版 URL 永远不在新版清单里，导致复核 job
    # 只复制了新版文件，Claude 根本没法做新旧对比。
    known = {
        str(item.get("url") or "")
        for source in ("entries", "previous_entries")
        for item in manifest.get(source) or []
        if isinstance(item, dict)
    }
    return [url for url in dict.fromkeys(urls) if not known or url in known]


def _manifest_side_maps(manifest: dict) -> tuple[dict[str, dict], dict[str, dict]]:
    """返回（旧版 URL→entry，新版 URL→entry）。"""

    def index(source: str) -> dict[str, dict]:
        return {
            str(item.get("url") or ""): item
            for item in manifest.get(source) or []
            if isinstance(item, dict) and item.get("url")
        }

    return index("previous_entries"), index("entries")


def _blob_read_plan(event: dict, manifest: dict) -> list[dict]:
    """按 manifest 的旧/新清单分侧列出要复制的文件。

    稳定 URL（无内容哈希）下同一个 URL 在 entries / previous_entries 里可能
    指向不同的 blob；按 URL 从 BundleVault 取只会拿到最新正文，旧版会丢失。
    这里把 URL 绑定到对应侧的 manifest entry，后续直接读 entry["blob"]。
    """
    frontend = _frontend(event)
    requested: list[tuple[str, str, str]] = []

    def add(side: str, role: str, url: object) -> None:
        value = str(url or "")
        if value:
            requested.append((side, role, value))

    for key, role in (("main_js", "main_js"), ("main_css", "main_css")):
        block = frontend.get(key) if isinstance(frontend.get(key), dict) else {}
        old_url = block.get("old_url") or manifest.get(f"previous_{key}_url")
        new_url = block.get("new_url") or manifest.get(f"{key}_url")
        add("旧版", role, old_url)
        add("新版", role, new_url)
    changed = frontend.get("changed_files")
    if isinstance(changed, list):
        for item in changed[:12]:
            if not isinstance(item, dict):
                continue
            add("旧版", "changed_file", item.get("old_url"))
            add("新版", "changed_file", item.get("new_url"))

    old_map, new_map = _manifest_side_maps(manifest)
    have_manifest = bool(old_map or new_map)
    rows: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for side, role, url in requested:
        entry = (old_map if side == "旧版" else new_map).get(url)
        # 与旧行为保持一致：manifest 可用时只复制清单里出现过的 URL。
        if have_manifest and entry is None:
            continue
        identity = (side, url)
        if identity in seen:
            continue
        seen.add(identity)
        rows.append({"side": side, "sides": [side], "role": role, "url": url, "entry": entry or {}})

    # 同一 URL 且两侧 blob 完全相同时只写一份，避免 main.css 等未变文件重复占预算；
    # sides 记录两侧，context_report 仍能分别对上旧/新版。
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        grouped.setdefault(row["url"], []).append(row)
    plan: list[dict] = []
    for url, group in grouped.items():
        if len(group) == 2 and {row["side"] for row in group} == {"旧版", "新版"}:
            old_row = next(row for row in group if row["side"] == "旧版")
            new_row = next(row for row in group if row["side"] == "新版")
            old_blob = str((old_row.get("entry") or {}).get("blob") or "")
            new_blob = str((new_row.get("entry") or {}).get("blob") or "")
            if old_blob and old_blob == new_blob:
                plan.append(
                    {
                        "side": "旧版/新版",
                        "sides": ["旧版", "新版"],
                        "role": old_row["role"],
                        "url": url,
                        "entry": old_row["entry"],
                    }
                )
                continue
        plan.extend(group)
    return plan


def _write_blob_files(
    event: dict,
    manifest: dict,
    vault_dir: Path,
    files_dir: Path,
    budget: int,
) -> tuple[list[dict], int]:
    try:
        from webwatch import bundle_mirror
    except Exception:  # noqa: BLE001
        return [], 0
    plan = _blob_read_plan(event, manifest)
    used = 0
    written: list[dict] = []
    legacy_vault = None
    for row in plan:
        if used >= budget:
            break
        entry = row.get("entry") if isinstance(row.get("entry"), dict) else {}
        blob = str(entry.get("blob") or "")
        digest = str(entry.get("hash") or "")
        body = bundle_mirror.read_blob(Path(vault_dir), blob) if blob.startswith("blobs/") else None
        # 内容寻址校验：blob 与 manifest hash 不一致时宁可不给，不能把错文件当证据。
        if body is not None and digest and hashlib.sha256(body).hexdigest() != digest:
            body = None
        if body is None and blob and not blob.startswith("blobs/"):
            # 兼容旧清单 / 测试夹具：没有内容寻址 blob 时才按 URL 读；生产新清单
            # 一律走 blob，避免稳定 URL 被最新正文顶替。
            try:
                from webwatch import bundle_vault

                if legacy_vault is None:
                    legacy_vault = bundle_vault.BundleVault(
                        Path(vault_dir), str(event.get("source") or "")
                    )
                body = legacy_vault.read(str(row.get("url") or ""))
            except Exception:  # noqa: BLE001
                body = None
        if not body:
            continue
        url = str(row.get("url") or "")
        sides = list(row.get("sides") or [row.get("side") or ""])
        truncated = False
        allowed = min(len(body), MAX_BLOB_FILE_BYTES, budget - used)
        if allowed <= 0:
            break
        data = body[:allowed]
        if len(data) < len(body):
            truncated = True
        # 文件名由「侧别 + URL」哈希决定：稳定 URL 的旧/新两侧不能撞同一个文件名。
        path_name = hashlib.sha256(("+".join(sides) + "|" + url).encode("utf-8")).hexdigest()[:16]
        suffix = Path(url.split("?", 1)[0]).suffix
        if suffix and re.fullmatch(r"\.[A-Za-z0-9]{1,8}", suffix):
            path_name += suffix
        target = files_dir / path_name
        target.parent.mkdir(parents=True, exist_ok=True)
        if truncated:
            text = data.decode("utf-8", "replace") + f"\n…（已截断，原文 {len(body)} 字节）\n"
            target.write_text(_scrub_text(text), encoding="utf-8")
            used += len(target.read_bytes())
        else:
            try:
                # 公开 JS 也可能带查询串 / 调试 token；复制进 job 前统一脱敏。
                target.write_text(_scrub_text(data.decode("utf-8")), encoding="utf-8")
                used += len(target.read_bytes())
            except UnicodeDecodeError:
                target.write_bytes(data)
                used += len(data)
        written.append(
            {
                "url": _scrub_text(url),
                "file": f"evidence/files/{target.name}",
                "bytes": len(data),
                "original_bytes": len(body),
                "sha256": hashlib.sha256(data).hexdigest(),
                "truncated": truncated,
                "side": str(row.get("side") or ""),
                "sides": sides,
                "name": str(entry.get("name") or ""),
                "key": str(entry.get("key") or ""),
            }
        )
    return written, used


def _build_mirror_summary(manifest: dict) -> dict:
    """从完整新旧 manifest 计算全站摘要（不读正文，683 文件也可秒级）。"""
    empty = {
        "available": False,
        "source": "",
        "new_snapshot": "",
        "old_snapshot": "",
        "complete": False,
        "previous_complete": False,
        "previous_exact": False,
        "files_total": 0,
        "previous_files_total": 0,
        "added": 0,
        "removed": 0,
        "content_changed": 0,
        "unchanged": 0,
        "missing": 0,
        "page_text_changed": False,
        "page_title_changed": False,
    }
    if not isinstance(manifest, dict) or not manifest.get("available"):
        return empty
    new_entries = [item for item in (manifest.get("entries") or []) if isinstance(item, dict)]
    old_entries = [item for item in (manifest.get("previous_entries") or []) if isinstance(item, dict)]
    new_map = {str(item.get("key") or ""): item for item in new_entries if item.get("key")}
    old_map = {str(item.get("key") or ""): item for item in old_entries if item.get("key")}

    def ok(item: dict | None) -> bool:
        return bool(item and item.get("hash") and item.get("status") != "missing")

    added = removed = changed = unchanged = missing = 0
    for key in set(old_map) | set(new_map):
        old_item = old_map.get(key)
        new_item = new_map.get(key)
        if old_item is None:
            added += 1 if ok(new_item) else 0
        elif new_item is None:
            removed += 1 if ok(old_item) else 0
        elif not ok(old_item) or not ok(new_item):
            missing += 1
        elif str(old_item.get("hash")) != str(new_item.get("hash")):
            changed += 1
        else:
            unchanged += 1
    page = manifest.get("page") if isinstance(manifest.get("page"), dict) else {}
    old_text = str(manifest.get("previous_page_text_sha256") or "")
    new_text = str(page.get("text_sha256") or "")
    old_title = ""
    new_title = str(page.get("title") or "")
    return {
        **empty,
        "available": True,
        "source": str(manifest.get("source") or ""),
        "new_snapshot": str(manifest.get("snapshot") or ""),
        "old_snapshot": str(manifest.get("previous_snapshot") or ""),
        "complete": bool(manifest.get("complete", True)),
        "previous_complete": bool(manifest.get("previous_complete", False)),
        "previous_exact": bool(manifest.get("previous_exact", False)),
        "files_total": len(new_entries),
        "previous_files_total": len(old_entries),
        "added": added,
        "removed": removed,
        "content_changed": changed,
        "unchanged": unchanged,
        "missing": missing,
        "page_text_changed": bool(old_text and new_text and old_text != new_text),
        "page_title_changed": bool(old_title and new_title and old_title != new_title),
    }


def _build_diff_report(manifest: dict, event: dict, vault_dir: Path) -> dict:
    """对 main.js/main.css 和变化的 js/css 文件生成确定性 old→new diff。"""
    result = {
        "available": False,
        "source": "",
        "new_snapshot": "",
        "old_snapshot": "",
        "files_total": 0,
        "changed_files_total": 0,
        "compared_files": 0,
        "coverage": 0.0,
        "baseline_missing": False,
        "truncated": False,
        "files": [],
    }
    if not isinstance(manifest, dict) or not manifest.get("available"):
        return result
    try:
        from webwatch import bundle_mirror
        from webwatch.frontend_evidence import _file_diff, _strip_build_meta
    except Exception:  # noqa: BLE001
        return result
    source = str(event.get("source") or manifest.get("source") or "")
    frontend = _frontend(event)
    new_entries = [item for item in (manifest.get("entries") or []) if isinstance(item, dict)]
    old_entries = [item for item in (manifest.get("previous_entries") or []) if isinstance(item, dict)]
    old_map = {str(item.get("key") or ""): item for item in old_entries if item.get("key")}
    new_map = {str(item.get("key") or ""): item for item in new_entries if item.get("key")}
    old_url_map = {str(item.get("url") or ""): item for item in old_entries if item.get("url")}
    new_url_map = {str(item.get("url") or ""): item for item in new_entries if item.get("url")}
    changed_text = [
        (old_map[key], new_map[key])
        for key in sorted(set(old_map) & set(new_map))
        if str(old_map[key].get("hash") or "") != str(new_map[key].get("hash") or "")
        and str(new_map[key].get("kind") or "") in ("js", "css")
    ]
    pairs: list[tuple[str, str, str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add_pair(name: str, kind: str, old_url: str, new_url: str) -> None:
        key = (str(old_url or ""), str(new_url or ""))
        if key in seen or (not old_url and not new_url):
            return
        seen.add(key)
        pairs.append((name or "前端文件", kind or "other", old_url, new_url))

    main_js = frontend.get("main_js") if isinstance(frontend.get("main_js"), dict) else {}
    main_css = frontend.get("main_css") if isinstance(frontend.get("main_css"), dict) else {}
    add_pair(
        "main.js",
        "js",
        str(main_js.get("old_url") or manifest.get("previous_main_js_url") or ""),
        str(main_js.get("new_url") or manifest.get("main_js_url") or ""),
    )
    add_pair(
        "main.css",
        "css",
        str(main_css.get("old_url") or manifest.get("previous_main_css_url") or ""),
        str(main_css.get("new_url") or manifest.get("main_css_url") or ""),
    )
    for old_item, new_item in changed_text:
        add_pair(
            str(new_item.get("name") or new_item.get("key") or "前端文件"),
            str(new_item.get("kind") or "js"),
            str(old_item.get("url") or ""),
            str(new_item.get("url") or ""),
        )

    def read_side(entry: dict | None) -> bytes:
        """按 manifest entry 的 blob 读取一侧正文，并校验内容哈希。

        不能退回 BundleVault.read(url)：稳定 URL 下它只会返回最新正文，
        旧版文件会被新版顶替，diff 直接变成空。
        """
        if not isinstance(entry, dict):
            return b""
        blob = str(entry.get("blob") or "")
        if not blob:
            return b""
        body = bundle_mirror.read_blob(Path(vault_dir), blob)
        if body is None:
            return b""
        digest = str(entry.get("hash") or "")
        if digest and hashlib.sha256(body).hexdigest() != digest:
            return b""
        return body

    files: list[dict] = []
    compared = 0
    baseline_missing = False
    truncated = False
    for name, kind, old_url, new_url in pairs:
        old_entry = old_url_map.get(old_url) if old_url else None
        new_entry = new_url_map.get(new_url) if new_url else None
        old_body = read_side(old_entry)
        new_body = read_side(new_entry)
        old_text = old_body.decode("utf-8", "replace") if old_body else ""
        new_text = new_body.decode("utf-8", "replace") if new_body else ""
        if kind == "js" and name.endswith("main.js"):
            old_text = _strip_build_meta(old_text) if old_text else old_text
            new_text = _strip_build_meta(new_text) if new_text else new_text
        diff = None
        unchanged = bool(old_text) and old_text == new_text
        if old_text and new_text:
            # 两侧正文都读到才算“比较完成”；内容完全一致时不必再跑片段 diff。
            compared += 1
            if not unchanged:
                diff = _file_diff(old_text, new_text, name, kind)
        elif old_url and not old_text:
            baseline_missing = True
        record = {
            "file": name,
            "kind": kind,
            "old_url": old_url,
            "new_url": new_url,
            "old_size": len(old_body),
            "new_size": len(new_body),
            "added_count": int(diff.get("added_count") or 0) if diff else 0,
            "removed_count": int(diff.get("removed_count") or 0) if diff else 0,
            "diff": str(diff.get("diff") or "") if diff else "",
            "unchanged": unchanged,
            "missing": not (old_text and new_text),
        }
        if record["diff"] and "diff 已截断" in record["diff"]:
            truncated = True
        files.append(record)
    expected = len(changed_text)
    coverage = 1.0 if expected <= 0 else min(1.0, compared / expected)
    return {
        **result,
        "available": True,
        "source": source,
        "new_snapshot": str(manifest.get("snapshot") or ""),
        "old_snapshot": str(manifest.get("previous_snapshot") or ""),
        "files_total": len(new_entries),
        "changed_files_total": expected,
        "compared_files": compared,
        "coverage": round(coverage, 4),
        "baseline_missing": baseline_missing,
        "truncated": truncated,
        "files": files,
    }


def _build_context_report(
    event: dict,
    manifest: dict,
    mirror_summary: dict,
    diff_report: dict,
    written_files: list[dict],
) -> dict:
    """生成机器可读的上下文完整性报告；worker/agent 据此决定能否 confirmed。"""
    frontend = _frontend(event)
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    main_js = frontend.get("main_js") if isinstance(frontend.get("main_js"), dict) else {}
    main_css = frontend.get("main_css") if isinstance(frontend.get("main_css"), dict) else {}
    specs: list[dict] = []

    def add_spec(url: object, side: str, role: str, required: bool) -> None:
        value = _scrub_text(str(url or ""))
        if not value:
            return
        for item in specs:
            if item["url"] == value and item["side"] == side:
                item["required"] = bool(item["required"] or required)
                return
        specs.append({"url": value, "side": side, "role": role, "required": bool(required)})

    main_js_old = str(main_js.get("old_url") or manifest.get("previous_main_js_url") or "")
    main_js_new = str(main_js.get("new_url") or manifest.get("main_js_url") or "")
    main_js_url_missing = not main_js_old or not main_js_new
    # main.js 的旧/新两侧必须各自成行：稳定 URL 下 URL 相同，但侧别和 blob 不同。
    add_spec(main_js_old, "旧版", "main_js", True)
    add_spec(main_js_new, "新版", "main_js", True)
    main_css_old = str(main_css.get("old_url") or manifest.get("previous_main_css_url") or "")
    main_css_new = str(main_css.get("new_url") or manifest.get("main_css_url") or "")
    plan = _blob_read_plan(event, manifest)
    css_rows = [row for row in plan if row.get("role") == "main_css"]
    if main_css_old and main_css_new and main_css_old == main_css_new:
        # 同 URL 同内容只写一份（旧版/新版）；同 URL 内容变化仍按两侧分别成行。
        if len(css_rows) == 1 and set(css_rows[0].get("sides") or []) >= {"旧版", "新版"}:
            add_spec(main_css_old, "旧版/新版", "main_css", False)
        else:
            add_spec(main_css_old, "旧版", "main_css", False)
            add_spec(main_css_new, "新版", "main_css", False)
    else:
        add_spec(main_css_old, "旧版", "main_css", False)
        add_spec(main_css_new, "新版", "main_css", False)
    for row in plan:
        if row.get("role") in ("main_js", "main_css"):
            continue
        add_spec(row.get("url"), str(row.get("side") or ""), "changed_file", False)

    def find_written(url: str, side: str) -> dict | None:
        for item in written_files or []:
            if not isinstance(item, dict):
                continue
            if _scrub_text(str(item.get("url") or "")) != url:
                continue
            sides = item.get("sides") or [item.get("side") or ""]
            if side in sides or (side == "旧版/新版" and len(sides) >= 2):
                return item
        return None

    files: list[dict] = []
    for spec in specs:
        item = find_written(spec["url"], spec["side"])
        sides = list(item.get("sides") or [item.get("side") or ""]) if item else [spec["side"]]
        files.append(
            {
                "url": spec["url"],
                "side": spec["side"],
                "sides": sides,
                "role": spec["role"],
                "required": bool(spec["required"]),
                "expected": True,
                "present": bool(item),
                "file": str(item.get("file") or "") if item else "",
                "bytes": int(item.get("bytes") or 0) if item else 0,
                "sha256": str(item.get("sha256") or "") if item else "",
                "truncated": bool(item.get("truncated")) if item else False,
            }
        )
    required_rows = [row for row in files if row["required"]]
    required_missing = [row for row in required_rows if not row["present"]]
    required_truncated = [row for row in required_rows if row["present"] and row["truncated"]]
    optional_missing = [row for row in files if not row["required"] and not row["present"]]

    gaps: list[dict] = []

    def gap(code: str, detail: str) -> None:
        gaps.append({"code": code, "detail": detail})

    if not mirror_summary.get("available"):
        gap("MIRROR_UNAVAILABLE", "没有可用的 bundle-vault 新旧快照")
    elif not mirror_summary.get("old_snapshot"):
        gap("OLD_SNAPSHOT_MISSING", "找不到旧版快照")
    elif not mirror_summary.get("complete") or not mirror_summary.get("previous_complete"):
        gap("SNAPSHOT_INCOMPLETE", "新版或旧版快照不完整")
    if mirror_summary.get("old_snapshot") and not mirror_summary.get("previous_exact"):
        gap("PREVIOUS_SNAPSHOT_NOT_EXACT", "旧版快照不是按 old_commit/main_js 精确匹配")
    if required_missing:
        gap("MAIN_JS_MISSING", "关键 main.js 旧/新文件缺失：" + "、".join(row["url"] for row in required_missing[:3]))
    if required_truncated:
        gap("MAIN_JS_TRUNCATED", "关键 main.js 文件被截断")
    if main_js_url_missing and not required_missing:
        gap("MAIN_JS_MISSING", "事件缺少 main.js 旧/新一侧的 URL")
    coverage = float(diff_report.get("coverage") or 0.0)
    if coverage < 0.5:
        gap("DIFF_COVERAGE_LOW", f"diff 覆盖率 {coverage:.2f} < 0.5")
    elif coverage < 0.9:
        gap("DIFF_COVERAGE_PARTIAL", f"diff 覆盖率 {coverage:.2f} < 0.9")
    if not str(payload.get("quality") or "").strip():
        gap("QUALITY_MISSING", "事件缺少 payload.quality")
    if optional_missing:
        gap("OPTIONAL_FILE_MISSING", "次要文件缺失：" + "、".join(row["url"] for row in optional_missing[:3]))

    blocking_codes = {
        "MIRROR_UNAVAILABLE", "OLD_SNAPSHOT_MISSING", "SNAPSHOT_INCOMPLETE",
        "MAIN_JS_MISSING", "MAIN_JS_TRUNCATED", "DIFF_COVERAGE_LOW",
    }
    degraded_codes = {"PREVIOUS_SNAPSHOT_NOT_EXACT", "DIFF_COVERAGE_PARTIAL", "OPTIONAL_FILE_MISSING", "QUALITY_MISSING"}
    codes = {item["code"] for item in gaps}
    status = "blocked" if codes & blocking_codes else ("degraded" if codes & degraded_codes else "complete")
    try:
        from .recheck import content_hash

        event_hash = content_hash(event)
    except Exception:  # noqa: BLE001
        event_hash = hashlib.sha256(
            json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
    digest_material = {
        "event_hash": event_hash,
        "mirror_summary": mirror_summary,
        "diff_report": diff_report,
        "files": files,
    }
    context_digest = hashlib.sha256(
        json.dumps(digest_material, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "schema_version": 1,
        "status": status,
        "event_id": str(event.get("id") or ""),
        "event_hash": event_hash,
        "context_digest": context_digest,
        # 与 verdict.context_ack.checks 对齐：mirror_diff 覆盖 mirror_summary + diff_report。
        "required_checks": ["mirror_diff", "old_new_files", "event_hash"],
        "gaps": gaps,
        "files": files,
    }


def recent_events(
    events_dir: Path,
    source: str,
    kind: str,
    current_id: str,
    limit: int = MAX_RECENT_EVENTS,
) -> list[dict]:
    if not events_dir.is_dir():
        return []
    rows: list[tuple[int, str, dict]] = []
    for path in events_dir.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if str(data.get("source") or "") != source or str(data.get("kind") or "") != kind:
            continue
        event_id = str(data.get("id") or "")
        if not event_id or event_id == current_id:
            continue
        changed = str(data.get("changed_at") or "")
        rows.append(
            (
                _parse_ts(changed),
                event_id,
                {
                    "id": _scrub_text(event_id)[:200],
                    "title": _scrub_text(str(data.get("title") or ""))[:200],
                    "summary": _scrub_text(str(data.get("summary") or ""))[:240],
                    "level": data.get("level"),
                    "changed_at": _scrub_text(changed)[:80],
                },
            )
        )
    rows.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [row[2] for row in rows[:limit]]


def _parse_ts(value: str) -> int:
    try:
        from webwatch.events import parse_iso

        parsed = parse_iso(value)
        return int(parsed.timestamp()) if parsed else 0
    except Exception:  # noqa: BLE001
        return 0


def _render_template(template: str, replacements: dict[str, str]) -> str:
    text = template
    for key, value in replacements.items():
        text = text.replace(key, value)
    return text


def load_template(name: str) -> str:
    path = Path(__file__).with_name(name)
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise JobError(f"缺少模板 {path}: {exc}") from exc


def _manifest_brief_line(manifest: dict) -> str:
    if not manifest.get("available"):
        return "- `evidence/manifest.json` 无可用清单：版本仓库不可用，无法提供完整资源清单"
    scope = manifest.get("manifest_scope")
    if scope == "relevant":
        return "- `evidence/manifest.json` 只列本条事件相关 URL；完整版本清单在只读目录 `bundle-vault/`"
    if scope == "complete-no-url":
        return "- `evidence/manifest.json` 已保留全部清单条目；版本仓库仍可在只读目录 `bundle-vault/` 查阅"
    return "- `evidence/manifest.json` 仅保留最多 12 条主要条目（不完整），可到只读目录 `bundle-vault/` 查全量"


def build_brief(
    event: dict,
    manifest: dict,
    written_files: list[dict],
    mirror_summary: dict | None = None,
    context_report: dict | None = None,
    diff_report: dict | None = None,
) -> str:
    frontend = _frontend(event)
    totals = frontend.get("totals") if isinstance(frontend.get("totals"), dict) else {}
    mirror_summary = mirror_summary if isinstance(mirror_summary, dict) else {}
    context_report = context_report if isinstance(context_report, dict) else {}
    diff_report = diff_report if isinstance(diff_report, dict) else {}
    quality = str((event.get("payload") or {}).get("quality") or "missing")
    status = str(context_report.get("status") or "unknown")
    gaps = [str(item.get("code") or "") for item in context_report.get("gaps") or [] if isinstance(item, dict)]
    expected_files = [item for item in context_report.get("files") or [] if isinstance(item, dict)]
    missing_files = [item for item in expected_files if not item.get("present")]
    lines = [
        "# 复核简报",
        "",
        f"- 事件：{event.get('id')}",
        f"- 来源：{event.get('source')} / 类型：{event.get('kind')}",
        f"- 当前级别：{event.get('level')}（{event.get('level_label')}）",
        f"- 当前质量：{quality}",
        f"- 页面：{event.get('page_url') or '（无）'}",
        f"- 变化时间：{event.get('changed_at') or '（无）'}",
        "",
        "## 上下文完整性",
        "",
        f"- 上下文状态：{status}" + (f"（缺口：{'、'.join(gaps)}）" if gaps else ""),
        f"- 新版快照：{mirror_summary.get('new_snapshot') or '无快照'}"
        f"（{mirror_summary.get('files_total', '?')} 文件，{'完整' if mirror_summary.get('complete') else '不完整'}）",
        f"- 旧版快照：{mirror_summary.get('old_snapshot') or '未找到'}"
        f"（{mirror_summary.get('previous_files_total', '?')} 文件，"
        f"{'完整' if mirror_summary.get('previous_complete') else '不完整/未找到'}）",
        f"- 镜像差异：新增 {mirror_summary.get('added', '?')} / 移除 {mirror_summary.get('removed', '?')} / "
        f"内容变化 {mirror_summary.get('content_changed', '?')} / 未变 {mirror_summary.get('unchanged', '?')} / "
        f"缺失 {mirror_summary.get('missing', '?')}；页面文本变化：{'是' if mirror_summary.get('page_text_changed') else '否'}",
        f"- 确定性 diff：已比较 {diff_report.get('compared_files', '?')} / {diff_report.get('changed_files_total', '?')} 个变化文件，"
        f"覆盖率 {float(diff_report.get('coverage') or 0.0):.0%}",
        f"- 证据截断：{'是' if frontend.get('truncated') else '否'}；"
        f"旧基线缺失：{'是' if frontend.get('baseline_missing') else '否'}；"
        f"diff 截断：{'是' if diff_report.get('truncated') else '否'}",
        f"- 版本仓库：{'可用' if manifest.get('available') else '不可用'}"
        f"（新版 {manifest.get('snapshot') or '无快照'}"
        f" / 旧版 {manifest.get('previous_snapshot') or '未找到'}；"
        f"旧版精确匹配：{'是' if manifest.get('previous_exact') else '否'}）",
        _manifest_brief_line(manifest),
        f"- 只读全量数据目录：/run/deepseek-recheck-webwatch（events / state / frontend-cache / bundle-vault，只读）",
        f"- 已复制关键文件：{len(written_files)} 个（预期 {len(expected_files)} 个，缺失 {len(missing_files)} 个）",
    ]
    for item in written_files[:16]:
        side = f"{item.get('side')}：" if item.get("side") else ""
        suffix = "（截断）" if item.get("truncated") else ""
        lines.append(f"  - {side}{item.get('file')} ← {item.get('url')}（{item.get('bytes')} 字节）{suffix}")
    lines.extend(
        [
            "",
            "## 当前标题与摘要",
            "",
            f"标题：{event.get('title') or '（空）'}",
            "",
            f"摘要：{event.get('summary') or '（空）'}",
            "",
            f"影响：{event.get('impact') or '（空）'}",
            "",
            f"建议：{event.get('action') or '（空）'}",
            "",
            "## 证据概览",
            "",
            f"- 事件证据包资源清单总数：{totals.get('manifest', '?')}，新增 {totals.get('added', '?')}，"
            f"移除 {totals.get('removed', '?')}，内容变化 {totals.get('changed', '?')}",
            "",
            "## 下一步",
            "",
            "1. 先读 CONTEXT.md、context_report.json 与 event.json，再读 evidence/diff_report.json。",
            "2. 必须核对旧版和新版关键文件（至少 main.js 两侧），不能只看新版就下结论。",
            "3. 用 recent-events.json 判断是否与近期事件重复。",
            "4. 把结论写入 out/verdict.json（结构见 AGENT.md），可另写 out/RESULT.md。",
        ]
    )
    return "\n".join(lines) + "\n"


def _job_size(job_dir: Path) -> int:
    total = 0
    for path in job_dir.rglob("*"):
        if path.is_file() and "out" not in path.relative_to(job_dir).parts:
            try:
                total += path.stat().st_size
            except OSError:
                pass
    return total


def job_digest(job_dir: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(job_dir.rglob("*")):
        rel = path.relative_to(job_dir).as_posix()
        if not path.is_file() or rel.startswith("out/"):
            continue
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def build_job(
    job_dir: Path,
    event: dict,
    *,
    events_dir: Path,
    vault_dir: Path,
    max_bytes: int | None = None,
    prompt_template: str | None = None,
    context_template: str | None = None,
) -> dict:
    """生成 job；返回 job 信息（大小、摘要、快照等）。"""
    max_bytes = max_bytes or cfg.job_max_bytes()
    job_dir = Path(job_dir)
    job_dir.mkdir(parents=True, exist_ok=True)
    # 只清理 worker 自己生成的旧内容；保留 out/ 让失败现场可回放。
    for name in (
        "AGENT.md", "CONTEXT.md", "event.json", "BRIEF.md", "context_report.json",
        "evidence", "recent-events.json",
    ):
        target = job_dir / name
        if target.is_dir() and not target.is_symlink():
            import shutil

            shutil.rmtree(target, ignore_errors=True)
        elif target.exists() or target.is_symlink():
            try:
                target.unlink()
            except OSError:
                pass
    (job_dir / "out").mkdir(parents=True, exist_ok=True)

    clean_event = sanitize_event(event)
    source = str(event.get("source") or "")
    full_manifest = _snapshot_index(Path(vault_dir), source, event)
    if full_manifest is None:
        # 没有可用版本仓库时仍要生成 job（worker 依据 context_report 决定是否派发），
        # 但所有依赖新旧快照的字段都留空并写进 gaps。
        full_manifest = {
            "available": False,
            "source": source,
            "snapshot": "",
            "complete": False,
            "entries": [],
            "previous_snapshot": "",
            "previous_entries": [],
            "previous_complete": False,
            "previous_exact": False,
            "previous_main_js_url": "",
            "previous_main_css_url": "",
            "previous_page_text_sha256": "",
        }
        manifest = full_manifest
    else:
        # mirror_summary/diff_report 必须基于**完整**新旧清单计算，不能用裁剪后的清单；
        # job 里给 agent 看的 manifest 仍按事件相关 URL 精简。
        manifest = _compact_manifest(full_manifest, event)
    mirror_summary = _build_mirror_summary(full_manifest)
    diff_report = _build_diff_report(full_manifest, event, Path(vault_dir))
    written_files: list[dict] = []
    context_report: dict = {}
    diff_limit = MAX_CHANGES_DIFF_CHARS
    blob_budget = MAX_BLOB_BYTES
    trimmed = False
    while True:
        # 每一轮都清空上一轮的 blob 副本：预算缩小时旧的大文件不会被覆盖，
        # 不清空会残留在目录里被 _job_size 计入，也会让 agent 读到新旧混杂的证据。
        import shutil

        files_dir = job_dir / "evidence" / "files"
        if files_dir.is_dir() and not files_dir.is_symlink():
            shutil.rmtree(files_dir, ignore_errors=True)
        files_dir.mkdir(parents=True, exist_ok=True)
        _json_dump(job_dir / "event.json", clean_event)
        _json_dump(job_dir / "evidence" / "frontend.json", clean_event.get("payload", {}).get("frontend") or {"available": False})
        _json_dump(job_dir / "evidence" / "manifest.json", manifest)
        _json_dump(job_dir / "evidence" / "mirror_summary.json", mirror_summary)
        _json_dump(job_dir / "evidence" / "diff_report.json", diff_report)
        _write_text(
            job_dir / "evidence" / "changes.diff",
            changes_diff(event, diff_limit, diff_report),
        )
        written_files, _ = _write_blob_files(
            event, manifest, Path(vault_dir), files_dir, blob_budget
        )
        # context_report 必须用本轮实际写入的文件计算：预算缩减后可能截断/缺失，
        # 状态要与磁盘上的证据一致。event_hash 用原始事件，与队列版本守卫同源。
        context_report = _build_context_report(
            event, full_manifest, mirror_summary, diff_report, written_files
        )
        _json_dump(job_dir / "context_report.json", context_report)
        _json_dump(
            job_dir / "recent-events.json",
            recent_events(
                Path(events_dir),
                str(event.get("source") or ""),
                str(event.get("kind") or ""),
                str(event.get("id") or ""),
            ),
        )
        _write_text(
            job_dir / "BRIEF.md",
            build_brief(
                clean_event, manifest, written_files,
                mirror_summary, context_report, diff_report,
            ),
        )

        prompt = prompt_template if prompt_template is not None else load_template("recheck_prompt.md")
        context = context_template if context_template is not None else load_template("recheck_context.md")
        replacements = {
            "{{EVENT_ID}}": str(event.get("id") or ""),
            "{{EVENT_SOURCE}}": str(event.get("source") or ""),
            "{{EVENT_CHANGED_AT}}": str(event.get("changed_at") or ""),
            "{{JOB_DIR}}": ".",
            "{{OUT_DIR}}": "out",
            "{{MAX_TITLE_CHARS}}": str(cfg.MAX_TITLE_CHARS),
            "{{MAX_SUMMARY_CHARS}}": str(cfg.MAX_SUMMARY_CHARS),
        }
        _write_text(job_dir / "AGENT.md", _render_template(prompt, replacements))
        _write_text(job_dir / "CONTEXT.md", _render_template(context, replacements))

        size = _job_size(job_dir)
        if size <= max_bytes:
            break
        if diff_limit > 8_000:
            diff_limit //= 2
            continue
        if blob_budget > 0:
            blob_budget //= 2
            continue
        # 最后手段：削减大列表后重建一次。裁剪必须落盘再重算体积，
        # 并且最多裁一次，否则裁完仍超限时会在这一分支反复重写目录。
        if not trimmed:
            trimmed = True
            for key in (
                "changed_files", "snippets", "changed_code_snippets",
                "removed_code_snippets", "removed_i18n_refs", "added_i18n_refs",
                "api_added", "api_removed", "cjk_added", "cjk_removed",
            ):
                value = (clean_event.get("payload", {}).get("frontend") or {}).get(key)
                if isinstance(value, list) and len(value) > 5:
                    clean_event["payload"]["frontend"][key] = value[:5]
            continue
        raise JobError(f"job 超过上限：{size} > {max_bytes} 字节")

    return {
        "dir": str(job_dir),
        "digest": job_digest(job_dir),
        "bytes": _job_size(job_dir),
        "files": len(written_files),
        "vault_available": bool(manifest.get("available")),
        "vault_snapshot": str(manifest.get("snapshot") or ""),
        "context_status": str(context_report.get("status") or ""),
        "context_digest": str(context_report.get("context_digest") or ""),
        "mirror_files_total": int(mirror_summary.get("files_total") or 0),
        "diff_coverage": float(diff_report.get("coverage") or 0.0),
    }
