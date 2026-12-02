"""大文件证据存储：内容寻址 + 按来源/任务保留 30 版 / 总量 2GB（D39）。

口径（2026-12-01）：
  - 证据根下按 ``<source>/<task_id>/`` 分目录，文件名形如
    ``<ts>-<sha256 前 8 位>-<label>.bin``，同名 ``.json`` 存元数据；
    SQLite 里只记路径，证据内容不落库。
  - 同一目录里已经有相同 sha256 的内容 → 不重复写内容，直接返回已有记录；
    同时把 sidecar 的 created_at 刷成本次保存时间，避免刚返回的路径被 prune
    当成最旧版本删掉（内容寻址不改变「它仍在使用」这个事实）。
  - 每个 (source, task_id) 只留最近 ``keep_versions`` 个版本；全部证据总量不超过
    ``max_bytes``。超出时按 created_at 从旧到新删，``.bin`` 与同名 ``.json`` 一起删。
  - 只删证据根之下的文件：不删目录、不删证据根本身、不碰目录树外的任何东西。

路径安全：
  - source 只允许字母 / 数字 / 下划线 / 连字符；
  - task_id 形如 ``docs.pages`` / ``harness.release``，真实配置里带点，所以额外允许
    ``.``，但仍然拒绝 ``.`` / ``..`` 与路径分隔符；
  - label 里的其它字符统一替换成下划线，且截断到 64 字符。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config

# 证据根。测试直接替换本模块的 ROOT（不要改 config，避免误碰生产路径）。
ROOT = Path(config.EVIDENCE_DIR)

_LABEL_CLEAN_RE = re.compile(r"[^A-Za-z0-9_-]+")
_TS_CLEAN_RE = re.compile(r"[^0-9A-Za-z]+")
_SOURCE_RE = re.compile(r"[A-Za-z0-9_-]+")
_TASK_RE = re.compile(r"[A-Za-z0-9._-]+")
_MAX_LABEL_LEN = 64


def configure(data_dir: str | Path) -> None:
    """把证据根切换到本轮数据目录。

    模块级 ROOT 是 import 时的快照；不切换的话 --data-dir / dry-run 都会写到
    默认生产目录（/var/lib/.../evidence），隔离就失效了。
    """
    global ROOT
    ROOT = Path(data_dir) / config.EVIDENCE_DIRNAME


def _root() -> Path:
    return Path(ROOT)


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="microseconds")


def _parse_timestamp(text: object) -> float | None:
    """把 ISO 文本解析成 epoch 秒；naive 按本机时区解释（与 _now_iso 一致）。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.astimezone()
        return moment.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _set_mtime(path: Path, created_at: str) -> None:
    """把文件 mtime 对齐到逻辑创建时间；sidecar 丢失时 prune 靠它兜底。"""
    stamp = _parse_timestamp(created_at)
    if stamp is None:
        return
    try:
        os.utime(path, (stamp, stamp))
    except (OSError, OverflowError, ValueError):
        pass


# ---------------------------------------------------------------- 路径与元数据


def _safe_source(source: str) -> str:
    if not isinstance(source, str) or not _SOURCE_RE.fullmatch(source):
        raise ValueError(
            f"非法的来源名 {source!r}：只允许字母、数字、下划线、连字符")
    return source


def _safe_task_id(task_id: str) -> str:
    if (not isinstance(task_id, str) or task_id in (".", "..")
            or not _TASK_RE.fullmatch(task_id)):
        raise ValueError(
            f"非法的任务 id {task_id!r}：只允许字母、数字、点、下划线、连字符，"
            "且不能是 . 或 ..")
    return task_id


def _safe_label(label: str) -> str:
    cleaned = _LABEL_CLEAN_RE.sub("_", str(label)).strip("_-")
    cleaned = cleaned[:_MAX_LABEL_LEN].strip("_-")
    return cleaned or "evidence"


def _filename_ts(created_at: str) -> str:
    """把 ISO 时间压成文件名安全的片段，同时尽量保留可排序性。"""
    token = _TS_CLEAN_RE.sub("", created_at)
    return token or "0"


def _label_from_name(bin_path: Path) -> str:
    parts = bin_path.stem.split("-", 2)
    return parts[2] if len(parts) == 3 and parts[2] else "evidence"


