"""跟踪回放工作区，清理已结束或中断的回放。"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import shutil
import stat
import time
import uuid
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from pathlib import Path

from . import config, fsutil

DEFAULT_ROOT = Path(config.JUDGE_WORK_ROOT).parent / "judge-replays"
FAILURE_LIMIT = max(0, config.REPLAY_FAILURE_LIMIT_MIB) * 1024**2
DAY = 86400
INDEX = ".replay-retention"
MARKER = ".finished-replay"
RUNNING = ".running-replay"
RECORDS = ".replay-records"
RECORD_FILES = ("judge_agent.log", "analysis.json", "metadata.json")
logger = logging.getLogger(__name__)


@contextmanager
def _locked(index: Path):
    # 同时运行的回放与定时清理只在登记、清理时互斥，模型判读仍并行。
    with (index / "retention.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            if lock.tell() == 0:
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def _redirect(path: Path) -> bool:
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)() or path.is_mount()


def child(root: Path, name: str) -> Path:
    if not name or name in {".", "..", INDEX} or Path(name).name != name:
        raise ValueError("回放目录名无效")
    path = root / name
    if path.is_symlink() or (path.exists() and _redirect(path)):
        raise ValueError("回放目录不能重定向")
    return path


def destination(root: Path, name: str) -> Path:
    path = child(root, name)
    try:
        path.mkdir(parents=True)
    except FileExistsError:
        path = root / (name + "-" + uuid.uuid4().hex[:12])
        path.mkdir()
    return path


def _write(path: Path, payload: dict) -> None:
    tmp = path.with_name(uuid.uuid4().hex + ".tmp")
    try:
        with tmp.open("x", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, allow_nan=False)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _prepare_index(root: Path) -> Path:
    index = root / INDEX
    for directory in (index, index / "active", index / "objects"):
        directory.mkdir(mode=0o700, exist_ok=True)
        if _redirect(directory):
            raise ValueError("回放管理目录不能重定向")
    return index


@contextmanager
def tracking(dest: Path, group: dict, *, root: Path | None = None):
    """写原文前锁住登记文件。进程中断后系统自动解锁，清理器按失败回放处理。"""
    dest = dest.absolute()
    root = (root or dest.parent).absolute()
    rel = dest.relative_to(root)
    if not rel.parts or INDEX in rel.parts or ".." in rel.parts or dest.resolve() != dest:
        raise ValueError("回放目录越界")
    reserved = dest.stat() if dest.is_dir() and not any(dest.iterdir()) else None
    index = _prepare_index(root)
    run_id = uuid.uuid4().hex
    pointer = index / "active" / (run_id + ".json")
    with ExitStack() as stack:
        def track(path: Path) -> None:
            path = path.absolute()
            if path.parent != dest.parent or path.resolve() != path or _redirect(path):
                raise ValueError("回放临时目录越界")
            info = path.stat()
            summary = {"source": group["target"], "old": group["old"], "new": group["new"],
                       "finished": time.time(), "success": False, "score": {}}
            entry = {"path": rel.as_posix(), "staging": path.name,
                     "identity": [info.st_dev, info.st_ino], "summary": summary}
            if reserved is not None:
                entry["reserved"] = [reserved.st_dev, reserved.st_ino]
            with _locked(index):
                if (path / RUNNING).exists():
                    raise FileExistsError("回放工作区正在使用或等待清理")
                _write(pointer, entry)
                handle = stack.enter_context(pointer.open("rb"))
                if not fsutil.try_lock(handle):
                    raise RuntimeError("无法锁定回放记录")
                _write(path / RUNNING, {"id": run_id})

        try:
            yield track
        finally:
            stack.close()
            with suppress(OSError, ValueError):
                if reserved is not None and dest.is_dir() and os.path.samestat(dest.stat(), reserved):
                    dest.rmdir()
            with suppress(OSError, ValueError):
                with _locked(index):
                    if pointer.exists() and _workspace(root, pointer) is None:
                        pointer.unlink()


def finished(workdir: Path, root: Path) -> bool:
    work = workdir.absolute()
    try:
        run_id = _read(work / MARKER)["id"]
        if not isinstance(run_id, str) or uuid.UUID(hex=run_id).hex != run_id:
            return False
        base = root.absolute()
        return _workspace(base, base / INDEX / "active" / (run_id + ".json")) == work
    except (KeyError, ValueError, OSError):
        return False


def resume(workdir: Path) -> None:
    """重新判读前让工作区退出清理队列，并分离已共享的静态文件。"""
    work = workdir.absolute()
    marker = work / MARKER
    if not marker.is_file():
        return
    index = next((base / INDEX for base in work.parents if (base / INDEX).is_dir()), None)
    if index is None or index.resolve() != index or work.resolve() != work:
        raise ValueError("找不到回放对应的管理目录")
    with _locked(index):
        run_id = _read(marker)["id"]
        if uuid.UUID(hex=run_id).hex != run_id:
            raise ValueError("回放标记无效")
        pointer = index / "active" / (run_id + ".json")
        if _workspace(index.parent, pointer) != work:
            raise ValueError("回放目录与记录不一致")
        for path in work.rglob("*"):
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink == 1:
                continue
            temp = path.with_name(".resume-" + uuid.uuid4().hex)
            try:
                with path.open("rb") as src, temp.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
                temp.replace(path)
            finally:
                temp.unlink(missing_ok=True)
        marker.unlink()
        pointer.unlink()


def _deduplicate(work: Path, objects: Path) -> None:
    # 只链接已结束回放的静态副本；判读时的可写文件和原始证据不参与。
    for path in work.rglob("*"):
        rel = path.relative_to(work)
        if rel.parts[0] not in {"old", "new", "derived"} and rel.as_posix() not in {
            "full.diff", "manifest.diff", "derived.diff", "tools/q.py",
        }:
            continue
        try:
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                    not info.st_size or path.resolve() != path):
                continue
            digest = _digest(path)
            blob = objects / digest
            if os.name == "posix":
                if os.geteuid() == 0:
                    os.chown(path, 0, -1, follow_symlinks=False)
                path.chmod(info.st_mode & 0o555)
            try:
                os.link(path, blob)
            except FileExistsError:
                if (blob.is_symlink() or not blob.is_file() or blob.stat().st_size != info.st_size
                        or _digest(blob) != digest):
                    continue
                temp = path.with_name(".link-" + uuid.uuid4().hex)
                os.link(blob, temp)
                try:
                    temp.replace(path)
                finally:
                    temp.unlink(missing_ok=True)
        except OSError:
            continue


def finish(workdir: Path, *, source: str, old: str, new: str, success: bool,
           score: dict, now: float | None = None, root: Path | None = None,
           built_only: bool = False) -> Path:
    work = Path(workdir).absolute()
    root = Path(root or work.parent).absolute()
    rel = work.relative_to(root)
    if (not rel.parts or INDEX in rel.parts or ".." in rel.parts or not work.is_dir()
            or work.resolve() != work or _redirect(work)):
        raise ValueError("回放目录必须是输出根下的独立真实目录")
    index = _prepare_index(root)
    run_id = uuid.uuid4().hex
    info = work.stat()
    record = index / (run_id + ".json")
    metrics = {k: v for k, v in score.items() if k in {
        "level", "reference_level", "qcheck", "hit", "missed", "expected",
        "false_positive", "evidence", "score", "wall_seconds", "answer_written",
        "turns", "tool_calls", "tool_errors", "input", "output", "cache_read", "cost",
    } and type(v) in (int, float, bool)}
    summary = {"source": source, "old": old, "new": new, "success": success,
               "built_only": built_only,
               "finished": time.time() if now is None else now, "score": metrics}
    for key in ("cases_sha256", "group", "variant", "requested_model"):
        if isinstance(score.get(key), str) and score[key]:
            summary[key] = score[key]
    with _locked(index):
        _write(index / "active" / record.name, {
            "path": rel.as_posix(), "identity": [info.st_dev, info.st_ino], "summary": summary,
        })
        _write(work / MARKER, {"id": run_id})
        (work / RUNNING).unlink(missing_ok=True)
        _write(record, summary)
        if not built_only:
            _deduplicate(work, index / "objects")
    return record


def register(workdir: Path, group: dict, result: dict, *, root: Path | None = None,
             built_only: bool = False) -> None:
    root = root or workdir.parent
    check = result.get("qcheck")
    score = dict(result)
    if group.get("tag"):
        score.setdefault("group", group["tag"])
    for key in ("turns", "tool_calls", "tool_errors", "input", "output", "cache_read", "cost"):
        value = (result.get("judge_agent") or result.get("stats") or {}).get(key)
        if type(value) in (int, float):
            score[key] = value
    if isinstance(check, dict):
        score["qcheck"] = bool(check.get("ok"))
    success = built_only or (not result.get("error") and bool(result.get("answer_written"))
                             and score.get("qcheck") is not False)
    finish(workdir, root=root, source=group["target"], old=group["old"], new=group["new"],
           success=success, score=score, built_only=built_only)
    maintain(root)


def _read(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise ValueError("回放索引缺失")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("回放索引格式错误")
    return value


def _workspace(root: Path, pointer: Path) -> Path | None:
    entry = _read(pointer)
    rel = Path(entry["path"])
    if not rel.parts or rel.anchor or ".." in rel.parts or INDEX in rel.parts:
        raise ValueError("回放索引越界")
    work = root / rel
    paths = [work]
    marker = MARKER
    if "staging" in entry:
        marker = RUNNING
        paths.append(child(work.parent, entry["staging"]))
    for path in paths:
        if not path.is_dir() or path.resolve() != path or _redirect(path):
            continue
        info = path.stat()
        if [info.st_dev, info.st_ino] != entry["identity"]:
            continue
        if (path / marker).is_file() and _read(path / marker).get("id") == pointer.stem:
            return path
    return None


def _sizes(work: Path) -> dict:
    sizes = {}
    for path in work.rglob("*"):
        info = path.lstat()
        if stat.S_ISREG(info.st_mode) and path.name not in (MARKER, RUNNING):
            sizes[info.st_dev, info.st_ino] = info.st_size
    return sizes


def _remove_workspace(work: Path) -> None:
    # 删除中断时保留完成标记，下一轮仍能核对身份并继续清理。
    for item in work.iterdir():
        if item.name in (MARKER, RUNNING):
            continue
        if item.is_symlink() or not item.is_dir():
            item.unlink()
        elif _redirect(item):
            raise ValueError("回放子目录不能重定向")
        else:
            shutil.rmtree(item)
    (work / MARKER).unlink(missing_ok=True)
    (work / RUNNING).unlink(missing_ok=True)
    work.rmdir()


def _archive_records(work: Path, root: Path, pointer: Path) -> None:
    # 删除前留档判读明细：judge_agent.log 有逐次工具调用和耗时，analysis.json 是答案。
    records = root / RECORDS
    if records.is_symlink() or (records.exists() and _redirect(records)):
        raise ValueError("回放记录目录不能重定向")
    records.mkdir(exist_ok=True)
    target = records / pointer.stem
    if target.is_symlink() or (target.exists() and _redirect(target)):
        raise ValueError("回放记录目录不能重定向")
    target.mkdir(exist_ok=True)
    for name in RECORD_FILES:
        source = work / name
        if source.is_symlink() or not source.is_file():
            continue
        temporary = target / (uuid.uuid4().hex + ".tmp")
        try:
            shutil.copy2(source, temporary)
            temporary.replace(target / name)
        finally:
            temporary.unlink(missing_ok=True)
    shutil.copy2(pointer, target / "record.json")


def prune(root: Path, *, now: float | None = None, failure_limit: int = FAILURE_LIMIT,
          dry_run: bool = True) -> dict:
    root = Path(root).absolute()
    index = root / INDEX
    active = index / "active"
    objects = index / "objects"
    result = {"removed": 0, "errors": 0, "failed_bytes": 0}
    if not active.is_dir():
        return result
    if root.resolve() != root or any(_redirect(p) for p in (index, active, objects)):
        raise ValueError("回放索引目录不能重定向")
    with nullcontext() if dry_run else _locked(index):
        return _prune(root, time.time() if now is None else now, failure_limit, dry_run)


def _prune(root: Path, now: float, failure_limit: int, dry_run: bool) -> dict:
    index = root / INDEX
    active, objects = index / "active", index / "objects"
    result = {"removed": 0, "errors": 0, "failed_bytes": 0}
    expired, failed = [], []
    for pointer in active.glob("*.json"):
        try:
            if uuid.UUID(hex=pointer.stem).hex != pointer.stem:
                continue
            if pointer.is_symlink():
                raise ValueError("回放索引不能重定向")
            with pointer.open("rb") as handle:
                if not fsutil.try_lock(handle):
                    continue
            work = _workspace(root, pointer)
            if work is None:
                if not dry_run:
                    pointer.unlink(missing_ok=True)
                continue
            entry = _read(pointer)
            if not dry_run and "reserved" in entry:
                reserved = root / entry["path"]
                with suppress(OSError):
                    info = reserved.lstat()
                    if [info.st_dev, info.st_ino] == entry["reserved"] and not _redirect(reserved):
                        reserved.rmdir()
            score_file = index / pointer.name
            if score_file.exists():
                record = _read(score_file)
            else:
                record = entry["summary"]
                if not dry_run:
                    _write(score_file, record)
            stamp, success = record["finished"], record["success"]
            if type(success) is not bool or not isinstance(stamp, (int, float)):
                raise ValueError("回放记录无效")
            if now - stamp >= (DAY if success else 7 * DAY):
                expired.append((pointer, work))
            elif not success:
                failed.append((stamp, pointer, work, _sizes(work)))
        except (ValueError, KeyError, TypeError, OSError):
            result["errors"] += 1

    # 按实际文件计费，硬链接只记一次。保留最新的一段失败回放。
    counted = set()
    over = False
    for _, pointer, work, sizes in sorted(failed, reverse=True):
        extra = sum(sizes[key] for key in sizes.keys() - counted)
        if over or result["failed_bytes"] + extra > failure_limit:
            over = True
            expired.append((pointer, work))
            continue
        counted.update(sizes)
        result["failed_bytes"] += extra
    for pointer, work in expired:
        try:
            if not dry_run:
                if _workspace(root, pointer) != work:
                    continue
                _archive_records(work, root, pointer)
                _remove_workspace(work)
                pointer.unlink(missing_ok=True)
            result["removed"] += 1
        except (ValueError, KeyError, TypeError, OSError):
            result["errors"] += 1
    if not dry_run:
        for blob in objects.glob("*"):
            try:
                if (len(blob.name) == 64 and all(c in "0123456789abcdef" for c in blob.name)
                        and blob.is_file() and not blob.is_symlink() and blob.stat().st_nlink == 1):
                    blob.unlink()
            except OSError:
                result["errors"] += 1
    return result


def maintain(root: Path) -> None:
    try:
        result = prune(root, dry_run=False)
        if result["errors"]:
            logger.warning("有 %d 条回放清理记录需要检查", result["errors"])
    except (OSError, ValueError) as exc:
        logger.warning("回放清理未完成：%s", type(exc).__name__)


def discover_roots(base: Path) -> list[Path]:
    base = Path(base).absolute()
    if not base.is_dir():
        return []
    roots: list[Path] = []
    for here, dirs, _ in os.walk(base):
        if INDEX in dirs:
            roots.append(Path(here))
            dirs.remove(INDEX)
    return sorted(roots)


def main() -> int:
    parser = argparse.ArgumentParser(description="回放临时材料清理，默认只预览")
    parser.add_argument("--root", type=Path, default=None,
                        help="只处理指定回放根；默认扫描 PIPELINE_JUDGE_WORK_ROOT 同级的全部回放根")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    roots = [args.root] if args.root is not None else discover_roots(Path(config.JUDGE_WORK_ROOT).parent)
    result = {"removed": 0, "errors": 0, "failed_bytes": 0}
    for root in roots:
        if args.apply and root.exists() and not os.access(root, os.W_OK):
            parser.error("回放根目录不可写，请检查目录权限及清理服务的 ReadWritePaths，"
                         "仅放行实际回放目录")
        try:
            part = prune(root, dry_run=not args.apply)
        except (OSError, ValueError):
            result["errors"] += 1
            continue
        for key in result:
            result[key] += part[key]
    print(json.dumps(result))
    return int(bool(result["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
