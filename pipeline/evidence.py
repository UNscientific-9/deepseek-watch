"""按来源的版本化证据快照（D39 / 第一 P0 施工口径）。

布局（每个来源独立，互不挤占；一个来源失败不影响其它来源）：

    evidence/<source>/
      2026-12-03T23-00-05/          # 一次「完整全量」的版本，绝不覆盖
        manifest.json               # 版本时间 + 每个文件的 sha256 / 大小 / 相对路径
        files/<task_id>/...         # 该版本的全部文件，逐个存放
      latest.json                   # 指向最近一次完整版本
      candidate-<时间>/              # 全量轮候选（转正或删除）
      pending/<轮次>/files/...       # 轻量变化与全量未转正的已核实观测
    evidence/blobs/<sha前两位>/<sha> # 内容寻址去重仓库；版本文件用硬链接指向它
    evidence/bundles/<事件 id 哈希>/  # 事件包：判读工作目录原样（old/ new/ full.diff ...）

口径（2026-12-03 拍板，见 docs/第一P0-证据留存-施工口径.md）：
  - 轻量轮只比对，发现变化才把变化文件写进 pending/<轮次>/，不碰历史快照；
  - 全量轮先写 candidate-<时间>/，整轮结束后按来源判定：
      * 不完整但清单核验通过 → 移入 pending，不覆盖最近完整快照；
      * 不可提交的候选按引用保留供判读取件，不作为后续比对基线；
      * 文件集合一致 + 所有 sha256 相同 → 候选删除，只留老快照；
      * 有任何不同 → 候选转正为新版本，老版本继续保留；
  - 淘汰只在该来源内部：先按「最近 30 个完整版本」保底，再按来源额度从最旧
    版本整版删除；latest.json 指向的最新完整快照永远保留；单一版本本身超过
    来源额度的极端场景不处理（见 docs/review.md）。
  - 淘汰后统一清理没有任何现存证据引用的 blob（blob 跨来源共用，不能按来源
    单独删）；版本目录里的文件是硬链接，删版本不会误删仍被引用的内容。
  - 版本名与 pending 轮次名都用 YYYY-MM-DDTHH-MM-SS（可由时间串可靠排序），
    同秒多轮则以数字后缀排序（-10 在 -9 之后）。
  - 事件包（2026-12-10 拍板）存的是**判读工作目录原样**，不是抽取后的信号清单：
    判读成功后工作区会被删掉，事后要回答「模型当时看到了什么、写了什么」，只有
    原文答得出来；抽成清单再存等于把模型看到的东西先降级再留档。
  - 事件包里的 old/ new/ 用硬链接指回证据（内容与 blob 一致时直接连 blob），所以
    磁盘不涨；证据淘汰只删自己那个目录项，链接数还在，包里的数据删不掉。

路径安全：
  - source 只允许字母 / 数字 / 下划线 / 连字符；
  - 版本目录名必须是严格的时间戳格式，别的目录一律不认、不动；
  - 相对路径拒绝绝对路径、盘符、. / ..；非法字符替换成下划线并追加原串哈希，
    避免 a:b 与 a_b 撞成同一个文件。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from . import config, fsutil, jsonio, store
from .store import now_iso

logger = logging.getLogger(__name__)

# 证据根。测试直接替换本模块的 ROOT（不要改 config，避免误碰生产路径）。
ROOT = Path(config.EVIDENCE_DIR)

_SOURCE_RE = re.compile(r"[A-Za-z0-9_-]+")
_HEX_RE = re.compile(r"[0-9a-f]{64}")
_VERSION_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2})(?:-(\d+))?$")
_CANDIDATE_PREFIX = "candidate-"
_BAD_PATH_CHARS_RE = re.compile(r'[<>:"|?*\x00-\x1f]')
_MAX_SEGMENT_LEN = 120
_FILES_DIRNAME = "files"
_PENDING_DIRNAME = "pending"
_MANIFEST_NAME = "manifest.json"
_LATEST_NAME = "latest.json"
# 事件包（判读工作目录原样）：不属于任何来源，直接放证据根下。
_BUNDLES_DIRNAME = "bundles"
_BUNDLE_META_NAME = "bundle.json"
_BACKUP_DIRNAME = "backups"
_BACKUP_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_STALE_CANDIDATE_SECONDS = 24 * 3600
# 内容寻址的去重仓库：同一份字节只存一份，版本目录里的文件用硬链接指过来。
# 链接失败（跨设备 / 文件系统不支持）时退回普通拷贝，正确性不受影响。
_BLOBS_DIRNAME = "blobs"


class _PathConflict(FileExistsError):
    """同轮次目录里同一路径已有不同内容。"""


def configure(data_dir: str | Path) -> None:
    """把证据根切换到本轮数据目录。

    模块级 ROOT 是 import 时的快照；不切换的话 --data-dir / dry-run 都会写到
    默认生产目录（/var/lib/.../evidence），隔离就失效了。
    """
    global ROOT
    ROOT = config.data_paths(data_dir).evidence


def root() -> Path:
    return Path(ROOT)


def _safe_source(source: object) -> str:
    if not isinstance(source, str) or not _SOURCE_RE.fullmatch(source):
        raise ValueError(
            f"非法的来源名 {source!r}：只允许字母、数字、下划线、连字符")
    return source


def _safe_segment(part: str, original: str) -> str:
    safe = _BAD_PATH_CHARS_RE.sub("_", part).strip(" .")
    if not safe:
        raise ValueError(f"非法的证据路径片段 {original!r}")
    if len(safe) > _MAX_SEGMENT_LEN:
        safe = safe[:_MAX_SEGMENT_LEN]
    if safe != part:
        # 替换过字符：追加原串哈希，避免 a:b 与 a_b 同名互相覆盖。
        safe = safe + "-" + hashlib.sha256(original.encode("utf-8")).hexdigest()[:8]
    return safe


def _safe_rel(rel_path: object) -> str:
    """把调用方给的相对路径规整成安全的 POSIX 相对路径。"""
    text = str(rel_path or "").strip().replace("\\", "/")
    if not text:
        raise ValueError("证据相对路径不能为空")
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        raise ValueError(f"证据路径必须是相对路径：{rel_path!r}")
    parts: list[str] = []
    for raw in text.split("/"):
        if raw in ("", "."):
            continue
        if raw == "..":
            raise ValueError(f"证据路径不能包含 ..：{rel_path!r}")
        parts.append(_safe_segment(raw, raw))
    if not parts:
        raise ValueError(f"证据路径非法：{rel_path!r}")
    return "/".join(parts)


def _stamp(cycle_at: object) -> str:
    """把轮次时间压成目录名安全的 2026-12-03T23-00-05（可字典序排序）。"""
    raw = str(cycle_at or "").strip()
    moment = store.parse_iso(raw) if raw else None
    if moment is None:
        moment = datetime.now(timezone.utc).astimezone()
    elif moment.tzinfo is not None:
        moment = moment.astimezone()
    return moment.strftime("%Y-%m-%dT%H-%M-%S")


# 原子写只有一份实现（fsutil）。这里保留同名别名：证据写盘与 compare 都按
# evidence.write_atomic 调用，改名会牵动一串调用点。
write_atomic = fsutil.write_atomic


def _json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")


def _sha256_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


# ---------------------------------------------------------------- 目录


def source_dir(source: object) -> Path:
    return root() / _safe_source(source)


def round_sort_key(name: str) -> tuple[str, int]:
    """同秒的后缀是数字序号；按字符串排序会把 -10 放在 -2 前。"""
    match = _VERSION_RE.fullmatch(name)
    return (match[1], int(match[2] or 1)) if match else (name, 1)


def _round_dirs(root: Path) -> list[str]:
    """版本和增量共用轮次名校验、目录筛选和同秒顺序。"""
    if not root.is_dir():
        return []
    names = (entry.name for entry in root.iterdir() if _VERSION_RE.fullmatch(entry.name)
             and not entry.is_symlink() and entry.is_dir())
    return sorted(names, key=round_sort_key)


def _version_dirs(sd: Path) -> list[str]:
    return [name for name in _round_dirs(sd) if (sd / name / _MANIFEST_NAME).is_file()]


def versions(source: object) -> list[str]:
    return _version_dirs(source_dir(source))


def pending_rounds(source: object, after: str = "", before: str = "") -> list[str]:
    """pending/ 下按时间升序的轮次名；可限定 (after, before) 开区间。

    轻量轮的文件写进 pending/<轮次>/files，它不是完整版本，只是「这一轮变了哪些
    文件」。判读一条新事件时，要把 base 之后、当前轮之前的 pending 依次叠到完整
    版本上，才等于「上一轮结束时」的旧版内容（否则会重复计算前面轻量轮报过的变化）。
    """
    names = _round_dirs(source_dir(source) / _PENDING_DIRNAME)
    lower, upper = round_sort_key(after), round_sort_key(before)
    return [name for name in names if (not after or round_sort_key(name) > lower)
            and (not before or round_sort_key(name) < upper)]


def _snapshot_metadata(path: Path) -> dict[str, Any]:
    """缺失或格式坏了沿用兜底；暂时没权限读，不能擅自选择另一个版本。"""
    try:
        return jsonio.parse_json_object(path.read_text(encoding="utf-8")) or {}
    except (FileNotFoundError, UnicodeError):
        return {}


def latest_version(source: object) -> str:
    """latest.json 指向的版本；记录坏了就退回最新的完整版本目录。"""
    sd = source_dir(source)
    record = _snapshot_metadata(sd / _LATEST_NAME)
    name = str(record.get("version") or "").strip()
    if name and _VERSION_RE.fullmatch(name) and (sd / name / _MANIFEST_NAME).is_file():
        return name
    names = _version_dirs(sd)
    return names[-1] if names else ""


def read_manifest(source: object, version: str | None = None) -> dict[str, Any]:
    """读某个版本的 manifest；不传版本时读 latest。"""
    sd = source_dir(source)
    name = str(version or "").strip() or latest_version(source)
    if not name:
        return {}
    if not _VERSION_RE.fullmatch(name):
        raise ValueError(f"非法的证据版本名 {name!r}")
    return _snapshot_metadata(sd / name / _MANIFEST_NAME)


def read_file(source: object, rel_path: object, version: str | None = None) -> bytes:
    """按相对路径读回证据；只允许证据根之下，越界一律 ValueError。"""
    sd = source_dir(source)
    name = str(version or "").strip() or latest_version(source)
    if not name or not _VERSION_RE.fullmatch(name):
        raise FileNotFoundError(f"来源 {source!r} 还没有完整版本")
    base = (sd / name / _FILES_DIRNAME).resolve()
    target = (sd / name / _FILES_DIRNAME / _safe_rel(rel_path)).resolve()
    if target == base or not target.is_relative_to(base):
        raise ValueError(f"证据路径越界：{rel_path!r}")
    if not target.is_file():
        raise FileNotFoundError(f"证据不存在：{rel_path!r}")
    return target.read_bytes()


# ---------------------------------------------------------------- 写入


def _blob_path(digest: str) -> Path:
    return root() / _BLOBS_DIRNAME / digest[:2] / digest


def read_blob(digest: str) -> bytes:
    """按可信 SHA 读取本地原件，调用方仍需校验实际字节。"""
    if not _HEX_RE.fullmatch(digest):
        raise ValueError("无效的原件 SHA-256")
    return _blob_path(digest).read_bytes()


def _ensure_blob(payload: bytes, digest: str) -> Path:
    """复用已核实的 blob；读失败时保留原件并让本轮重试，不当作内容损坏。"""
    path = _blob_path(digest)
    if (path.is_file() and not path.is_symlink()
            and path.stat().st_size == len(payload)
            and _sha256_file(path) == digest):
        return path
    write_atomic(path, payload)
    return path


def _link_or_copy(target: Path, blob: Path, payload: bytes) -> None:
    """版本目录里的文件优先硬链接到 blob；不支持硬链接时退回拷贝。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        if target.exists():
            target.unlink()
        os.link(blob, target)
    except OSError:
        # 跨设备 / Windows 权限 / 文件系统不支持：仍然写一份完整拷贝。
        write_atomic(target, payload)


