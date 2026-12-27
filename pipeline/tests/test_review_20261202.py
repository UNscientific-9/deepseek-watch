"""2026-12-02 影子上线前审核修复的回归用例（第 1 批 + 第 3 批）。

覆盖：
- 第 4 条：文档站英文路径 → /zh-cn 中文镜像
- 第 1 条：sitemap 异常收缩保护（先观察一轮，连续两轮才接受）
- 第 2 条：首轮完整遍历跨预算轮累计
- 第 5 条：解析失败必须记成正式结果，不许说「没变化」
- 第 8 条：前端文件按字节核对，文案没变但字节变了也不能算「内容一致」
- 第 6 条：commits 信号带 sha；页面结构变化带前后 HTML 哈希
- 第 7 条：平台用量页 / 充值页公告纳入比对
- 第 3 批第 7 条：chat / platform 前端文件新增、不再引用都要报
- 第 3 批第 3 条：前端文件内容变化最多逐条列 10 个，其余给汇总

2026-12-10 信号抽取层下线后，比对层只产出事实（file_change / raw_only_change /
new_page / page_html / banner）：语义信号（可见文案 / i18n / CSS 规则 / 接口清单 /
页面属性 / 页面链接 / 语言包 / 构建元数据 / 模型版本）全部删除，断言这些行为的
用例已整类删掉；剩下的用例改成断言事实（哪个文件变了、前后哈希 / 体积 / 行数、
action 是什么、本轮是否完整）。
"""

from __future__ import annotations

import json
import unittest
from unittest import mock

from pipeline import compare, config, extract, fetch as fetchmod, run, store
from pipeline.tests.test_compare import CompareTestBase, FakeConn, html_response

PAGE_A = "<html><body><p>旧的正文内容，足够长足够长足够长足够长足够长。</p></body></html>"
PAGE_B = "<html><body><p>另一个页面，也足够长足够长足够长足够长足够长。</p></body></html>"
PAGE_C = "<html><body><p>第三个页面，也足够长足够长足够长足够长足够长。</p></body></html>"
PAGE_D = "<html><body><p>第四个页面，也足够长足够长足够长足够长足够长。</p></body></html>"


def sitemap(*paths: str) -> str:
    urls = "".join("<url><loc>https://api-docs.deepseek.com" + p + "</loc></url>"
                   for p in paths)
    return "<urlset>" + urls + "</urlset>"


def xml_response(body: str) -> FakeConn:
    return html_response(body, headers={"Content-Type": "application/xml"})


class ZhPageMappingTests(CompareTestBase):
    def test_english_paths_map_to_zh_cn(self) -> None:
        mapped = compare._docs_zh_pages([
            "https://api-docs.deepseek.com/quick_start/pricing/",
            "https://api-docs.deepseek.com/zh-cn/guides/vision/",
            "https://www.deepseek.com/zh/",
            "https://api-docs.deepseek.com/sitemap-0.xml"])
        self.assertIn("https://api-docs.deepseek.com/zh-cn/quick_start/pricing/", mapped)
        self.assertIn("https://api-docs.deepseek.com/zh-cn/guides/vision/", mapped)
        self.assertIn("https://www.deepseek.com/zh/", mapped)
        self.assertNotIn("https://api-docs.deepseek.com/sitemap-0.xml", mapped)

    def test_docs_task_compares_zh_mirror(self) -> None:
        task = self.docs_task()
        outcome = self.run_task(task, [xml_response(sitemap("/quick_start/pricing/")),
                                       html_response(PAGE_A)])
        self.assertIn(
            "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/",
            outcome.baseline.objects,
        )


