"""2026-12-02 影子上线前审核修复的回归用例（第 1 批 + 第 3 批）。

覆盖：
- 第 3 条：Next.js RSC 正文抽取（正则 + 导航壳场景）
- 第 4 条：文档站英文路径 → /zh-cn 中文镜像
- 第 1 条：sitemap 异常收缩保护（先观察一轮，连续两轮才接受）
- 第 2 条：首轮完整遍历跨预算轮累计
- 第 5 条：解析失败后 304 不得洗成 unchanged
- 第 8 条：script/style 同时比字节指纹，文案没变也不能判 0 级
- 第 6 条：commits / page_html 信号带内容指纹
- 第 7 条：平台用量页 / 充值页公告纳入比对
- 第 3 批第 7 条：chat / platform 前端文件新增、不再引用都要报
- 第 3 批第 3 条：前端变化信号不能只报前 10 个（可见文案全报，其余给汇总）
"""

from __future__ import annotations

import json
import unittest
from unittest import mock

from pipeline import compare, config, extract, fetch as fetchmod, rules, store
from pipeline.tests.test_compare import CompareTestBase, FakeConn, html_response

PAGE_A = "<html><body><p>旧的正文内容，足够长足够长足够长足够长足够长。</p></body></html>"
PAGE_B = "<html><body><p>另一个页面，也足够长足够长足够长足够长足够长。</p></body></html>"
PAGE_C = "<html><body><p>第三个页面，足够长足够长足够长足够长足够长。</p></body></html>"
PAGE_D = "<html><body><p>第四个页面，足够长足够长足够长足够长足够长。</p></body></html>"


def sitemap(*paths: str) -> str:
    return ("<urlset>" + "".join(
        "<url><loc>https://api-docs.deepseek.com" + path + "</loc></url>"
        for path in paths
    ) + "</urlset>")


def xml_response(body: str) -> FakeConn:
    return html_response(body, headers={"Content-Type": "application/xml"})


class RscExtractTests(unittest.TestCase):
    def test_rsc_payload_is_parsed(self) -> None:
        html = (r'<script>self.__next_f.push([1,"\"DeepSeek 官方正文足够长'
                r'足够长足够长足够长\""])</script>')
        text = extract.page_text(html)
        self.assertIn("DeepSeek 官方正文", text)

    def test_rsc_body_beats_nav_shell(self) -> None:
        nav = "首页 文档 API 价格 新闻 关于 我们 登录 注册 语言 中文 English 更多"
        body = "DeepSeek 官方正文" + "很长的内容" * 30
        html = ('<div>' + nav + '</div><script>self.__next_f.push([1,"\\"'
                + body + '\\""])</script>')
        text = extract.page_text(html)
        self.assertIn("DeepSeek 官方正文", text)


class ZhPageMappingTests(CompareTestBase):
    def test_english_paths_map_to_zh_cn(self) -> None:
        mapped = compare._docs_zh_pages([
            "https://api-docs.deepseek.com/quick_start/pricing/",
            "https://api-docs.deepseek.com/zh-cn/guides/vision/",
            "https://www.deepseek.com/zh/",
            "https://api-docs.deepseek.com/sitemap-0.xml",
        ])
        self.assertIn("https://api-docs.deepseek.com/zh-cn/quick_start/pricing/", mapped)
        self.assertIn("https://api-docs.deepseek.com/zh-cn/guides/vision/", mapped)
        self.assertIn("https://www.deepseek.com/zh/", mapped)
        self.assertNotIn("https://api-docs.deepseek.com/sitemap-0.xml", mapped)

    def test_docs_task_compares_zh_mirror(self) -> None:
        task = self.docs_task()
        outcome = self.run_task(task, [
            xml_response(sitemap("/quick_start/pricing/")),
            html_response(PAGE_A),
        ])
        self.assertIn(
            "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/",
            outcome.baseline.objects,
        )