def _staging_dir(parent: Path) -> Path:
    parent.mkdir(parents=True, exist_ok=True)
    for index in range(1000):
        path = parent / f".stage-{os.getpid()}-{index}"
        try:
            path.mkdir()
            return path
        except FileExistsError:
            continue
    raise RuntimeError(f"无法创建证据暂存目录：{parent}")


def _place_new_file(src: Path, dest: Path, payload: bytes) -> None:
    try:
        os.link(src, dest)
        return
    except FileExistsError:
        raise
    except OSError:
        pass
    created = False
    try:
        with open(dest, "xb") as handle:
            created = True
            handle.write(payload)
    except Exception:
        if created:
            try:
                dest.unlink()
            except OSError:
                pass
        raise


def _ensure_dir(path: Path, created: list[Path]) -> None:
    missing: list[Path] = []
    current = path
    while not current.exists() and not current.is_symlink():
        missing.append(current)
        parent = current.parent
        if parent == current:
            break
        current = parent
    if current.is_symlink() or not current.is_dir():
        raise FileExistsError(f"证据目录被占用：{current}")
    for directory in reversed(missing):
        try:
            directory.mkdir()
        except FileExistsError:
            if directory.is_symlink() or not directory.is_dir():
                raise
            continue
        created.append(directory)


