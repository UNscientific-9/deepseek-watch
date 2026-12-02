"""fetch.py 的测试：安全边界 + 失败语义。

两条原则贯穿全文件：
  1. 安全边界不能被改松（白名单、跳转、DNS、钉 IP）；
  2. **失败不能被当成成功**（半截正文、断网、验证码页、空正文都必须抛错）。
第二条是本项目最容易做错的地方，也是 D0/D15/D24/D25 的落点。
"""

from __future__ import annotations

import gzip
import json
import ssl
import time
import unittest
from unittest import mock

from pipeline import config, fetch as fetchmod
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


# ---------------------------------------------------------------- URL 校验

class UrlValidationTests(unittest.TestCase):
    def test_accepts_official_hosts(self) -> None:
        for url in (
            "https://api-docs.deepseek.com/zh-cn/",
            "https://www.deepseek.com/zh/",
            "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/",
        ):
            self.assertTrue(validate_url(url, allowed_hosts=DOCS).hostname)

    def test_rejects_unsafe_urls(self) -> None:
        for url in (
            "http://api-docs.deepseek.com/",
            "https://api-docs.deepseek.com.evil.example/",
            "https://api-docs.deepseek.com:8443/",
            "https://user:fake@api-docs.deepseek.com/",
            "https://evil.example/",
        ):
            with self.assertRaises(UnsafeURL):
                validate_url(url, allowed_hosts=DOCS)

    def test_ip_literal_rejected_even_when_whitelisted(self) -> None:
        """白名单里就算写了 IP，也不许直接抓 IP —— 这条以前其实没被测到。"""
        with self.assertRaises(UnsafeURL) as caught:
            validate_url("https://127.0.0.1/", allowed_hosts=("127.0.0.1",))
        self.assertIn("IP 字面量", caught.exception.reason)

    def test_port_zero_is_not_treated_as_default(self) -> None:
        with self.assertRaises(UnsafeURL):
            validate_url("https://api-docs.deepseek.com:0/", allowed_hosts=DOCS)

    def test_missing_whitelist_is_rejected(self) -> None:
        with self.assertRaises(UnsafeURL):
            validate_url("https://api-docs.deepseek.com/", allowed_hosts=())

    def test_host_suffix_confusion_is_rejected(self) -> None:
        self.assertTrue(_host_allowed("api-docs.deepseek.com", ("deepseek.com",)))
        self.assertFalse(_host_allowed("evildeepseek.com", ("deepseek.com",)))
        self.assertFalse(_host_allowed("evil-deepseek.com", ("deepseek.com",)))

    def test_other_source_hosts_are_not_accepted(self) -> None:
        with self.assertRaises(UnsafeURL):
            validate_url("https://api.github.com/repos/x/y", allowed_hosts=DOCS)


# ---------------------------------------------------------------- 重定向