class SitemapShrinkTests(CompareTestBase):
    def test_shrink_waits_one_round_then_accepts(self) -> None:
        task = self.docs_task()
        full = sitemap("/a/", "/b/", "/c/")
        self.run_task(task, [
            xml_response(full), html_response(PAGE_A),
            html_response(PAGE_B), html_response(PAGE_C),
        ])
        shrunk = sitemap("/a/")
        with mock.patch.object(compare, "_SITEMAP_SHRINK_MIN_PAGES", 2):
            second = self.run_task(task, [xml_response(shrunk), html_response(PAGE_A)])
            self.assertEqual(second.count(compare.STATUS_GONE), 0,
                             "第一次看到收缩不能判页面消失")
            self.assertFalse(second.complete)
            third = self.run_task(task, [xml_response(shrunk), html_response(PAGE_A)])
            self.assertEqual(third.count(compare.STATUS_GONE), 2,
                             "连续两轮收缩才接受新清单")


class PassSeenTests(CompareTestBase):
    def test_first_pass_accumulates_across_budget_rounds(self) -> None:
        task = self.docs_task()
        # 第一轮：比完页面 A 就把预算烧光，首轮遍历应当保持未完成。
        fetchmod.set_round_deadline(0.05)
        calls = {"n": 0}

        def fake_fetch(url, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return xml_response(sitemap("/a/", "/b/"))
            while fetchmod.round_remaining() > 0:
                pass
            return html_response(PAGE_A)

        with mock.patch.object(fetchmod, "fetch", side_effect=fake_fetch), \
             mock.patch.object(fetchmod, "fetch_with_retry", side_effect=fake_fetch):
            first = compare.compare_task(self.conn, task, data_dir=self.data_dir)
        self.assertFalse(first.baseline.meta.get("first_pass_complete"))
        self.assertEqual(json.loads(store.state_get(
            self.conn, "pass_seen:docs.pages", "[]")),
            ["https://api-docs.deepseek.com/zh-cn/a/"])

        # 第二轮：从游标接着比 B；首轮完整必须成立，累计集合清空。
        fetchmod.clear_round_deadline()
        second = self.run_task(task, [xml_response(sitemap("/a/", "/b/")),
                                      html_response(PAGE_B)])
        self.assertTrue(second.baseline.meta.get("first_pass_complete"))
        self.assertEqual(json.loads(store.state_get(
            self.conn, "pass_seen:docs.pages", "[]")), [])

        # 第三轮：新增页面 C 必须发 new_page（证明第 2 条的用户可见结果）。
        third = self.run_task(task, [
            xml_response(sitemap("/a/", "/b/", "/c/")),
            html_response(PAGE_A), html_response(PAGE_B), html_response(PAGE_C),
        ])
        new_pages = [s for s in third.signals if s.get("kind") == "new_page"]
        self.assertEqual(len(new_pages), 1)
        self.assertIn("/zh-cn/c/", new_pages[0]["page"])


    def test_persistent_fetch_failure_does_not_block_first_pass(self) -> None:
        """第 1 条回归：一页持续抓不到，不能让窗口内新页面永久丢失 new_page。"""
        task = self.docs_task()
        failure = fetchmod.FetchError(
            "https://api-docs.deepseek.com/zh-cn/b/", "HTTP 404")

        # 第 1 轮：a 成功、b 持续抓不到。b 没有基线但已经「尝试过」，
        # 首轮遍历必须能完成。
        first = self.run_task(task, [
            xml_response(sitemap("/a/", "/b/")),
            html_response(PAGE_A), failure,
        ])
        self.assertTrue(first.baseline.meta.get("first_pass_complete"))
        self.assertIn("https://api-docs.deepseek.com/zh-cn/b/",
                      first.baseline.meta.get("first_pass_attempted") or [])
        self.assertFalse([s for s in first.signals if s.get("kind") == "new_page"])

        # 第 2 轮：b 仍失败，新增 c。c 是真正的新闻页，必须报 new_page。
        second = self.run_task(task, [
            xml_response(sitemap("/a/", "/b/", "/c/")),
            html_response(PAGE_A), failure, html_response(PAGE_C),
        ])
        new_pages = [s for s in second.signals if s.get("kind") == "new_page"]
        self.assertEqual(len(new_pages), 1)
        self.assertIn("/zh-cn/c/", new_pages[0]["page"])

        # 第 3 轮：b 恢复。它本来就在 sitemap 里，不能补报 new_page；只补基线。
        third = self.run_task(task, [
            xml_response(sitemap("/a/", "/b/", "/c/")),
            html_response(PAGE_A), html_response(PAGE_B), html_response(PAGE_C),
        ])
        self.assertFalse([s for s in third.signals if s.get("kind") == "new_page"])
        self.assertIn("https://api-docs.deepseek.com/zh-cn/b/",
                      third.baseline.objects)
        self.assertNotIn("https://api-docs.deepseek.com/zh-cn/b/",
                         third.baseline.meta.get("first_pass_attempted") or [])

        # 第 4 轮：真正新增 d，必须恢复正常报 new_page。
        fourth = self.run_task(task, [
            xml_response(sitemap("/a/", "/b/", "/c/", "/d/")),
            html_response(PAGE_A), html_response(PAGE_B), html_response(PAGE_C),
            html_response(PAGE_D),
        ])
        new_pages = [s for s in fourth.signals if s.get("kind") == "new_page"]
        self.assertEqual(len(new_pages), 1)
        self.assertIn("/zh-cn/d/", new_pages[0]["page"])


class ParseFailed304Tests(CompareTestBase):
    def test_304_after_parse_failure_stays_parse_failed(self) -> None:
        task = self.docs_task()
        one = sitemap("/a/")
        empty = "<html><body><script>var x=1</script></body></html>"
        self.run_task(task, [
            xml_response(one),
            html_response(empty, headers={"ETag": '"v1"'}),
        ])
        second = self.run_task(task, [
            xml_response(one),
            FakeConn(status=304, body=b"", headers={"ETag": '"v1"'}),
        ])
        page_results = [r for r in second.results if r.key.endswith("/a/")]
        self.assertEqual(len(page_results), 1)
        self.assertEqual(page_results[0].status, compare.STATUS_PARSE_FAILED)
        self.assertFalse(second.complete, "正文仍不可用，不许说「没变化」")


class VerifyByteChangeTests(CompareTestBase):
    SITEMAP = sitemap("/a/")
    BASE = "https://api-docs.deepseek.com/zh-cn/assets/js/main."
    OLD = BASE + "0c15113f.js"
    NEW = BASE + "9ab31f02.js"
    THIRD = BASE + "77aa88bb.js"

    def _page(self, js: str) -> str:
        return ('<html><body><p>正文内容足够长足够长足够长足够长足够长。</p>'
                '<script src="' + js + '"></script></body></html>')

    def _round(self, js: str, body: str) -> list:
        return [xml_response(self.SITEMAP), html_response(self._page(js)),
                FakeConn(body=body.encode())]

    def test_same_visible_text_but_different_bytes_is_not_zero(self) -> None:
        task = self.docs_task()
        self.run_task(task, [xml_response(self.SITEMAP),
                             html_response(self._page(self.OLD))])
        self.run_task(task, self._round(self.NEW, 't("登录")'))
        changed = self.run_task(task, self._round(self.THIRD, 't("登录");var x=2'))
        html_signal = [s for s in changed.signals if s.get("kind") == "page_html"][0]
        self.assertFalse(html_signal["content_verified"],
                         "文案没变但字节变了，不能声称内容一致")
        self.assertEqual(rules.signal_level(html_signal)[0], 1)


class SignatureContentTests(CompareTestBase):
    def test_commits_signal_carries_sha(self) -> None:
        task = config.task("harness.commits")
        baseline = compare.Baseline(task["id"], self.data_dir)
        baseline.put("newest", "oldsha")
        outcome = compare.Outcome(task_id=task["id"], source="harness",
                                  cycle_at=compare.now_iso())
        commits = [{"sha": "newsha", "commit": {"message": "feat: x"}}]
        with mock.patch.object(fetchmod, "fetch_json", return_value=commits):
            compare._compare_commits(task, baseline, outcome)
        self.assertEqual(outcome.signals[0]["sha"], "newsha")

    def test_page_html_signal_carries_new_hash(self) -> None:
        task = self.docs_task()
        one = sitemap("/a/")
        self.run_task(task, [xml_response(one), html_response(PAGE_A)])
        changed_page = PAGE_A.replace("</body>", "<!-- shell only --></body>")
        changed = self.run_task(task, [xml_response(one), html_response(changed_page)])
        signal = [s for s in changed.signals if s.get("kind") == "page_html"][0]
        self.assertTrue(signal.get("html_sha"))

    def test_content_signature_changes_with_sha(self) -> None:
        from pipeline import run
        first = run._content_signature([{"kind": "commits", "detail": "x", "sha": "a"}])
        second = run._content_signature([{"kind": "commits", "detail": "x", "sha": "b"}])
        self.assertNotEqual(first, second)


class BannerNoticeTests(CompareTestBase):
    def _task(self) -> dict:
        return config.task("platform.page")

    def _payload(self, usage_text: str) -> dict:
        return {"data": {"biz_data": {"settings": {
            "banner": {"value": {"items": []}},
            "notice_usage": {"value": [{"content": {"zh_CN": usage_text}}]},
            "notice_topup": {"value": []},
        }}}}

    def test_notice_usage_change_is_reported(self) -> None:
        task = self._task()
        baseline = compare.Baseline(task["id"], self.data_dir)
        with mock.patch.object(fetchmod, "fetch_json",
                               return_value=self._payload("旧公告")):
            signal, ok = compare._compare_banner(task, baseline)
        self.assertIsNone(signal, "第一次只建基线")
        self.assertTrue(ok)
        with mock.patch.object(fetchmod, "fetch_json",
                               return_value=self._payload("新的计费公告")):
            signal, ok = compare._compare_banner(task, baseline)
        self.assertTrue(ok)
        self.assertEqual(signal["kind"], "banner")
        self.assertIn("新的计费公告", " ".join(signal["added"]))


class AssetAddRemoveTests(CompareTestBase):
    """第 7 条：chat / platform 的前端文件新增或不再被引用，必须报出来。

    这两个站点的页面是 JS 空壳，用户能看到的变化全在前端包里；旧逻辑只在
    同一个文件名内容变化时报，新增 / 移除文件完全静默（会漏掉真功能变化）。
    """

    MAIN_OLD = "https://chat.deepseek.com/static/js/main.0c15113f.js"
    MAIN_NEW = "https://chat.deepseek.com/static/js/main.9ab31f02.js"
    EXTRA = "https://chat.deepseek.com/static/js/extra.js"

    def _page(self, *scripts: str) -> str:
        tags = "".join('<script src="' + url + '"></script>' for url in scripts)
        return '<html><body><div id="root"></div>' + tags + "</body></html>"

    def test_first_round_does_not_report_existing_assets_as_new(self) -> None:
        task = config.task("chat.page")
        outcome = self.run_task(task, [html_response(self._page(self.MAIN_OLD, self.EXTRA)),
                                       FakeConn(body=b"AAA"), FakeConn(body=b"BBB")])
        self.assertEqual([s for s in outcome.signals if s.get("kind") == "asset_url"], [],
                         "首轮建基线，不能把现有前端文件全报成新增")

    def test_new_asset_reference_is_reported(self) -> None:
        task = config.task("chat.page")
        self.run_task(task, [html_response(self._page(self.MAIN_OLD)),
                             FakeConn(body=b"AAA")])
        outcome = self.run_task(task, [
            html_response(self._page(self.MAIN_OLD, self.EXTRA)),
            FakeConn(body=b"AAA"), FakeConn(body=b"BBB"),
        ])
        added = [s for s in outcome.signals
                 if s.get("kind") == "asset_url" and s.get("action") == "add"]
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]["asset"], self.EXTRA)
        self.assertGreaterEqual(rules.signal_level(added[0])[0], 1,
                                "新增前端文件不能是 0 级噪音")
        html = [s for s in outcome.signals if s.get("kind") == "page_html"][0]
        self.assertFalse(html["refs_only"], "有新增文件，不能判纯重建")

    def test_dropped_asset_reference_is_reported(self) -> None:
        task = config.task("chat.page")
        self.run_task(task, [html_response(self._page(self.MAIN_OLD, self.EXTRA)),
                             FakeConn(body=b"AAA"), FakeConn(body=b"BBB")])
        outcome = self.run_task(task, [html_response(self._page(self.MAIN_OLD)),
                                       FakeConn(body=b"AAA")])
        removed = [s for s in outcome.signals
                   if s.get("kind") == "asset_url" and s.get("action") == "remove"]
        self.assertEqual(len(removed), 1)
        self.assertEqual(removed[0]["asset"], self.EXTRA)
        self.assertGreaterEqual(rules.signal_level(removed[0])[0], 1,
                                "不再引用前端文件不能是 0 级噪音")

    def test_rebuild_plus_dropped_asset_is_not_pure_rebuild(self) -> None:
        """改名 + 移除同时发生：资源清单不完整，不能当纯重建压成 0 级。"""
        task = config.task("chat.page")
        self.run_task(task, [html_response(self._page(self.MAIN_OLD, self.EXTRA)),
                             FakeConn(body=b"AAA"), FakeConn(body=b"BBB")])
        outcome = self.run_task(task, [html_response(self._page(self.MAIN_NEW)),
                                       FakeConn(body=b"AAA")])
        html = [s for s in outcome.signals if s.get("kind") == "page_html"][0]
        self.assertFalse(html["refs_only"], "有文件不再被引用，不能判纯重建")
        self.assertGreaterEqual(rules.signal_level(html)[0], 1)