def _publish_files(base_dir: Path, stage: Path,
                   items: list[tuple[str, bytes, str]]) -> None:
    base_dir.parent.mkdir(parents=True, exist_ok=True)
    if base_dir.is_symlink() or (base_dir.exists() and not base_dir.is_dir()):
        raise FileExistsError(f"证据目录被占用：{base_dir}")
    if not base_dir.exists():
        try:
            os.rename(stage, base_dir)
            return
        except OSError:
            if base_dir.is_symlink() or (base_dir.exists() and not base_dir.is_dir()):
                raise
            base_dir.mkdir(parents=True, exist_ok=True)
    if base_dir.is_symlink() or not base_dir.is_dir():
        raise FileExistsError(f"证据目录被占用：{base_dir}")

    stage_files = stage / _FILES_DIRNAME
    files_dir = base_dir / _FILES_DIRNAME
    if files_dir.is_symlink():
        raise FileExistsError(f"证据目录被占用：{files_dir}")
    to_create: list[tuple[Path, Path, bytes]] = []
    for rel, payload, digest in items:
        current = files_dir
        for part in Path(rel).parts[:-1]:
            current = current / part
            if current.is_symlink():
                raise FileExistsError(f"证据路径被占用：{rel}")
        dest = files_dir / rel
        if dest.is_symlink():
            raise FileExistsError(f"证据路径被占用：{rel}")
        if dest.exists():
            if not dest.is_file():
                raise FileExistsError(f"证据路径被占用：{rel}")
            if dest.stat().st_size != len(payload) or _sha256_file(dest) != digest:
                raise _PathConflict(f"证据路径已存在且内容不同：{rel}")
            continue
        to_create.append((stage_files / rel, dest, payload))

    created_files: list[Path] = []
    created_dirs: list[Path] = []
    try:
        for src, dest, payload in to_create:
            _ensure_dir(dest.parent, created_dirs)
            _place_new_file(src, dest, payload)
            created_files.append(dest)
    except Exception:
        for path in reversed(created_files):
            try:
                path.unlink()
            except OSError:
                pass
        for path in reversed(created_dirs):
            try:
                path.rmdir()
            except OSError:
                pass
        raise


def _write_files(base_dir: Path, files: Iterable[tuple[str, bytes]], *,
                 stage_parent: Path | None = None) -> dict[str, Any]:
    by_rel: dict[str, bytes] = {}
    for rel_path, data in files:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("证据内容必须是 bytes / bytearray / memoryview")
        rel = _safe_rel(rel_path)
        payload = bytes(data)
        if by_rel.setdefault(rel, payload) != payload:
            raise ValueError(f"同批证据路径对应不同内容：{rel}")
    items = [(rel, body, hashlib.sha256(body).hexdigest()) for rel, body in by_rel.items()]
    total = sum(len(payload) for _rel, payload, _digest in items)
    stage = _staging_dir(stage_parent or base_dir.parent)
    try:
        stage_files = stage / _FILES_DIRNAME
        stage_files.mkdir(parents=True, exist_ok=True)
        for rel, payload, digest in items:
            blob = _ensure_blob(payload, digest)
            _link_or_copy(stage_files / rel, blob, payload)
        _publish_files(base_dir, stage, items)
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)
    return {"written": len(items), "bytes": total, "dir": str(base_dir),
            "files": [{"path": rel, "sha256": digest, "size": len(payload)}
                      for rel, payload, digest in items]}


def _stage_pending_dir(sd: Path, source_id: str, name: str,
                       files: Iterable[tuple[str, bytes]]) -> dict[str, Any]:
    target = sd / _PENDING_DIRNAME / name
    result = _write_files(target, files, stage_parent=sd)
    result["source"] = source_id
    result["round"] = target.name
    return result


def stage_pending(source: object, cycle_at: object,
                  files: Iterable[tuple[str, bytes]]) -> dict[str, Any]:
    """轻量轮：把「本轮发生变化」的文件写进 pending/<轮次>/。

    只写增量，不碰任何历史完整快照。同一轮里同一来源的多个任务共用同一个
    pending 目录，按任务 id 分子目录，所以后到的任务不会覆盖先到的。
    """
    sd = source_dir(source)
    return _stage_pending_dir(sd, _safe_source(source), _stamp(cycle_at), files)


def stage_pending_unique(source: object, cycle_at: object,
                         files: Iterable[tuple[str, bytes]]) -> dict[str, Any]:
    """轻量轮写盘；同秒同路径已有不同内容时换独立轮次，保留已有证据。"""
    sd = source_dir(source)
    source_id = _safe_source(source)
    stamp = _stamp(cycle_at)
    payload_items = list(files)
    for name in _round_names(stamp):
        if os.path.lexists(sd / name) or os.path.lexists(sd / (_CANDIDATE_PREFIX + name)):
            continue
        try:
            return _stage_pending_dir(sd, source_id, name, payload_items)
        except _PathConflict:
            continue
    raise FileExistsError(f"证据轮次冲突过多：{stamp}")


def _round_names(stamp: str):
    yield stamp
    for index in range(2, 1000):
        yield f"{stamp}-{index}"


def _occupied(sd: Path, name: str) -> bool:
    return os.path.lexists(sd / name) or os.path.lexists(sd / _PENDING_DIRNAME / name)


def candidate_dir(source: object, cycle_at: object) -> Path:
    sd = source_dir(source)
    for name in _round_names(_stamp(cycle_at)):
        target = sd / (_CANDIDATE_PREFIX + name)
        if os.path.lexists(target) or not _occupied(sd, name):
            return target
    raise FileExistsError("全量候选轮次冲突过多")


def stage_candidate(source: object, cycle_at: object,
                    files: Iterable[tuple[str, bytes]]) -> dict[str, Any]:
    """全量轮：把本轮抓到的文件写进该来源的候选目录（整轮结束后再判定）。"""
    sd = source_dir(source)
    target = candidate_dir(source, cycle_at)
    result = _write_files(target, files, stage_parent=sd)
    result["source"] = _safe_source(source)
    result["candidate"] = target.name
    result["round"] = target.name.removeprefix(_CANDIDATE_PREFIX)
    return result


# ---------------------------------------------------------------- 候选判定


def iter_files(root: Path) -> Iterable[Path]:
    """扫描失败要传给调用方，不能像 rglob 一样静默略过无权限读取的子目录。"""
    if root.is_symlink():
        raise OSError(f"证据快照目录是符号链接：{root}")
    with os.scandir(root) as entries:
        for item in entries:
            if item.is_dir(follow_symlinks=False):
                yield from iter_files(Path(item.path))
            elif item.is_file(follow_symlinks=False):
                yield Path(item.path)
            else:
                raise OSError(f"证据快照包含非普通文件：{item.path}")


def _manifest_files(files_root: Path) -> dict[str, dict[str, Any]]:
    """全量转正时重新读取原件，不能只信写入时的哈希。"""
    return {path.relative_to(files_root).as_posix():
            {"sha256": _sha256_file(path), "size": path.stat().st_size}
            for path in iter_files(files_root)}


def _tree_file_totals(path: Path) -> tuple[int, int]:
    """按路径数普通文件和逻辑字节；硬链接各算一项，符号链接不计。"""
    if os.name == "posix":
        try:
            todo = [path]
            files = total = 0
            while todo:
                with os.scandir(todo.pop()) as entries:
                    for entry in entries:
                        if entry.is_dir(follow_symlinks=False):
                            todo.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            info = entry.stat(follow_symlinks=False)
                            if stat.S_ISREG(info.st_mode):
                                files += 1
                                total += info.st_size
            return files, total
        except OSError:
            # 扫描中抖动时重走原 pathlib 口径（也沿用各 Python 对不可读子树的处理）。
            pass
    files = total = 0
    for entry in path.rglob("*"):
        try:
            if not entry.is_file() or entry.is_symlink():
                continue
            total += entry.stat().st_size
        except OSError:
            continue
        files += 1
    return files, total


