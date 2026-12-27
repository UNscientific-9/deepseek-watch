"""常驻 prettier 进程（Python 侧生命周期）自测。

保护三件事，也是这次改造的全部理由：
  1. 只启动一次：一轮几十个文件共用同一个 node 进程，不能每个文件都 spawn 一次；
  2. 空闲退出：没有请求时进程自己走人，不能一直占着几十 MB 内存；
  3. 崩溃降级：node 起不来 / 进程崩了 / 协议坏了，必须退回「每次 spawn 一次」，
     绝不能让整轮流水线失败。

怎么测：用一个假 Node 进程（一个 Python 脚本，协议完全相同）来跑，所以不需要本机
装 node 和 prettier——真把 prettier 装进测试环境反而更难造「启动失败」「崩了」
「不回应」这些情况。真 daemon 脚本另有一组用 node 直接跑的协议自测（本机没 node 就跳过）。
"""

from __future__ import annotations

import shutil
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from pipeline import diff_material
from pipeline.tests.support import cleanup, temp_dir

# 假 daemon：命令行参数是 (模式, 空闲秒数, 启动记录文件)。
# 模式 ok / crash / silent / garbage 分别对应正常、启动即崩、收请求不回应、回乱码。
# 「格式化」就是把分号后换成换行——结果必然多行，正好满足 _accept_pretty 的判据，
# 也方便断言走的是常驻进程而不是逐次 spawn。
_FAKE_DAEMON_SOURCE = r'''
import json
import queue
import sys
import threading
import time

mode, idle, marker = sys.argv[1], float(sys.argv[2]), sys.argv[3]

if marker:
    with open(marker, "a", encoding="utf-8") as handle:
        handle.write("start\n")

if mode == "crash":
    sys.exit(1)

if mode == "garbage":
    sys.stdout.write("not-a-json-line\n")
    sys.stdout.flush()
    sys.exit(0)

if mode == "silent":
    # 收下请求但永不回应；stdin 一关就退，免得测试还要等 close() 的 2 秒超时才杀
    for _line in sys.stdin:
        pass
    sys.exit(0)

lines = queue.Queue()


def _reader():
    for line in sys.stdin:
        lines.put(line)
    lines.put(None)


threading.Thread(target=_reader, daemon=True).start()

while True:
    try:
        line = lines.get(timeout=idle)
    except queue.Empty:
        sys.exit(0)          # 空闲超时自退，与真 daemon 行为一致
    if line is None:
        sys.exit(0)          # stdin 关了：Python 侧收工
    request = json.loads(line)
    results = []
    for code in request.get("items") or []:
        if "SYNTAX_ERROR" in str(code):
            results.append({"ok": False, "error": "boom"})
            continue
        results.append({"ok": True, "text": str(code).replace(";", ";\n")})
    sys.stdout.write(json.dumps({"id": request.get("id"), "results": results}) + "\n")
    sys.stdout.flush()
'''


def _wait_exit(check, timeout: float = 15.0) -> None:
    """等「进程还在跑」的判断变假；真超时就交给调用方的断言报错。"""
    deadline = time.monotonic() + timeout
    while check() and time.monotonic() < deadline:
        time.sleep(0.05)


class _FakeDaemonCase(unittest.TestCase):
    """公共夹具：一个假 daemon 脚本 + 一个记录启动次数的文件。"""

    def setUp(self) -> None:
        self.tmp = temp_dir("prettier-daemon-test-")
        self.addCleanup(cleanup, self.tmp)
        self.script = self.tmp / "fake_daemon.py"
        self.script.write_text(_FAKE_DAEMON_SOURCE, encoding="utf-8")
        self.marker = self.tmp / "starts.txt"

    def _slot(self, mode: str = "ok", idle: float = 300.0,
              timeout: float = 5.0) -> diff_material._PrettierSlot:
        """按假 daemon 拼启动命令；命令工厂就是被测对象之外唯一需要换掉的东西。"""
        command = lambda seconds: [sys.executable, str(self.script), mode, str(seconds),
                                   str(self.marker)]
        slot = diff_material._PrettierSlot(idle_seconds=idle, timeout=timeout,
                                           command_factory=command)
        self.addCleanup(slot.close)
        return slot

    def _starts(self) -> int:
        """假 daemon 写了几行「启动」记录。"""
        if not self.marker.exists():
            return 0
        return len(self.marker.read_text(encoding="utf-8").splitlines())


