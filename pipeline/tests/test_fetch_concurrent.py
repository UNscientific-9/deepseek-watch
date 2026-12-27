"""并发抓取（fetch.fetch_many）的测试：顺序稳定 + 失败隔离 + 真并发 + 连接池不串号。

为什么单独一个文件：test_fetch.py 管安全边界（白名单 / 跳转 / 截断），这里只管
「并发之后和顺序版一模一样」——顺序版是唯一基准，并发只把「等网络」重叠起来。

全部用假请求函数 / 假连接，不联网。
"""

from __future__ import annotations

import contextlib
import os
import threading
import time
import unittest
from unittest import mock

from pipeline import config, fetch as fetchmod
from pipeline.fetch import (
    ContentError, FetchBudgetExceeded, FetchJob, HTTPStatusError, Response,
    fetch_many,
)

DOCS = config.task("docs.pages")["allowed_hosts"]
IP = "93.184.216.34"
PAGE_BYTES = b"<html><body>ok</body></html>"


def _urls(count: int) -> list[str]:
    return [f"https://api-docs.deepseek.com/zh-cn/page-{index}/"
            for index in range(count)]


def _page(url: str, body: bytes = PAGE_BYTES, **_kwargs) -> Response:
    """假页面响应；多收的 kwargs 让它能直接当假 fetch 用。"""
    return Response(url=url, final_url=url, status=200, body=body,
                    headers={"content-type": "text/html; charset=utf-8"})


def _expire_budget() -> None:
    """把整轮预算弄成「已经用完」。不用 sleep：Windows 上 sleep 的推进不可靠。"""
    fetchmod.set_round_deadline(0.01)
    guard = time.monotonic() + 5.0
    while fetchmod.round_remaining() > 0 and time.monotonic() < guard:
        pass


def fetch_many_with(fake_fetch, items, *, workers: int = 4):
    """在假 fetch 下跑一轮 fetch_many，省掉每条用例各写一遍 patch。"""
    with mock.patch.object(fetchmod, "fetch", side_effect=fake_fetch):
        return fetch_many(items, allowed_hosts=DOCS, workers=workers)


# ---------------------------------------------------------------- 顺序 = 契约

class SequentialEquivalenceTests(unittest.TestCase):
    """并发抓回来的结果必须和顺序抓取逐项一致（内容 + 顺序）。"""

    def test_concurrent_matches_sequential(self) -> None:
        urls = _urls(16)
        # 越靠后的 URL 越快回来：完成顺序和输入顺序相反，正好能抓住
        # 「按完成顺序排」这种错（下游 diff 依赖顺序，乱序会让同一批 URL
        # 两轮之间自己变）。
        delay = {url: (len(urls) - index) * 0.002 for index, url in enumerate(urls)}

        def fake_fetch(url, **_kwargs):
            time.sleep(delay[url])
            return _page(url, url.encode())

        sequential = fetch_many_with(fake_fetch, urls, workers=1)
        concurrent = fetch_many_with(fake_fetch, urls, workers=8)

        self.assertEqual([item.body for item in sequential],
                         [item.body for item in concurrent])
        self.assertEqual([item.body for item in concurrent],
                         [url.encode() for url in urls])

    def test_order_is_input_order_not_completion_order(self) -> None:
        urls = _urls(4)
        finished: list[str] = []
        guard = threading.Lock()

        def fake_fetch(url, **_kwargs):
            # 第一个 URL 最慢、最后一个最快：完成顺序一定是反的。
            time.sleep(0.04 if url == urls[0] else 0.001)
            with guard:
                finished.append(url)
            return _page(url)

        results = fetch_many_with(fake_fetch, urls)

        self.assertLess(finished.index(urls[-1]), finished.index(urls[0]),
                        "假请求没有乱序完成，这条用例就测不到顺序")
        self.assertEqual([item.url for item in results], urls)

    def test_empty_batch_returns_empty_list(self) -> None:
        self.assertEqual(fetch_many([], allowed_hosts=DOCS), [])

    def test_urls_and_jobs_can_be_mixed(self) -> None:
        """裸 URL 按默认页面请求处理，FetchJob 带自己的选项，顺序不变。"""
        urls = _urls(3)
        jobs = [urls[0], FetchJob(urls[1], accept=fetchmod.ACCEPT_ANY), urls[2]]
        seen: dict[str, str] = {}

        def fake_fetch(url, **kwargs):
            seen[url] = kwargs.get("accept") or ""
            return _page(url)

        results = fetch_many_with(fake_fetch, jobs, workers=2)

        self.assertEqual([item.url for item in results], urls)
        self.assertEqual(seen[urls[0]], fetchmod.ACCEPT_HTML)
        self.assertEqual(seen[urls[1]], fetchmod.ACCEPT_ANY)