class SitemapShrinkTests(CompareTestBase):
    def test_shrink_waits_one_round_then_accepts(self) -> None:
        task = self.docs_task()
        full = sitemap("/a/", "/b/", "/c/")
        self.run_task(task, [xml_response(full), html_response(PAGE_A),
                             html_response(PAGE_B), html_response(PAGE_C)])
        shrunk = sitemap("/a/")
        with mock.patch.object(compare, "_SITEMAP_SHRINK_MIN_PAGES", 2):
            second = self.run_task(task, [xml_response(shrunk), html_response(PAGE_A)])
            self.assertEqual(second.count(compare.STATUS_GONE), 0,
                             "第一次看到收缩不能判页面消失")
            self.assertFalse(second.complete)
            third = self.run_task(task, [xml_response(shrunk), html_response(PAGE_A)])
            # 收缩接受后还有一道「消失二次确认」（R3）：页面真的没了也要再看一轮。
            self.assertEqual(third.count(compare.STATUS_GONE), 0,
                             "接受新清单的当轮仍不报消失，先留一轮确认")
            fourth = self.run_task(task, [xml_response(shrunk), html_response(PAGE_A)])
            self.assertEqual(fourth.count(compare.STATUS_GONE), 2,
                             "连续两轮收缩 + 消失确认后，才报页面消失")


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
        self.assertEqual(json.loads(store.state_get(self.conn, "pass_seen:docs.pages", "[]")),
                         ["https://api-docs.deepseek.com/zh-cn/a/"])

        # 第二轮：从游标接着比 B；首轮完整必须成立，累计集合清空。
        fetchmod.clear_round_deadline()
        second = self.run_task(task, [xml_response(sitemap("/a/", "/b/")),
                                      html_response(PAGE_B)])
        self.assertTrue(second.baseline.meta.get("first_pass_complete"))
        self.assertEqual(json.loads(store.state_get(self.conn, "pass_seen:docs.pages", "[]")),
                         [])

        # 第三轮：新增页面 C 必须发 new_page（证明第 2 条的用户可见结果）。
        third = self.run_task(task, [xml_response(sitemap("/a/", "/b/", "/c/")),
                                     html_response(PAGE_A), html_response(PAGE_B),
                                     html_response(PAGE_C)])
        new_pages = [s for s in third.signals if s.get("kind") == "new_page"]
        self.assertEqual(len(new_pages), 1)
        self.assertIn("/zh-cn/c/", new_pages[0]["page"])

    def test_new_page_carries_html_sha(self) -> None:
        """新增页面只给事实：地址 + HTML 哈希（正文由模型自己读证据里的原文）。"""
        task = self.docs_task()
        self.run_task(task, [xml_response(sitemap("/a/", "/b/")),
                             html_response(PAGE_A), html_response(PAGE_B)])
        page_c = ('<html><head><title>新公告页</title></head><body>'
                  '<p>第三个页面，也足够长足够长足够长足够长足够长。</p></body></html>')
        second = self.run_task(task, [xml_response(sitemap("/a/", "/b/", "/c/")),
                                      html_response(PAGE_A), html_response(PAGE_B),
                                      html_response(page_c)])
        new_pages = [s for s in second.signals if s.get("kind") == "new_page"]
        self.assertEqual(len(new_pages), 1)
        self.assertEqual(new_pages[0]["page"],
                         "https://api-docs.deepseek.com/zh-cn/c/")
        self.assertEqual(new_pages[0]["html_sha"],
                         extract.sha256_hex(page_c.encode()))

    def test_persistent_fetch_failure_does_not_block_first_pass(self) -> None:
        """第 1 条回归：一页持续抓不到，不能让窗口内新页面永久丢失 new_page。"""
        task = self.docs_task()
        b_url = "https://api-docs.deepseek.com/zh-cn/b/"
        failure = fetchmod.FetchError(b_url, "HTTP 404")

        # 第 1 轮：a 成功、b 持续抓不到。b 没有基线但已经「尝试过」，
        # 首轮遍历必须能完成。
        first = self.run_task(task, [xml_response(sitemap("/a/", "/b/")),
                                     html_response(PAGE_A), failure])
        self.assertTrue(first.baseline.meta.get("first_pass_complete"))
        self.assertIn(b_url, first.baseline.meta.get("first_pass_attempted") or [])
        self.assertFalse([s for s in first.signals if s.get("kind") == "new_page"])

        # 第 2 轮：b 仍失败，新增 c。c 是真正的新闻页，必须报 new_page。
        second = self.run_task(task, [xml_response(sitemap("/a/", "/b/", "/c/")),
                                      html_response(PAGE_A), failure, html_response(PAGE_C)])
        new_pages = [s for s in second.signals if s.get("kind") == "new_page"]
        self.assertEqual(len(new_pages), 1)
        self.assertIn("/zh-cn/c/", new_pages[0]["page"])

        # 第 3 轮：b 恢复。它本来就在 sitemap 里，不能补报 new_page；只补基线。
        third = self.run_task(task, [xml_response(sitemap("/a/", "/b/", "/c/")),
                                     html_response(PAGE_A), html_response(PAGE_B),
                                     html_response(PAGE_C)])
        self.assertFalse([s for s in third.signals if s.get("kind") == "new_page"])
        self.assertIn(b_url, third.baseline.objects)
        self.assertNotIn(b_url, third.baseline.meta.get("first_pass_attempted") or [])

        # 第 4 轮：真正新增 d，必须恢复正常报 new_page。
        fourth = self.run_task(task, [xml_response(sitemap("/a/", "/b/", "/c/", "/d/")),
                                      html_response(PAGE_A), html_response(PAGE_B),
                                      html_response(PAGE_C), html_response(PAGE_D)])
        new_pages = [s for s in fourth.signals if s.get("kind") == "new_page"]
        self.assertEqual(len(new_pages), 1)
        self.assertIn("/zh-cn/d/", new_pages[0]["page"])