class DaemonLifecycleTests(_FakeDaemonCase):
    """按需启动 / 批量 / 空闲退出 / 崩溃降级。"""

    def test_starts_only_once_for_many_batches(self) -> None:
        """一轮里多次格式化必须共用同一个进程——否则改造毫无意义。"""
        slot = self._slot()
        first = slot.format_many(["var a=1;var b=2;"])
        self.assertIsNotNone(first)
        self.assertIn(chr(10), first[0])
        for _ in range(4):
            self.assertIsNotNone(slot.format_many(["var c=3;"]))
        self.assertEqual(self._starts(), 1, "常驻进程被重复拉起了")

    def test_batch_returns_one_result_per_item_in_order(self) -> None:
        """一次请求多个文件，结果条数与顺序必须对得上。"""
        slot = self._slot()
        out = slot.format_many(["var a=1;", "var b=2;var c=3;"])
        self.assertEqual(len(out), 2)
        self.assertTrue(out[0].startswith("var a=1;"))
        self.assertIn("var b=2;", out[1])
        self.assertIn("var c=3;", out[1])

    def test_one_bad_file_does_not_spoil_the_batch(self) -> None:
        """单个文件语法错误只让这一项降级，同批其它文件照常拿到结果。"""
        slot = self._slot()
        out = slot.format_many(["var a=1;var b=2;", "SYNTAX_ERROR"])
        self.assertEqual(len(out), 2)
        self.assertIsNotNone(out[0])
        self.assertIsNone(out[1])

    def test_idle_process_exits_and_restarts_on_demand(self) -> None:
        """空闲后必须自己退出（不能一直占内存），下次要格式化再按需拉起。"""
        slot = self._slot(idle=0.3)
        self.assertIsNotNone(slot.format_many(["var a=1;"]))
        self.assertTrue(slot.alive)
        _wait_exit(lambda: slot.alive)
        self.assertFalse(slot.alive, "空闲后进程没有自己退出")
        self.assertIsNotNone(slot.format_many(["var b=2;"]), "空闲退出后没有再按需拉起")
        self.assertEqual(self._starts(), 2)

    def test_crash_falls_back_and_gives_up_after_limit(self) -> None:
        """进程一启动就崩：当次必须报告不可用，且不能无限重试拖慢每个文件。"""
        slot = self._slot(mode="crash")
        self.assertIsNone(slot.format_many(["var a=1;"]))
        self.assertIsNone(slot.format_many(["var a=2;"]))
        # 到上限后不再尝试启动，否则每个文件都要白等一次冷启动
        for _ in range(3):
            self.assertIsNone(slot.format_many(["var a=3;"]))
        self.assertEqual(self._starts(), diff_material.PRETTIER_DAEMON_MAX_FAILURES)

    def test_silent_process_times_out_instead_of_hanging(self) -> None:
        """进程不回应时必须按超时放弃，不能把整轮流水线挂住。"""
        slot = self._slot(mode="silent", timeout=0.3)
        started = time.monotonic()
        self.assertIsNone(slot.format_many(["var a=1;"]))
        self.assertLess(time.monotonic() - started, 10.0, "超时没有生效")

    def test_garbage_reply_is_rejected(self) -> None:
        """响应不是 JSON 说明协议坏了，宁可降级也不能拿半截数据去切分。"""
        slot = self._slot(mode="garbage")
        self.assertIsNone(slot.format_many(["var a=1;"]))

    def test_empty_items_never_start_the_process(self) -> None:
        """没有正文要格式化时不该拉起进程（空请求纯属浪费一次冷启动）。"""
        slot = self._slot()
        self.assertIsNone(slot.format_many([]))
        self.assertEqual(self._starts(), 0)