def _read_meta(bin_path: Path) -> dict[str, Any]:
    """读同名元数据；缺失 / 坏 JSON / 不是对象都按「没有元数据」处理。"""
    try:
        with open(bin_path.with_suffix(".json"), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _result(
    bin_path: Path, root: Path, *, digest: str, size: int, label: str
) -> dict[str, Any]:
    """save / 去重命中共用的返回结构（CONTEXT 第 4 节契约）。"""
    return {
        "path": bin_path.relative_to(root).as_posix(),
        "sha256": digest,
        "size": size,
        "label": label,
    }


def _write_atomic(path: Path, data: bytes) -> None:
    """先写同目录临时文件再原子替换，避免留下写了一半的证据。

    写入 / 替换失败时清掉临时文件：否则每失败一次就留下一个 prune 统计不到的
    ``.tmp``，反复失败会让证据目录无限增长，D39 的 2GB 上限也管不到它。
    """
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _write_meta(meta_path: Path, payload: dict[str, Any]) -> None:
    _write_atomic(
        meta_path,
        json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8"),
    )


def _refresh_meta(
    bin_path: Path,
    *,
    digest: str,
    size: int,
    created_at: str,
    source: str,
    task_id: str,
) -> str:
    """去重命中时补齐 / 刷新 sidecar，返回最终 label。

    - sidecar 缺失 / 损坏（崩溃遗留的孤儿 bin）：用文件名恢复 label，补齐必需字段；
    - sidecar 正常：保留原 label / source / task_id，把 created_at 刷成本次时间，
      否则 prune 会把刚返回给调用方的旧记录当成最旧版本删掉（D39 保留窗口）。
    """
    payload = dict(_read_meta(bin_path))
    label = payload.get("label")
    if not isinstance(label, str) or not label:
        label = _label_from_name(bin_path)
        payload["label"] = label
    payload["sha256"] = digest
    payload["size"] = size
    payload.setdefault("source", source)
    payload.setdefault("task_id", task_id)
    payload["created_at"] = created_at
    _write_meta(bin_path.with_suffix(".json"), payload)
    _set_mtime(bin_path, created_at)
    return label


def _unique_paths(directory: Path, stem: str) -> tuple[Path, Path]:
    """同一时间戳 + 前 8 位哈希 + label 撞名时加序号，绝不覆盖已有证据。"""
    for index in range(1, 1000):
        suffix = "" if index == 1 else f"-{index}"
        bin_path = directory / f"{stem}{suffix}.bin"
        meta_path = directory / f"{stem}{suffix}.json"
        if not bin_path.exists() and not meta_path.exists():
            return bin_path, meta_path
    raise RuntimeError(f"证据文件名冲突过多：{directory / stem}")


def _find_existing(
    directory: Path,
    digest: str,
    size: int,
    root: Path,
    created_at: str,
    *,
    source: str,
    task_id: str,
) -> dict[str, Any] | None:
    """内容寻址：同目录下已有同 sha256 的证据就不再写一份。

    元数据只能描述证据，不能证明「内容没变」：必须实算文件哈希后再返回，
    否则截断 / 磁盘损坏 / sidecar 与 bin 不一致时会把坏文件当成目标内容
    返回成功（后续 load 拿到与 sha256 不符的字节，属于 D0-1）。
    """
    for bin_path in sorted(directory.glob("*.bin")):
        if not bin_path.is_file() or bin_path.is_symlink():
            continue
        try:
            if bin_path.stat().st_size != size:
                continue
            if _file_digest(bin_path) != digest:
                continue
        except OSError:
            # 候选文件在扫描 / 读取时消失或不可读：跳过，继续找或新写一份。
            continue
        label = _refresh_meta(
            bin_path,
            digest=digest,
            size=size,
            created_at=created_at,
            source=source,
            task_id=task_id,
        )
        return _result(bin_path, root, digest=digest, size=size, label=label)
    return None


# ---------------------------------------------------------------- 对外接口


def save(
    blob: bytes,
    *,
    source: str,
    task_id: str,
    label: str,
    ts: str | None = None,
) -> dict[str, Any]:
    """保存一份证据，返回 ``{"path", "sha256", "size", "label"}``。

    ``path`` 是相对证据根的 POSIX 路径；同一份内容在同一目录下只存一份。
    复用已有内容时不重写 bin，但会把 sidecar 的 created_at 与文件 mtime
    刷成本次保存时间，避免刚返回的路径被 prune 当成最旧版本删掉。
    """
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        raise TypeError("blob 必须是 bytes / bytearray / memoryview")
    data = bytes(blob)
    source_id = _safe_source(source)
    task = _safe_task_id(task_id)
    safe_label = _safe_label(label)
    created_at = str(ts) if ts else _now_iso()
    digest = hashlib.sha256(data).hexdigest()
    size = len(data)

    root = _root()
    directory = root / source_id / task
    # 目录必须是 root 下的真实路径：已有符号链接会让 mkdir(exist_ok=True) 沿用链接，
    # 把证据写到证据根之外；load 会拒绝这种路径，prune 也不会跟随链接去删。
    if (root / source_id).is_symlink() or directory.is_symlink():
        raise ValueError(f"证据目录越界（疑似符号链接）：{directory}")
    directory.mkdir(parents=True, exist_ok=True)
    root_real = root.resolve()
    if directory.resolve() != root_real / source_id / task:
        raise ValueError(f"证据目录越界（疑似符号链接）：{directory}")

    existing = _find_existing(
        directory,
        digest,
        size,
        root,
        created_at,
        source=source_id,
        task_id=task,
    )
    if existing is not None:
        return existing

    stem = f"{_filename_ts(created_at)}-{digest[:8]}-{safe_label}"
    bin_path, meta_path = _unique_paths(directory, stem)
    meta = {
        "sha256": digest,
        "size": size,
        "label": safe_label,
        "source": source_id,
        "task_id": task,
        "created_at": created_at,
    }
    _write_atomic(bin_path, data)
    _set_mtime(bin_path, created_at)
    _write_meta(meta_path, meta)
    return _result(bin_path, root, digest=digest, size=size, label=safe_label)


def load(rel_path: str | Path) -> bytes:
    """按相对路径读回证据；只允许证据根之下，越界一律 ValueError。"""
    root = _root().resolve()
    rel = Path(rel_path)
    if rel.is_absolute():
        raise ValueError(f"证据路径必须是相对路径：{rel_path!r}")
    target = (root / rel).resolve()
    if target == root or not target.is_relative_to(root):
        raise ValueError(f"证据路径越界：{rel_path!r}")
    if not target.is_file():
        raise FileNotFoundError(f"证据不存在：{rel_path!r}")
    return target.read_bytes()


def _oldest_first(item: dict[str, Any]) -> tuple[float, str]:
    """按收集时算好的 (时间, 路径) 排序，保证淘汰结果可复现。"""
    return item["order"]


def _collect_versions(root: Path) -> list[dict[str, Any]]:
    """列出证据根下符合 ``<source>/<task_id>/*.bin`` 布局的版本（不跟随符号链接）。"""
    versions: list[dict[str, Any]] = []
    for bin_path in sorted(root.rglob("*.bin")):
        if bin_path.is_symlink() or not bin_path.is_file():
            continue
        parts = bin_path.relative_to(root).parts
        if (len(parts) != 3
                or not _SOURCE_RE.fullmatch(parts[0])
                or not _TASK_RE.fullmatch(parts[1])):
            # 证据只写在 <source>/<task_id>/<file> 这一层，且两段名字都经过
            # save 的同一套过滤；更深 / 更浅 / 名字非法的文件不是本模块写的，
            # 宁可不动它，也不猜它属于哪个来源。
            continue
        stat = bin_path.stat()
        created_at = _parse_timestamp(_read_meta(bin_path).get("created_at"))
        versions.append({
            "bin": bin_path,
            "source": parts[0],
            "task_id": parts[1],
            "size": stat.st_size,
            # 同一时间戳按路径稳定排序，保证淘汰结果可复现。
            "order": (stat.st_mtime if created_at is None else created_at,
                      str(bin_path)),
        })
    return versions


def prune(
    *,
    keep_versions: int | None = None,
    max_bytes: int | None = None,
) -> dict[str, int]:
    """按 D39 淘汰旧证据，返回 ``{"removed", "kept", "bytes"}``。

    ``removed`` / ``kept`` 数的是版本（一个 ``.bin`` + 同名 ``.json`` 算一个），
    ``bytes`` 是淘汰后剩余证据内容的字节数（不含元数据）。
    """
    keep = config.EVIDENCE_KEEP_VERSIONS if keep_versions is None else int(keep_versions)
    limit = config.EVIDENCE_MAX_BYTES if max_bytes is None else int(max_bytes)
    keep = max(0, keep)
    limit = max(0, limit)

    root = _root()
    root.mkdir(parents=True, exist_ok=True)
    versions = _collect_versions(root)
    doomed: set[Path] = set()

    # 1) 每个 (source, task_id) 分组只留最近 keep 个版本。
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in versions:
        groups.setdefault((item["source"], item["task_id"]), []).append(item)
    for items in groups.values():
        items.sort(key=_oldest_first)
        excess = len(items) - keep
        if excess > 0:
            doomed.update(item["bin"] for item in items[:excess])

    # 2) 全部证据总量超限时，继续从最旧的开始删。
    remaining = [item for item in versions if item["bin"] not in doomed]
    total = sum(int(item["size"]) for item in remaining)
    kept = len(remaining)
    remaining.sort(key=_oldest_first)
    for item in remaining:
        if total <= limit:
            break
        doomed.add(item["bin"])
        total -= int(item["size"])
        kept -= 1

    for bin_path in sorted(doomed):
        bin_path.unlink(missing_ok=True)
        bin_path.with_suffix(".json").unlink(missing_ok=True)

    return {
        "removed": len(doomed),
        "kept": kept,
        "bytes": total,
    }