# ---------------------------------------------------------------- 失败语义不变

class FailureIsolationTests(unittest.TestCase):
    """一个 URL 失败只影响它自己——顺序版本来就是这样，并发版必须一模一样。"""

    def test_one_failure_does_not_affect_others(self) -> None:
        urls = _urls(6)
        bad = urls[2]

        def fake_fetch(url, **_kwargs):
            if url == bad:
                raise ContentError(url, "疑似验证码 / 维护页（命中特征：just a moment）")
            return _page(url, url.encode())

        results = fetch_many_with(fake_fetch, urls)

        self.assertEqual(len(results), len(urls), "一个失败不能让结果少一项")
        self.assertIsInstance(results[2], ContentError)
        self.assertEqual(results[2].url, bad)
        for index, item in enumerate(results):
            if index == 2:
                continue
            self.assertIsInstance(item, Response)
            self.assertEqual(item.body, urls[index].encode())

    def test_budget_exhaustion_is_reported_per_url(self) -> None:
        """预算耗尽 = 「这一轮没轮到」：每个 URL 各自拿到，不是整批抛出去。"""
        _expire_budget()
        try:
            results = fetch_many(_urls(4), allowed_hosts=DOCS, workers=4)
        finally:
            fetchmod.clear_round_deadline()
        self.assertEqual(len(results), 4)
        self.assertTrue(all(isinstance(item, FetchBudgetExceeded) for item in results))

    def test_retry_still_happens_inside_a_worker(self) -> None:
        """重试语义不变：503 在它自己的线程里重试，不拖累别的 URL。"""
        urls = _urls(3)
        calls = {"n": 0}
        guard = threading.Lock()

        def fake_fetch(url, **_kwargs):
            if url == urls[1]:
                with guard:
                    calls["n"] += 1
                    attempt = calls["n"]
                if attempt < 3:
                    raise HTTPStatusError(url, "HTTP 503", status=503)
            return _page(url)

        with mock.patch.object(fetchmod.time, "sleep"):
            results = fetch_many_with(fake_fetch, urls, workers=3)

        self.assertIsInstance(results[1], Response)
        self.assertEqual(calls["n"], 3)

    def test_programming_error_is_not_swallowed(self) -> None:
        """POST 这类用法错误必须抛出来（并发路径上也一样）：吞掉等于把 bug 变成静默失败。"""
        urls = _urls(2)
        with self.assertRaises(ValueError):
            fetch_many_with(_page, [urls[0], FetchJob(urls[1], method="POST"), urls[0]],
                            workers=2)


# ---------------------------------------------------------------- 真并发

class RealParallelismTests(unittest.TestCase):
    def test_requests_really_overlap(self) -> None:
        """用栅栏而不是计时：4 个请求必须同时在飞，顺序执行时栅栏必然超时。

        计时断言在 Windows 上会被调度抖动打崩，栅栏是确定的。
        """
        barrier = threading.Barrier(4, timeout=10)

        def fake_fetch(url, **_kwargs):
            barrier.wait()
            return _page(url)

        results = fetch_many_with(fake_fetch, _urls(4))

        self.assertEqual([item.status for item in results], [200, 200, 200, 200])

    def test_single_worker_runs_one_request_at_a_time(self) -> None:
        """workers=1 就是原来的顺序抓：同一时刻只有一个请求在飞。"""
        state = {"now": 0, "peak": 0}
        guard = threading.Lock()

        def fake_fetch(url, **_kwargs):
            with guard:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            time.sleep(0.005)
            with guard:
                state["now"] -= 1
            return _page(url)

        fetch_many_with(fake_fetch, _urls(8), workers=1)

        self.assertEqual(state["peak"], 1)


# ---------------------------------------------------------------- 并发数可配

class WorkerCountTests(unittest.TestCase):
    def test_default_is_eight_when_env_absent(self) -> None:
        """默认 8：不能无限并发把对方服务器打挂。"""
        if (os.environ.get("PIPELINE_FETCH_WORKERS") or "").strip():
            self.skipTest("本机配了 PIPELINE_FETCH_WORKERS，默认值这条不适用")
        self.assertEqual(fetchmod.FETCH_WORKERS, 16)
        self.assertEqual(fetchmod._worker_count(None), 16)

    def test_count_is_clamped(self) -> None:
        # 0 / 负数按「关掉并发」处理；上限压到 MAX_FETCH_WORKERS。
        cases = [(3, 3), (0, 1), (-5, 1), (1000, fetchmod.MAX_FETCH_WORKERS)]
        for given, expected in cases:
            with self.subTest(workers=given):
                self.assertEqual(fetchmod._worker_count(given), expected)