class DaemonFallbackTests(_FakeDaemonCase):
    """常驻进程不可用时必须退回原来的「每次 spawn 一次」，结果不能变。"""

    def _format_many(self, slot, texts: list, one_shot=None) -> list:
        """跑一遍批量格式化；one_shot 换掉「逐次 spawn」那条降级路。"""
        fallback = one_shot or (lambda text, _dir: text.replace(";", ";\n"))
        with mock.patch.object(diff_material, "_SLOT", slot), \
                mock.patch.object(diff_material, "_format_with_prettier", side_effect=fallback):
            return diff_material._format_many_with_prettier(texts)

    def test_no_command_falls_back_to_one_shot(self) -> None:
        """连启动命令都拼不出来（没装 node / prettier）：逐条走老路。"""
        slot = diff_material._PrettierSlot(command_factory=lambda seconds: None)
        self.addCleanup(slot.close)
        out = self._format_many(slot, ["var a=1;", "var b=2;"])
        # 降级路径必须把逐条 spawn 的结果原样交出去，不能自己再加工一遍
        self.assertEqual(out, ["var a=1;\n", "var b=2;\n"])

    def test_crashed_daemon_falls_back_to_one_shot(self) -> None:
        """进程崩了也要拿到结果：降级路径的结果必须和常驻路径一致。"""
        out = self._format_many(self._slot(mode="crash"), ["var a=1;"])
        self.assertEqual(len(out), 1)
        self.assertIsNotNone(out[0], "常驻进程崩了以后没有降级")

    def test_daemon_path_never_spawns_per_file(self) -> None:
        """常驻进程能用时，逐次 spawn 那条路一次都不许走。"""
        out = self._format_many(self._slot(), ["var a=1;", "var b=2;"],
                                one_shot=AssertionError("不该走逐次 spawn"))
        self.assertEqual(len(out), 2)
        self.assertEqual(self._starts(), 1)

    def test_texts_that_need_no_format_are_not_sent(self) -> None:
        """空 / 纯空白 / 超上限的正文直接判 raw，不占一次请求也不拉起进程。"""
        out = self._format_many(self._slot(), ["", "   "])
        self.assertEqual(out, [None, None])
        self.assertEqual(self._starts(), 0)

    def test_prepare_uses_one_process_for_two_files(self) -> None:
        """两份正文（一个文件的新旧两版）只许拉起一个进程，且都标成 prettier 展开。"""
        slot = self._slot()
        with mock.patch.object(diff_material, "_SLOT", slot):
            first_text, first_method, first_ok = diff_material._prepare("var a=1;\nvar b=2;",
                                                                       work_dir=None)
            second_text, second_method, second_ok = diff_material._prepare("var c=1;\nvar d=2;",
                                                                          work_dir=None)
        self.assertEqual(first_method, "prettier")
        self.assertTrue(first_ok)
        self.assertEqual(second_method, "prettier")
        self.assertTrue(second_ok)
        self.assertIn(chr(10), first_text, "格式化结果必须是多行")
        self.assertIn(chr(10), second_text, "格式化结果必须是多行")
        self.assertEqual(self._starts(), 1, "两个文件各拉起了一次进程")

    def test_prepare_still_works_when_daemon_dies(self) -> None:
        """常驻进程不可用时照样拿到可用的展开结果（回退切分器），绝不抛异常。"""
        slot = self._slot(mode="crash")
        with mock.patch.object(diff_material, "_SLOT", slot), \
                mock.patch.object(diff_material, "_format_with_prettier", return_value=None):
            text, method, ok = diff_material._prepare("var a=1;\nvar b=2;", work_dir=None)
        self.assertEqual(method, "split")
        self.assertTrue(ok, "切分器结果必须被标成可靠，否则材料会被判不可用")
        self.assertGreaterEqual(len(text.splitlines()), 2,
                                "回退结果也得是多行，否则 diff 无法定位")


def _write_fake_package(root: Path) -> None:
    """最小 prettier 包：package.json + index.cjs，格式化 = 分号后换行。"""
    root.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text('{"name": "prettier", "main": "index.cjs"}',
                                       encoding="utf-8")
    (root / "index.cjs").write_text(
        "module.exports = { format: async (code) => String(code).replace(/;/g, ';\\n') };\n",
        encoding="utf-8")


_NODE = shutil.which("node")


