"""200 假页面的结构校验（审计 P1#3 / D15）。

为什么单独一个文件：test_fetch.py 管安全边界，这里只管「200 到底是不是真页面」。
每条用例都同时验证两件事——
  1. 假页面必须抛 ContentError（调用方按 fetch_failed 处理，绝不写进基线）；
  2. 正常页面 / 正常 JSON 不能被误判（误杀同样等于漏报，代价一样大）。

背景：旧判定只扫前 3000 字、且只在正文很短时才判，大体积 WAF 拦截页、
200 的 JSON 错误页、登录壳都会被当成正文写进基线，之后真变化就再也看不见了。
"""

from __future__ import annotations

import contextlib
import shutil
import unittest
from pathlib import Path
from unittest import mock

from pipeline import compare, config, fetch as fetchmod, store
from pipeline.fetch import ContentError, fetch, fetch_json, head, looks_like_challenge

DOCS = config.task("docs.pages")["allowed_hosts"]
GH = config.DSH_ALLOWED_HOSTS
DOCS_PAGE_URL = "https://api-docs.deepseek.com/zh-cn/error-codes/"


# ---------------------------------------------------------------- 假网络

class FakeResponse:
    """够 http.client.HTTPResponse 用的假响应（与 test_fetch.py 同形，刻意不共享）。"""

    def __init__(self, status: int = 200, body: bytes = b"", headers=None,
                 reason: str = "OK") -> None:
        self.status, self.body, self._pos = status, body, 0
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.reason = reason

    def getheader(self, name: str):
        return self.headers.get(name.lower())

    def getheaders(self):
        return list(self.headers.items())

    def read(self, amt: int | None = None) -> bytes:
        size = len(self.body) if not amt else amt
        out = self.body[self._pos:self._pos + size]
        self._pos += len(out)
        return out


def page_response(body: str, content_type: str = "text/html; charset=utf-8") -> FakeResponse:
    raw = body.encode("utf-8")
    return FakeResponse(body=raw, headers={"Content-Type": content_type,
                                           "Content-Length": str(len(raw))})


@contextlib.contextmanager
def fake_network(responses):
    """把连接层和 DNS 换掉，按顺序吐 responses；异常原样抛给用例断言。"""
    state = {"i": 0}

    class FakeConn:
        def __init__(self, host: str, ip: str, timeout: float, context) -> None:
            pass

        def request(self, method: str, path: str, headers=None) -> None:
            pass

        def getresponse(self):
            index = min(state["i"], len(responses) - 1)
            state["i"] += 1
            return responses[index]

        def close(self) -> None:
            pass

    with mock.patch.object(fetchmod, "_PinnedHTTPSConnection", FakeConn), \
            mock.patch.object(fetchmod, "_resolve_public", lambda host: ["93.184.216.34"]):
        yield


def fetch_page(responses, url: str = DOCS_PAGE_URL, **kwargs):
    """用假网络抓一次页面。"""
    with fake_network(responses):
        return fetch(url, allowed_hosts=DOCS, **kwargs)


# ---------------------------------------------------------------- 假页面素材

def _large_waf_page() -> str:
    """大体积拦截页：特征词在 3000 字之后，标题里没有，全靠结构判定认出来。"""
    script = "<script>" + "var _cf=function(){return 1};" * 220 + "</script>"
    return ("<!doctype html><html><head><title>Error</title>" + script
            + "</head><body><h1>Access denied</h1>"
              "<p>Request blocked by the security policy.</p></body></html>")


def _docs_error_code_page() -> str:
    """正常大文档页：正文里正当地写着 access denied，不能被误判成拦截页。"""
    nav = "".join(
        '<a class="menu__link" href="/zh-cn/doc-%d/">文档第%d章</a>' % (index, index)
        for index in range(1, 41))
    paragraphs = "".join(
        "<p>本页说明错误码的含义：第 %d 条 access denied 表示请求被网关拒绝，"
        "请核对密钥与权限后重试。</p>" % index
        for index in range(1, 201))
    return ("<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<title>错误码 - DeepSeek API Docs</title>"
            "<link rel=\"canonical\" href=\"https://api-docs.deepseek.com/zh-cn/error-codes/\">"
            "</head><body><nav>" + nav + "</nav><main>" + paragraphs
            + "</main></body></html>")


