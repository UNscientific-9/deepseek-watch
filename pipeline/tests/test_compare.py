"""compare.py 的测试：只看一件事——「没有变化」到底是不是被证明出来的。

D0 的两条最高原则都落在这里，所以这些用例比功能覆盖更重要：
  - 任何一项失败 / 跳过 / 截断，本轮就不许说「没变化」（D24）；
  - 抓不到不许伪装成「没变化」（D15）；
  - 半截比完要能从下一轮接着比（D25）；
  - 纯重建只有「正文一致 + 只差带哈希的文件名」才算 0 级（D29）。
"""

from __future__ import annotations

import json
import shutil
import unittest
from pathlib import Path
from unittest import mock

from pipeline import compare, config, extract, fetch as fetchmod, rules, store


class FakeConn:
    """够 http.client.HTTPResponse 用的假响应。"""

    def __init__(self, status=200, body=b"", headers=None, reason="OK"):
        self.status = status
        self.body = body
        self._pos = 0
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.reason = reason

    def getheader(self, name):
        return self.headers.get(name.lower())

    def getheaders(self):
        return list(self.headers.items())

    def read(self, amt=None):
        if self._pos >= len(self.body):
            return b""
        size = len(self.body) if not amt else amt
        out = self.body[self._pos:self._pos + size]
        self._pos += len(out)
        return out

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def validators(self) -> dict:
        return {k: v for k, v in self.headers.items()
                if k in ("etag", "last-modified", "content-length")}


def html_response(body: str, status: int = 200, headers: dict | None = None) -> FakeConn:
    raw = body.encode()
    merged = {"Content-Type": "text/html; charset=utf-8", "Content-Length": str(len(raw))}
    merged.update(headers or {})
    return FakeConn(status=status, body=raw, headers=merged)


def json_response(payload):
    """fetch_json 直接返回解析后的对象，所以这里给的是数据本身。"""
    return payload


