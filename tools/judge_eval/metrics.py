"""判读评测的轻量过程指标与输入指纹。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
from pathlib import Path
from typing import Any

from pipeline import jsonio, judge_script_usage

LARGE_OUTPUT_BYTES = 30 * 1024
NAVIGATION_NAME = "导航.md"

_MATERIAL_DIRS = ("old", "new", "derived")
_MATERIAL_FILES = ("full.diff", "derived.diff", "manifest.diff", "index.md", "unpaired.txt")
_Q_SUBCOMMANDS = frozenset({
    "digest", "get", "range", "lines", "diffgrep", "stat", "scan", "hunks",
    "strings", "find", "trace", "ctx", "usages", "quote", "guide", "check",
    "linediff", "linecmp", "tokdiff", "verify-review", "window", "groups", "jsondiff", "align",
})
_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def empty_process_metrics() -> dict[str, Any]:
    return {
        **judge_script_usage.empty_usage(),
        "bash_commands": 0,
        "bash_repeated": 0,
        "q_calls_total": 0,
        "q_subcommands": {},
        "head_sed_calls": 0,
        "q_head_sed_calls": 0,
        "tool_output_bytes": 0,
        "tool_large_outputs": 0,
    }


def _basename(token: str) -> str:
    return token.replace("\\", "/").rsplit("/", 1)[-1]


def _shell_segments(command: str) -> list[list[str]]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = "#"
    segments: list[list[str]] = []
    current: list[str] = []
    try:
        for token in lexer:
            if token and all(char in ";&|()\n" for char in token):
                if current:
                    segments.append(current)
                    current = []
            else:
                current.append(token)
    except ValueError:
        return []
    if current:
        segments.append(current)
    return segments


def _classify_command(command: str) -> tuple[dict[str, int], int, bool]:
    q_counts: dict[str, int] = {}
    head_sed = 0
    q_seen = False
    for segment in _shell_segments(command):
        executable = ""
        for token in segment:
            if not _ENV_ASSIGNMENT.match(token):
                executable = _basename(token)
                break
        if executable in {"head", "sed"}:
            head_sed += 1
        for index, token in enumerate(segment):
            if _basename(token) != "q.py":
                continue
            q_seen = True
            candidate = segment[index + 1] if index + 1 < len(segment) else ""
            subcommand = candidate if candidate in _Q_SUBCOMMANDS else "other"
            q_counts[subcommand] = q_counts.get(subcommand, 0) + 1
    return q_counts, head_sed, bool(q_seen and head_sed)


def _text_bytes(value: Any) -> int:
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    if isinstance(value, list):
        return sum(_text_bytes(item) for item in value)
    if isinstance(value, dict):
        return _text_bytes(value.get("text"))
    return 0


def stream_pi_process(path: str | Path) -> dict[str, Any]:
    """流式统计 judge_agent.log，只保留固定计数、已知子命令名和命令哈希。"""
    stats = empty_process_metrics()
    seen_commands: set[bytes] = set()
    try:
        stream = Path(path).open("r", encoding="utf-8", errors="replace")
    except OSError:
        return stats

    with stream:
        for item in jsonio.iter_json_lines(stream):
            kind = item.get("type")
            if kind == "tool_execution_start":
                judge_script_usage.record_usage(stats, item)
                if item.get("toolName") != "bash":
                    continue
                stats["bash_commands"] += 1
                args = item.get("args")
                command = args.get("command") if isinstance(args, dict) else None
                if not isinstance(command, str) or not command.strip():
                    continue
                command = command.strip()
                digest = hashlib.sha256(command.encode("utf-8")).digest()
                if digest in seen_commands:
                    stats["bash_repeated"] += 1
                else:
                    seen_commands.add(digest)
                q_counts, head_sed, q_clip = _classify_command(command)
                for name, count in q_counts.items():
                    stats["q_subcommands"][name] = stats["q_subcommands"].get(name, 0) + count
                    stats["q_calls_total"] += count
                stats["head_sed_calls"] += head_sed
                if q_clip:
                    stats["q_head_sed_calls"] += 1
            elif kind == "tool_execution_end":
                result = item.get("result")
                content = result.get("content") if isinstance(result, dict) else None
                size = _text_bytes(content)
                stats["tool_output_bytes"] += size
                if size >= LARGE_OUTPUT_BYTES:
                    stats["tool_large_outputs"] += 1
    return stats


def _hash_stream(hasher: Any, path: Path) -> None:
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)


def _hash_file(hasher: Any, path: Path, label: str) -> None:
    hasher.update(label.encode("utf-8"))
    if path.is_symlink():
        hasher.update(b"L:" + os.readlink(path).encode("utf-8", errors="replace"))
    else:
        _hash_stream(hasher, path)
    hasher.update(b"\0")


def _hash_tree(hasher: Any, root: Path, marker: str) -> None:
    hasher.update(marker.encode("utf-8"))
    if not root.is_dir():
        hasher.update(b"missing\0")
        return
    files = sorted(
        (path for path in root.rglob("*") if path.is_file() or path.is_symlink()),
        key=lambda path: path.relative_to(root).as_posix(),
    )
    for path in files:
        rel = path.relative_to(root).as_posix()
        _hash_file(hasher, path, f"F:{rel}\0")


def _file_sha256(path: Path) -> str:
    if not path.is_file() and not path.is_symlink():
        return ""
    hasher = hashlib.sha256()
    _hash_file(hasher, path, "")
    return hasher.hexdigest()


def _tools_sha256(workdir: Path) -> str:
    root = workdir / "tools"
    if not root.is_dir():
        return ""
    hasher = hashlib.sha256()
    _hash_tree(hasher, root, "tools\0")
    return hasher.hexdigest()


def _stable_json_bytes(path: Path) -> bytes:
    raw = path.read_bytes()
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return raw
    if isinstance(payload, dict):
        payload = {key: value for key, value in payload.items() if key != "generated_at"}
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _materials_sha256(workdir: Path) -> str:
    hasher = hashlib.sha256()
    for dirname in _MATERIAL_DIRS:
        _hash_tree(hasher, workdir / dirname, f"D:{dirname}\0")
    for filename in _MATERIAL_FILES:
        path = workdir / filename
        label = f"M:{filename}\0"
        if path.is_file() or path.is_symlink():
            _hash_file(hasher, path, label)
        else:
            hasher.update((label + "missing\0").encode("utf-8"))
    metadata = workdir / "metadata.json"
    if metadata.is_file() or metadata.is_symlink():
        hasher.update(b"M:metadata.json\0")
        if metadata.is_symlink():
            hasher.update(b"L:" + os.readlink(metadata).encode("utf-8", errors="replace"))
        else:
            hasher.update(_stable_json_bytes(metadata))
        hasher.update(b"\0")
    else:
        hasher.update(b"M:metadata.json\0missing\0")
    return hasher.hexdigest()


def fingerprint_inputs(workdir: str | Path, *, task_card: str | None) -> dict[str, str]:
    root = Path(workdir)
    return {
        "tool": _tools_sha256(root),
        "materials": _materials_sha256(root),
        "task_card": hashlib.sha256(task_card.encode("utf-8")).hexdigest() if task_card is not None else "",
        "navigation": _file_sha256(root / NAVIGATION_NAME),
    }
