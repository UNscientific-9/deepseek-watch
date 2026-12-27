"""按 git 提交取历史版比对模块，与工作区代码同进程并存、互不干扰。

为什么不切 worktree：两版必须跑在同一份录像、同一个进程里，时间、配置、数据目录
才完全一致。切 worktree 会带出两份 config、两套模块状态，差异来源一下就变多了。

同进程加载靠模块名隔离：历史版以 pipeline.compare__<sha> 注册，它的 from . import x
仍然指向当前工作区的 config / fetch / store —— 这些模块这次没有改，本来就该共用。
"""
from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

COMPARE_PATH = "pipeline/compare.py"
_SAFE = re.compile(r"[^0-9a-zA-Z_]")


class VintageError(RuntimeError):
    pass


def resolve(rev: str, *, repo: Path) -> str:
    result = subprocess.run(["git", "rev-parse", rev], cwd=str(repo),
                            capture_output=True, text=True)
    if result.returncode != 0:
        raise VintageError("取不到提交 " + repr(rev) + "：" + result.stderr.strip()[:300])
    return result.stdout.strip()


def _source(rev: str, *, repo: Path) -> bytes:
    result = subprocess.run(["git", "show", rev + ":" + COMPARE_PATH], cwd=str(repo),
                            capture_output=True)
    if result.returncode != 0:
        raise VintageError("提交 " + rev[:12] + " 里没有 " + COMPARE_PATH)
    return result.stdout


def current() -> ModuleType:
    from pipeline import compare
    return compare


def load(rev: str, *, repo: Path, cache_dir: Path) -> ModuleType:
    """把某个提交里的 compare.py 加载成独立模块；同一提交只落一次盘。"""
    sha = resolve(rev, repo=repo)
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / ("compare-" + sha + ".py")
    if not path.exists() or path.read_bytes() != _source(sha, repo=repo):
        path.write_bytes(_source(sha, repo=repo))
    name = "pipeline.compare__" + _SAFE.sub("_", sha[:16])
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise VintageError("无法加载 " + str(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        sys.modules.pop(name, None)
        raise VintageError("提交 " + sha[:12] + " 的 compare.py 在当前代码上加载失败："
                           + type(exc).__name__ + ": " + str(exc)[:300]) from exc
    if not hasattr(module, "compare_task"):
        raise VintageError("提交 " + sha[:12] + " 的 compare.py 没有 compare_task")
    return module


def label(rev: str, *, repo: Path) -> str:
    return resolve(rev, repo=repo)[:12]
