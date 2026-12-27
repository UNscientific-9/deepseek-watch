"""前端包正文差异材料：把新旧两份脚本变成「AI 能自己导航」的差异材料。

为什么需要它（2026-12-09 复盘定口径）：
    现在的证据包只告诉 AI「哪个文件变了、多少字节、语言表新增几条」，
    AI 看不到具体哪行代码改了，只能复述版本号和文件大小。
    实测同一条事件（Platform 12-08 那次 Harness Key 放开删除）：
      - 只给现有信号：AI 写「Harness Key 删除文案改写」——把行为变化写成了文案变化；
      - 给完整差异材料：AI 写「删除按钮去掉了 disabled，从不可删改为可删」——写对了。
    所以差异材料必须进证据包，而且要按「清单 + 索引 + 逐处展开」组织，
    让 AI 自己判断哪处重要，而不是由上游替它挑。

这份材料只依赖两个通用工具：JS 格式化器（prettier，MIT）与标准库 difflib。
输出格式是本项目自己定的：中文表头、行号区间、首行摘要，没有外部模板。

口径：
    - 纯函数：不联网、不读文件、不调模型、不判级；
    - 切分绝不丢字符：去掉空白后必须与输入一致，否则整段回退原文（宁可 diff 难做，
      也不能让 AI 看到被吞掉一半的代码）；
    - 材料有硬上限（字符数 / hunk 数 / 单行长度），超限截断并如实标注；
    - 不做任何「这处重要 / 那处不重要」的判断，排序只按 diff 出现顺序。
"""

from __future__ import annotations

import atexit
import difflib
import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

# 单行长度上限：压缩包没切开的超长行会把多处变化并成一行，必须截断并标注。
MAX_LINE_CHARS = 2_000
# prettier 的输入上限：超过就不送 prettier，直接走内置切分器。
# 2026-12-10 实测：这条上限原来被当成「超了就不切分」，于是 8.7MB 的差异组里
# index.md 只剩 0.9KB——整份文件保持一条 670 万字符的单行，diff 只有 1 行可定位，
# 模型 get 一次就是 377 页。切分本身很便宜（6MB 单行 0.29 秒 / 17.3 万行 / 非空白
# 字符数一致），所以限额只留在 prettier 这一侧：内置切分器永远照切。
# 2026-12-15：1.66MB 单行 JS 在这台 1.7GB 内存的服务器上让 node 默认约 250MB 堆
# 连崩两次（常驻进程一次 + 直接 spawn 兜底一次，白等约 20 秒）才退回切分器；
# 1MB 的包实测 1.1 秒、内存有余量，所以阈值收到 1MB，更大的包不再尝试 prettier。
MAX_PRETTIER_CHARS = 1024 * 1024
# 「超长单行被切开」要在材料里点名的门槛（原始单行字符数）。
# 压缩包里的 JS 几乎都是单行，全部点名会让索引多出几百行噪音；实测真正让人读不了的是
# 十万字符以上的那种（08 组 bundle_facts 一行 500 万字符，切开后 17 万行）。
VIEW_NOTE_MIN_CHARS = 100_000
# prettier 单次调用超时：1MB 的包实测 1.1 秒，给足 30 秒余量。
PRETTIER_TIMEOUT = 30.0
# 常驻进程的空闲退出秒数：一轮里两次格式化之间通常只隔几秒，5 分钟足够覆盖整轮；
# 再长就是白占 60~100MB 内存，短了又会在慢轮里反复重启（重启一次仍要 0.5~1 秒）。
PRETTIER_DAEMON_IDLE_SECONDS = 300.0
# 一次批量请求最多两份正文（新旧各一份），超时给单份的两倍。
PRETTIER_DAEMON_TIMEOUT = PRETTIER_TIMEOUT * 2
# 连续失败多少次后彻底放弃常驻进程、改用每次 spawn。给一次重试机会：偶发一次崩溃
# （被 OOM 杀、机器卡顿超时）不该让整轮退回慢路径，但反复崩就不能再让每个文件白等。
PRETTIER_DAEMON_MAX_FAILURES = 2
# 常驻进程脚本与解析口径。口径必须与 CLI 兜底路径完全一致，否则两条路的排版不同，
# 会让同一份材料在两轮之间出现整块替换的假差异。
PRETTIER_DAEMON_SCRIPT = "prettier_daemon.mjs"
PRETTIER_PARSER = "babel"
PRETTIER_PRINT_WIDTH = 120
# 环境变量：指定 node 可执行文件与 prettier 入口（服务器装好后由 systemd 环境注入）。
NODE_ENV_KEY = "DSH_NODE_BIN"
PRETTIER_ENV_KEY = "PRETTIER_BIN"