def _dir_bytes(path: Path) -> int:
    return _tree_file_totals(path)[1] if path.is_dir() else 0


def _version_bytes(version_dir: Path) -> int:
    """版本目录字节数：汇总 manifest 里记的文件大小，避免每轮对整棵树逐文件 stat。

    manifest 只覆盖 files/ 下的文件；额外加上 manifest.json 自身，口径与
    _dir_bytes 一致。manifest 缺失 / 损坏时退回全树统计。
    """
    manifest = jsonio.read_json_object(version_dir / _MANIFEST_NAME, {})
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(files, dict):
        return _dir_bytes(version_dir)
    total = sum(int(item.get("size") or 0) for item in files.values()
                if isinstance(item, dict))
    try:
        total += (version_dir / _MANIFEST_NAME).stat().st_size
    except OSError:
        pass
    return total


def _unique_version_name(sd: Path, stamp: str) -> str:
    for name in _round_names(stamp):
        if not _occupied(sd, name):
            return name
    raise FileExistsError(f"版本名冲突过多：{sd / stamp}")


def _write_latest(sd: Path, manifest: dict[str, Any]) -> None:
    record = {
        "source": manifest.get("source"),
        "version": manifest.get("version"),
        "updated_at": now_iso(),
        "file_count": int(manifest.get("file_count") or 0),
        "bytes": int(manifest.get("bytes") or 0),
    }
    write_atomic(sd / _LATEST_NAME, _json_bytes(record))


def referenced_names(conn: object) -> tuple[set[str], set[str]]:
    """仍未判读或仍有缺件待恢复的事件还引用着的证据名：(轮次, 版本)。

    清理 pending / 候选目录时只比「内容有没有被新版本覆盖」，淘汰版本时只比
    「够不够老」，都不看谁还在读：目录一删，事件登记的 evidence_refs 就指向空，
    判读取不到材料，重试到上限成死信——变化永远不上站，且没有告警能区分
    「材料被清理」和「模型失败」。所以清理前先把「还有人要读的」挑出来跳过。

    判读死信不算保护对象：重试已经用尽、等人工处理，再留着只会把来源额度占满；
    例外是记了 evidence_gaps 的待补证 / 部分待核实事件——原件是恢复重判的唯一依据，
    在缺件恢复前不能被淘汰掉。
    轮次名转正后就是版本目录名，所以它同时进 versions。
    """
    rounds: set[str] = set()
    versions: set[str] = set()
    if conn is None:
        return rounds, versions
    gap_ids = set(store.evidence_gap_ids(conn))
    # 查不到引用不能解释成「无人引用」；由上层跳过本轮清理。
    for event in store.list_unjudged(conn, queue=True):
        if event["attempts"] < config.JUDGE_MAX_ATTEMPTS or event["id"] in gap_ids:
            _protect_event_refs(event, rounds, versions)
        gap_ids.discard(event["id"])
    for event_id in sorted(gap_ids):
        event = store.get_event(conn, event_id)
        if event is not None:
            _protect_event_refs(event, rounds, versions)
    return rounds, versions


def prior_pending_rounds(refs: dict) -> list[str]:
    """旧版还依赖基线到本次事件首轮之间的增量原文。"""
    source = str(refs.get("source") or "")
    base = str(refs.get("base_version") or "")
    rounds = refs.get("rounds")
    first = str(rounds[0] if isinstance(rounds, list) and rounds else refs.get("round") or "")
    if not base or not first or not _SOURCE_RE.fullmatch(source):
        return []
    return pending_rounds(source, after=base, before=first)


def _protect_event_refs(event: dict, rounds: set[str], versions: set[str]) -> None:
    refs = jsonio.parse_json_object(event.get("evidence_json"), {})
    for key in ("round", "rounds"):
        value = refs.get(key)
        for name in (value if isinstance(value, list) else [value]):
            text = str(name or "").strip()
            if text:
                rounds.add(text)
                versions.add(text)
    base = str(refs.get("base_version") or "").strip()
    if base:
        versions.add(base)
        rounds.update(prior_pending_rounds(refs))


def referenced_rounds(conn: object) -> set[str]:
    """未判读事件还要读的轮次（pending/<轮次> / candidate-<轮次>）。"""
    return referenced_names(conn)[0]


def referenced_versions(conn: object) -> set[str]:
    """未判读事件还要读的版本（base_version + 轮次转正后的版本目录）。"""
    return referenced_names(conn)[1]


def _cleanup_pending(sd: Path, version: str,
                     manifest_files: dict[str, dict[str, Any]],
                     keep_rounds: set[str] | None = None) -> int:
    """候选转正后清掉「确实已经被新版本覆盖」的 pending。

    只按目录名比较是不够的：pending 里可能有新版本里没有的文件（站点在轻量轮
    和全量轮之间把它删了 / 改名了），按名字删掉就等于把唯一一份原件丢了，而
    事件里还写着「当时这个文件是这样」。所以逐个文件比 sha256：整份 pending
    都能在新版本的同一路径找到同内容才删；内容寻址的重复文件本身不额外占用正文空间。

    keep_rounds 是仍有未判读事件要读的轮次：内容虽然已被新版本覆盖，但事件
    正指着这个目录，删掉就是永久死信（见 referenced_rounds）。
    """
    pending_root = sd / _PENDING_DIRNAME
    removed = 0
    if not pending_root.is_dir():
        return 0
    keep = keep_rounds or set()
    latest = round_sort_key(version)
    for name in pending_rounds(sd.name):
        if round_sort_key(name) > latest:
            break
        if name in keep:
            continue
        entry = pending_root / name
        root = entry / _FILES_DIRNAME
        if not root.is_dir():
            continue
        if all(_sha256_file(path) == manifest_files.get(
                path.relative_to(root).as_posix(), {}).get("sha256") for path in iter_files(root)):
            shutil.rmtree(entry)
            removed += 1
    return removed


def _repair_old_files(root: Path, candidate: Path, current: dict,
                      expected: dict) -> None:
    """修复旧版本指针下的坏/缺原件，不改其清单与版本；只有同 SHA 才能写回。"""
    if current.keys() - expected.keys():
        return
    for rel, item in expected.items():
        if current.get(rel) == item:
            continue
        raw = (candidate / rel).read_bytes()
        if len(raw) != item["size"] or hashlib.sha256(raw).hexdigest() != item["sha256"]:
            raise OSError("候选原件在检查后发生变化")
        dest = root / rel
        _ensure_dir(dest.parent, [])
        write_atomic(dest, raw)