class CompareTestBase(unittest.TestCase):
    def setUp(self) -> None:
        # 用仓库内 .tmp 下的固定目录：系统临时目录在沙箱里删不掉，会刷一屏权限噪音。
        self.data_dir = Path.cwd() / ".tmp" / "pipeline-compare-tests" / self._testMethodName
        shutil.rmtree(self.data_dir, ignore_errors=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.conn = store.open_db(self.data_dir / "t.sqlite3")
        fetchmod.clear_round_deadline()

    def tearDown(self) -> None:
        fetchmod.clear_round_deadline()
        self.conn.close()
        shutil.rmtree(self.data_dir, ignore_errors=True)

    def docs_task(self) -> dict:
        """docs.pages 去掉「官网首页」这个额外页面，让用例只关心 sitemap 里的页面。"""
        task = config.task("docs.pages")
        task["extra_pages"] = ()
        return task

    def run_task(self, task: dict, responses: list, *, full=False) -> compare.Outcome:
        """把网络换成按顺序返回的假响应。"""
        state = {"i": 0}
        order = list(responses)

        def fake_fetch(url, **kwargs):
            if not order:
                raise AssertionError("没有更多假响应了：" + url)
            item = order.pop(0)
            if isinstance(item, Exception):
                raise item
            if not isinstance(item, FakeConn):
                raise AssertionError("这里要的是 HTTP 响应，拿到：" + repr(item))
            return item

        def fake_json(url, **kwargs):
            if not order:
                raise AssertionError("没有更多假响应了：" + url)
            item = order.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        with mock.patch.object(fetchmod, "fetch", side_effect=fake_fetch), \
             mock.patch.object(fetchmod, "fetch_with_retry", side_effect=fake_fetch), \
             mock.patch.object(fetchmod, "fetch_json", side_effect=fake_json):
            return compare.compare_task(self.conn, task, data_dir=self.data_dir, full=full)


SITEMAP = ("<urlset><url><loc>https://api-docs.deepseek.com/a/</loc></url>"
           "<url><loc>https://api-docs.deepseek.com/b/</loc></url></urlset>")

PAGE_A = "<html><body><p>旧的正文内容，足够长足够长足够长足够长足够长。</p></body></html>"
PAGE_B = "<html><body><p>另一个页面，也足够长足够长足够长足够长足够长。</p></body></html>"


class CompletenessTests(CompareTestBase):
    """D24：只有全部比完且全部成功，才允许说「没变化」。"""

    def test_all_success_means_complete(self) -> None:
        task = self.docs_task()
        outcome = self.run_task(task, [
            html_response(SITEMAP, headers={"Content-Type": "application/xml"}),
            html_response(PAGE_A), html_response(PAGE_B),
        ])
        self.assertTrue(outcome.complete, outcome.notes)
        # 首次运行只建基线：不能把现有 71 个页面全报成「新页面」。
        self.assertEqual(outcome.signals, [])
        self.assertEqual(outcome.count(compare.STATUS_UNCHANGED), 2)

    def test_one_fetch_failure_makes_cycle_incomplete(self) -> None:
        task = self.docs_task()
        failure = fetchmod.FetchError("https://api-docs.deepseek.com/b/", "HTTP 403")
        outcome = self.run_task(task, [
            html_response(SITEMAP, headers={"Content-Type": "application/xml"}),
            html_response(PAGE_A), failure,
        ])
        self.assertFalse(outcome.complete, "有一页没抓到，本轮就不许说「没变化」")
        self.assertEqual(outcome.count(compare.STATUS_FETCH_FAILED), 1)

    def test_missing_sitemap_is_failure_not_unchanged(self) -> None:
        task = self.docs_task()
        outcome = self.run_task(task, [fetchmod.FetchError("sitemap", "HTTP 503")])
        self.assertFalse(outcome.complete)
        self.assertGreaterEqual(outcome.count(compare.STATUS_FETCH_FAILED), 1)

    def test_empty_sitemap_is_failure_not_unchanged(self) -> None:
        """解析出 0 个页面 = 没比成，绝不能等于「都没变」。"""
        task = self.docs_task()
        outcome = self.run_task(task, [
            html_response("<urlset></urlset>", headers={"Content-Type": "application/xml"}),
        ])
        self.assertFalse(outcome.complete)
        self.assertIn("0 个页面", " ".join(outcome.notes))

    def test_no_results_at_all_is_incomplete(self) -> None:
        outcome = compare.Outcome(task_id="x", source="docs", cycle_at="now")
        outcome.finalize()
        self.assertFalse(outcome.complete)

    def test_skipped_counts_as_incomplete(self) -> None:
        """D28 的「跳过」也属于 D24 里的「跳过」，不能当成没变化。"""
        outcome = compare.Outcome(task_id="x", source="fingerprint", cycle_at="now")
        outcome.results.append(compare.ObjectResult(key="catalog", status=compare.STATUS_SKIPPED))
        outcome.finalize()
        self.assertFalse(outcome.complete)


class PageChangeTests(CompareTestBase):
    def _baseline_round(self, task):
        self.run_task(task, [
            html_response(SITEMAP, headers={"Content-Type": "application/xml"}),
            html_response(PAGE_A), html_response(PAGE_B),
        ])

    def test_text_change_produces_signal_and_level(self) -> None:
        task = self.docs_task()
        self._baseline_round(task)
        changed = PAGE_A.replace("旧的正文内容", "新的正文内容，价格调整为 2 元 / 百万 tokens")
        outcome = self.run_task(task, [
            html_response(SITEMAP, headers={"Content-Type": "application/xml"}),
            html_response(changed), html_response(PAGE_B),
        ])
        self.assertTrue(outcome.complete)
        signals = outcome.signals
        self.assertTrue(any(s.get("kind") == "page_text" for s in signals))
        signal = [s for s in signals if s.get("kind") == "page_text"][0]
        self.assertIn("旧的正文内容", signal["before"])
        self.assertIn("新的正文内容", signal["after"])
        # 关键页 + 金额 -> 3 级
        level, _why = rules.signal_level(signal)
        self.assertEqual(level, 3)

    def test_304_means_unchanged(self) -> None:
        task = self.docs_task()
        self._baseline_round(task)
        outcome = self.run_task(task, [
            html_response(SITEMAP, headers={"Content-Type": "application/xml"}),
            FakeConn(status=304, headers={"ETag": '"x"'}),
            FakeConn(status=304, headers={"ETag": '"y"'}),
        ])
        self.assertTrue(outcome.complete)
        self.assertEqual(outcome.count(compare.STATUS_UNCHANGED), 2)
        self.assertEqual(outcome.signals, [])

    def test_gone_page_is_reported(self) -> None:
        task = self.docs_task()
        self._baseline_round(task)
        only_a = "<urlset><url><loc>https://api-docs.deepseek.com/a/</loc></url></urlset>"
        outcome = self.run_task(task, [
            html_response(only_a, headers={"Content-Type": "application/xml"}),
            html_response(PAGE_A),
        ])
        self.assertEqual(outcome.count(compare.STATUS_GONE), 1)

    def test_unparseable_page_is_published_but_incomplete(self) -> None:
        """D17：抓到了但抽不出正文，要照常发布并写明解析失败，但本轮记不完整。"""
        task = self.docs_task()
        self._baseline_round(task)
        outcome = self.run_task(task, [
            html_response(SITEMAP, headers={"Content-Type": "application/xml"}),
            html_response("<html><script>x</script></html>"), html_response(PAGE_B),
        ])
        self.assertFalse(outcome.complete)
        self.assertEqual(outcome.count(compare.STATUS_PARSE_FAILED), 1)
        self.assertTrue(any("正文抽取失败" in (s.get("detail") or "")
                            for s in outcome.signals))


class BudgetAndCursorTests(CompareTestBase):
    def test_budget_exhaustion_truncates_and_resumes(self) -> None:
        """D25：截断不是免责——记下游标，下一轮接着比。"""
        task = self.docs_task()
        self.run_task(task, [
            html_response(SITEMAP, headers={"Content-Type": "application/xml"}),
            html_response(PAGE_A), html_response(PAGE_B),
        ])
        # 第二轮：比到第一个页面时预算就用完，剩下的应当被截断并记下游标
        fetchmod.set_round_deadline(0.05)
        calls = {"n": 0}

        def fake_fetch(url, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return html_response(SITEMAP, headers={"Content-Type": "application/xml"})
            # 把预算耗光，模拟「这一页比完就用完了」
            while fetchmod.round_remaining() > 0:
                pass
            return html_response(PAGE_A)

        with mock.patch.object(fetchmod, "fetch", side_effect=fake_fetch):
            outcome = compare.compare_task(self.conn, task, data_dir=self.data_dir)
        self.assertFalse(outcome.complete, "没比完就不许说「没变化」")
        self.assertEqual(outcome.count(compare.STATUS_TRUNCATED), 1)
        self.assertGreaterEqual(int(store.state_get(self.conn, "cursor:docs.pages", "0")), 1)


class PureRebuildTests(unittest.TestCase):
    """D29：只有「正文哈希一致 + 仅带哈希的文件名变化」才算 0 级噪音。"""

    OLD = ["https://api-docs.deepseek.com/static/js/main.0c15113f.js"]
    NEW = ["https://api-docs.deepseek.com/static/js/main.9ab31f02.js"]

    def test_hash_rename_detected(self) -> None:
        self.assertTrue(compare._refs_only_changed(set(self.OLD), set(self.NEW)))

    def test_docs_rename_is_minor_not_noise(self) -> None:
        """文档站只比引用地址、没下载资源内容：按 1 级处理，当噪音会吞掉真变更（D0-1）。"""
        signal = {"kind": "asset_url", "asset": self.NEW[0], "action": "rename",
                  "ref_kind": "script", "content_verified": False}
        level, _why = rules.signal_level(signal)
        self.assertEqual(level, 1)

    def test_docs_page_html_refs_only_is_not_zero(self) -> None:
        signal = {"kind": "page_html", "page": self.OLD[0], "refs_only": True,
                  "content_verified": False}
        level, _why = rules.signal_level(signal)
        self.assertEqual(level, 1)

    def test_text_change_is_never_pure_rebuild(self) -> None:
        old = {"https://api-docs.deepseek.com/static/js/main.0c15113f.js",
               "https://api-docs.deepseek.com/static/js/extra.js"}
        new = {"https://api-docs.deepseek.com/static/js/main.9ab31f02.js"}
        self.assertFalse(compare._refs_only_changed(old, new))

    def test_brand_new_asset_is_not_a_rename(self) -> None:
        self.assertFalse(compare._refs_only_changed(set(), set(self.NEW)))


class DocsRebuildVerifyTests(CompareTestBase):
    """文档站重建：只比文件名就判「纯重建＝噪音」会漏掉真变更（D0-1）。

    重建时会把改名后的前端文件抓下来，核对里面中文文案有没有变；
    第一次遇到重建没有上一版记录，只能如实说「内容未核对」。
    """

    SITEMAP = '<urlset><url><loc>https://api-docs.deepseek.com/a/</loc></url></urlset>'
    BASE = "https://api-docs.deepseek.com/zh-cn/assets/js/main."
    OLD = BASE + "0c15113f.js"
    NEW = BASE + "9ab31f02.js"
    THIRD = BASE + "77aa88bb.js"

    def _page(self, js: str) -> str:
        return ('<html><body><p>正文内容足够长足够长足够长足够长足够长。</p>'
                '<script src="' + js + '"></script></body></html>')

    def _round(self, js: str, body: str) -> list:
        return [html_response(self.SITEMAP, headers={"Content-Type": "application/xml"}),
                html_response(self._page(js)),
                FakeConn(body=body.encode())]

    def test_first_rebuild_says_unverified_then_identical_text_is_noise(self) -> None:
        task = self.docs_task()
        self.run_task(task, [html_response(self.SITEMAP,
                                           headers={"Content-Type": "application/xml"}),
                             html_response(self._page(self.OLD))])
        first = self.run_task(task, self._round(self.NEW, 't("登录")'))
        html_first = [s for s in first.signals if s.get("kind") == "page_html"][0]
        self.assertFalse(html_first["content_verified"])
        self.assertEqual(rules.signal_level(html_first)[0], 1)
        second = self.run_task(task, self._round(self.THIRD, 't("登录")'))
        html_second = [s for s in second.signals if s.get("kind") == "page_html"][0]
        self.assertTrue(html_second["content_verified"])
        self.assertEqual(rules.signal_level(html_second)[0], 0)

    def test_shared_asset_is_checked_once_and_reported_once(self) -> None:
        """71 个页面共用同一份前端文件：只抓一次、只报一条，不能按页面重复。"""
        task = self.docs_task()
        two = ('<urlset><url><loc>https://api-docs.deepseek.com/a/</loc></url>'
               '<url><loc>https://api-docs.deepseek.com/b/</loc></url></urlset>')
        xml = html_response(two, headers={"Content-Type": "application/xml"})
        self.run_task(task, [xml, html_response(self._page(self.OLD)),
                             html_response(self._page(self.OLD))])
        # 注意顺序：第一个页面比完当场就会去核对那个新文件，所以资源响应排在两页之间。
        # 下面每轮只给一份资源响应——真抓第二次就会「没有更多假响应」直接报错。
        first = self.run_task(task, [xml, html_response(self._page(self.NEW)),
                                     FakeConn(body='t("登录")'.encode()),
                                     html_response(self._page(self.NEW))])
        self.assertEqual(len([s for s in first.signals
                              if s.get("kind") == "page_html"]), 2)
        self.assertEqual(len([s for s in first.signals
                              if s.get("kind") == "asset_url"]), 1,
                         "两个页面共用同一个文件，改名只能报一条")
        changed = self.run_task(task, [xml, html_response(self._page(self.THIRD)),
                                       FakeConn(body='t("登录成功")'.encode()),
                                       html_response(self._page(self.THIRD))])
        visible = [s for s in changed.signals if s.get("kind") == "frontend_visible"]
        self.assertEqual(len(visible), 1, "同一个文件变了只报一条，不要按页面重复")

    def test_rebuild_with_changed_text_is_notable_with_quotes(self) -> None:
        task = self.docs_task()
        self.run_task(task, [html_response(self.SITEMAP,
                                           headers={"Content-Type": "application/xml"}),
                             html_response(self._page(self.OLD))])
        self.run_task(task, self._round(self.NEW, 't("登录")'))
        changed = self.run_task(task, self._round(self.THIRD, 't("登录成功")'))
        visible = [s for s in changed.signals if s.get("kind") == "frontend_visible"]
        self.assertEqual(len(visible), 1)
        self.assertIn("登录成功", visible[0]["added"])
        self.assertIn("登录", visible[0]["removed"])
        self.assertEqual(rules.signal_level(visible[0])[0], 2)
        html_signal = [s for s in changed.signals if s.get("kind") == "page_html"][0]
        self.assertFalse(html_signal["content_verified"], "文案变了就不能当纯重建")


class SimpleSourceTests(CompareTestBase):
    def test_commits_baseline_then_change(self) -> None:
        task = config.task("harness.commits")
        first = self.run_task(task, [json_response([{"sha": "aaa", "commit": {"message": "feat"}}])])
        self.assertTrue(first.complete)
        self.assertEqual(first.signals, [])  # 首次只建基线，不报假变化
        second = self.run_task(task, [json_response([
            {"sha": "bbb", "commit": {"message": "release(dsh): 0.3.0"}},
            {"sha": "aaa", "commit": {"message": "feat"}},
        ])])
        self.assertEqual(len(second.signals), 1)
        self.assertEqual(second.signals[0]["kind"], "commits_release")

    def test_release_new_tag(self) -> None:
        task = config.task("harness.release")
        self.run_task(task, [json_response([{"tag_name": "dsh-v0.2.2"}, {"tag_name": "dsh-v0.2.1"}])])
        outcome = self.run_task(task, [json_response([{"tag_name": "dsh-v0.2.3"},
                                                     {"tag_name": "dsh-v0.2.2"},
                                                     {"tag_name": "dsh-v0.2.1"}])])
        self.assertEqual(outcome.count(compare.STATUS_CHANGED), 1)
        self.assertIn("dsh-v0.2.3", outcome.signals[0]["detail"])

    def test_catalog_disabled_without_key(self) -> None:
        """没配 key = 这项检查没启用：不算比过，但也不该永久堵住「没变化」（D28）。"""
        task = config.task("fingerprint.catalog")
        with mock.patch.dict("os.environ", {config.API_KEY_ENV: ""}):
            outcome = self.run_task(task, [])
        self.assertEqual(outcome.count(compare.STATUS_DISABLED), 1)
        self.assertEqual(outcome.count(compare.STATUS_SKIPPED), 0)
        self.assertIn("未配置", outcome.results[0].detail)
        self.assertTrue(outcome.complete)


class Round2RegressionTests(CompareTestBase):
    """第二轮独立审查证实的漏洞，每条留一个回归用例。"""

    CHAT_PAGE = ('<html><body><div id="root"></div>'
                 '<script src="https://chat.deepseek.com/static/js/main.{name}.js">'
                 '</script></body></html>')
    PLATFORM_PAGE = ('<html><body><div id="root"></div>'
                     '<script src="https://platform.deepseek.com/static/js/app.11111111.js">'
                     '</script></body></html>')

    def _chat_round(self, name: str, body: bytes) -> list:
        return [html_response(self.CHAT_PAGE.format(name=name)), FakeConn(body=body)]

    def test_asset_pure_rebuild_with_same_content_is_zero_level(self) -> None:
        """D29：资源内容逐字节相同 + 只换了带哈希的文件名，才算 0 级纯重建。"""
        task = config.task("chat.page")
        self.run_task(task, self._chat_round("0c15113f", b"AAA"))
        outcome = self.run_task(task, self._chat_round("9ab31f02", b"AAA"))
        html = [s for s in outcome.signals if s.get("kind") == "page_html"]
        self.assertEqual(len(html), 1)
        self.assertTrue(html[0]["refs_only"])
        self.assertEqual(rules.signal_level(html[0])[0], 0)
        self.assertFalse([s for s in outcome.signals if s.get("kind") == "asset_content"])

    def test_asset_content_change_under_new_name_is_not_noise(self) -> None:
        """文件名换哈希不等于内容没变：内容变了就不能当纯重建压成 0 级。"""
        task = config.task("chat.page")
        self.run_task(task, self._chat_round("0c15113f", b"AAA"))
        outcome = self.run_task(task, self._chat_round("9ab31f02", b"BBBB"))
        content = [s for s in outcome.signals if s.get("kind") == "asset_content"]
        self.assertEqual(len(content), 1)
        self.assertTrue(content[0]["before_sha"])
        self.assertTrue(content[0]["after_sha"])
        self.assertIn("内容变化", content[0]["detail"])
        noise = [s for s in outcome.signals
                 if s.get("kind") == "page_html" and s.get("refs_only")]
        self.assertEqual(noise, [], "资源内容变了，不能判纯重建")

    def _banner(self, texts: list) -> dict:
        items = [{"show": True, "type": "info", "content": {"zh_CN": text}}
                 for text in texts]
        return {"data": {"biz_data": {"settings": {"banner": {"value": {"items": items}}}}}}

    def _platform_round(self, texts: list) -> list:
        return [html_response(self.PLATFORM_PAGE), FakeConn(body=b"AAA"),
                json_response(self._banner(texts))]

    def test_platform_banner_change_is_reported(self) -> None:
        """页面是空壳，公告只能从站点接口拿（D28）；变了必须报。"""
        task = config.task("platform.page")
        self.run_task(task, self._platform_round(["公告一"]))
        same = self.run_task(task, self._platform_round(["公告一"]))
        self.assertEqual(same.signals, [])
        changed = self.run_task(task, self._platform_round(["公告一", "公告二：额度调整"]))
        banner = [s for s in changed.signals if s.get("kind") == "banner"]
        self.assertEqual(len(banner), 1)
        self.assertIn("公告二", banner[0]["added"][0])
        self.assertEqual(rules.signal_level(banner[0])[0], 2)

    def test_first_banner_round_only_builds_baseline(self) -> None:
        """第一次拿到公告清单时没有「之前」，报「新增」就是假事件。"""
        task = config.task("platform.page")
        first = self.run_task(task, self._platform_round(["公告一", "公告二"]))
        self.assertEqual([s for s in first.signals if s.get("kind") == "banner"], [])
        # 首轮必须是「完整、建基线」，不能靠报错来避免假事件。
        self.assertTrue(first.complete, first.notes)
        self.assertEqual(first.count(compare.STATUS_PARSE_FAILED), 0)
        third = self.run_task(task, self._platform_round(["公告一", "公告二", "公告三"]))
        banner = [s for s in third.signals if s.get("kind") == "banner"]
        self.assertEqual(len(banner), 1)
        self.assertIn("公告三", banner[0]["added"][0])

    def test_banner_failure_means_not_complete(self) -> None:
        task = config.task("platform.page")
        self.run_task(task, self._platform_round(["公告一"]))
        outcome = self.run_task(task, [html_response(self.PLATFORM_PAGE),
                                       FakeConn(body=b"AAA"),
                                       fetchmod.FetchError("https://platform.deepseek.com/", "boom")])
        self.assertFalse(outcome.complete, "公告没抓到，不能说「公告没变化」")

    def test_empty_release_list_is_parse_failure(self) -> None:
        outcome = self.run_task(config.task("harness.release"), [json_response([])])
        self.assertEqual(outcome.count(compare.STATUS_PARSE_FAILED), 1)
        self.assertEqual(outcome.count(compare.STATUS_GONE), 0)
        self.assertFalse(outcome.complete)

    def test_failed_page_is_not_counted_as_covered(self) -> None:
        task = self.docs_task()
        outcome = self.run_task(task, [
            html_response(SITEMAP, headers={"Content-Type": "application/xml"}),
            html_response(PAGE_A),
            fetchmod.FetchError("https://api-docs.deepseek.com/b/", "boom"),
        ])
        self.assertEqual(outcome.total, 2)
        self.assertEqual(outcome.covered, 1)
        self.assertFalse(outcome.complete)


class FrontendVisibleTests(CompareTestBase):
    """chat/platform 是 JS 空壳：用户看得到的文案只在 bundle 里，必须比出前后差异。

    没有这一条，前端所有改动都只能落到「内容变化（体积 1.6 MB → 1.6 MB）」这种
    说不清的证据上；而旧系统这类改动是 2 级、会进 QQ 播报的。
    """

    PAGE = ('<html><body><div id="root"></div>'
            '<script src="https://chat.deepseek.com/static/js/main.{name}.js">'
            '</script></body></html>')

    def _round(self, name: str, body: bytes) -> list:
        return [html_response(self.PAGE.format(name=name)), FakeConn(body=body)]

    def test_visible_text_change_is_notable_with_quotes(self) -> None:
        task = config.task("chat.page")
        self.run_task(task, self._round("0c15113f", 't("旧提示")'.encode()))
        outcome = self.run_task(task, self._round("9ab31f02",
                                                  't("新提示：本轮用量")'.encode()))
        visible = [s for s in outcome.signals if s.get("kind") == "frontend_visible"]
        self.assertEqual(len(visible), 1)
        self.assertIn("新提示：本轮用量", visible[0]["added"])
        self.assertIn("旧提示", visible[0]["removed"])
        self.assertEqual(rules.signal_level(visible[0])[0], 2)

    def test_content_change_without_visible_text_is_minor(self) -> None:
        task = config.task("chat.page")
        self.run_task(task, self._round("0c15113f", b"var a=1;var b=2;"))
        outcome = self.run_task(task, self._round("9ab31f02", b"var a=1;var b=3;"))
        kinds = [s.get("kind") for s in outcome.signals]
        self.assertIn("asset_content", kinds)
        self.assertNotIn("frontend_visible", kinds)

    def test_legacy_entry_gets_strings_backfilled_without_false_change(self) -> None:
        """老基线第一次拿到正文时补记文案；内容没变，所以不许因此报出变化。"""
        task = config.task("chat.page")
        self.run_task(task, self._round("0c15113f", 't("旧提示")'.encode()))
        path = self.data_dir / "baseline" / "chat.page.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        for entry in data["objects"].values():
            if not isinstance(entry, dict):
                continue
            for asset in (entry.get("assets") or {}).values():
                asset.pop("visible", None)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        outcome = self.run_task(task, self._round("9ab31f02", 't("旧提示")'.encode()))
        self.assertEqual([s for s in outcome.signals
                          if s.get("kind") == "frontend_visible"], [])
        data = json.loads(path.read_text(encoding="utf-8"))
        assets = [asset for entry in data["objects"].values() if isinstance(entry, dict)
                  for asset in (entry.get("assets") or {}).values()]
        self.assertTrue(any(asset.get("visible") == ["旧提示"] for asset in assets),
                        "内容拿得到时要把文案补记下来，否则下次真变了没法比")

    def test_old_baseline_without_strings_falls_back_instead_of_guessing(self) -> None:
        """升级前的老基线没记过文案：不能凭空说「新增 N 条文案」。"""
        task = config.task("chat.page")
        self.run_task(task, self._round("0c15113f", 't("旧提示")'.encode()))
        path = self.data_dir / "baseline" / "chat.page.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        for entry in data["objects"].values():
            for asset in (entry.get("assets") or {}).values():
                asset.pop("visible", None)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        outcome = self.run_task(task, self._round("9ab31f02", 't("新提示")'.encode()))
        kinds = [s.get("kind") for s in outcome.signals]
        self.assertIn("asset_content", kinds)
        self.assertNotIn("frontend_visible", kinds)


class AppDedupeTests(CompareTestBase):
    """D31：同一平台同一版本只出一条事件，别的渠道晚一天上架不算新事件。"""

    TENCENT = '<span class="AppInfo_version__0KNZh">V<!-- -->{v}</span>'
    XIAOMI = '<div style="float: left">版本号</div><div style="float:right;">{v}</div>'

    def _task(self) -> dict:
        task = config.task("app.versions")
        task["channels"] = tuple(c for c in task["channels"]
                                 if c["channel"] in ("tencent", "xiaomi"))
        return task

    def _round(self, tencent: str, xiaomi: str) -> list:
        return [html_response(self.TENCENT.format(v=tencent)),
                html_response(self.XIAOMI.format(v=xiaomi))]

    def test_same_version_on_two_channels_is_one_event(self) -> None:
        task = self._task()
        self.run_task(task, self._round("2.9.0", "2.9.0"))
        outcome = self.run_task(task, self._round("2.10.0", "2.10.0"))
        signals = [s for s in outcome.signals if s.get("kind") == "app_version"]
        self.assertEqual(len(signals), 1, "同一个安卓版本不该出两条事件")
        self.assertIn("2.10.0", signals[0]["detail"])
        self.assertTrue(any("已经报过" in note for note in outcome.notes))

    def test_later_channel_same_version_is_not_repeated(self) -> None:
        """D31：别的商店隔一天才上架同一个版本，不该再来一条事件。"""
        task = self._task()
        self.run_task(task, self._round("2.9.0", "2.9.0"))
        first = self.run_task(task, self._round("2.10.0", "2.9.0"))
        self.assertEqual(len([s for s in first.signals
                              if s.get("kind") == "app_version"]), 1)
        later = self.run_task(task, self._round("2.10.0", "2.10.0"))
        self.assertEqual([s for s in later.signals if s.get("kind") == "app_version"], [])

    def test_different_versions_still_reported_separately(self) -> None:
        task = self._task()
        self.run_task(task, self._round("2.9.0", "2.9.0"))
        outcome = self.run_task(task, self._round("2.10.0", "2.11.0"))
        self.assertEqual(len([s for s in outcome.signals
                              if s.get("kind") == "app_version"]), 2)


class DesktopFeedTests(unittest.TestCase):
    FEED = ("# dsh-feed-origin: stable\n"
            "version: 0.2.2-rc.5\n"
            "files:\n"
            "  - url: >-\n"
            "      https://download.deepseek.com/dsh-desk/bin/win-x64/stable/dsh.exe\n"
            "    size: 299594368\n"
            "    sha512: >-\n"
            "      abcdef\n")

    def test_folded_scalar_url_is_parsed(self) -> None:
        """清单里的链接是折叠标量，只按 key:value 取会拿到 ">-"（D32 会丢链接）。"""
        fields = compare._parse_feed(self.FEED)
        self.assertEqual(fields["version"], "0.2.2-rc.5")
        self.assertEqual(fields["url"],
                         "https://download.deepseek.com/dsh-desk/bin/win-x64/stable/dsh.exe")

    def test_missing_url_stays_missing(self) -> None:
        fields = compare._parse_feed("version: 1.0.0\n")
        self.assertNotIn("url", fields)
        self.assertEqual(fields["version"], "1.0.0")


class DesktopCompareTests(CompareTestBase):
    URL_A = "https://download.deepseek.com/dsh-desk/feeds/win-x64/stable.yml"
    URL_B = "https://download.deepseek.com/dsh-desk/feeds/win-x64/nightly.yml"

    def _feed(self, version: str):
        return html_response(
            "version: " + version + "\nfiles:\n  - url: >-\n"
            "      https://download.deepseek.com/dsh-desk/bin/win-x64/stable/dsh.exe\n"
            "    size: 1\n")

    def test_same_version_across_channels_reported_once(self) -> None:
        task = config.task("harness.desktop")
        task["feeds"] = (("win-x64", "stable", self.URL_A), ("win-x64", "nightly", self.URL_B))
        self.run_task(task, [self._feed("1.0.0"), self._feed("1.0.0")])
        outcome = self.run_task(task, [self._feed("1.0.1"), self._feed("1.0.1")])
        self.assertEqual(len(outcome.signals), 1)
        self.assertEqual(outcome.signals[0]["version"], "1.0.1")
        self.assertTrue(outcome.signals[0]["download_url"].startswith(
            "https://download.deepseek.com/"))
        self.assertTrue(outcome.complete)


class ModelVersionTests(CompareTestBase):
    def _page(self, text: str):
        return html_response("<html><body><main><p>" + text + "</p></main></body></html>")

    def test_new_style_name_is_detected(self) -> None:
        task = config.task("fingerprint.versions")
        self.run_task(task, [self._page("DeepSeek-V4.1-Flash 每百万 tokens 1 元")])
        outcome = self.run_task(task, [self._page("DeepSeek-V4.1-Flash 与 DeepSeek V5 同价")])
        self.assertIn("V5", " ".join(s.get("detail", "") for s in outcome.signals))

    def test_removal_is_reported_too(self) -> None:
        task = config.task("fingerprint.versions")
        self.run_task(task, [self._page("DeepSeek-V4.1-Flash 与 DeepSeek-V3.2-Exp 在售")])
        outcome = self.run_task(task, [self._page("DeepSeek-V4.1-Flash 在售")])
        self.assertEqual(outcome.count(compare.STATUS_CHANGED), 1)
        self.assertTrue(any("不再出现" in s.get("detail", "") for s in outcome.signals))

    def test_no_version_found_is_parse_failure(self) -> None:
        outcome = self.run_task(config.task("fingerprint.versions"),
                                [html_response("<html><body><p>整页没有版本号</p></body></html>")])
        self.assertEqual(outcome.count(compare.STATUS_PARSE_FAILED), 1)
        self.assertFalse(outcome.complete)


class FingerprintModelSetTests(CompareTestBase):
    def test_model_set_never_shrinks(self) -> None:
        """探不到某个模型不代表它下线；把它从集合里删掉等于永久漏监控。"""
        task = config.task("fingerprint.fp")

        def fake_request(path, **kwargs):
            model = (kwargs.get("payload") or {}).get("model")
            return {"system_fingerprint": "fp-1" if model == "deepseek-chat" else ""}

        with mock.patch.object(compare.api, "api_key", return_value="k"), \
             mock.patch.object(compare.api, "request", side_effect=fake_request):
            compare.compare_task(self.conn, task, data_dir=self.data_dir)
            second = compare.compare_task(self.conn, task, data_dir=self.data_dir)
        stored = json.loads((self.data_dir / "baseline" / "fingerprint.fp.json")
                            .read_text(encoding="utf-8"))["objects"]
        self.assertIn("deepseek-chat", stored["models"])
        self.assertIn("deepseek-reasoner", stored["models"])
        self.assertGreaterEqual(second.count(compare.STATUS_FETCH_FAILED), 1)


class AppVersionTests(unittest.TestCase):
    def test_per_channel_patterns(self) -> None:
        channels = {c["channel"]: c for c in config.task("app.versions")["channels"]}
        ios = '<meta name="version" content="2646.1.0-external"><span>版本 2.10.0</span>'
        tencent = ('<script id="aegis" src="//static.pc.yyb.qq.com/yybpcclient/'
                   'aegis.1.35.26.min.js"></script>'
                   '<span class="AppInfo_version__0KNZh">V<!-- -->2.10.0</span>')
        xiaomi = '<div style="float: left">版本号</div><div style="float:right;">2.10.0</div>'
        self.assertEqual(compare.extract_app_version(
            ios, channels["app-store"]["version_pattern"]), "2.10.0")
        self.assertEqual(compare.extract_app_version(
            tencent, channels["tencent"]["version_pattern"]), "2.10.0")
        self.assertEqual(compare.extract_app_version(
            xiaomi, channels["xiaomi"]["version_pattern"]), "2.10.0")

    def test_generic_path_ignores_page_build_version(self) -> None:
        self.assertEqual(compare.extract_app_version('<meta name="version" '
                                                    'content="2646.1.0-external">'), "")


class ExtractTests(unittest.TestCase):
    def test_visible_text_skips_scripts(self) -> None:
        text = extract.visible_text(
            "<html><head><title>T</title></head><body><script>var a=1</script>"
            "<p>正文一</p><div>正文二</div></body></html>")
        self.assertIn("正文一", text)
        self.assertIn("正文二", text)
        self.assertNotIn("var a=1", text)

    def test_visible_text_skips_site_chrome(self) -> None:
        # 第 2 条回归：导航 / 页脚 / 侧栏 / 站点头部不算正文，否则页脚年份
        # 一改，70 个文档页会同时报「正文变了」。
        text = extract.visible_text(
            "<html><body>"
            "<header><div>DeepSeek API 文档 更多资源 中文（中国） English</div></header>"
            "<nav>快速开始 API 指南 新闻 更新日志</nav>"
            "<main><header><h1>语音识别</h1></header>"
            "<p>真正的正文内容，足够长。</p>"
            "<aside>侧栏入口</aside>"
            "<footer>微信公众号 Discord GitHub Copyright © 2026 DeepSeek, Inc.</footer>"
            "</main></body></html>")
        self.assertIn("语音识别", text)
        self.assertIn("真正的正文内容", text)
        for chrome in ("更多资源", "快速开始", "侧栏入口", "微信公众号", "Copyright"):
            with self.subTest(chrome=chrome):
                self.assertNotIn(chrome, text)

    def test_footer_year_change_does_not_change_text(self) -> None:
        # 第 2 条的用户可见结果：只改页脚年份，正文哈希必须不变。
        def page(year: str, body: str = "价格说明正文") -> str:
            return ("<html><body><nav>导航</nav><main><p>" + body + "</p></main>"
                    "<footer>Copyright © " + year + " DeepSeek, Inc.</footer></body></html>")
        self.assertEqual(extract.page_text(page("2026")), extract.page_text(page("2027")))
        self.assertNotEqual(extract.page_text(page("2026")),
                            extract.page_text(page("2026", "价格说明正文有更新")))

    def test_noise_lines_are_dropped(self) -> None:
        text = extract.visible_text(
            "<html><body><main>"
            "<p>跳到主要内容</p><p>本页目录</p><p>复制 Markdown</p>"
            "<p>最后更新于 2026-12-01</p><p>正文保留</p>"
            "</main></body></html>")
        self.assertEqual(text, "正文保留")

    def test_references_are_absolute_and_deduped(self) -> None:
        refs = extract.references(
            '<html><script src="/static/main.9ab31f02.js"></script>'
            '<link href="/static/site.css" rel="stylesheet">'
            '<img src="https://cdn.deepseek.com/a.png"></html>',
            "https://api-docs.deepseek.com/zh-cn/")
        urls = [r["url"] for r in refs]
        self.assertIn("https://api-docs.deepseek.com/static/main.9ab31f02.js", urls)
        self.assertEqual(len(urls), len(set(urls)))
        self.assertEqual([r["kind"] for r in refs if "site.css" in r["url"]], ["style"])

    def test_hashed_filename_detection(self) -> None:
        self.assertTrue(extract.has_content_hash("https://x/static/js/main.9ab31f02.js"))
        self.assertFalse(extract.has_content_hash("https://x/static/js/main.js"))

    def test_strip_hash_keeps_same_identity(self) -> None:
        old = extract.strip_hash_from_url("https://x/static/js/main.0c15113f.js")
        new = extract.strip_hash_from_url("https://x/static/js/main.9ab31f02.js")
        self.assertEqual(old, new)

    def test_text_diff_reports_both_sides(self) -> None:
        diff = extract.text_diff("第一行\n第二行", "第一行\n第三行")
        self.assertIn("第二行", diff["removed"])
        self.assertIn("第三行", diff["added"])


if __name__ == "__main__":
    unittest.main()