# 字符串边界：单引号、双引号、反引号（chr(96) 避免源码里出现难读的转义）。
_QUOTE_CHARS = ("'", '"', chr(96))
# 一段引号串最长允许多少字符。压缩 JS 里的正则常出现 /['"]/ 这种孤立引号，
# 会被误当成字符串起点，一路吞到下一个同类引号——实测能吞掉 6 万字符，把
# 整段代码并成一行，正好是这套材料要解决的问题。超过这个长度就判定为误识别，
# 按普通字符处理，让 , ; { } 的断行点照常生效（多断几行远好于吞掉大段）。
_MAX_QUOTED_SPAN = 5_000
_BREAK_CHARS = ";,{}"


def split_js(text: str) -> str:
    """把压缩成单行的 JS 切成多行：按 , ; { } 断行，字符串内部不切。

    不识别正则字面量：里面出现 , ; { } 会多断几行。这只影响排版，
    不影响 diff 定位，也不会丢字符——校验由 split_verified 兜底。
    """
    out: list[str] = []
    buf: list[str] = []
    indent = 0
    i = 0
    n = len(text)
    # 每类引号已证实没有合法结束符的右边界，最多三个数。
    failed_until: dict[str, int] = {}
    while i < n:
        ch = text[i]
        if ch in _QUOTE_CHARS:
            quote = ch
            # The old loop accepts only an unescaped closer within the
            # existing span limit. str.find scans the same window in C.
            limit = i + _MAX_QUOTED_SPAN
            j = text.find(quote, i + 1, limit)
            while j >= 0 and text[j - 1] == "\\":
                # 候选结束引号是否转义只由它前面的连续反斜线数决定；
                # 这段反斜线不可能跨过起始引号。重叠窗口不用重新判已排除的位置。
                frontier = failed_until.get(quote, 0)
                if j < frontier:
                    j = text.find(quote, frontier, limit)
                    continue
                slash = j - 1
                while slash > i + 1 and text[slash - 1] == "\\":
                    slash -= 1
                if (j - slash) % 2 == 0:
                    break
                j = text.find(quote, j + 1, limit)
            if j < 0:
                failed_until[quote] = limit
                buf.append(ch)
                i += 1
                continue
            buf.append(text[i:j + 1])
            i = j + 1
            continue
        if ch == "{":
            buf.append(ch)
            indent += 1
            out.append("  " * max(0, indent - 1) + "".join(buf).strip())
            buf = []
            i += 1
            continue
        if ch == "}":
            if "".join(buf).strip():
                out.append("  " * max(0, indent) + "".join(buf).strip())
                buf = []
            indent = max(0, indent - 1)
            out.append("  " * indent + "}")
            i += 1
            continue
        if ch in _BREAK_CHARS:
            buf.append(ch)
            out.append("  " * max(0, indent) + "".join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    if "".join(buf).strip():
        out.append("  " * max(0, indent) + "".join(buf).strip())
    return "\n".join(out)


def _non_space_len(text: str) -> int:
    # split() without a separator recognizes the same Unicode whitespace as
    # str.isspace(). Only lengths are added, so chunk boundaries never affect
    # the result; bounded chunks avoid allocating a token list for a whole blob.
    return sum(sum(map(len, text[start:start + 4096].split()))
               for start in range(0, len(text), 4096))


def split_verified(text: str) -> tuple[str, bool]:
    """切分并校验不丢字符；校验不过返回原文。第二个返回值表示是否切分成功。

    不按大小放弃切分（原因见 MAX_PRETTIER_CHARS 的注释）：切分只要保证
    「非空白字符数一致」就采用，否则退回原文——宁可 diff 难做，也不能让模型
    看到被吞掉一半的代码。
    """
    if not isinstance(text, str) or not text.strip():
        return "", False
    result = split_js(text)
    if _non_space_len(result) != _non_space_len(text):
        return text, False
    return result, True


def view_note(original: str, prepared: str, how: str) -> dict[str, Any] | None:
    """「加工过的视图」：原始文件本来长什么样，材料里变成了什么样。

    为什么必须写（2026-12-10 实测 08 / 09 组）：模型引用的行号形如
    「new/xxx.json:1」，而那份原件是 500 万字符的一整行、材料里切成了 17 万行——
    不说清楚，模型会以为官网原文只有一行，引用位置全错。

    只给「原始单行且超过 VIEW_NOTE_MIN_CHARS」的文件：压缩包里几乎所有 JS 都是单行，
    逐个点名只会把索引撑成噪音；真正让人读不了的是十万字符以上的那种。
    返回 None 表示这份正文不需要专门说明。
    """
    if not isinstance(original, str) or not original or not isinstance(prepared, str):
        return None
    if how not in ("split", "prettier"):
        return None
    original_lines = len(original.splitlines()) or 1
    view_lines = len(prepared.splitlines())
    if original_lines > 1 or view_lines <= 1:
        return None
    if len(original) < VIEW_NOTE_MIN_CHARS:
        return None
    chars = f"{len(original):,}"
    lines = f"{view_lines:,}"
    if how == "split":
        # 切分器由 split_verified 守门：走到这里说明非空白字符数与原文完全一致。
        note = (f"原始为单行 {chars} 字符，已切分为 {lines} 行以便定位；"
                f"内容未改，非空白字符数一致")
    else:
        note = (f"原始为单行 {chars} 字符，已由 prettier 重排为 {lines} 行；"
                f"正文未改（空白与标点会规范化）")
    return {
        "engine": how,
        "original_chars": len(original),
        "original_lines": original_lines,
        "view_lines": view_lines,
        "note": note,
    }


def _find_prettier() -> tuple[str, str] | None:
    """找 node + prettier；找不到返回 None（生产上没装就自动降级到内置切分器）。"""
    node = os.environ.get(NODE_ENV_KEY) or shutil.which("node")
    if not node:
        return None
    candidate = os.environ.get(PRETTIER_ENV_KEY)
    if candidate and Path(candidate).is_file():
        return node, candidate
    # PATH 里的 prettier：npm -g 或发行版包管理器装的那种。没有这条兜底，
    # 换台机器、环境变量漏配就会静默降级到低精度切分器，而日志里看不出来。
    which_prettier = shutil.which("prettier")
    if which_prettier:
        return node, which_prettier
    # 兜底：项目内自带的 prettier（tools/node_modules），仅本地开发用
    local = Path(__file__).resolve().parent.parent / "tools" / "node_modules" / "prettier" / "bin" / "prettier.cjs"
    if local.is_file():
        return node, str(local)
    return None


def _cleanup_stale(base: Path) -> None:
    """清掉异常退出（SIGTERM / 断电）留下的临时文件。

    finally 只覆盖 Python 异常；systemd 超时发 SIGTERM 打断整轮时不会执行，
    残留文件会一直堆在 facts 目录里。超过 1 小时的直接删。
    """
    try:
        now = time.time()
        for path in base.glob("diffmat-*.js"):
            try:
                # 15 分钟：一轮最多几分钟，超过这个时间的必然是异常残留。
                if now - path.stat().st_mtime > 900:
                    path.unlink(missing_ok=True)
            except OSError:
                continue
    except OSError:
        return


def _needs_format(text: object) -> bool:
    """这段正文值不值得送格式化。

    空 / 非字符串 / 超过 prettier 上限的正文不该送 prettier，
    送过去纯属白花一次往返（还可能是几 MB 的无效负载）。
    注意「不送 prettier」不等于「不切分」：超上限的正文照样由内置切分器切开。
    """
    return isinstance(text, str) and bool(text.strip()) and len(text) <= MAX_PRETTIER_CHARS


def _accept_pretty(pretty: str | None) -> str | None:
    """校验 prettier 输出；不合格返回 None，由调用方降级。

    prettier 3 在 Windows 遇到含非 ASCII 的绝对路径时会静默输出原文
    （returncode 仍是 0）。判据是「有没有真的展开」：压缩包是单行，
    格式化成功必然变成多行；输出仍是单行就说明它原样回显了。
    注意不能比「非空白字符数」——prettier 会规范化分号、引号、括号，
    字符数本来就会变，那样比会把正常的格式化全部误杀。
    也不能拿超长行当判据——压缩包里的 i18n 长字符串格式化后本来就长，
    超长行由 _clip_line 在材料里单独截断并标注。
    """
    if not pretty or not pretty.strip():
        return None
    if len(pretty.splitlines()) <= 1:
        return None
    return pretty


def _daemon_command(idle_seconds: float = PRETTIER_DAEMON_IDLE_SECONDS) -> list[str] | None:
    """拼常驻进程的启动命令；node / prettier / 脚本缺任何一样都返回 None（走老路）。"""
    found = _find_prettier()
    if found is None:
        return None
    script = Path(__file__).resolve().parent / PRETTIER_DAEMON_SCRIPT
    if not script.is_file():
        return None
    node, prettier = found
    return [node, str(script), prettier, str(int(idle_seconds))]


class _PrettierDaemon:
    """常驻 prettier 进程的句柄：一行 JSON 请求，一行 JSON 响应。

    单独一层是为了把「进程怎么活」和「怎么格式化」分开：生命周期可以在没有
    node 的机器上用假进程完整测出来，格式化逻辑则完全不受影响。
    """

    def __init__(self, command: list[str], *, timeout: float) -> None:
        self._command = list(command)
        self._timeout = timeout
        self._proc: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._reader: threading.Thread | None = None
        self._lock = threading.Lock()
        self._next_id = 0
        # 进程明确说「我干不了」（模块加载不了 / 请求协议坏了）时为 True：
        # 这种失败是确定性的，重试只会让每个文件都白等一次启动。
        self.fatal = False

    def alive(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    def start(self) -> bool:
        """拉起进程；返回 False 表示起不来（调用方降级，不再重试）。"""
        self.close()
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            # Windows 下别弹控制台窗口：流水线可能由计划任务 / 服务拉起，弹窗会挡住流程
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.Popen(
                self._command,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace",
                bufsize=1, **kwargs)
        except (OSError, ValueError):
            return False
        self._proc = proc
        self._lines = queue.Queue()
        self._reader = threading.Thread(
            target=self._pump, args=(proc, self._lines), daemon=True)
        self._reader.start()
        return True

    @staticmethod
    def _pump(proc: subprocess.Popen[str], lines: queue.Queue[str | None]) -> None:
        """后台读 stdout。

        读写必须分两个线程：请求可能有几 MB，写管道的同时不读响应就会互相卡死。
        读到 EOF 放一个 None 进去，让等待方立刻知道「进程没了」而不是干等到超时。
        """
        stream = proc.stdout
        if stream is None:
            lines.put(None)
            return
        try:
            for line in stream:
                lines.put(line)
        except (OSError, ValueError):
            pass
        finally:
            lines.put(None)

    def request(self, items: list[str]) -> list[str | None] | None:
        """一次请求拿回多个结果；返回 None 表示这次没成（调用方必须降级）。"""
        if not items:
            return []
        with self._lock:
            if not self.alive() and not self.start():
                return None
            self._next_id += 1
            request_id = self._next_id
            payload = json.dumps({
                "id": request_id,
                "parser": PRETTIER_PARSER,
                "printWidth": PRETTIER_PRINT_WIDTH,
                "items": list(items),
            }, ensure_ascii=False)
            proc = self._proc
            if proc is None or proc.stdin is None:
                self.close()
                return None
            try:
                proc.stdin.write(payload + chr(10))
                proc.stdin.flush()
            except (OSError, ValueError):
                # 进程在我们写之前就没了（崩溃 / 被系统杀掉）
                self.close()
                return None
            results = self._read_reply(request_id, len(items))
            if results is None:
                self.close()
            return results

    def _read_reply(self, request_id: int, expected: int) -> list[str | None] | None:
        try:
            line = self._lines.get(timeout=self._timeout)
        except queue.Empty:
            return None
        if line is None:
            return None
        try:
            reply = json.loads(line)
        except (TypeError, ValueError):
            return None
        if not isinstance(reply, dict):
            return None
        if "error" in reply and reply.get("id") != request_id:
            # 没有 id 的 error 是启动级失败：确定性错误，让上层永久退回逐次 spawn
            self.fatal = True
            return None
        if reply.get("id") != request_id:
            # 响应对不上号（上次超时留下的迟到响应之类）：整条链路已经不可信
            return None
        results = reply.get("results")
        if not isinstance(results, list) or len(results) != expected:
            return None
        out: list[str | None] = []
        for item in results:
            if isinstance(item, dict) and item.get("ok") and isinstance(item.get("text"), str):
                out.append(item["text"])
            else:
                # 单个文件语法错误：这一项降级到内置切分器，不影响同批其它文件
                out.append(None)
        return out

    def close(self) -> None:
        """收掉进程：先关 stdin 让它自己退，等不到就杀。"""
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except (OSError, subprocess.SubprocessError):
                pass
        except (OSError, subprocess.SubprocessError):
            pass
        # 读端也要关：重启一次就漏一个文件句柄，长轮里会攒到句柄上限
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except (OSError, ValueError):
            pass


class _PrettierSlot:
    """进程级单例：第一次真要格式化时才拉起常驻进程，坏掉就永久退回「每次 spawn」。

    常驻进程只是加速手段，不是正确性依赖：任何一步失败都返回 None 让调用方走老路，
    绝不允许异常冒泡出去把整轮流水线打断。
    """

    def __init__(self, *, idle_seconds: float = PRETTIER_DAEMON_IDLE_SECONDS,
                 timeout: float = PRETTIER_DAEMON_TIMEOUT,
                 command_factory: Callable[[float], list[str] | None] | None = None) -> None:
        self._idle_seconds = idle_seconds
        self._timeout = timeout
        # 命令工厂在调用时才解析（而不是 def 时绑定），否则测试与换机器改
        # _find_prettier 都不生效。
        self._command_factory = command_factory or _daemon_command
        # 命令只解析一次：常驻进程活着时每批都跑一遍 _find_prettier（shutil.which
        # + 多次文件探测）纯属白费，node / prettier 的位置一轮内不会变。
        self._command: list[str] | None = None
        self._command_ready = False
        self._daemon: _PrettierDaemon | None = None
        self._failures = 0
        self._disabled = False
        # 流水线目前是单线程，但并发改造随时可能落到这条路上：不加锁的话两个线程
        # 会各自拉起一个进程，多出来的那个要等满空闲超时才走。
        self._lock = threading.Lock()

    @property
    def alive(self) -> bool:
        """常驻进程当前是否活着（诊断与测试用）。"""
        return self._daemon is not None and self._daemon.alive()

    def format_many(self, texts: list[str]) -> list[str | None] | None:
        """批量格式化；返回 None 表示常驻进程不可用，调用方必须回退到每次 spawn。"""
        if not texts:
            return None
        with self._lock:
            if self._disabled:
                return None
            if not self._command_ready:
                # node / prettier / 脚本缺一件：这台机器就是没有常驻条件，别每个文件都再算一遍
                self._command = self._command_factory(self._idle_seconds)
                self._command_ready = True
                if self._command is None:
                    self._disabled = True
                    return None
            if self._daemon is None:
                self._daemon = _PrettierDaemon(self._command, timeout=self._timeout)
            results = self._daemon.request(texts)
            if results is not None:
                self._failures = 0
                return results
            # 进程没了：可能是空闲自退（正常，下次请求会重新拉起），也可能是崩了。
            # 分不清就不猜：先记一笔失败，连续失败到上限才彻底放弃常驻进程。
            if self._daemon.fatal:
                self._disabled = True
            self._failures += 1
            if self._failures >= PRETTIER_DAEMON_MAX_FAILURES:
                self._disabled = True
            self.close()
            return None

    def close(self) -> None:
        daemon = self._daemon
        self._daemon = None
        if daemon is not None:
            daemon.close()


# 一轮流水线里所有文件共用同一个常驻进程：这就是把「每文件一次冷启动」摊薄的全部意义。
_SLOT = _PrettierSlot()
# 进程退出时收掉子进程：常驻进程自己也会在空闲后走人，但一轮结束后就没人再发请求，
# 等满 5 分钟纯属浪费内存。
atexit.register(_SLOT.close)


def _format_many_with_prettier(texts: list[str],
                               work_dir: str | None = None) -> list[str | None]:
    """批量格式化：优先走常驻进程，拿不到就逐条回退到「每次 spawn 一次」。

    返回与 texts 等长的列表，某项为 None 表示这一项没格式化成功（调用方降级）。
    常驻进程的任何问题都不许冒泡成异常——格式化器挂了只是材料变粗，整轮不能失败。
    """
    wanted = [text if _needs_format(text) else None for text in texts]
    if not any(text is not None for text in wanted):
        return [None] * len(texts)
    batch = _SLOT.format_many([text for text in wanted if text is not None])
    if batch is None:
        # 常驻进程不可用：退回原来的「每条 spawn 一次」，慢但结果一样
        return [_format_with_prettier(text, work_dir) if text is not None else None
                for text in wanted]
    out: list[str | None] = [None] * len(texts)
    cursor = 0
    for index, text in enumerate(wanted):
        if text is None:
            continue
        out[index] = _accept_pretty(batch[cursor])
        cursor += 1
    return out


def _format_with_prettier(text: str, work_dir: str | None) -> str | None:
    """用 prettier 把压缩包展开成多行；失败返回 None，由调用方降级。

    这是常驻进程不可用时的兜底路径：每次都要 spawn 一次 node（冷启动 0.5~1 秒），
    所以正常一轮里不该走到这里——只有 _format_many_with_prettier 判定常驻进程
    用不了时才会逐条落到这个函数。
    """
    found = _find_prettier()
    if found is None:
        return None
    node, prettier = found
    # 不建临时目录：某些沙箱允许建目录但不允许在新建目录里写文件，
    # 直接在给定工作目录里用唯一文件名更稳。
    base = Path(work_dir) if work_dir else Path(tempfile.gettempdir())
    _cleanup_stale(base)
    src_path = base / ("diffmat-" + uuid.uuid4().hex[:12] + ".js")
    try:
        src_path.write_text(text, encoding="utf-8")
        # 文件参数必须用相对名 + cwd：prettier 3 在 Windows 下遇到含非 ASCII
        # 字符的绝对路径会静默输出原文（returncode 仍是 0），格式化等于没做。
        proc = subprocess.run(
            [node, prettier, "--parser", PRETTIER_PARSER,
             "--print-width", str(PRETTIER_PRINT_WIDTH), src_path.name],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(base), timeout=PRETTIER_TIMEOUT)
        if proc.returncode != 0:
            return None
        return _accept_pretty(proc.stdout)
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        try:
            src_path.unlink(missing_ok=True)
        except OSError:
            pass


def _prepare(text: str, work_dir: str | None = None) -> tuple[str, str, bool]:
    """把正文变成多行。返回 (文本, 方式, 是否可靠)。

    方式：prettier（最好） / split（内置切分器） / raw（原样，无法切分）。
    可靠性：切分后若出现超长行，说明字符串状态可能错乱，标记不可靠。
    单份调用也走批量接口（长度为 1 的批）：这样「要不要用常驻进程」只有一处判断，
    不会出现一条路走进程、另一条路还在逐次 spawn。
    """
    pretty = _format_many_with_prettier([text], work_dir)[0]
    return _prepare_with_pretty(text, pretty)


def _prepare_with_pretty(text: str, pretty: str | None) -> tuple[str, str, bool]:
    """用已经拿到的 prettier 结果组装 (文本, 方式, 是否可靠)。

    pretty 为 None 就降级到内置切分器。拆成两半是为了让调用方能先把新旧两份
    正文合成一次批量请求，再分别落成材料。
    """
    # 只有「空正文」才判 raw：超上限的正文仍然要切分（prettier 只是不参与），
    # 否则整份文件保持一条几百 MB 的单行，材料等于废掉。
    if not isinstance(text, str) or not text.strip():
        return "", "raw", False
    if pretty is not None:
        return pretty, "prettier", True
    split, ok = split_verified(text)
    if not ok:
        return text, "raw", False
    longest = max((len(line) for line in split.splitlines()), default=0)
    # 切分器在某处吞掉一段代码（出现超长行）仍然可用：材料里会标注超长行、
    # 并附上未经切分的原文片段做交叉核对。只有「整份文件基本被吞成一行」
    # （最长行超过全文一半）才判定不可用——那种情况下 diff 就是整文件替换，
    # 没有任何定位价值。
    # 上限取「全文四分之一」和 20 万字符里更小的那个：1.1 MB 的包允许出现
    # 十万字符左右的局部长行（切分器在某个 i18n 表处吞了一段），但 40 万字符的
    # 那种已经等于把大半个包吞成一行，材料会被截成 2000 字符、真变化看不见。
    limit = min(len(text) // 4, 200_000)
    limit = max(limit, MAX_LINE_CHARS * 5)
    return split, "split", longest <= limit