def finalize_source(source: object, cycle_at: object, *, complete: bool,
                    keep_incomplete: bool = False,
                    keep_rounds: set[str] | None = None,
                    expected_files: dict[str, dict[str, Any]] | None = None,
                    cleanup: bool = True) -> dict[str, Any]:
    """管线有本轮期望清单：先验原件，不完整的已核实观测只归入增量。

    带校验清单的观测归为 pending；无可提交清单且已有引用时保留候选，
    仍可按轮次查证，但这份未提交的候选不进入任何后续比对基线。

    keep_rounds 是仍有未判读事件要读的轮次（见 referenced_rounds）：转正会顺手
    清掉「内容已被新版本覆盖」的 pending，但这些轮次必须留着。
    """
    source_id = _safe_source(source)
    sd = source_dir(source_id)
    cand = candidate_dir(source_id, cycle_at)
    if not cand.is_dir():
        return {"status": "missing", "source": source_id}
    name = cand.name.removeprefix(_CANDIDATE_PREFIX)
    observed = expected_files is not None
    if not complete and not observed:
        if not cleanup or keep_incomplete or name in (keep_rounds or ()):
            return {"status": "incomplete_kept", "source": source_id}
        shutil.rmtree(cand, ignore_errors=True)
        return {"status": "incomplete", "source": source_id}
    files = _manifest_files(cand / _FILES_DIRNAME)
    if observed and files != expected_files:
        missing, extra = expected_files.keys() - files.keys(), files.keys() - expected_files.keys()
        wrong = {rel for rel in files.keys() & expected_files.keys()
                 if files[rel] != expected_files[rel]}
        return {"status": "mismatch", "source": source_id,
                "missing": len(missing), "extra": len(extra), "corrupt": len(wrong)}
    if not files:
        if cleanup:
            shutil.rmtree(cand, ignore_errors=True)
        return {"status": "empty", "source": source_id}
    if not complete:
        # 同名原件保留已有引用，也能供下一轮恢复真正的上一版。完整指针不动。
        dest = sd / _PENDING_DIRNAME / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        if os.path.lexists(dest):
            raise FileExistsError("已存在同轮次的增量原件")
        os.rename(cand, dest)
        return {"status": "observed", "source": source_id, "file_count": len(files)}
    latest = latest_version(source_id)
    latest_manifest = read_manifest(source_id, latest) if latest else {}
    latest_files = latest_manifest.get("files") if isinstance(
        latest_manifest.get("files"), dict) else {}
    # 不能只看清单相同：上版原件可能本机丢失或损坏。保留新校验通过的原件。
    latest_healthy = False
    previous_damaged = False
    if latest and latest_files == files and not keep_incomplete and cleanup:
        latest_root = sd / latest / _FILES_DIRNAME
        try:
            old_files = _manifest_files(latest_root)
            latest_healthy = old_files == files
            if not latest_healthy:
                # 历史事件仍指向旧版本：有可信同字节时也恢复旧路径。
                _repair_old_files(latest_root, cand / _FILES_DIRNAME, old_files, files)
        except OSError as exc:
            logger.warning("上一完整快照无法校验或恢复：%s（%s）", source_id, type(exc).__name__)
        previous_damaged = not latest_healthy
    if latest_healthy:
        shutil.rmtree(cand, ignore_errors=True)
        return {"status": "unchanged", "source": source_id, "version": latest,
                "file_count": len(files)}
    version = cand.name.removeprefix(_CANDIDATE_PREFIX)
    if _occupied(sd, version):
        version = _unique_version_name(sd, _stamp(cycle_at))
    manifest = {
        "source": source_id,
        "version": version,
        "created_at": now_iso(),
        "round_at": str(cycle_at or ""),
        "complete": True,
        "file_count": len(files),
        "bytes": sum(int(item.get("size") or 0) for item in files.values()),
        "files": files,
    }
    while True:
        manifest["version"] = version
        write_atomic(cand / _MANIFEST_NAME, _json_bytes(manifest))
        target = sd / version
        try:
            os.replace(cand, target)
            break
        except OSError:
            # 目标在竞态里被占用：换下一个版本名重试；其它失败原样上抛，不留空目录。
            if not (target.exists() or target.is_symlink()):
                raise
            next_version = _unique_version_name(sd, _stamp(cycle_at))
            if next_version == version:
                raise
            version = next_version
    _write_latest(sd, manifest)
    # latest 已提交。清理失败不能再把这次转正判为失败，否则比对基线落后一版。
    try:
        cleared = _cleanup_pending(sd, version, files, keep_rounds) if cleanup else 0
    except OSError as exc:
        cleared = 0
        logger.warning("证据已转正，pending 清理未完成：%s（%s）", source_id, type(exc).__name__)
    return {"status": "promoted", "source": source_id, "version": version,
            "file_count": len(files), "bytes": int(manifest["bytes"]),
            "pending_cleared": cleared, "previous_damaged": previous_damaged}


def finalize_sources(cycle_at: object,
                     complete_by_source: dict[str, bool],
                     keep_incomplete_by_source: dict[str, bool] | None = None,
                     *, conn: object = None,
                     expected_by_source: dict[str, dict[str, dict[str, Any]]] | None = None,
                     ) -> dict[str, dict[str, Any]]:
    """按来源逐个判定候选；一个来源失败不影响其它来源。

    conn 用来查「还有未判读事件要读的轮次」。没有它就只能按内容清 pending，
    会把还没判读的事件材料一起删掉（见 referenced_rounds）。
    """
    keep = keep_incomplete_by_source or {}
    try:
        protect = referenced_rounds(conn)
        cleanup = True
    except (OSError, sqlite3.Error) as exc:
        # 引用保护读失败不等于无人引用；仍可各自转正，先不清历史。
        protect = set()
        cleanup = False
        logger.warning("证据引用暂时不可读，本轮跳过清理：%s", type(exc).__name__)
    results: dict[str, dict[str, Any]] = {}
    for source_id, complete in complete_by_source.items():
        try:
            results[source_id] = finalize_source(
                source_id, cycle_at, complete=bool(complete),
                keep_incomplete=bool(keep.get(source_id)),
                keep_rounds=protect, cleanup=cleanup,
                expected_files=(expected_by_source or {}).get(source_id))
        except Exception as exc:  # noqa: BLE001 - 单来源失败不影响其它来源
            results[source_id] = {"status": "error", "source": source_id,
                                  "error": type(exc).__name__}
    return results


# ---------------------------------------------------------------- 淘汰


def _prune_candidates(sd: Path, keep_rounds: set[str] | None = None) -> list[str]:
    """清掉崩溃留下的过期候选（超过 24 小时仍未转正）。

    仍有未判读事件引用的候选不删：候选目录里的原件就是那些事件的判读材料，
    删掉等于把事件打成死信（见 referenced_rounds）。
    """
    keep = keep_rounds or set()
    removed: list[str] = []
    for entry in sd.iterdir():
        if not entry.is_dir() or entry.is_symlink():
            continue
        if not entry.name.startswith(_CANDIDATE_PREFIX):
            continue
        if entry.name[len(_CANDIDATE_PREFIX):] in keep:
            continue
        try:
            age = datetime.now().timestamp() - entry.stat().st_mtime
        except OSError:
            continue
        if age >= _STALE_CANDIDATE_SECONDS:
            shutil.rmtree(entry, ignore_errors=True)
            removed.append(entry.name)
    return removed


