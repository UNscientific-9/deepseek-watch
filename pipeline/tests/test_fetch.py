"""fetch.py 的测试：安全边界 + 失败语义。

两条原则贯穿全文件：
  1. 安全边界不能被改松（白名单、跳转、DNS、钉 IP）；
  2. **失败不能被当成成功**（半截正文、断网、验证码页、空正文都必须抛错）。
第二条是本项目最容易做错的地方，也是 D0/D15/D24/D25 的落点。
"""

from __future__ import annotations

import contextlib
import gzip
import http.client
import json
import socket
import ssl
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest import mock

from pipeline import api, config, fetch as fetchmod
from pipeline.fetch import (
    ContentError, FetchBudgetExceeded, FetchError, HTTPStatusError, ParseError,
    Response, TooLarge, UnsafeURL, _host_allowed, _read_body, _resolve_public,
    fetch, fetch_json, fetch_with_retry, head, is_retryable, looks_like_challenge,
    validate_url,
)

DOCS = config.task("docs.pages")["allowed_hosts"]
GH = config.DSH_ALLOWED_HOSTS


# ---------------------------------------------------------------- 假网络

class FakeResponse:
    """够 http.client.HTTPResponse 用的假响应。"""

    def __init__(self, status: int = 200, body: bytes = b"", headers=None,
                 reason: str = "OK", read_error: BaseException | None = None) -> None:
        self.status = status
        self.body = body
        self._pos = 0
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.reason = reason
        self.read_error = read_error

    def getheader(self, name: str):
        return self.headers.get(name.lower())

    def getheaders(self):
        return list(self.headers.items())

    def read(self, amt: int | None = None) -> bytes:
        if self.read_error is not None:
            raise self.read_error
        if self._pos >= len(self.body):
            return b""
        size = len(self.body) if not amt else amt
        out = self.body[self._pos:self._pos + size]
        self._pos += len(out)
        return out


def html(body: str, **kwargs) -> FakeResponse:
    raw = body.encode("utf-8")
    return FakeResponse(body=raw, headers={
        "Content-Type": "text/html; charset=utf-8",
        "Content-Length": str(len(raw)),
    }, **kwargs)


def fake_network(responses, *, error_on_connect: BaseException | None = None):
    """把连接层换掉；返回 (Conn 类, 状态字典)。"""
    state = {"i": 0, "requests": []}

    class FakeConn:
        def __init__(self, host: str, ip: str, timeout: float, context) -> None:
            pass

        def request(self, method: str, path: str, headers=None) -> None:
            if error_on_connect is not None:
                raise error_on_connect
            state["requests"].append((method, path))

        def getresponse(self):
            index = min(state["i"], len(responses) - 1)
            state["i"] += 1
            return responses[index]

        def close(self) -> None:
            pass

    return FakeConn, state


def _expire_budget() -> None:
    """把整轮预算弄成「已经用完」。不用 sleep：Windows 上 sleep 的推进不可靠。"""
    fetchmod.set_round_deadline(0.01)
    guard = time.monotonic() + 5.0
    while fetchmod.round_remaining() > 0 and time.monotonic() < guard:
        pass


def with_fake_network(responses, *, ip="93.184.216.34", error_on_connect=None):
    Conn, state = fake_network(responses, error_on_connect=error_on_connect)
    patches = [
        mock.patch.object(fetchmod, "_PinnedHTTPSConnection", Conn),
        mock.patch.object(fetchmod, "_resolve_public", lambda host: [ip]),
    ]
    return patches, state


@contextlib.contextmanager
def fake_net(responses, *, ip="93.184.216.34"):
    """装上假网络的上下文：用例只关心状态字典。"""
    Conn, state = fake_network(responses)
    with mock.patch.object(fetchmod, "_PinnedHTTPSConnection", Conn), \
         mock.patch.object(fetchmod, "_resolve_public", lambda host: [ip]):
        yield state


# ---------------------------------------------------------------- 连接复用