class ParseFailedResultTests(CompareTestBase):
    """第 5 条：解析失败必须记成正式结果，不许说「没变化」。

    2026-12-10 抽取层下线后，「正文抽不出来」这个概念不存在了：解析失败只等于
    「抓到的响应是空的」。这里断言事实——正式 parse_failed 结果 + 本轮不完整，
    而且下一轮再抓到空响应仍然是 parse_failed，不会因为「上一轮见过」就变 unchanged。
    """

    ONE = sitemap("/a/")

    def test_empty_response_is_formal_parse_failed_result(self) -> None:
        outcome = self.run_task(self.docs_task(),
                                [xml_response(self.ONE), html_response("")])
        page_results = [r for r in outcome.results if r.key.endswith("/a/")]
        self.assertEqual(len(page_results), 1)
        self.assertEqual(page_results[0].status, compare.STATUS_PARSE_FAILED)
        self.assertEqual(outcome.count(compare.STATUS_PARSE_FAILED), 1,
                         "解析失败要记成一条正式结果，不能只写 note")
        self.assertFalse(outcome.complete, "抓到的页面是空的，不许说「没变化」")

    def test_repeated_empty_response_stays_parse_failed(self) -> None:
        task = self.docs_task()
        self.run_task(task, [xml_response(self.ONE), html_response("")])
        second = self.run_task(task, [xml_response(self.ONE), html_response("")])
        page_results = [r for r in second.results if r.key.endswith("/a/")]
        self.assertEqual(len(page_results), 1)
        self.assertEqual(page_results[0].status, compare.STATUS_PARSE_FAILED)
        signals = [s for s in second.signals if s.get("kind") == "page_html"]
        self.assertEqual(len(signals), 1, second.signals)
        self.assertTrue(signals[0]["parse_failed"])
        self.assertEqual(signals[0]["html_sha"], extract.sha256_hex(b""))
        self.assertFalse(second.complete, "正文仍不可用，不许说「没变化」")


class VerifyByteChangeTests(CompareTestBase):
    """第 8 条：前端文件按字节核对，文案一个字没变但字节变了也不能算「内容一致」。"""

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

    def test_same_text_but_different_bytes_is_not_verified(self) -> None:
        task = self.docs_task()
        self.run_task(task, [xml_response(self.SITEMAP),
                             html_response(self._page(self.OLD))])
        self.run_task(task, self._round(self.NEW, 't("登录")'))
        changed = self.run_task(task, self._round(self.THIRD, 't("登录");var x=2'))
        rename = [s for s in changed.signals
                  if s.get("kind") == "file_change" and s.get("action") == "rename"]
        self.assertEqual(len(rename), 1, changed.signals)
        # 文案没变、字节变了：不能标成「纯重建（内容已核对）」，必须写清与上一版不同。
        self.assertFalse(rename[0].get("rebuild"),
                         "字节变了就不是纯重建，不能声称内容一致")
        self.assertIn("与上一版不同", rename[0]["detail"])


