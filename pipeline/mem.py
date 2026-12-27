"""把已经释放的堆内存还给系统。

CPython 的 pymalloc 只把整块空闲的 arena 交回 malloc，glibc 又默认把空闲堆留在
进程里不还给内核：一轮巡检里几百个响应体和几十万条临时字符串释放之后，RSS 仍
停在高位，看起来像「内存只涨不落」。每跑完一个来源调一次 malloc_trim，峰值 RSS
才等于真实的同时占用（全量轮实测 132MB → 106MB）。

malloc_trim 只有 glibc 有：其他平台（含开发机的 Windows）静默跳过，调用方不必分支。
"""

from __future__ import annotations

import ctypes
import gc
import logging
import sys

logger = logging.getLogger(__name__)

_libc: ctypes.CDLL | None = None
if sys.platform.startswith("linux"):
    try:
        _libc = ctypes.CDLL("libc.so.6")
    except OSError:
        _libc = None


def release() -> None:
    """回收不可达对象，并把空闲堆还给系统。"""
    gc.collect()
    if _libc is None:
        return
    try:
        _libc.malloc_trim(0)
    except (AttributeError, OSError) as exc:
        logger.debug("malloc_trim 不可用：%s", type(exc).__name__)