def _login_shell() -> str:
    """登录壳：被顶替成登录页时正文只剩一个表单，静态 HTML 里就有密码框。"""
    return ("<!doctype html><html><head><title>登录 - DeepSeek</title></head><body>"
            "<form method=\"post\" action=\"/login\">"
            "<input name=\"account\" type=\"text\">"
            "<input name=\"password\" type=\"password\">"
            "<button type=\"submit\">登录</button></form></body></html>")


# ---------------------------------------------------------------- 假页面必须按「没抓到」处理

class FakePageTests(unittest.TestCase):
    def test_large_waf_page_is_rejected(self) -> None:
        """回归 P1#3：特征词在第 3000 字之后的大拦截页，旧判定会漏掉。"""
        body = _large_waf_page()
        self.assertGreater(len(body), fetchmod.CHALLENGE_SHORT_BODY)
        self.assertGreater(body.lower().index("access denied"), 3000)
        # 判定靠「薄壳」：拦截页几乎没正文、也没有站内链接。
        self.assertTrue(fetchmod._looks_thin(body[:fetchmod.CHALLENGE_SCAN_CHARS]))
        self.assertTrue(looks_like_challenge(body, content_type="text/html"))
        with self.assertRaises(ContentError) as caught:
            fetch_page([page_response(body)])
        self.assertIn("验证码", caught.exception.reason)
        # D15：命中按「没抓到」处理，调用方记 fetch_failed，不写基线。
        self.assertEqual(caught.exception.kind, "content")

    def test_login_shell_is_rejected(self) -> None:
        """登录壳：标题正常、正文极短、静态 HTML 里带密码框。"""
        body = _login_shell()
        self.assertEqual(looks_like_challenge(body, content_type="text/html"), "")
        with self.assertRaises(ContentError) as caught:
            fetch_page([page_response(body)])
        self.assertIn("登录壳", caught.exception.reason)

    def test_bad_responses_are_rejected(self) -> None:
        """200 不等于抓到页面：这三类响应都按「没抓到」处理，reason 说清是哪一类。"""
        cases = {
            # 写进基线会让之后真变化全都看不见。
            "200 的 JSON 错误页": (
                page_response('{"error":{"message":"Unauthorized","code":"auth_failed"}}',
                              "application/json"), "Content-Type"),
            # 整段 JSON 冒充 text/html：没有 <html 结构，同样不是页面。
            "整段 JSON 冒充 text/html": (
                page_response('{"error":"Unauthorized"}'), "HTML 页面结构"),
            # 网关报错常以 200 + text/plain 返回（"upstream connect error"）。
            "网关 200 + text/plain": (
                page_response("upstream connect error or disconnect", "text/plain"),
                "Content-Type"),
        }
        for name, (response, reason) in cases.items():
            with self.subTest(case=name):
                with self.assertRaises(ContentError) as caught:
                    fetch_page([response])
                self.assertIn(reason, caught.exception.reason)


# ---------------------------------------------------------------- 正常内容不能被误判