class SignatureContentTests(CompareTestBase):
    SITEMAP = sitemap("/a/")

    def test_commits_signal_carries_sha(self) -> None:
        task = config.task("harness.commits")
        baseline = compare.Baseline(task["id"], self.data_dir)
        baseline.put("newest", "oldsha")
        outcome = compare.Outcome(task_id=task["id"], source="harness", cycle_at=compare.now_iso())
        # 提交列表走条件请求（B-01），拿到的是「响应」而不是解析好的数据。
        raw = json.dumps([{"sha": "newsha", "commit": {"message": "feat: x"}}]).encode("utf-8")
        response = FakeConn(body=raw, url=task["url"], headers={
            "Content-Type": "application/json", "Content-Length": str(len(raw))})
        with mock.patch.object(fetchmod, "fetch_with_retry", return_value=response):
            compare._compare_commits(task, baseline, outcome)
        self.assertEqual(outcome.signals[0]["sha"], "newsha")

    def test_page_change_fact_carries_hashes(self) -> None:
        task = self.docs_task()
        self.run_task(task, [xml_response(self.SITEMAP), html_response(PAGE_A)])
        # 只改骨架（p 外面包一层 section）：正文节点没变，但结构变了，
        # 必须报成「这个页面文件变了」并带上前后的哈希 / 体积 / 行数。
        changed_page = PAGE_A.replace("<p>", "<section><p>").replace("</p>", "</p></section>")
        changed = self.run_task(task, [xml_response(self.SITEMAP), html_response(changed_page)])
        facts = [s for s in changed.signals if s.get("kind") == "file_change"]
        self.assertEqual(len(facts), 1, changed.signals)
        fact = facts[0]
        self.assertEqual(fact["action"], "change")
        self.assertEqual(fact["page"], "https://api-docs.deepseek.com/zh-cn/a/")
        self.assertEqual(fact["before_sha"], extract.sha256_hex(PAGE_A.encode()))
        self.assertEqual(fact["after_sha"], extract.sha256_hex(changed_page.encode()))
        self.assertNotEqual(fact["before_sha"], fact["after_sha"])
        self.assertEqual((fact["before_size"], fact["after_size"]),
                         (len(PAGE_A.encode()), len(changed_page.encode())))
        self.assertEqual((fact["before_lines"], fact["after_lines"]), (1, 1))

    def test_comment_only_change_leaves_raw_only_trace(self) -> None:
        """只加 HTML 注释（用户看不到）：不报 1 级页面变化，只留 0 级痕迹。

        D29 收紧后，注释 / 属性顺序 / 标签间空白 / 行内脚本这类变化只记
        raw_only_change；以前这里报 page_html，用例是旧口径。
        """
        task = self.docs_task()
        self.run_task(task, [xml_response(self.SITEMAP), html_response(PAGE_A)])
        changed_page = PAGE_A.replace("</body>", "<!-- shell only --></body>")
        changed = self.run_task(task, [xml_response(self.SITEMAP), html_response(changed_page)])
        for kind in ("page_html", "file_change"):
            self.assertNotIn(kind, [s.get("kind") for s in changed.signals], changed.signals)
        raw_only = [s for s in changed.signals if s.get("kind") == "raw_only_change"]
        self.assertEqual(len(raw_only), 1, changed.signals)
        self.assertTrue(raw_only[0].get("after_sha"))

    def test_content_signature_changes_with_sha(self) -> None:
        first = run._content_signature([{"kind": "commits", "detail": "x", "sha": "a"}])
        second = run._content_signature([{"kind": "commits", "detail": "x", "sha": "b"}])
        self.assertNotEqual(first, second)