def _referenced_blob_hashes() -> set[str]:
    """所有现存证据（版本 / 候选 / pending / 旧目录）引用到的 sha256 集合。"""
    refs: set[str] = set()
    base = root()
    if not base.is_dir():
        return refs
    for sd in base.iterdir():
        if (not sd.is_dir() or sd.is_symlink()
                or sd.name in (_BLOBS_DIRNAME, _BUNDLES_DIRNAME)):
            continue
        for entry in sd.iterdir():
            if not entry.is_dir() or entry.is_symlink():
                continue
            files = None
            if entry.name != _PENDING_DIRNAME and not entry.name.startswith(_CANDIDATE_PREFIX):
                files = _snapshot_metadata(entry / _MANIFEST_NAME).get("files")
            if isinstance(files, dict):
                refs.update(str(item["sha256"]) for item in files.values()
                            if isinstance(item, dict) and item.get("sha256"))
            else:
                # pending、候选或损坏的清单都要扫原件；无法核实时中止本轮 blob 淘汰。
                refs.update(_sha256_file(path) for path in iter_files(entry))
    return refs


def prune_blobs() -> dict[str, Any]:
    """删除没有任何现存证据引用的 blob；只由 prune_all 在淘汰后调用。"""
    base = root() / _BLOBS_DIRNAME
    if not base.is_dir():
        return {"removed": 0, "bytes": 0}
    refs = _referenced_blob_hashes()
    removed = 0
    freed = 0
    directories: list[Path] = []
    # 一次遍历同时收「要删的文件」和「待清理的目录」：blob 树是去重后的全量
    # 历史（几千个文件），整棵树走两遍纯属重复。
    for path in sorted(base.rglob("*")):
        if path.is_dir():
            directories.append(path)
            continue
        if not path.is_file() or path.is_symlink() or path.name in refs:
            continue
        try:
            freed += path.stat().st_size
        except OSError:
            pass
        try:
            path.unlink()
            removed += 1
        except OSError:
            pass
    # 文件删完再自底向上删空目录（非空的 rmdir 会失败，直接忽略）。
    for path in sorted(directories, key=lambda p: len(p.parts), reverse=True):
        try:
            path.rmdir()
        except OSError:
            pass
    return {"removed": removed, "bytes": freed}


def prune_source(source: object, *, keep_versions: int | None = None,
                 quota: int | None = None,
                 keep_rounds: set[str] | None = None,
                 protected_versions: set[str] | None = None) -> dict[str, Any]:
    """在该来源内部淘汰旧证据：先保最近 N 版，再按来源额度整版删最旧。

    keep_rounds / protected_versions 是「还有未判读事件要读」的轮次与版本
    （见 referenced_names）：淘汰宁可少删一版，也不能把判读材料删掉。
    """
    source_id = _safe_source(source)
    sd = source_dir(source_id)
    keep = config.EVIDENCE_KEEP_VERSIONS if keep_versions is None else int(keep_versions)
    limit = (config.EVIDENCE_SOURCE_QUOTAS.get(source_id, 0)
             if quota is None else int(quota))
    keep = max(1, keep)
    limit = max(0, limit)
    protect = protected_versions or set()
    protected_rounds = keep_rounds or set()
    if not sd.is_dir():
        return {"source": source_id, "removed_versions": 0, "removed": 0,
                "kept": 0, "bytes": 0}
    removed_candidates = _prune_candidates(sd, keep_rounds)
    latest = latest_version(source_id)
    names = _version_dirs(sd)
    doomed: set[str] = set()
    # 1) 版本数上限：从最旧开始删，latest 永不参与。
    excess = len(names) - keep
    if excess > 0:
        for name in names:
            if excess <= 0:
                break
            if name == latest:
                continue
            if name in protect:
                continue
            doomed.add(name)
            excess -= 1
    remaining = [name for name in names if name not in doomed]
    sizes = {name: _version_bytes(sd / name) for name in remaining}
    pending_root = sd / _PENDING_DIRNAME
    # 保留下来的 pending（新版本里没有这份文件，见 _cleanup_pending）不能永远留着：
    # 比「最老的保留版本」还旧就已经超出留存窗口，按名字（时间戳）删掉，避免
    # 它们一直占着来源额度、把正常版本挤掉。
    # 还有未判读事件要读的轮次不删：判读死信已在 referenced_names 里排除，
    # 留下来的都是还会再试的，删掉就是永久死信。
    oldest_kept = remaining[0] if remaining else ""
    if oldest_kept:
        for name in pending_rounds(source_id, before=oldest_kept):
            if name not in protected_rounds:
                shutil.rmtree(pending_root / name, ignore_errors=True)
    pending_bytes = 0
    if pending_root.is_dir():
        for entry in pending_root.iterdir():
            if entry.is_dir() and not entry.is_symlink():
                pending_bytes += _dir_bytes(entry)
    total = sum(sizes.values()) + pending_bytes
    # 2) 来源额度：从最旧版本整版删，latest 与「唯一剩余版本」永远保留。
    while limit and total > limit and len(remaining) > 1:
        victim = next((name for name in remaining
                       if name != latest and name not in protect), "")
        if not victim:
            break
        removed = sizes.pop(victim, 0)
        remaining.remove(victim)
        doomed.add(victim)
        total -= removed
    for name in sorted(doomed):
        shutil.rmtree(sd / name, ignore_errors=True)
    return {
        "source": source_id,
        "removed_versions": len(doomed),
        "removed_candidates": removed_candidates,
        "kept": len(remaining),
        "bytes": total,
        "latest": latest,
    }


def prune_all(*, keep_versions: int | None = None,
              keep_rounds: set[str] | None = None,
              protected_versions: set[str] | None = None) -> dict[str, dict[str, Any]]:
    """遍历所有来源做淘汰；证据根不存在时直接返回空结果。"""
    base = root()
    if not base.is_dir():
        return {}
    known = list(config.SOURCE_ORDER)
    for entry in base.iterdir():
        if (entry.is_dir() and not entry.is_symlink()
                and entry.name not in (_BLOBS_DIRNAME, _BUNDLES_DIRNAME)
                and _SOURCE_RE.fullmatch(entry.name)):
            if entry.name not in known:
                known.append(entry.name)
    results: dict[str, dict[str, Any]] = {}
    for source_id in known:
        try:
            results[source_id] = prune_source(
                source_id, keep_versions=keep_versions, keep_rounds=keep_rounds,
                protected_versions=protected_versions)
        except Exception as exc:  # noqa: BLE001 - 单来源淘汰失败不影响其它来源
            results[source_id] = {"source": source_id, "error": type(exc).__name__}
    try:
        results[_BLOBS_DIRNAME] = prune_blobs()
    except Exception as exc:  # noqa: BLE001 - 去重仓库清理失败不影响淘汰结果
        results[_BLOBS_DIRNAME] = {"error": type(exc).__name__}
    return results

# ---------------------------------------------------------------- 证据备份快照

def backup_root() -> Path:
    """备份快照根：<数据目录>/backups/evidence/（与 evidence/ 平级，不参与淘汰）。

    故意放在 evidence/ 外面：prune_all / prune_blobs 只遍历证据根下的来源目录，
    备份目录一旦混进去会被当成来源删掉。
    """
    return root().parent / _BACKUP_DIRNAME / "evidence"


