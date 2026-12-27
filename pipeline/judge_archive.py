"""判读工作区 → 事件包（2026-12-10 口径）。

判读成功后把整个工作区原样存成事件包：old/ new/ full.diff metadata.json
analysis.json judge_agent.log 一份不落，不抽取、不裁剪。事后要回答「模型当时看到了什么、
写了什么」，只有这份包答得出来。

2026-12-10 起不再压成 tar.gz：事件包是一个目录，old/ new/ 里的文件用硬链接指回
证据（内容与 blob 一致时直接连 blob 仓库，否则连工作区那份），磁盘不涨、模型
照常读、证据淘汰也删不掉。压缩和硬链接不能同时成立——压缩包里的文件只能是
复制品——所以这里选了硬链接。

失败的工作区不打包、原样保留（排查现场比省磁盘重要）。

安全边界：
  - 包的目录名由事件 id 的哈希决定（evidence.bundle_name），不含任何用户输入，
    杜绝 ../ 穿越；
  - 存包时跳过符号链接，不把工作区外的东西带进包里；
  - 存放位置默认是证据根下的 bundles/，可以显式指定（测试 / 特殊部署）。
"""

from __future__ import annotations

import logging
import os
import shutil
from datetime import datetime, timedelta
from pathlib import Path

from . import evidence

logger = logging.getLogger(__name__)


def archive_workspace(workdir: Path, *, archive_root: Path | None = None,
                      event_id: str = "") -> Path | None:
    """把整个判读工作区存成事件包，成功返回包路径并删除原目录。

    - workdir 不存在 / 不是目录：记一条日志并返回 None（没有可归档的东西，
      不是错误）；
    - 存包失败（磁盘满、权限等）：异常抛给调用方，原工作区保持原样，排查现场
      不丢；半成品包由 evidence.save_bundle 自己清掉；
    - 存包成功但原目录删不掉：记 warning 并照常返回包路径（包本身有效，残留
      目录下一轮可人工清理，不能反过来把已完成的归档判成失败）。
    """
    workdir = Path(workdir)
    if not workdir.is_dir():
        logger.warning("判读工作区不存在，跳过归档：%s", workdir)
        return None
    stem = str(event_id or workdir.name)
    base = Path(archive_root) if archive_root is not None else evidence.bundles_root()
    info = evidence.save_bundle(stem, workdir, base=base)
    if not info:
        # save_bundle 只在工作区不是目录时返回空；上面已经拦过，走到这里说明
        # 工作区在存的途中没了。按失败处理，让调用方保留现场而不是以为存好了。
        raise FileNotFoundError("判读工作区在归档途中消失：" + str(workdir))
    target = base / evidence.bundle_name(stem)
    try:
        shutil.rmtree(workdir)
    except OSError as exc:
        logger.warning("判读工作区已存成事件包，但删除原目录失败（%s）：%s",
                       type(exc).__name__, workdir)
    logger.info("判读工作区已存成事件包：%s（%s 个文件，硬链接 %s 个，"
                "退回复制 %s 个）", target, info.get("files"),
                info.get("hardlinked"), info.get("copied"))
    return target


def _tree_size(root: Path) -> int:
    total = 0
    for current, _dirnames, filenames in os.walk(root, followlinks=False):
        for name in filenames:
            path = Path(current) / name
            try:
                if path.is_symlink():
                    continue
                total += path.stat().st_size
            except OSError:
                continue
    return total