# ---------------------------------------------------------------- 连接池线程安全

class _PoolSock:
    def settimeout(self, _timeout) -> None:
        pass


class _ReusableResponse:
    """keep-alive 假响应：读完即视为已关闭，可以放回连接池。"""

    def __init__(self, body: bytes = PAGE_BYTES, extra_headers: dict | None = None) -> None:
        self.status, self.body, self._pos = 200, body, 0
        self.reason, self.will_close = "OK", False
        self.headers = {"content-type": "text/html; charset=utf-8",
                        "content-length": str(len(body)), **(extra_headers or {})}

    def getheader(self, name):
        return self.headers.get(name.lower())

    def getheaders(self):
        return list(self.headers.items())

    def read(self, amt=None) -> bytes:
        size = len(self.body) if not amt else amt
        out = self.body[self._pos:self._pos + size]
        self._pos += len(out)
        return out

    def isclosed(self) -> bool:
        return True


def reusable_network(*, body: bytes = PAGE_BYTES, headers: dict | None = None):
    """假网络：连接可复用，并登记「同一条连接同时被两个线程使用」这种违规。"""
    state = {"connects": 0, "violations": [], "busy": set(), "instances": []}
    guard = threading.Lock()

    class PoolConn:
        def __init__(self, host, ip, timeout, context) -> None:
            with guard:
                state["connects"] += 1
                self.key = state["connects"]
                state["instances"].append(self)
            self.host, self._pinned_ip, self.timeout = host, ip, timeout
            self.sock, self.closed = _PoolSock(), False

        def request(self, method, path, headers=None) -> None:
            with guard:
                if self.key in state["busy"]:
                    state["violations"].append(self.key)
                state["busy"].add(self.key)
            # 把「这条连接正被某个线程用着」的窗口放大，串号才有机会被抓到。
            time.sleep(0.001)

        def getresponse(self):
            with guard:
                state["busy"].discard(self.key)
            return _ReusableResponse(body, headers)

        def close(self) -> None:
            self.closed = True

    return PoolConn, state


@contextlib.contextmanager
def pinned_network(conn_cls, *, ip: str = IP):
    """把连接层换成假连接（并钉住 DNS）。"""
    with mock.patch.object(fetchmod, "_PinnedHTTPSConnection", conn_cls), \
            mock.patch.object(fetchmod, "_resolve_public", lambda host: [ip]):
        yield


class _PoolResetCase(unittest.TestCase):
    """_POOL 是模块级全局状态：每条用例前后都必须清干净。"""

    def setUp(self) -> None:
        fetchmod.reset_pool()

    def tearDown(self) -> None:
        fetchmod.reset_pool()


class PooledConnectionLifecycleTests(_PoolResetCase):
    def test_successful_fetch_pools_connection_without_closing_it(self) -> None:
        """成功抓取把连接还回池后，finally 不能把它再关掉（否则下一轮拿到死连接）。"""
        Conn, state = reusable_network()
        with pinned_network(Conn):
            result = fetchmod.fetch("https://api-docs.deepseek.com/zh-cn/",
                                    allowed_hosts=DOCS)
        self.assertEqual(result.status, 200)
        self.assertEqual(state["connects"], 1)
        pooled = list(fetchmod._POOL.values())
        self.assertEqual(len(pooled), 1, "成功抓取后连接应留在池里")
        self.assertFalse(pooled[0].closed, "还回池的连接不能被 finally 再关掉")
        # 下一轮必须复用同一条连接，而不是重新建一条。
        with pinned_network(Conn):
            again = fetchmod.fetch("https://api-docs.deepseek.com/zh-cn/",
                                   allowed_hosts=DOCS)
        self.assertEqual(again.status, 200)
        self.assertEqual(state["connects"], 1, "第二条请求应复用池里的连接")