def _backup_days() -> list[str]:
    base = backup_root()
    if not base.is_dir():
        return []
    return sorted(entry.name for entry in base.iterdir()
                  if entry.is_dir() and not entry.is_symlink()
                  and _BACKUP_DAY_RE.fullmatch(entry.name))


def snapshot(*, keep_days: int | None = None) -> dict[str, Any]:
    """给证据目录拍一份「硬链接快照」，一天一份，按天数保留。

    为什么用硬链接而不是打包：证据文件写一次就不再改（blob 内容寻址 + 原子写 +
    版本目录用硬链接指过去），所以快照几乎不占空间（只多目录项），1400 个文件
    拍一次不到一秒。被淘汰 / 误删的原件因为快照里还有硬链接引用，数据不会真的
    消失，保留期内随时能翻回来。

    同一天重复调用直接跳过：一轮 5 分钟，不能每轮都重建一份。
    """
    days = int(keep_days if keep_days is not None
               else config.EVIDENCE_BACKUP_KEEP_DAYS)
    src = root()
    if not src.is_dir():
        return {"status": "skipped", "reason": "证据目录不存在"}
    day = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d")
    dest = backup_root() / day
    if dest.is_dir():
        return {"status": "exists", "day": day}
    files = 0
    linked = 0
    total = 0
    try:
        dest.mkdir(parents=True, exist_ok=True)
        for path in sorted(src.rglob("*")):
            rel = path.relative_to(src)
            target = dest / rel
            if path.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not path.is_file() or path.is_symlink():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(path, target)
                linked += 1
            except OSError:
                # 跨设备 / 文件系统不支持硬链接：退回普通拷贝，正确性不受影响。
                shutil.copy2(path, target)
            files += 1
            try:
                total += target.stat().st_size
            except OSError:
                pass
        write_atomic(dest / "BACKUP.json", _json_bytes({
            "day": day,
            "created_at": now_iso(),
            "source": str(src),
            "files": files,
            "hardlinked": linked,
            "bytes": total,
        }))
    except Exception as exc:  # noqa: BLE001 - 拍一半的快照不能留下
        shutil.rmtree(dest, ignore_errors=True)
        return {"status": "error", "error": type(exc).__name__}
    removed = 0
    if days > 0:
        deadline = datetime.now(timezone.utc).astimezone() - timedelta(days=days)
        cutoff = deadline.strftime("%Y-%m-%d")
        for name in _backup_days():
            if name >= cutoff:
                continue
            shutil.rmtree(backup_root() / name, ignore_errors=True)
            removed += 1
    return {"status": "created", "day": day, "files": files, "bytes": total,
            "hardlinked": linked, "removed_days": removed}

# ---------------------------------------------------------------- 事件包

def bundles_root() -> Path:
    return root() / _BUNDLES_DIRNAME


def bundle_name(event_id: object) -> str:
    """事件包的目录名：只由事件 id 决定（同一条事件重复存也是同一个包）。

    用 id 的哈希而不是 id 本身：事件 id 里有冒号 / 斜杠，直接当文件名要清洗，
    清洗后又有撞名风险（a:b 与 a_b）。哈希后零清洗、零撞名。
    """
    digest = hashlib.sha256(str(event_id or "").encode("utf-8")).hexdigest()
    return digest[:20]


def bundle_rel(event_id: object) -> str:
    """事件包在证据根下的相对路径（写指针用，不需要文件真的存在）。"""
    return _BUNDLES_DIRNAME + "/" + bundle_name(event_id)


def bundle_path(event_id: object) -> Path:
    return root() / _BUNDLES_DIRNAME / bundle_name(event_id)


def _bundle_link_source(path: Path, digest: str) -> Path:
    blob = _blob_path(digest)
    try:
        if (blob.is_file() and not blob.is_symlink() and blob.stat().st_size == path.stat().st_size
                and _sha256_file(blob) == digest):
            return blob
    except OSError:
        pass
    return path