class AssetSignalCapTests(CompareTestBase):
    """第 3 条：基线记住了全部资源，信号不能只报前 10 个、把后面的悄悄丢掉。"""

    def _page(self, count: int) -> str:
        tags = "".join('<script src="https://chat.deepseek.com/static/js/chunk'
                       + str(i) + '.js"></script>' for i in range(count))
        return '<html><body><div id="root"></div>' + tags + "</body></html>"

    def _round(self, count: int, bodies: list[bytes]) -> list:
        return [html_response(self._page(count))] + [FakeConn(body=b) for b in bodies]

    def test_all_visible_changes_are_reported(self) -> None:
        task = config.task("chat.page")
        old = [('t("旧文案' + str(i) + '")').encode() for i in range(12)]
        new = [('t("新文案' + str(i) + '")').encode() for i in range(12)]
        self.run_task(task, self._round(12, old))
        outcome = self.run_task(task, self._round(12, new))
        visible = [s for s in outcome.signals if s.get("kind") == "frontend_visible"]
        self.assertEqual(len(visible), 12, "用户可见文案变化一条都不能省")

    def test_non_visible_changes_are_capped_with_summary(self) -> None:
        task = config.task("chat.page")
        old = [("var a=" + str(i) + ";").encode() for i in range(12)]
        new = [("var a=" + str(i) + "0;").encode() for i in range(12)]
        self.run_task(task, self._round(12, old))
        outcome = self.run_task(task, self._round(12, new))
        content = [s for s in outcome.signals if s.get("kind") == "asset_content"]
        detailed = [s for s in content if s.get("asset")]
        summary = [s for s in content if not s.get("asset")]
        self.assertEqual(len(detailed), 10, "没有可见文案的内容变化最多逐条列 10 个")
        self.assertEqual(len(summary), 1, "被截断的数量必须有一条汇总说明")
        self.assertIn("另有 2 个", summary[0]["detail"])


if __name__ == "__main__":
    unittest.main()