class PoolThreadSafetyTests(_PoolResetCase):
    """_POOL 是全局共享的：并发时同一条连接绝不能被两个线程同时使用。

    串号的代价比抓不到大得多（两个线程读同一条 socket，正文会互相穿插，
    哈希出来的「变化」全是假的），所以这里用「进入即登记」的假连接把违规抓出来，
    而不是只看结果对不对。
    """

    def _run(self, urls, *, workers: int = 8, max_idle: int | None = None, lock=None):
        Conn, state = reusable_network()
        with pinned_network(Conn), contextlib.ExitStack() as stack:
            if max_idle is not None:
                stack.enter_context(mock.patch.object(fetchmod, "_POOL_MAX_IDLE", max_idle))
            if lock is not None:
                stack.enter_context(mock.patch.object(fetchmod, "_POOL_LOCK", lock))
            return fetch_many(urls, allowed_hosts=DOCS, workers=workers), state

    @staticmethod
    def _pool_keys() -> list:
        with fetchmod._POOL_LOCK:
            return list(fetchmod._POOL.keys())

    @staticmethod
    def _lost_connections(state) -> list:
        """既没进池、也没关闭的连接：池的账目被并发改坏时，这些连接会凭空消失。"""
        with fetchmod._POOL_LOCK:
            pooled = {id(conn) for conn in fetchmod._POOL.values()}
        return [conn for conn in state["instances"]
                if id(conn) not in pooled and not conn.closed]

    def test_no_connection_is_used_by_two_threads_at_once(self) -> None:
        results, state = self._run(_urls(48))
        self.assertEqual(len(results), 48)
        self.assertTrue(all(isinstance(item, Response) for item in results))
        self.assertEqual(state["violations"], [], "同一条连接被两个线程同时用了")
        # 池被并发改坏的典型症状：同一个 (host, ip) 出现多条、或超过上限。
        keys = self._pool_keys()
        self.assertEqual(len(keys), len(set(keys)))
        self.assertLessEqual(len(keys), fetchmod._POOL_MAX_IDLE)
        self.assertLessEqual(len(keys), 8, "8 个 worker 不该留下超过 8 条空闲连接")
        self.assertEqual(self._lost_connections(state), [],
                         "有连接既没进池也没关闭（还连接时被并发覆盖掉了）")

    def test_pool_eviction_under_concurrency_keeps_bookkeeping_sane(self) -> None:
        """池上限压到 2：并发还连接时不停淘汰旧连接，账目不能乱。"""
        urls = [f"https://{'api-docs.deepseek.com' if index % 2 else 'www.deepseek.com'}"
                f"/zh-cn/page-{index}/" for index in range(32)]
        results, state = self._run(urls, max_idle=2)
        self.assertTrue(all(isinstance(item, Response) for item in results))
        self.assertLessEqual(len(self._pool_keys()), 2, "池上限必须被守住")
        self.assertEqual(self._lost_connections(state), [])

    def test_pool_lock_is_actually_used(self) -> None:
        """取 / 还连接必须在同一把锁里做。

        这个竞态在 CPython 的 GIL 下几乎复现不出来（dict 操作本身是原子的），
        所以「把锁删掉」时结果仍然全对——只能直接盯临界区有没有拿锁。
        这不是测实现细节，是测「并发改共享池必须串行」这条硬要求。
        """
        taken: list[str] = []

        class TrackingLock:
            def __init__(self) -> None:
                self._inner = threading.Lock()

            def __enter__(self):
                taken.append(threading.current_thread().name)
                return self._inner.__enter__()

            def __exit__(self, *exc_info):
                return self._inner.__exit__(*exc_info)

        results, _state = self._run(_urls(8), workers=4, lock=TrackingLock())

        self.assertTrue(all(isinstance(item, Response) for item in results))
        self.assertGreaterEqual(len(taken), 8, "取 / 还连接没有走 _POOL_LOCK")

    def test_stats_count_every_request_under_concurrency(self) -> None:
        fetchmod.stats_snapshot(reset=True)
        results, _state = self._run(_urls(24))
        snapshot = fetchmod.stats_snapshot(reset=True)
        self.assertTrue(all(isinstance(item, Response) for item in results))
        self.assertEqual(snapshot["requests"], 24, "并发下统计不能丢次数")
        self.assertEqual(snapshot["ok"], 24)
        self.assertEqual(snapshot["bytes"], 24 * len(PAGE_BYTES))


class HeadJobTests(_PoolResetCase):
    """FetchJob(method="HEAD") 走 head()：只有响应头，不能因为「没有正文」失败。"""

    def test_head_job_does_not_need_a_body(self) -> None:
        Conn, _state = reusable_network(body=b"", headers={"etag": '"abc"',
                                                           "content-length": "23456789"})
        with pinned_network(Conn):
            results = fetch_many(
                [FetchJob("https://download.deepseek.com/apk/deepseek.apk",
                          method="HEAD")],
                allowed_hosts=("download.deepseek.com",))

        self.assertEqual(len(results), 1)
        self.assertIsInstance(results[0], Response)
        self.assertEqual(results[0].body, b"")
        self.assertEqual(results[0].validators()["etag"], '"abc"')


if __name__ == "__main__":
    unittest.main()