class NormalContentTests(unittest.TestCase):
    def test_normal_content_is_not_misjudged(self) -> None:
        """文档站本来就大、正文里就有 access denied：页面和 JSON 都不能误杀（误杀 = 漏报）。"""
        body = _docs_error_code_page()
        self.assertGreater(len(body), fetchmod.CHALLENGE_SCAN_CHARS // 2)
        # 判定靠的是「正文页 vs 薄壳」，不是页面大小：正文和导航链接都在，就不算拦截页。
        self.assertFalse(fetchmod._looks_thin(body[:fetchmod.CHALLENGE_SCAN_CHARS]))
        page = fetch_page([page_response(body)])
        self.assertEqual(page.status, 200)
        self.assertIn("access denied", page.text)
        self.assertEqual(looks_like_challenge(body, content_type="text/html"), "")
        # 同一个 JSON（含 access denied 字样）走接口通道必须照常返回。
        raw = '{"ok":true,"note":"access denied / request blocked are error words"}'
        with fake_network([page_response(raw, "application/json")]):
            data = fetch_json("https://api.github.com/repos/x/y", allowed_hosts=GH)
        self.assertTrue(data["ok"])
        self.assertEqual(looks_like_challenge(raw, content_type="application/json"), "")

    def test_sitemap_xml_still_passes_page_fetch(self) -> None:
        """sitemap 走的是页面入口：XML 不是假页面，结构由 XML 解析负责。"""
        xml = ('<?xml version="1.0" encoding="UTF-8"?>'
               "<urlset><url><loc>https://api-docs.deepseek.com/zh-cn/</loc></url></urlset>")
        self.assertIn("<urlset>", fetch_page([page_response(xml, "application/xml")]).text)

    def test_page_without_content_type_is_not_rejected(self) -> None:
        """没有 Content-Type 就判断不了类型，宁可放过也不误杀。"""
        raw = "<html><body><p>页面正文</p></body></html>".encode()
        response = fetch_page([FakeResponse(body=raw, headers={"Content-Length": str(len(raw))})])
        self.assertEqual(response.status, 200)


# ---------------------------------------------------------------- 原有行为不许被带坏

class PreservedBehaviourTests(unittest.TestCase):
    def test_missing_body_is_not_a_failure(self) -> None:
        """没有正文不等于失败：304（条件请求）和 HEAD（官方 APK）都不许被判成假页面。"""
        with self.subTest(case="304 只有响应头"):
            response = fetch_page([FakeResponse(status=304, headers={"ETag": '"abc"'})],
                                  extra_headers={"If-None-Match": '"abc"'})
            self.assertEqual(response.status, 304)
            self.assertEqual(response.validators()["etag"], '"abc"')
        with self.subTest(case="HEAD 只有响应头"):
            with fake_network([FakeResponse(headers={"ETag": '"abc"',
                                                     "Content-Length": "23456789"})]):
                response = head("https://download.deepseek.com/apk/deepseek.apk",
                                allowed_hosts=("download.deepseek.com",))
            self.assertEqual(response.body, b"")

    def test_challenge_error_is_not_retryable(self) -> None:
        """假页面重试也是同一张假页面：不许把整轮时间预算耗在重试上。"""
        error = ContentError(DOCS_PAGE_URL, "疑似验证码 / 维护页")
        self.assertFalse(fetchmod.is_retryable(error))


# ---------------------------------------------------------------- 接上比对层：按「没抓到」处理

class NotWrittenToBaselineTests(unittest.TestCase):
    """D15：假页面按「没抓到」处理——记 fetch_failed，基线里不留这一页的正文。

    这是整条链路的落点：抓取层抛 ContentError，比对层必须把它当失败，而不是
    把拦截页的正文当成「页面变了」写进基线（写进去之后真变化就再也看不见了）。
    """

    def setUp(self) -> None:
        self.data_dir = Path.cwd() / ".tmp" / "pipeline-fetch-integrity" / self._testMethodName
        shutil.rmtree(self.data_dir, ignore_errors=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        fetchmod.clear_round_deadline()
        shutil.rmtree(self.data_dir, ignore_errors=True)

    def test_waf_page_is_fetch_failed_and_never_baselined(self) -> None:
        task = config.task("docs.pages")
        task["extra_pages"] = ()
        sitemap = ('<urlset><url><loc>' + DOCS_PAGE_URL + "</loc></url></urlset>")
        conn = store.open_db(self.data_dir / "t.sqlite3")
        try:
            with fake_network([page_response(sitemap, "application/xml"),
                               page_response(_large_waf_page())]):
                outcome = compare.compare_task(conn, task, data_dir=self.data_dir)
        finally:
            conn.close()
        self.assertEqual(outcome.count(compare.STATUS_FETCH_FAILED), 1)
        self.assertFalse(outcome.complete, "有一页是假页面，本轮不许说「没变化」")
        self.assertIsNone(outcome.baseline.get(DOCS_PAGE_URL),
                          "拦截页的正文绝不能进基线")


if __name__ == "__main__":
    unittest.main()