class RedirectTests(unittest.TestCase):
    def test_same_host_redirect_is_followed(self) -> None:
        location = "https://api-docs.deepseek.com/zh-cn/new/"
        responses = [
            FakeResponse(status=302, headers={"Location": location}),
            html("<html><body>ok</body></html>"),
        ]
        patches, state = with_fake_network(responses)
        with patches[0], patches[1]:
            response = fetch("https://api-docs.deepseek.com/zh-cn/old/", allowed_hosts=DOCS)
        self.assertEqual(response.redirects, 1)
        self.assertEqual(response.final_url, location)
        self.assertEqual(len(state["requests"]), 2)

    def test_redirect_to_other_host_is_rejected(self) -> None:
        """每一跳都要重新校验：跳到非白名单必须当场拒绝。"""
        responses = [FakeResponse(status=302, headers={"Location": "https://evil.example/x"})]
        patches, _state = with_fake_network(responses)
        with patches[0], patches[1]:
            with self.assertRaises(UnsafeURL):
                fetch("https://api-docs.deepseek.com/zh-cn/", allowed_hosts=DOCS)

    def test_too_many_redirects_is_rejected(self) -> None:
        loop = "https://api-docs.deepseek.com/loop/"
        responses = [FakeResponse(status=302, headers={"Location": loop})]
        patches, state = with_fake_network(responses)
        with patches[0], patches[1]:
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
        patches, state = with_fake_network(responses)
        with patches[0], patches[1]:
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

    def test_rejects_private_dns_resolution(self) -> None:
        with self.assertRaises(UnsafeURL):
            self._resolve_with("169.254.169.254")

    def test_rejects_nat64_prefix(self) -> None:
        """64:ff9b::/96 的 is_global 是 True，但能映射到内网 IPv4。"""
        with self.assertRaises(UnsafeURL):
            self._resolve_with("64:ff9b::a00:1")

    def test_rejects_ipv4_mapped_ipv6(self) -> None:
        with self.assertRaises(UnsafeURL):
            self._resolve_with("::ffff:127.0.0.1")

    def test_accepts_public_ip(self) -> None:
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
    def test_truncated_body_is_rejected(self) -> None:
        """声明 1000 字节只收到 100：必须报错，不能把半截当完整（D25）。"""
        response = FakeResponse(body=b"x" * 100, headers={"Content-Length": "1000"})
        with self.assertRaises(ParseError) as caught:
            _read_body(response, "https://api-docs.deepseek.com/")
        self.assertIn("正文不完整", caught.exception.reason)

    def test_empty_body_against_declared_length_is_rejected(self) -> None:
        response = FakeResponse(body=b"", headers={"Content-Length": "5000"})
        with self.assertRaises(ParseError):
            _read_body(response, "https://api-docs.deepseek.com/")

    def test_complete_body_passes(self) -> None:
        raw = b"<html>ok</html>"
        response = FakeResponse(body=raw, headers={"Content-Length": str(len(raw))})
        self.assertEqual(_read_body(response, "https://api-docs.deepseek.com/"), raw)

    def test_truncated_gzip_is_rejected(self) -> None:
        raw = gzip.compress(b"a" * 100)
        with self.assertRaises(ParseError):
            fetchmod._decompress_limited(raw[: len(raw) // 2], "gzip", "https://x/")

    def test_multi_member_gzip_is_fully_decoded(self) -> None:
        raw = gzip.compress(b"a" * 100) + gzip.compress(b"b" * 100)
        self.assertEqual(
            fetchmod._decompress_limited(raw, "gzip", "https://x/"), b"a" * 100 + b"b" * 100
        )

    def test_unknown_content_encoding_is_rejected(self) -> None:
        with self.assertRaises(ParseError):
            fetchmod._decompress_limited(b"\x1b.\x00\xbe", "br", "https://x/")

    def test_content_length_over_limit_is_rejected(self) -> None:
        response = FakeResponse(headers={"Content-Length": str(fetchmod.MAX_COMPRESSED_BYTES + 1)})
        with self.assertRaises(TooLarge):
            _read_body(response, "https://api-docs.deepseek.com/")

    def test_gzip_decompression_bomb_is_rejected(self) -> None:
        raw = gzip.compress(b"\0" * (fetchmod.MAX_BODY_BYTES + 1))
        with self.assertRaises(TooLarge):
            fetchmod._decompress_limited(raw, "gzip", "https://x/")


# ---------------------------------------------------------------- 失败语义

class FailureSemanticsTests(unittest.TestCase):
    def test_read_error_becomes_fetch_error(self) -> None:
        """读到一半断网必须算「抓取失败」，不能穿透成原生异常。"""
        responses = [FakeResponse(read_error=ConnectionResetError(104, "reset"))]
        patches, _state = with_fake_network(responses)
        with patches[0], patches[1]:
            with self.assertRaises(FetchError) as caught:
                fetch("https://api-docs.deepseek.com/zh-cn/", allowed_hosts=DOCS)
        self.assertNotIsInstance(caught.exception, (ConnectionResetError, OSError))
        self.assertIn("读取正文失败", caught.exception.reason)

    def test_read_error_is_retried(self) -> None:
        responses = [FakeResponse(read_error=ConnectionResetError(104, "reset"))]
        patches, state = with_fake_network(responses)
        with patches[0], patches[1]:
            with self.assertRaises(FetchError):
                fetch_with_retry("https://api-docs.deepseek.com/zh-cn/", allowed_hosts=DOCS,
                                 backoff=0, retries=2)
        self.assertEqual(len(state["requests"]), 3)

    def test_empty_200_body_is_rejected(self) -> None:
        responses = [FakeResponse(body=b"", headers={"Content-Type": "text/html"})]
        patches, _state = with_fake_network(responses)
        with patches[0], patches[1]:
            with self.assertRaises(ContentError):
                fetch("https://api-docs.deepseek.com/zh-cn/", allowed_hosts=DOCS)

    def test_404_is_not_retried(self) -> None:
        with mock.patch.object(fetchmod, "fetch",
                               side_effect=HTTPStatusError("u", "HTTP 404", status=404)) as patched:
            with self.assertRaises(HTTPStatusError):
                fetch_with_retry("https://api-docs.deepseek.com/", allowed_hosts=DOCS, backoff=0)
        self.assertEqual(patched.call_count, 1)

    def test_retryable_classification(self) -> None:
        self.assertTrue(is_retryable(HTTPStatusError("u", "HTTP 503", status=503)))
        self.assertTrue(is_retryable(HTTPStatusError("u", "HTTP 429", status=429)))
        self.assertFalse(is_retryable(HTTPStatusError("u", "HTTP 404", status=404)))
        self.assertFalse(is_retryable(UnsafeURL("u", "x")))
        self.assertFalse(is_retryable(TooLarge("u", "x")))
        self.assertFalse(is_retryable(ParseError("u", "x")))
        self.assertFalse(is_retryable(ContentError("u", "x")))
        self.assertFalse(is_retryable(FetchBudgetExceeded("u", "x")))
        self.assertTrue(is_retryable(FetchError("u", "连接失败")))

    def test_retries_then_succeeds(self) -> None:
        calls = {"n": 0}

        def fake_fetch(url, **_kwargs):
            calls["n"] += 1
            if calls["n"] < 3:
                raise HTTPStatusError(url, "HTTP 503", status=503)
            return "ok"

        with mock.patch.object(fetchmod, "fetch", side_effect=fake_fetch):
            self.assertEqual(fetch_with_retry("https://x/", allowed_hosts=DOCS, backoff=0), "ok")
        self.assertEqual(calls["n"], 3)


# ---------------------------------------------------------------- 验证码页

class ChallengeTests(unittest.TestCase):
    def test_cloudflare_page_is_detected_by_title(self) -> None:
        self.assertTrue(looks_like_challenge(
            "<html><title>Just a moment...</title><body>x</body></html>",
            content_type="text/html"))

    def test_large_challenge_page_is_still_detected(self) -> None:
        """拦截页也可能很长（实测有 14k 字符的），只看标题也能认出来。"""
        body = "<html><title>Attention Required! | Cloudflare</title>" + "x" * 14000 + "</html>"
        self.assertTrue(looks_like_challenge(body, content_type="text/html"))

    def test_中文拦截页_is_detected(self) -> None:
        self.assertTrue(looks_like_challenge(
            "<html><title>人机验证</title></html>", content_type="text/html"))

    def test_real_docs_page_with_access_denied_is_not_flagged(self) -> None:
        """错误码文档里本来就有 access denied，正文长、标题正常，不能误杀（误杀=漏报）。"""
        body = ("<html><title>错误码 - DeepSeek API Docs</title><body>"
                + "access denied 是一种错误码。" * 500 + "</body></html>")
        self.assertEqual(looks_like_challenge(body, content_type="text/html"), "")

    def test_chat_sized_page_is_not_flagged(self) -> None:
        body = "<html><title>DeepSeek</title><body>" + "x" * 8400 + "</body></html>"
        self.assertEqual(looks_like_challenge(body, content_type="text/html"), "")

    def test_json_is_not_a_challenge(self) -> None:
        self.assertEqual(
            looks_like_challenge('{"access denied": true}', content_type="application/json"), "")

    def test_challenge_page_is_never_returned_as_content(self) -> None:
        """接上调用方：200 的拦截页必须抛 ContentError，不能当成页面正文。"""
        responses = [html("<html><title>Attention Required! | Cloudflare</title></html>")]
        patches, _state = with_fake_network(responses)
        with patches[0], patches[1]:
            with self.assertRaises(ContentError) as caught:
                fetch("https://api-docs.deepseek.com/zh-cn/", allowed_hosts=DOCS)
        self.assertIn("验证码", caught.exception.reason)


# ---------------------------------------------------------------- HEAD

class HeadTests(unittest.TestCase):
    def test_head_returns_validators(self) -> None:
        responses = [FakeResponse(headers={"ETag": '"abc"', "Content-Length": "123"})]
        patches, _state = with_fake_network(responses)
        with patches[0], patches[1]:
            response = head("https://download.deepseek.com/apk/deepseek.apk",
                            allowed_hosts=("download.deepseek.com",))
        self.assertEqual(response.validators()["etag"], '"abc"')

    def test_head_without_validators_is_not_fetched(self) -> None:
        """没有 ETag / Last-Modified / Content-Length 就无法判断有没有变，
        必须算「没抓到」，不能默认成「没变化」。"""
        responses = [FakeResponse(headers={})]
        patches, _state = with_fake_network(responses)
        with patches[0], patches[1]:
            with self.assertRaises(ContentError):
                head("https://download.deepseek.com/apk/deepseek.apk",
                     allowed_hosts=("download.deepseek.com",))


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

        with mock.patch.object(fetchmod, "fetch", side_effect=fake_fetch):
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
        responses = [html("<html><body>ok</body></html>")]
        patches, _state = with_fake_network(responses)
        with patches[0], patches[1]:
            with mock.patch.object(ssl, "create_default_context",
                                   side_effect=AssertionError("不该每次请求都建 SSL 上下文")):
                fetch("https://api-docs.deepseek.com/zh-cn/", allowed_hosts=DOCS)


class ConditionalRequestTests(unittest.TestCase):
    def test_304_is_a_valid_answer(self) -> None:
        """304 = 服务端确认「和你手里那份一样」，是「没变化」的合法证据。"""
        responses = [FakeResponse(status=304, headers={"ETag": '"abc"'})]
        patches, _state = with_fake_network(responses)
        with patches[0], patches[1]:
            response = fetch("https://api-docs.deepseek.com/zh-cn/", allowed_hosts=DOCS,
                             extra_headers={"If-None-Match": '"abc"'})
        self.assertEqual(response.status, 304)
        self.assertEqual(response.validators()["etag"], '"abc"')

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
            fetch("https://api-docs.deepseek.com/zh-cn/", allowed_hosts=DOCS,
                  extra_headers={"Authorization": "Bearer secret",
                                 "If-None-Match": '"x"'})
        self.assertNotIn("Authorization", seen)
        self.assertEqual(seen["If-None-Match"], '"x"')


if __name__ == "__main__":
    unittest.main()