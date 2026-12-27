"""落盘工具：全仓唯一一处「原子写」。

为什么要单独一个模块（2026-12-05 收口）：
    原本有三套写盘方式——evidence.write_atomic（6 处复用，已是对的）、
    compare.Baseline.save（自己写 tmp + replace，命名是 {name}.tmp）、
    run._save_health（直接 write_text，**非原子**）。第三处最要命：告警冷却状态
    被 SIGTERM 等进程中断打断会留半截 JSON，下一轮读坏当空 → 冷却丢失 → 同一故障
    重复发信。本模块不做 fsync，断电级的持久性不在保证范围内。

口径：
  - 临时文件固定叫 `.{name}.{pid}.tmp`（同目录、隐藏、带 pid，多进程不互相踩）；
  - 写完 os.replace 原子替换；失败时 finally 里尽力删掉临时文件；
  - 只收 bytes：调用方自己决定编码（文本先 encode），避免这里猜编码。
  - 追加写（ledger.append_rows）不是替换，不需要原子，不并入。
"""

from __future__ import annotations

import errno
import os
from pathlib import Path


def lock_is_contention(exc: OSError) -> bool:
    """这个 OSError 是「锁被另一个进程持有」，还是「锁机制本身坏了」。

    fcntl.flock 争用给 BlockingIOError（EAGAIN / EWOULDBLOCK），部分平台给
    EACCES；Windows 的 msvcrt.locking 争用同样是 EACCES。ENOLCK / EBADF / EIO
    之类说明文件系统不支持锁或句柄坏了——那是故障，不能当成「上一轮还在跑」
    静默跳过整轮（那样比对照常不跑，systemd 还显示 success）。
    """
    if isinstance(exc, BlockingIOError):
        return True
    return exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK)


def try_lock(handle) -> bool:
    """尝试拿操作系统的独占文件锁；拿不到说明另一个进程正在跑。"""
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if lock_is_contention(exc):
            return False
        raise


def write_atomic(path: Path, data: bytes) -> None:
    """先写同目录临时文件再原子替换，避免留下写了一半的文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