class _ReusableResponse(FakeResponse):
    """支持 keep-alive 判定的假响应：读完即视为已关闭。"""

    def __init__(self, *args, will_close: bool = False, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.will_close = will_close

    def isclosed(self) -> bool:
        return True


class _PoolSock:
    def settimeout(self, _timeout) -> None:
        pass


def reusable_network(responses, *, ip="93.184.216.34"):
    """可复用连接的网络假件；返回 (Conn 类, 状态)。"""
    state = {"i": 0, "connects": 0, "requests": [], "fail_next": False}

    class PoolConn:
        def __init__(self, host: str, ip: str, timeout: float, context) -> None:
            state["connects"] += 1
            self.host = host
            self._pinned_ip = ip
            self.timeout = timeout
            self.sock = _PoolSock()
            self.closed = False

        def request(self, method: str, path: str, headers=None) -> None:
            state["requests"].append((method, path))

        def getresponse(self):
            if state["fail_next"]:
                state["fail_next"] = False
                raise http.client.RemoteDisconnected("stale idle connection")
            index = min(state["i"], len(responses) - 1)
            state["i"] += 1
            return responses[index]

        def close(self) -> None:
            self.closed = True

    return PoolConn, state


@contextlib.contextmanager
def pooled_net(responses):
    Conn, state = reusable_network(responses)
    with mock.patch.object(fetchmod, "_PinnedHTTPSConnection", Conn), \
         mock.patch.object(fetchmod, "_resolve_public", lambda host: ["93.184.216.34"]):
        yield state


class ConnectionReuseTests(unittest.TestCase):
    """GET / HEAD 的 keep-alive 连接要复用；服务端要求关闭 / 连接过期时不复用。"""

    URL = "https://api-docs.deepseek.com/zh-cn/"

    def tearDown(self) -> None:
        fetchmod.reset_pool()

    def _fetch_twice(self, responses):
        with pooled_net(responses) as state:
            fetch(self.URL, allowed_hosts=DOCS)
            fetch(self.URL, allowed_hosts=DOCS)
        return state

    @staticmethod
    def _response(*, will_close: bool = False) -> "_ReusableResponse":
        body = b"<html><body>ok</body></html>"
        return _ReusableResponse(
            body=body, will_close=will_close,
            headers={"Content-Type": "text/html; charset=utf-8",
                     "Content-Length": str(len(body))})

    def test_get_connection_is_reused(self) -> None:
        state = self._fetch_twice([self._response(), self._response()])
        self.assertEqual(state["connects"], 1, "两次 GET 应复用同一条连接")
        self.assertEqual(len(state["requests"]), 2)

    def _local_exchange(self, response: bytes, *, expire: bool) -> tuple[socket.socket, BaseException | None]:
        host, ip = "pool.test", "192.0.2.31"
        with socket.create_server(("127.0.0.1", 0)) as listener:
            listener.settimeout(5)
            client = socket.create_connection(listener.getsockname(), timeout=5)
            self.addCleanup(client.close)
            server, _ = listener.accept()
        self.addCleanup(server.close)
        server.settimeout(5)
        conn = fetchmod._PinnedHTTPSConnection(host, ip, 5, fetchmod._SSL_CONTEXT)
        self.addCleanup(conn.close)
        conn.sock = client
        fetchmod._pool_conn(host, ip, conn)
        fetchmod._DNS_CACHE[host] = (time.monotonic(), [ip])
        self.addCleanup(fetchmod._DNS_CACHE.pop, host, None)
        self.addCleanup(fetchmod.clear_round_deadline)
        with ThreadPoolExecutor(max_workers=1) as pool, server.makefile("rb") as request:
            result = pool.submit(fetch, f"https://{host}/", allowed_hosts=(host,), timeout=5)
            self.assertEqual(request.readline(), b"GET / HTTP/1.1\r\n")
            http.client.parse_headers(request)
            if expire:
                _expire_budget()
            server.sendall(response)
            # 保留异常栈，避免垃圾回收替请求路径关闭仍持有的响应。
            return client, result.exception(timeout=6)

    def test_budget_expiring_after_headers_closes_connection(self) -> None:
        client, error = self._local_exchange(
            b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nbody", expire=True)
        self.assertIsInstance(error, FetchBudgetExceeded)
        self.assertEqual(client.fileno(), -1)

    def test_redirect_closes_partially_read_response(self) -> None:
        client, error = self._local_exchange(
            b"HTTP/1.1 302 Found\r\nConnection: close\r\nContent-Length: 8192\r\n"
            b"Location: https://blocked.test/\r\n\r\n" + b"x" * 8192, expire=False)
        self.assertIsInstance(error, UnsafeURL)
        self.assertEqual(client.fileno(), -1)

    def test_connection_close_response_is_not_reused(self) -> None:
        state = self._fetch_twice([
            self._response(will_close=True), self._response(will_close=True)])
        self.assertEqual(state["connects"], 2, "服务端要求关闭时不能复用")

    def test_stale_pooled_connection_is_retried_fresh(self) -> None:
        with pooled_net([self._response(), self._response()]) as state:
            fetch(self.URL, allowed_hosts=DOCS)
            state["fail_next"] = True  # 下一次复用的空闲连接已被服务端关掉
            response = fetch(self.URL, allowed_hosts=DOCS)
        self.assertEqual(response.status, 200)
        self.assertEqual(state["connects"], 2, "过期连接应换新连接重试一次")


# ---------------------------------------------------------------- URL 校验

class UrlValidationTests(unittest.TestCase):
    def test_accepts_official_hosts(self) -> None:
        for url in (
            "https://api-docs.deepseek.com/zh-cn/",
            "https://www.deepseek.com/zh/",
            "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/",
        ):
            with self.subTest(url=url):
                self.assertTrue(validate_url(url, allowed_hosts=DOCS).hostname)

    def test_rejects_unsafe_urls(self) -> None:
        unsafe = {
            "明文 http": "http://api-docs.deepseek.com/",
            "后缀混淆": "https://api-docs.deepseek.com.evil.example/",
            "非默认端口": "https://api-docs.deepseek.com:8443/",
            "带凭据": "https://user:fake@api-docs.deepseek.com/",
            "非白名单": "https://evil.example/",
            "端口 0": "https://api-docs.deepseek.com:0/",
            "其它来源": "https://api.github.com/repos/x/y",
        }
        for name, url in unsafe.items():
            with self.subTest(case=name):
                with self.assertRaises(UnsafeURL):
                    validate_url(url, allowed_hosts=DOCS)

    def test_ip_literal_rejected_even_when_whitelisted(self) -> None:
        """白名单里就算写了 IP，也不许直接抓 IP —— 这条以前其实没被测到。"""
        with self.assertRaises(UnsafeURL) as caught:
            validate_url("https://127.0.0.1/", allowed_hosts=("127.0.0.1",))
        self.assertIn("IP 字面量", caught.exception.reason)

    def test_missing_whitelist_is_rejected(self) -> None:
        with self.assertRaises(UnsafeURL):
            validate_url("https://api-docs.deepseek.com/", allowed_hosts=())

    def test_host_suffix_confusion_is_rejected(self) -> None:
        self.assertTrue(_host_allowed("api-docs.deepseek.com", ("deepseek.com",)))
        self.assertFalse(_host_allowed("evildeepseek.com", ("deepseek.com",)))
        self.assertFalse(_host_allowed("evil-deepseek.com", ("deepseek.com",)))


# ---------------------------------------------------------------- 重定向

class RedirectTests(unittest.TestCase):
    def test_same_host_redirect_is_followed(self) -> None:
        location = "https://api-docs.deepseek.com/zh-cn/new/"
        responses = [
            FakeResponse(status=302, headers={"Location": location}),
            html("<html><body>ok</body></html>"),
        ]
        with fake_net(responses) as state:
            response = fetch("https://api-docs.deepseek.com/zh-cn/old/", allowed_hosts=DOCS)
        self.assertEqual(response.redirects, 1)
        self.assertEqual(response.final_url, location)
        self.assertEqual(len(state["requests"]), 2)

    def test_redirect_to_other_host_is_rejected(self) -> None:
        """每一跳都要重新校验：跳到非白名单必须当场拒绝。"""
        with fake_net([FakeResponse(status=302, headers={"Location": "https://evil.example/x"})]):
            with self.assertRaises(UnsafeURL):
                fetch("https://api-docs.deepseek.com/zh-cn/", allowed_hosts=DOCS)

    def test_too_many_redirects_is_rejected(self) -> None:
        loop = "https://api-docs.deepseek.com/loop/"
        responses = [FakeResponse(status=302, headers={"Location": loop})]
        with fake_net(responses) as state:
            with self.assertRaises(FetchError) as caught:
                fetch("https://api-docs.deepseek.com/zh-cn/", allowed_hosts=DOCS)
        self.assertIn("重定向超过", caught.exception.reason)
        self.assertEqual(len(state["requests"]), fetchmod.MAX_REDIRECTS + 1)

    def test_non_ascii_redirect_path_is_encoded(self) -> None:
        responses = [
            FakeResponse(status=302, headers={
                "Location": "https://api-docs.deepseek.com/zh-cn/%E4%B8%AD%E6%96%87/"}),
            html("<html><body>ok</body></html>"),
        ]
        with fake_net(responses) as state:
            fetch("https://api-docs.deepseek.com/zh-cn/", allowed_hosts=DOCS)
        self.assertIn("%E4%B8%AD%E6%96%87", state["requests"][1][1])


# ---------------------------------------------------------------- DNS / 钉 IP

class DnsAndBudgetTests(unittest.TestCase):
    def _resolve_with(self, ip: str):
        fetchmod._DNS_CACHE.clear()
        infos = [(2, 1, 6, "", (ip, 443))]
        with mock.patch.object(fetchmod.socket, "getaddrinfo", return_value=infos):
            try:
                return _resolve_public("api-docs.deepseek.com")
            finally:
                fetchmod._DNS_CACHE.clear()

    def test_dns_resolution_rules(self) -> None:
        """私有地址 / NAT64 / IPv4-mapped 都要拒；公网地址要放行。"""
        rejected = {
            "链路本地": "169.254.169.254",
            # 64:ff9b::/96 的 is_global 是 True，但能映射到内网 IPv4。
            "NAT64 前缀": "64:ff9b::a00:1",
            "IPv4-mapped": "::ffff:127.0.0.1",
        }
        for name, ip in rejected.items():
            with self.subTest(case=name):
                with self.assertRaises(UnsafeURL):
                    self._resolve_with(ip)
        self.assertEqual(self._resolve_with("93.184.216.34"), ["93.184.216.34"])

    def test_budget_exhausted_has_its_own_kind(self) -> None:
        """预算耗尽 ≠ 对方挂了：上层要能把「没比完」和「没抓到」分开（D24/D25）。"""
        _expire_budget()
        try:
            with self.assertRaises(FetchBudgetExceeded) as caught:
                fetch("https://api-docs.deepseek.com/zh-cn/", allowed_hosts=DOCS)
        finally:
            fetchmod.clear_round_deadline()
        self.assertEqual(caught.exception.kind, "budget")
        self.assertFalse(is_retryable(caught.exception))
        self.assertIsNone(fetchmod.round_remaining())

    def test_budget_stops_during_body_read(self) -> None:
        class SlowResponse(FakeResponse):
            def read(self, amt=None):
                raise AssertionError("预算已到，不应继续读取正文")

        _expire_budget()
        try:
            with self.assertRaises(FetchBudgetExceeded):
                _read_body(SlowResponse(), "https://api-docs.deepseek.com/")
        finally:
            fetchmod.clear_round_deadline()


# ---------------------------------------------------------------- 正文完整性

class BodyIntegrityTests(unittest.TestCase):
    URL = "https://api-docs.deepseek.com/"

    def test_truncated_body_is_rejected(self) -> None:
        """声明 1000 字节只收到 100：必须报错，不能把半截当完整（D25）。"""
        response = FakeResponse(body=b"x" * 100, headers={"Content-Length": "1000"})
        with self.assertRaises(ParseError) as caught:
            _read_body(response, self.URL)
        self.assertIn("正文不完整", caught.exception.reason)

    def test_incomplete_body_is_rejected(self) -> None:
        """空正文 / 声明长度超上限，都不能被当成完整正文。"""
        for name, response, error in (
            ("空正文", FakeResponse(body=b"", headers={"Content-Length": "5000"}), ParseError),
            ("声明超限", FakeResponse(
                headers={"Content-Length": str(fetchmod.MAX_COMPRESSED_BYTES + 1)}), TooLarge),
        ):
            with self.subTest(case=name):
                with self.assertRaises(error):
                    _read_body(response, self.URL)

    def test_complete_body_passes(self) -> None:
        raw = b"<html>ok</html>"
        response = FakeResponse(body=raw, headers={"Content-Length": str(len(raw))})
        self.assertEqual(_read_body(response, self.URL), raw)

    def test_truncated_gzip_is_rejected(self) -> None:
        raw = gzip.compress(b"a" * 100)
        with self.assertRaises(ParseError):
            fetchmod._decompress_limited(raw[: len(raw) // 2], "gzip", "https://x/")

    def test_multi_member_gzip_is_fully_decoded(self) -> None:
        raw = gzip.compress(b"a" * 100) + gzip.compress(b"b" * 100)
        self.assertEqual(
            fetchmod._decompress_limited(raw, "gzip", "https://x/"), b"a" * 100 + b"b" * 100
        )

    def test_bad_compression_is_rejected(self) -> None:
        """不认识的编码 / 解压炸弹都必须报错，不能把压缩流当正文。"""
        cases = {
            "未知编码": (b"\x1b.\x00\xbe", "br", ParseError),
            "解压炸弹": (gzip.compress(b"\0" * (fetchmod.MAX_BODY_BYTES + 1)), "gzip", TooLarge),
        }
        for name, (raw, encoding, error) in cases.items():
            with self.subTest(case=name):
                with self.assertRaises(error):
                    fetchmod._decompress_limited(raw, encoding, "https://x/")


# ---------------------------------------------------------------- 失败语义

class FailureSemanticsTests(unittest.TestCase):
    URL = "https://api-docs.deepseek.com/zh-cn/"

    def test_read_error_becomes_fetch_error(self) -> None:
        """读到一半断网必须算「抓取失败」，不能穿透成原生异常。"""
        responses = [FakeResponse(read_error=ConnectionResetError(104, "reset"))]
        with fake_net(responses):
            with self.assertRaises(FetchError) as caught:
                fetch(self.URL, allowed_hosts=DOCS)
        self.assertNotIsInstance(caught.exception, (ConnectionResetError, OSError))
        self.assertIn("读取正文失败", caught.exception.reason)

    def test_read_error_is_retried(self) -> None:
        responses = [FakeResponse(read_error=ConnectionResetError(104, "reset"))]
        with fake_net(responses) as state:
            with self.assertRaises(FetchError):
                fetch_with_retry(self.URL, allowed_hosts=DOCS, backoff=0, retries=2)
        self.assertEqual(len(state["requests"]), 3)

    def test_empty_200_body_is_rejected(self) -> None:
        responses = [FakeResponse(body=b"", headers={"Content-Type": "text/html"})]
        with fake_net(responses):
            with self.assertRaises(ContentError):
                fetch(self.URL, allowed_hosts=DOCS)

    def test_allow_empty_retries_once_then_returns_empty_response(self) -> None:
        responses = [FakeResponse(body=b"", headers={"Content-Type": "text/html"}),
                     FakeResponse(body=b"", headers={"Content-Type": "text/html"})]
        with fake_net(responses) as state:
            response = fetch_with_retry(self.URL, allowed_hosts=DOCS, allow_empty=True, backoff=0)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.body, b"")
        self.assertEqual(len(state["requests"]), 2)

    def test_allow_empty_recovers_if_second_attempt_has_body(self) -> None:
        responses = [FakeResponse(body=b"", headers={"Content-Type": "text/html"}),
                     FakeResponse(body=b"<html>ok</html>", headers={"Content-Type": "text/html"})]
        with fake_net(responses) as state:
            response = fetch_with_retry(self.URL, allowed_hosts=DOCS, allow_empty=True, backoff=0)
        self.assertEqual(response.text, "<html>ok</html>")
        self.assertEqual(len(state["requests"]), 2)

    def test_allow_empty_retries_again_after_retryable_error(self) -> None:
        """R5-1：空 200 立即重抓遇 503 后，下一轮重试里的空 200 仍要再抓一次。"""
        responses = [
            FakeResponse(body=b"", headers={"Content-Type": "text/html"}),
            FakeResponse(status=503, body=b"busy", headers={"Content-Type": "text/plain"}),
            FakeResponse(body=b"", headers={"Content-Type": "text/html"}),
            FakeResponse(body=b"<html>ok</html>", headers={"Content-Type": "text/html"}),
        ]
        with fake_net(responses) as state:
            response = fetch_with_retry(self.URL, allowed_hosts=DOCS, allow_empty=True,
                                        backoff=0, retries=2)
        self.assertEqual(response.text, "<html>ok</html>")
        self.assertEqual(len(state["requests"]), 4)

    def test_fetch_job_forwards_allow_empty(self) -> None:
        """R5-4：FetchJob / fetch_many 路径不能丢掉 allow_empty。"""
        seen: dict = {}

        def fake_retry(url, **kwargs):
            seen.update(kwargs)
            return Response(url=url, final_url=url, status=200, body=b"ok")

        with mock.patch.object(fetchmod, "fetch_with_retry", side_effect=fake_retry):
            results = fetchmod.fetch_many(
                [fetchmod.FetchJob(url=self.URL, allow_empty=True)], allowed_hosts=DOCS)
        self.assertEqual(len(results), 1)
        self.assertIsInstance(results[0], Response)
        self.assertTrue(seen.get("allow_empty"))

    def test_404_is_not_retried(self) -> None:
        with mock.patch.object(fetchmod, "fetch",
                               side_effect=HTTPStatusError("u", "HTTP 404", status=404)) as patched:
            with self.assertRaises(HTTPStatusError):
                fetch_with_retry("https://api-docs.deepseek.com/", allowed_hosts=DOCS, backoff=0)
        self.assertEqual(patched.call_count, 1)

    def test_retryable_classification(self) -> None:
        self.assertTrue(is_retryable(HTTPStatusError("u", "HTTP 503", status=503)))
        self.assertTrue(is_retryable(HTTPStatusError("u", "HTTP 429", status=429)))
        # Cloudflare 回源故障：瞬时错误，必须重试（D0：宁可多抓一遍）。
        for status in (521, 522, 524):
            with self.subTest(status=status):
                self.assertTrue(is_retryable(
                    HTTPStatusError("u", "HTTP %d" % status, status=status)))
        self.assertFalse(is_retryable(HTTPStatusError("u", "HTTP 404", status=404)))
        self.assertFalse(is_retryable(UnsafeURL("u", "x")))
        self.assertFalse(is_retryable(TooLarge("u", "x")))
        self.assertFalse(is_retryable(ParseError("u", "x")))
        self.assertFalse(is_retryable(ContentError("u", "x")))
        self.assertFalse(is_retryable(FetchBudgetExceeded("u", "x")))
        self.assertTrue(is_retryable(FetchError("u", "连接失败")))

    @staticmethod
    def _flaky(calls: dict):
        def fake_fetch(url, **_kwargs):
            calls["n"] += 1
            if calls["n"] < 3:
                raise HTTPStatusError(url, "HTTP 503", status=503)
            return "ok"
        return fake_fetch

    def test_retries_then_succeeds(self) -> None:
        calls = {"n": 0}
        with mock.patch.object(fetchmod, "fetch", side_effect=self._flaky(calls)):
            self.assertEqual(fetch_with_retry("https://x/", allowed_hosts=DOCS, backoff=0), "ok")
        self.assertEqual(calls["n"], 3)

    def test_retry_backoff_uses_retry_linear(self) -> None:
        """非零退避必须真的按 retry.linear 算：全部 backoff=0 会把接线错误藏住。"""
        calls = {"n": 0}
        sleeps: list[float] = []
        with mock.patch.object(fetchmod, "fetch", side_effect=self._flaky(calls)), \
                mock.patch.object(fetchmod.time, "sleep", side_effect=sleeps.append):
            self.assertEqual(fetch_with_retry("https://x/", allowed_hosts=DOCS,
                                              backoff=1.0, retries=2), "ok")
        self.assertEqual(sleeps, [1.0, 2.0])


# ---------------------------------------------------------------- 验证码页

class ChallengeTests(unittest.TestCase):
    def test_challenge_detection(self) -> None:
        """拦截页要认出来（标题 / 长页面 / 中文）；正常文档页与 JSON 不能误杀。

        误杀 = 漏报，所以「不该判成拦截页」的样本和「该判成」的一样重要。
        """
        flagged = {
            "Cloudflare 标题": "<html><title>Just a moment...</title><body>x</body></html>",
            # 拦截页也可能很长（实测有 14k 字符的），只看标题也能认出来。
            "超长拦截页": ("<html><title>Attention Required! | Cloudflare</title>"
                       + "x" * 14000 + "</html>"),
            "中文拦截页": "<html><title>人机验证</title></html>",
        }
        for name, body in flagged.items():
            with self.subTest(case=name):
                self.assertTrue(looks_like_challenge(body, content_type="text/html"))
        # 错误码文档里本来就有 access denied，正文长、标题正常，不能误杀。
        clean = {
            "正文含 access denied": (
                "<html><title>错误码 - DeepSeek API Docs</title><body>"
                + "access denied 是一种错误码。" * 500 + "</body></html>", "text/html"),
            "聊天页大小": ("<html><title>DeepSeek</title><body>" + "x" * 8400 + "</body></html>",
                      "text/html"),
            "JSON": ('{"access denied": true}', "application/json"),
        }
        for name, (body, content_type) in clean.items():
            with self.subTest(case=name):
                self.assertEqual(looks_like_challenge(body, content_type=content_type), "")

    def test_challenge_page_is_never_returned_as_content(self) -> None:
        """接上调用方：200 的拦截页必须抛 ContentError，不能当成页面正文。"""
        responses = [html("<html><title>Attention Required! | Cloudflare</title></html>")]
        with fake_net(responses):
            with self.assertRaises(ContentError) as caught:
                fetch("https://api-docs.deepseek.com/zh-cn/", allowed_hosts=DOCS)
        self.assertIn("验证码", caught.exception.reason)

    def test_brand_marker_missing_is_rejected(self) -> None:
        """WAF / 错误页换成通用壳时，结构可能看起来正常，但缺少品牌字样。"""
        responses = [html("<html><title>Example Page</title><body>Welcome to our documentation portal.</body></html>")]
        with fake_net(responses):
            with self.assertRaises(ContentError) as caught:
                fetch("https://api-docs.deepseek.com/zh-cn/", allowed_hosts=DOCS,
                      must_contain=("deepseek",))
        self.assertIn("品牌标识", caught.exception.reason)

    def test_brand_marker_present_passes(self) -> None:
        responses = [html("<html><title>DeepSeek API Docs</title><body>正文</body></html>")]
        with fake_net(responses):
            response = fetch("https://api-docs.deepseek.com/zh-cn/", allowed_hosts=DOCS,
                             must_contain=("deepseek",))
        self.assertEqual(response.status, 200)


# ---------------------------------------------------------------- HEAD

class HeadTests(unittest.TestCase):
    URL = "https://download.deepseek.com/apk/deepseek.apk"
    HOSTS = ("download.deepseek.com",)

    def test_head_returns_validators(self) -> None:
        responses = [FakeResponse(headers={"ETag": '"abc"', "Content-Length": "123"})]
        with fake_net(responses):
            response = head(self.URL, allowed_hosts=self.HOSTS)
        self.assertEqual(response.validators()["etag"], '"abc"')

    def test_head_without_validators_is_not_fetched(self) -> None:
        """没有 ETag / Last-Modified / Content-Length 就无法判断有没有变，
        必须算「没抓到」，不能默认成「没变化」。"""
        with fake_net([FakeResponse(headers={})]):
            with self.assertRaises(ContentError):
                head(self.URL, allowed_hosts=self.HOSTS)


# ---------------------------------------------------------------- JSON 与重试

class JsonTests(unittest.TestCase):
    def _json_response(self, payload) -> Response:
        raw = json.dumps(payload).encode()
        return Response(url="u", final_url="u", status=200, body=raw,
                        headers={"content-type": "application/json"})

    def test_fetch_json_uses_retry(self) -> None:
        calls = {"n": 0}

        def fake_fetch(*_a, **_k):
            calls["n"] += 1
            if calls["n"] < 3:
                raise HTTPStatusError("u", "HTTP 503", status=503)
            return self._json_response({"ok": True})

        with mock.patch.object(fetchmod, "fetch", side_effect=fake_fetch), \
                mock.patch.object(fetchmod.time, "sleep"):
            self.assertEqual(fetch_json("https://api.github.com/x", allowed_hosts=GH)["ok"], True)
        self.assertEqual(calls["n"], 3)

    def test_fetch_json_rejects_wrong_content_type(self) -> None:
        with mock.patch.object(fetchmod, "fetch", return_value=Response(
                url="u", final_url="u", status=200, body=b"<html>",
                headers={"content-type": "text/html"})):
            with self.assertRaises(ParseError):
                fetch_json("https://api.github.com/x", allowed_hosts=GH)

    def test_fetch_json_rejects_wrong_top_level(self) -> None:
        with mock.patch.object(fetchmod, "fetch", return_value=self._json_response({"a": 1})):
            with self.assertRaises(ParseError):
                fetch_json("https://api.github.com/x", allowed_hosts=GH, expect=list)


# ---------------------------------------------------------------- 脱敏与复用

class MiscTests(unittest.TestCase):
    def test_fetch_error_does_not_echo_secrets(self) -> None:
        url = "https://user:fake@api-docs.deepseek.com/x?api_key=abcd1234"
        message = str(UnsafeURL(url, "测试\x00注入"))
        self.assertNotIn("fake", message)
        self.assertNotIn("abcd1234", message)
        self.assertIn("***@", message)
        self.assertNotIn("\x00", message)

    def test_ssl_context_is_created_once(self) -> None:
        with fake_net([html("<html><body>ok</body></html>")]):
            with mock.patch.object(ssl, "create_default_context",
                                   side_effect=AssertionError("不该每次请求都建 SSL 上下文")):
                fetch("https://api-docs.deepseek.com/zh-cn/", allowed_hosts=DOCS)


class ConditionalRequestTests(unittest.TestCase):
    URL = "https://api-docs.deepseek.com/zh-cn/"

    def _fetch_with(self, responses, headers, **kwargs):
        with fake_net(responses) as state:
            response = fetch(self.URL, allowed_hosts=DOCS, extra_headers=headers, **kwargs)
        return response, state

    def test_304_is_a_valid_answer(self) -> None:
        """304 = 服务端确认「和你手里那份一样」，是「没变化」的合法证据。"""
        response, _state = self._fetch_with(
            [FakeResponse(status=304, headers={"ETag": '"abc"'})], {"If-None-Match": '"abc"'})
        self.assertEqual(response.status, 304)
        self.assertEqual(response.validators()["etag"], '"abc"')

    def test_304_with_mismatched_etag_is_a_failure(self) -> None:
        """304 必须回本轮的 ETag：异常 CDN 恒回 304 时不能静默「没变化」。"""
        with fake_net([FakeResponse(status=304, headers={"ETag": '"other"'})]):
            with self.assertRaises(FetchError) as caught:
                fetch(self.URL, allowed_hosts=DOCS, extra_headers={"If-None-Match": '"abc"'})
        self.assertIn("ETag", str(caught.exception))

    def test_304_without_etag_refetches_full_body(self) -> None:
        """只带 ETag 条件的 304 却没回 ETag：不能信，丢掉条件头重抓一次全文。"""
        responses = [FakeResponse(status=304, headers={}),
                     html("<html><body>真的内容</body></html>")]
        response, state = self._fetch_with(responses, {"If-None-Match": '"abc"'})
        self.assertEqual(response.status, 200)
        self.assertTrue(response.body)
        self.assertEqual(state["i"], 2, "应该重抓一次无条件请求")

    def test_304_with_matching_last_modified_is_valid(self) -> None:
        """只发 If-Modified-Since 时，核对返回的 Last-Modified 也算证明「没变」。"""
        stamp = "Wed, 21 Oct 2015 07:28:00 GMT"
        response, state = self._fetch_with(
            [FakeResponse(status=304, headers={"Last-Modified": stamp})],
            {"If-Modified-Since": stamp})
        self.assertEqual(response.status, 304)
        self.assertEqual(state["i"], 1)

    def test_304_without_any_validator_is_a_failure(self) -> None:
        """无条件请求也回 304：没有可校验的东西，绝不能当「没变化」。"""
        with fake_net([FakeResponse(status=304, headers={})]):
            with self.assertRaises(FetchError):
                fetch(self.URL, allowed_hosts=DOCS)

    def test_retry_after_is_honoured(self) -> None:
        """429 带 Retry-After 时按服务端要求等，不能只睡 1s 白撞。"""
        sleeps: list[float] = []
        calls = {"n": 0}

        def fake_fetch(*_args, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise HTTPStatusError("u", "HTTP 429", status=429, retry_after=7)
            return html("<html><body>ok</body></html>")

        with mock.patch.object(fetchmod, "fetch", side_effect=fake_fetch), \
                mock.patch.object(fetchmod.time, "sleep", side_effect=sleeps.append):
            fetch_with_retry(self.URL, allowed_hosts=DOCS, retries=1)
        self.assertEqual(sleeps, [7.0])

    def test_retry_after_accepts_all_http_date_formats_and_preserves_fallback(self) -> None:
        weekdays = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
        weekdays_long = ("Monday", "Tuesday", "Wednesday", "Thursday",
                         "Friday", "Saturday", "Sunday")
        months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
                  "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

        def http_dates(moment: datetime) -> tuple[str, str, str]:
            short = weekdays[moment.weekday()]
            long = weekdays_long[moment.weekday()]
            month = months[moment.month - 1]
            clock = f"{moment.hour:02d}:{moment.minute:02d}:{moment.second:02d}"
            return (
                f"{short}, {moment.day:02d} {month} {moment.year:04d} {clock} GMT",
                f"{long}, {moment.day:02d}-{month}-{moment.year % 100:02d} {clock} GMT",
                f"{short} {month} {moment.day:2d} {clock} {moment.year:04d}",
            )

        anchor = datetime.now(timezone.utc).replace(microsecond=0)
        target = anchor + timedelta(seconds=120)
        for header in http_dates(target):
            with self.subTest(header=header):
                started = datetime.now(timezone.utc)
                wait = fetchmod._retry_after_seconds(header)
                finished = datetime.now(timezone.utc)
                self.assertGreaterEqual(wait, (target - finished).total_seconds() - 0.05)
                self.assertLessEqual(wait, (target - started).total_seconds() + 0.05)

        for header, expected in {
            "2": 2.0,
            " 2.25 ": 2.25,
            "120": 120.0,
            "3600": 3600.0,
            "-1": 0.0,
            "NaN": 0.0,
            "Infinity": 0.0,
            "": 0.0,
            "not a date": 0.0,
            f"Fri, 31 Feb {target.year} 12:00:00 GMT": 0.0,
        }.items():
            with self.subTest(header=header):
                self.assertEqual(fetchmod._retry_after_seconds(header), expected)
        self.assertGreater(fetchmod._retry_after_seconds("9" * 400), 30.0)

        future = anchor + timedelta(days=365 * 30)
        started = datetime.now(timezone.utc)
        wait = fetchmod._retry_after_seconds(http_dates(future)[1])
        finished = datetime.now(timezone.utc)
        self.assertGreaterEqual(wait, (future - finished).total_seconds() - 0.05)
        self.assertLessEqual(wait, (future - started).total_seconds() + 0.05)

        past = anchor - timedelta(days=365 * 30)
        self.assertEqual(fetchmod._retry_after_seconds(http_dates(past)[1]), 0.0)

    def test_retry_after_larger_than_inline_wait_is_not_shortened(self) -> None:
        calls = 0

        def request():
            nonlocal calls
            calls += 1
            raise HTTPStatusError(
                self.URL, "HTTP 429", status=429,
                retry_after=fetchmod._retry_after_seconds("120"))

        started = time.monotonic()
        with self.assertRaises(FetchBudgetExceeded) as ctx:
            fetchmod._with_retry(request, retries=1, backoff=1.0)
        elapsed = time.monotonic() - started
        self.assertEqual(calls, 1)
        self.assertLess(elapsed, 5.0)
        self.assertEqual(ctx.exception.status, 429)
        self.assertIn("HTTP 429", ctx.exception.reason)
        self.assertIsInstance(ctx.exception.__cause__, HTTPStatusError)

    def test_only_conditional_headers_are_accepted(self) -> None:
        """凭据不许从 fetch 的后门进来（要带密钥就走 api.py）。"""
        seen: dict[str, str] = {}

        class RecordingConn:
            def __init__(self, *a, **k):
                pass

            def request(self, method, path, headers=None):
                seen.update(headers or {})

            def getresponse(self):
                return html("<html><body>ok</body></html>")

            def close(self):
                pass

        with mock.patch.object(fetchmod, "_PinnedHTTPSConnection", RecordingConn), \
             mock.patch.object(fetchmod, "_resolve_public", lambda host: ["93.184.216.34"]):
            fetch(self.URL, allowed_hosts=DOCS,
                  extra_headers={"Authorization": "Bearer secret",
                                 "If-None-Match": '"x"'})
        self.assertNotIn("Authorization", seen)
        self.assertEqual(seen["If-None-Match"], '"x"')


class _ApiResponse:
    """api.request 用的最小假响应。

    chunks 依次吐出；error 在读时抛出；repeat 恒定返回（模拟挤牙膏）；length 是声明的长度。
    closed / read_called 记在实例上，断言直接查本实例。
    """

    status = 200
    reason = "OK"

    def __init__(self, *, chunks=(), error=None, length=None, repeat=None) -> None:
        self._chunks = list(chunks)
        self._error = error
        self._length = length
        self._repeat = repeat
        self.closed = False
        self.read_called = False

    def getheader(self, name):
        return self._length

    def read(self, amt=None) -> bytes:
        self.read_called = True
        if self._error is not None:
            raise self._error
        if self._repeat is not None:
            return self._repeat
        return self._chunks.pop(0) if self._chunks else b""

    def close(self) -> None:
        self.closed = True


@contextlib.contextmanager
def api_request_patched(response, *, conn=None, **overrides):
    """装上 api 的假依赖；overrides 里以 time.monotonic 特判模块级补丁。"""
    conn = mock.Mock() if conn is None else conn
    patches = [
        mock.patch.object(api, "_resolve_public", return_value=["93.184.216.34"]),
        mock.patch.object(api, "pinned_request", return_value=(response, None, conn)),
        mock.patch.object(api, "api_key", return_value="fake-key"),
    ]
    for name, value in overrides.items():
        if name == "time.monotonic":
            patches.append(mock.patch("pipeline.api.time.monotonic", value))
        else:
            patches.append(mock.patch.object(api, name, value))
    with contextlib.ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        yield conn


class ApiConnectionCloseTests(unittest.TestCase):
    """api.request 必须显式关闭 pinned_request 返回的连接（Connection: close 不复用）。"""

    def test_closes_response_and_connection(self) -> None:
        """读完 / 读失败都要关闭 response 与 conn；读失败还要转成 ApiError。"""
        response = _ApiResponse(chunks=[b'{"data": []}'])
        with api_request_patched(response) as conn:
            self.assertEqual(api.request("/models"), {"data": []})
        self.assertTrue(response.closed)
        conn.close.assert_called_once()

        response = _ApiResponse(error=OSError("connection reset"))
        with api_request_patched(response) as conn:
            with self.assertRaises(api.ApiError) as ctx:
                api.request("/models")
        self.assertIn("读取响应失败", str(ctx.exception))
        self.assertTrue(response.closed)
        conn.close.assert_called_once()


class ApiResponseLimitTests(unittest.TestCase):
    """api 的响应读取必须有大小上限和总截止时间（其它网络出口已有同类保护）。"""

    def _run(self, response, *, patched: dict | None = None):
        with api_request_patched(response, **(patched or {})) as conn:
            with self.assertRaises(api.ApiError) as ctx:
                api.request("/models")
        return ctx.exception, conn, response

    def test_response_limits(self) -> None:
        """声明超限 / 实际超限 / 总读取超时都必须拒绝并关闭连接。"""
        declared = _ApiResponse(length=str(api.MAX_RESPONSE_BYTES + 1))
        exc, conn, _ = self._run(declared)
        self.assertIn("响应超过", str(exc))
        self.assertFalse(declared.read_called)
        self.assertTrue(declared.closed)
        conn.close.assert_called_once()

        huge = _ApiResponse(chunks=[b"x" * 17])
        exc, conn, _ = self._run(huge, patched={"MAX_RESPONSE_BYTES": 16})
        self.assertIn("响应超过 16 字节", str(exc))
        self.assertTrue(huge.closed)
        conn.close.assert_called_once()

        calls = {"n": 0}

        def fake_monotonic() -> float:
            calls["n"] += 1
            return 0.0 if calls["n"] == 1 else 10 ** 9

        trickle = _ApiResponse(repeat=b"x")
        exc, conn, _ = self._run(trickle, patched={"time.monotonic": fake_monotonic})
        self.assertIn("读取响应超时", str(exc))
        self.assertTrue(trickle.closed)
        conn.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