def _bundle_link(src: Path, dest: Path, *, stats: dict[str, int]) -> None:
    """把 src 落成 dest 的硬链接；连不上就退回复制（跨设备 / 文件系统不支持）。

    硬链接是这次改造的全部意义：同一份字节只存一份。跨设备（工作区在 /home、
    证据在 /var）连不上时退回普通拷贝，正确性不受影响，但要留一条日志——退回
    拷贝意味着这个包开始真的占磁盘了，不该悄无声息。
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dest)
    except OSError as exc:
        logger.warning("事件包硬链接失败，退回复制（%s）：%s -> %s",
                       type(exc).__name__, src, dest)
        shutil.copy2(src, dest)
        stats["copied"] = stats.get("copied", 0) + 1
        return
    stats["hardlinked"] = stats.get("hardlinked", 0) + 1


def _remove_bundle(path: Path) -> bool:
    """删掉一个事件包（目录或旧格式单文件）；删不掉返回 False。"""
    try:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    except OSError:
        return False
    return True


def save_bundle(event_id: object, workdir: object, *,
                base: Path | None = None) -> dict[str, Any]:
    """把判读工作目录原样存成事件包（2026-12-10 口径）。

    为什么原样存：判读成功后工作区会被删掉，事后要回答「模型当时到底看到了什么、
    写了什么」，只能靠这份包。抽成信号清单再存是错的——那已经是原文的降级副本，
    模型读过的 old/ new/ full.diff 反而没了。

    old/ new/ derived 包内重复文件按 SHA256 复用：blob 优先，没有 blob 时后续
    同内容路径共享包内首个 dest；普通文件仍直接硬链接已结束的工作区原件。

    先写同级临时目录、全部成功后再换成正式名字：中途失败只留一个待清理的临时
    目录，绝不出现「半个事件包」被当成完整留档。
    base 只给测试 / 特殊部署改存放位置用，默认证据根下的 bundles/。
    工作区不存在返回空字典（没有可存的东西，不是错误）；写盘失败照常抛出。
    """
    workdir = Path(workdir)
    if not workdir.is_dir():
        return {}
    base_dir = Path(base) if base is not None else bundles_root()
    target = base_dir / bundle_name(event_id)
    staging = base_dir / ("." + target.name + ".build-" + str(os.getpid())
                          + "-" + str(int(datetime.now(timezone.utc).timestamp() * 1e6)))
    stats: dict[str, int] = {"files": 0, "hardlinked": 0, "copied": 0, "bytes": 0}
    seen: dict[str, Path] = {}
    try:
        staging.mkdir(parents=True, exist_ok=True)
        for path in sorted(workdir.rglob("*")):
            rel = path.relative_to(workdir)
            dest = staging / rel
            if path.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            # 符号链接可能指向工作区外：入包就等于把外面的东西带进来，一律跳过。
            if not path.is_file() or path.is_symlink():
                continue
            source = path
            if rel.parts[0] in ("old", "new", "derived"):
                try:
                    digest = _sha256_file(path)
                except OSError as exc:
                    logger.warning("事件包无法计算摘要，按原件归档（%s）", type(exc).__name__)
                else:
                    source = seen.get(digest) or _bundle_link_source(path, digest)
                    seen.setdefault(digest, dest)
            _bundle_link(source, dest, stats=stats)
            stats["files"] += 1
            try:
                stats["bytes"] += path.stat().st_size
            except OSError:
                pass
        write_atomic(staging / _BUNDLE_META_NAME, _json_bytes({
            "event_id": str(event_id or ""),
            "created_at": now_iso(),
            # 记工作区路径只为排查时能对上号，包本身不依赖它（工作区马上会被删）。
            "workdir": str(workdir),
            "files": stats["files"],
            "hardlinked": stats["hardlinked"],
            "copied": stats["copied"],
            "bytes": stats["bytes"],
        }))
        if target.exists():
            # 同一条事件重判（合并轮次）会再存一次：旧包整份换掉，不留两代并存。
            _remove_bundle(target)
        staging.rename(target)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return {"path": bundle_rel(event_id), "files": stats["files"],
            "hardlinked": stats["hardlinked"], "copied": stats["copied"],
            "bytes": stats["bytes"]}


def _bundle_bytes(path: Path) -> int:
    """包的内容体积（所有文件大小之和）。

    刻意按「内容体积」而不是「实际新增磁盘」算：硬链接部分其实不占新空间，但每日
    备份快照也会把包里的文件连一份，链接关系每天在变；拿它当淘汰依据会让上限今天
    生效、明天失效。沿用原来那套「按体积 + 按天数」的口径，行为才可预测。
    """
    return _tree_file_totals(path)[1]


def bundle_info(event_id: object) -> dict[str, Any]:
    """事件包的概况（只读）：在不在、几个文件、建包时多少是硬链接、内容体积多大。

    链接数读建包时写下的 bundle.json，不是现场再数一遍 nlink：工作区删掉之后包里
    的文件就只剩自己一个链接（nlink 回落到 1），现场数只会数出 0，看不出当时到底
    零成本还是退回了复制。
    """
    path = bundle_path(event_id)
    out: dict[str, Any] = {"exists": False, "path": bundle_rel(event_id),
                           "files": 0, "hardlinked": 0, "copied": 0,
                           "bytes": 0, "created_at": ""}
    if not path.is_dir():
        return out
    files, total = _tree_file_totals(path)
    meta = jsonio.read_json_object(path / _BUNDLE_META_NAME, {})
    meta = meta if isinstance(meta, dict) else {}
    out.update({
        "exists": True,
        "files": files,
        "bytes": total,
        # 链接数只认建包时记下的：现场再数一遍 nlink 只会数出 0（工作区已经删了）。
        "hardlinked": int(meta.get("hardlinked") or 0),
        "copied": int(meta.get("copied") or 0),
        "created_at": str(meta.get("created_at") or ""),
    })
    return out


def _prune_bundle_staging(base: Path) -> None:
    """清掉崩溃留下的半成品包目录（超过 24 小时还没换成正式名字）。"""
    if not base.is_dir():
        return
    for entry in base.iterdir():
        if not entry.is_dir() or not entry.name.startswith("."):
            continue
        try:
            age = datetime.now().timestamp() - entry.stat().st_mtime
        except OSError:
            continue
        if age >= _STALE_CANDIDATE_SECONDS:
            shutil.rmtree(entry, ignore_errors=True)


def _bundle_entries() -> list[tuple[float, Path, int]]:
    """所有事件包（目录）+ 旧格式单文件，带修改时间与内容体积。"""
    base = bundles_root()
    if not base.is_dir():
        return []
    out: list[tuple[float, Path, int]] = []
    for entry in base.iterdir():
        if entry.is_symlink() or entry.name.startswith("."):
            continue
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        if entry.is_dir():
            out.append((mtime, entry, _bundle_bytes(entry)))
        elif entry.is_file() and entry.name.endswith(".json.gz"):
            # 旧格式（抽取后的信号清单）不再产生，但已经存在的要能被同一条保留
            # 策略带走，否则它们会永远占着磁盘。
            out.append((mtime, entry, entry.stat().st_size))
    return out


def prune_bundles(*, max_bytes: int | None = None,
                  max_age_days: int | None = None) -> dict[str, Any]:
    """按「总量上限 + 保留天数」清理事件包，从最旧的开始删。

    两道闸门同时生效：总量超了删最旧，时间超了也删。默认值来自 config，
    测试可以直接传参。任何异常都吞掉并返回 error，不影响本轮其它清理。
    """
    limit = int(max_bytes if max_bytes is not None else config.BUNDLE_MAX_BYTES)
    days = int(max_age_days if max_age_days is not None
               else config.BUNDLE_RETENTION_DAYS)
    try:
        _prune_bundle_staging(bundles_root())
        items = _bundle_entries()
    except Exception as exc:  # noqa: BLE001
        return {"removed": 0, "bytes": 0, "error": type(exc).__name__}
    if not items:
        return {"removed": 0, "bytes": 0, "kept": 0}
    deadline = None
    if days > 0:
        deadline = datetime.now(timezone.utc).timestamp() - days * 86400
    stamped = sorted(items)
    total = sum(size for _mtime, _path, size in stamped)
    removed = 0
    freed = 0
    for mtime, path, size in stamped:
        too_old = deadline is not None and mtime < deadline
        if not too_old and total <= limit:
            break
        if not _remove_bundle(path):
            continue
        removed += 1
        freed += size
        total -= size
    return {"removed": removed, "bytes": freed, "kept": len(stamped) - removed}


def resolve_ref(ref: object) -> list[dict[str, Any]]:
    """事件里登记的证据指针 → 这些原件现在还能不能读到。

    指针只记「来源 / 轮次目录名 / 相对路径 / sha256」，不记绝对路径（换机器、
    换数据目录都还能解析）。版本被淘汰后文件会消失，但 blob 是内容寻址的：
    只要这份内容还被任何版本引用就还在，所以最后一档回落到 blob。
    只读，不删除、不修复。
    """
    if not isinstance(ref, dict):
        return []
    source = str(ref.get("source") or "")
    round_name = str(ref.get("round") or "")
    stage = str(ref.get("stage") or "")
    files = ref.get("files") if isinstance(ref.get("files"), list) else []
    out: list[dict[str, Any]] = []
    base = root()
    for item in files:
        if not isinstance(item, dict):
            continue
        rel = str(item.get("path") or "")
        digest = str(item.get("sha256") or "")
        candidates: list[Path] = []
        if source and round_name and rel:
            sd = base / _safe_source(source)
            # 全量轮转正后的版本目录 / 轻量轮的 pending / 还没转正的候选，三档都试。
            candidates.append(sd / round_name / _FILES_DIRNAME / _safe_rel(rel))
            candidates.append(sd / _PENDING_DIRNAME / round_name / _FILES_DIRNAME
                              / _safe_rel(rel))
            candidates.append(sd / (_CANDIDATE_PREFIX + round_name) / _FILES_DIRNAME
                              / _safe_rel(rel))
        if len(digest) == 64 and _HEX_RE.fullmatch(digest):
            candidates.append(_blob_path(digest))
        found = ""
        for path in candidates:
            # 硬链接 / 同内容：存在即命中，不再复算 sha（几千个文件时很贵）。
            try:
                if path.is_file():
                    found = str(path)
                    break
            except OSError:
                continue
        out.append({"path": rel, "sha256": digest, "stage": stage,
                    "found": found})
    return out