class BannerNoticeTests(CompareTestBase):
    def _payload(self, usage_text: str) -> dict:
        return {"data": {"biz_data": {"settings": {
            "banner": {"value": {"items": []}}, "notice_topup": {"value": []},
            "notice_usage": {"value": [{"content": {"zh_CN": usage_text}}]}}}}}

    def test_notice_usage_change_is_reported(self) -> None:
        task = config.task("platform.page")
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
    2026-12-10 起这些事实统一是 file_change，action 取 add / remove / rename。
    """

    MAIN_OLD = "https://chat.deepseek.com/static/js/main.0c15113f.js"
    MAIN_NEW = "https://chat.deepseek.com/static/js/main.9ab31f02.js"
    EXTRA = "https://chat.deepseek.com/static/js/extra.js"

    def _page(self, *scripts: str) -> str:
        tags = "".join('<script src="' + url + '"></script>' for url in scripts)
        return '<html><body><div id="root"></div>' + tags + "</body></html>"

    def _facts(self, outcome, action: str) -> list:
        return [s for s in outcome.signals
                if s.get("kind") == "file_change" and s.get("action") == action]

    def _round(self, task, *scripts: str) -> compare.Outcome:
        """跑一轮：页面只引用这些脚本，按顺序给假字节（AAA / BBB）。"""
        return self.run_task(task, [html_response(self._page(*scripts))]
                             + [FakeConn(body=body) for body in (b"AAA", b"BBB")[:len(scripts)]])

    def test_first_round_does_not_report_existing_assets_as_new(self) -> None:
        outcome = self._round(config.task("chat.page"), self.MAIN_OLD, self.EXTRA)
        self.assertEqual(self._facts(outcome, "add"), [],
                         "首轮建基线，不能把现有前端文件全报成新增")

    def test_new_asset_reference_is_reported(self) -> None:
        task = config.task("chat.page")
        self._round(task, self.MAIN_OLD)
        outcome = self._round(task, self.MAIN_OLD, self.EXTRA)
        added = self._facts(outcome, "add")
        self.assertEqual(len(added), 1, outcome.signals)
        self.assertEqual(added[0]["asset"], self.EXTRA)
        # 新增引用不是改名：不能配成「纯重建」把新增压成噪音。
        self.assertEqual(self._facts(outcome, "rename"), [], outcome.signals)

    def test_dropped_asset_reference_is_reported(self) -> None:
        task = config.task("chat.page")
        self._round(task, self.MAIN_OLD, self.EXTRA)
        outcome = self._round(task, self.MAIN_OLD)
        removed = self._facts(outcome, "remove")
        self.assertEqual(len(removed), 1, outcome.signals)
        self.assertEqual(removed[0]["asset"], self.EXTRA)

    def test_rebuild_plus_dropped_asset_is_not_pure_rebuild(self) -> None:
        """改名 + 移除同时发生：改名要报，被移除的文件也必须单独报出来。"""
        task = config.task("chat.page")
        self._round(task, self.MAIN_OLD, self.EXTRA)
        outcome = self._round(task, self.MAIN_NEW)
        renamed = self._facts(outcome, "rename")
        self.assertEqual(len(renamed), 1, outcome.signals)
        self.assertEqual(renamed[0]["renamed"],
                         ["main.0c15113f.js → main.9ab31f02.js"])
        removed = self._facts(outcome, "remove")
        self.assertEqual(len(removed), 1, outcome.signals)
        self.assertEqual(removed[0]["asset"], self.EXTRA,
                         "有文件不再被引用，不能因为同时发生改名就漏报")


class AssetSignalCapTests(CompareTestBase):
    """第 3 条：基线记住了全部资源，事实不能只报前 10 个、把后面的悄悄丢掉。"""

    def _page(self, count: int) -> str:
        tags = "".join('<script src="https://chat.deepseek.com/static/js/chunk'
                       + str(i) + '.js"></script>' for i in range(count))
        return '<html><body><div id="root"></div>' + tags + "</body></html>"

    def _round(self, count: int, bodies: list[bytes]) -> list:
        return [html_response(self._page(count))] + [FakeConn(body=b) for b in bodies]

    def test_content_changes_are_capped_with_summary(self) -> None:
        task = config.task("chat.page")
        old = [("var a=" + str(i) + ";").encode() for i in range(12)]
        new = [("var a=" + str(i) + "0;").encode() for i in range(12)]
        self.run_task(task, self._round(12, old))
        outcome = self.run_task(task, self._round(12, new))
        facts = [s for s in outcome.signals if s.get("kind") == "file_change"]
        detailed = [s for s in facts if s.get("action") == "change" and s.get("asset")]
        summary = [s for s in facts if s.get("action") == "summary"]
        self.assertEqual(len(detailed), 10, "内容变化最多逐条列 10 个")
        self.assertEqual(len(summary), 1, "被截断的数量必须有一条汇总说明")
        self.assertIn("另有 2 个", summary[0]["detail"])


if __name__ == "__main__":
    unittest.main()