def prune_failed_workspaces(work_root: Path, *, max_count: int = 200,
                            max_bytes: int = 2 * 1024 * 1024 * 1024) -> int:
    """清理失败判读工作区，保留最近的 max_count 份且总量不超过 max_bytes。

    用户口径（P2-J18）：失败现场要留足回溯材料，但必须有上限，不能无限写满磁盘。
    max_count / max_bytes 传 0 或负数表示关闭对应闸门（与 prune_archives 一致）；
    最新一份永远保留，避免刚结束的失败现场被体积上限删掉（R2-3）。
    """
    root = Path(work_root)
    if not root.is_dir():
        return 0
    count_on = max_count is not None and max_count > 0
    bytes_on = max_bytes is not None and max_bytes > 0
    if not count_on and not bytes_on:
        return 0
    entries: list[tuple[float, Path]] = []
    for child in root.iterdir():
        if not child.name.startswith("judge-") or child.is_symlink() or not child.is_dir():
            continue
        try:
            entries.append((child.stat().st_mtime, child))
        except OSError:
            continue
    entries.sort(key=lambda item: item[0], reverse=True)
    removed = 0
    kept_count = 0
    kept_bytes = 0
    for index, (_mtime, child) in enumerate(entries):
        newest = index == 0
        if not newest and count_on and kept_count >= max_count:
            remove = True
        else:
            size = _tree_size(child) if bytes_on else 0
            if newest or not bytes_on or kept_bytes + size <= max_bytes:
                kept_count += 1
                kept_bytes += size
                remove = False
            else:
                remove = True
        if not remove:
            continue
        try:
            shutil.rmtree(child)
        except OSError as exc:
            logger.warning("清理失败判读工作区失败（%s）：%s", type(exc).__name__, child)
            continue
        removed += 1
    return removed


# ---------------------------------------------------------------- 旧归档清理
#
# 2026-12-10 之前事件包是 <data_dir>/judge-archive/<日期>/<事件 id>.tar.gz。
# 新口径不再产生这类文件，保留策略也已经统一到证据层（evidence.prune_bundles
# 的 180 天 / 200MB），这里只负责把历史上那批 tar.gz 按原口径带走——否则它们
# 永远没人清理。等旧归档全部过期，这一节可以整段删掉。

def _iter_archives(archive_root: Path) -> list[Path]:
    """列出 archive_root 下全部旧格式 .tar.gz（不跟随符号链接目录）。"""
    found: list[Path] = []
    for current, dirnames, filenames in os.walk(archive_root, followlinks=False):
        current_path = Path(current)
        dirnames[:] = sorted(
            name for name in dirnames
            if not (current_path / name).is_symlink())
        for name in filenames:
            path = current_path / name
            if path.suffix != ".gz" or not path.name.endswith(".tar.gz"):
                continue
            if path.is_symlink() or not path.is_file():
                continue
            found.append(path)
    return found


def _mtime(path: Path, moment: datetime) -> datetime:
    timestamp = path.stat().st_mtime
    if moment.tzinfo is not None:
        return datetime.fromtimestamp(timestamp, tz=moment.tzinfo)
    return datetime.fromtimestamp(timestamp)


def _unlink(path: Path) -> bool:
    try:
        path.unlink()
    except OSError as exc:
        logger.warning("清理旧判读归档失败（%s）：%s", type(exc).__name__, path)
        return False
    return True


def prune_archives(archive_root: Path, *, max_age_days: int = 90,
                   max_count: int = 500,
                   now: datetime | None = None) -> int:
    """按「最近 N 天 或 最多 M 条」清理旧格式 tar.gz 归档，返回删除的文件数。

    只清历史遗留：新事件包（目录 + 硬链接）由 evidence.prune_bundles 按
    180 天 / 200MB 清理，两套口径不要混在一起——混在一起会让包在 90 天就被删。
    max_age_days / max_count 传 0 或负数表示关闭那道闸门（测试 / 特殊部署用）。
    """
    root = Path(archive_root)
    if not root.is_dir():
        return 0
    moment = now or datetime.now()
    cutoff = (moment - timedelta(days=max_age_days)
              if max_age_days and max_age_days > 0 else None)
    removed = 0
    survivors: list[tuple[datetime, Path]] = []
    for path in _iter_archives(root):
        try:
            modified = _mtime(path, moment)
        except OSError:
            continue
        if cutoff is not None and modified < cutoff:
            if _unlink(path):
                removed += 1
        else:
            survivors.append((modified, path))
    if max_count and max_count > 0 and len(survivors) > max_count:
        survivors.sort(key=lambda item: item[0])
        for _modified, path in survivors[:len(survivors) - max_count]:
            if _unlink(path):
                removed += 1
    # 清掉空的日期目录；非空目录 rmdir 会失败，正好跳过。
    for current, _dirnames, _filenames in os.walk(root, topdown=False, followlinks=False):
        current_path = Path(current)
        if current_path == root:
            continue
        try:
            current_path.rmdir()
        except OSError:
            pass
    return removed