@unittest.skipUnless(_NODE, "本机没有 node，跳过真 daemon 脚本的协议自测")
class RealDaemonScriptTests(unittest.TestCase):
    """真跑一遍 pipeline/prettier_daemon.mjs：协议、批量、空闲退出都要对。

    不依赖 prettier 本体：造一个最小包（package.json + index.cjs）当入口传进去，
    这样测试环境不用 npm install 也能验证 Node 侧逻辑。
    """

    def setUp(self) -> None:
        self.tmp = temp_dir("prettier-daemon-node-")
        self.addCleanup(cleanup, self.tmp)
        package = self.tmp / "fake_prettier"
        _write_fake_package(package)
        (package / "bin").mkdir(parents=True)
        (package / "bin" / "prettier.cjs").write_text(
            "// 假 CLI 入口：daemon 只从它的位置反推包根，不执行它\n", encoding="utf-8")
        self.entry = package / "bin" / "prettier.cjs"
        self.script = Path(diff_material.__file__).resolve().parent / diff_material.PRETTIER_DAEMON_SCRIPT
        self.assertTrue(self.script.is_file(), "常驻进程脚本不在包内")

    def _daemon(self, idle: float = 300.0, entry: Path | None = None,
                timeout: float = 20.0) -> diff_material._PrettierDaemon:
        daemon = diff_material._PrettierDaemon(
            [_NODE, str(self.script), str(entry or self.entry), str(idle)], timeout=timeout)
        self.addCleanup(daemon.close)
        return daemon

    def test_batch_reply_and_idle_exit(self) -> None:
        daemon = self._daemon(idle=0.5)
        out = daemon.request(["var a=1;var b=2;", "var c=3;"])
        self.assertIsNotNone(out, "真 daemon 没有按协议回包")
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0].count(chr(10)), 2)
        _wait_exit(daemon.alive, timeout=20.0)
        self.assertFalse(daemon.alive(), "空闲后没有自己退出")

    def test_full_path_from_prettier_lookup_to_results(self) -> None:
        """_find_prettier 找到的入口要能一路走到真 daemon：拼命令、协议、结果校验。"""
        slot = diff_material._PrettierSlot(idle_seconds=0.5, timeout=20.0)
        self.addCleanup(slot.close)
        with mock.patch.object(diff_material, "_SLOT", slot), \
                mock.patch.object(diff_material, "_find_prettier",
                                  return_value=(_NODE, str(self.entry))):
            out = diff_material._format_many_with_prettier(["var a=1;var b=2;", "var c=3;var d=4;"])
        self.assertEqual(len(out), 2)
        for item in out:
            self.assertIsNotNone(item)
            self.assertIn(chr(10), item)

    def test_wrapper_entry_uses_sibling_node_modules(self) -> None:
        """入口是包装脚本时要能顺着旁边的 node_modules 找到 prettier 本体。

        Windows 上 npm -g 装出来的是 npm 目录下的 prettier.cmd，它不在包内；
        这条兜底不通的话，全局装 prettier 的机器会白白退回逐次 spawn。
        """
        wrapper_dir = self.tmp / "npm_global"
        module = wrapper_dir / "node_modules" / "prettier"
        _write_fake_package(module)
        wrapper = wrapper_dir / "prettier.cmd"
        wrapper.write_text("@echo off\n", encoding="utf-8")
        daemon = self._daemon(entry=wrapper)
        out = daemon.request(["var a=1;var b=2;"])
        self.assertIsNotNone(out, "包装脚本入口没能找到 prettier 本体")
        self.assertEqual(out[0].count(chr(10)), 2)

    def test_exits_when_stdin_closes(self) -> None:
        """管道一断（Python 侧被强杀）daemon 必须跟着走，不能留成孤儿进程。"""
        daemon = self._daemon(idle=300)
        self.assertIsNotNone(daemon.request(["var a=1;var b=2;"]))
        self.assertIsNotNone(daemon._proc)
        daemon._proc.stdin.close()
        _wait_exit(daemon.alive, timeout=10.0)
        self.assertFalse(daemon.alive(), "stdin 关闭后 daemon 没有退出")

    def test_missing_module_is_reported_not_hung(self) -> None:
        """模块加载不了必须立刻报致命错误，而不是让 Python 侧等到超时。"""
        daemon = self._daemon(entry=self.tmp / "不存在" / "prettier.cjs")
        result = daemon.request(["var a=1;"])
        if result is not None:
            # 这台机器全局装了 prettier，daemon 走了 node_modules 兜底加载，测不出缺模块
            self.skipTest("本机全局装了 prettier，缺模块路径测不出来")
        self.assertTrue(daemon.fatal, "缺模块必须报致命错误，好让 Python 侧永久降级")


if __name__ == "__main__":
    unittest.main()
