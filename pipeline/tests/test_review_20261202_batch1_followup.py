"""2026-12-02 第 1 批复核回归用例（只修关键项）。

覆盖：
- H2：解析失败页不再永久阻塞首轮完成，也不让新页面永远沉默
- H3：sitemap 收缩观察轮不再吞掉同批新增页面
- H4：pop 不存在的键不再把整份基线标脏
- H5/M4：旧基线公告迁移不误报；公告逐条比较，顺序/长文截断不再漏报
- H6/M1：子 sitemap 重复页面去重；空子 sitemap 不再让任务永久不完整
- M2/M3：核对过但内容不同 vs 未核对；旧基线没有 sha 不得声称一致

2026-12-10 信号抽取层下线：RSC 正文抽取（extract.page_text）随抽取层删除，
断言它的用例整类删掉；页面 / 前端文件的变化改成断言事实（file_change 的
action 与前后哈希、「是否已核对」）。
"""

from __future__ import annotations

import unittest
from unittest import mock

from pipeline import compare, config, extract, fetch as fetchmod
from pipeline.tests.test_compare import CompareTestBase, FakeConn, html_response
from pipeline.tests.test_review_20261202 import PAGE_A, PAGE_B, PAGE_C, sitemap, xml_response

PAGE_D = "<html><body><p>第四个页面，也足够长足够长足够长足够长足够长。</p></body></html>"


class DirtyDictTests(CompareTestBase):
    def test_pop_missing_key_does_not_dirty(self) -> None:
        baseline = compare.Baseline("docs.pages", self.data_dir)
        self.assertFalse(baseline.dirty)
        baseline.meta.pop("missing", None)
        self.assertFalse(baseline.dirty)
        baseline.meta["x"] = 1
        self.assertTrue(baseline.dirty)
        baseline.meta.pop("x", None)
        self.assertTrue(baseline.dirty)


class PageListDedupeTests(CompareTestBase):
    def test_duplicate_pages_across_child_sitemaps_are_fetched_once(self) -> None:
        task = self.docs_task()
        index = ("<sitemapindex>"
                 "<sitemap><loc>https://api-docs.deepseek.com/en-sitemap.xml</loc></sitemap>"
                 "<sitemap><loc>https://api-docs.deepseek.com/zh-cn/sitemap.xml</loc></sitemap>"
                 "</sitemapindex>")
        outcome = self.run_task(task, [xml_response(index), xml_response(sitemap("/a/")),
                                       xml_response(sitemap("/zh-cn/a/")),
                                       html_response(PAGE_A)])
        self.assertEqual(outcome.total, 1)
        page_results = [r for r in outcome.results if r.key.endswith("/a/")]
        self.assertEqual(len(page_results), 1)

    def test_empty_child_sitemap_does_not_block_first_pass(self) -> None:
        task = self.docs_task()
        index = ("<sitemapindex>"
                 "<sitemap><loc>https://api-docs.deepseek.com/empty.xml</loc></sitemap>"
                 "<sitemap><loc>https://api-docs.deepseek.com/pages.xml</loc></sitemap>"
                 "</sitemapindex>")
        outcome = self.run_task(task, [xml_response(index),
                                       xml_response("<urlset></urlset>"),
                                       xml_response(sitemap("/a/")), html_response(PAGE_A)])
        self.assertFalse(any(r.key == "sitemap" and r.status == compare.STATUS_TRUNCATED
                             for r in outcome.results), outcome.notes)
        self.assertTrue(outcome.baseline.meta.get("first_pass_complete"))


class ParseFailedFirstPassTests(CompareTestBase):
    """H2：解析失败的页面不能堵死首轮完成，也不能让新页面永久沉默。

    2026-12-10 抽取层下线后「解析失败」只等于「抓到的响应是空的」：这一页仍然
    算「见过」（基线里已记 html_sha），但本轮绝不许说「没变化」。
    """

    def test_parse_failed_page_does_not_block_first_pass(self) -> None:
        task = self.docs_task()
        first = self.run_task(task, [xml_response(sitemap("/a/")), html_response("")])
        self.assertTrue(first.baseline.meta.get("first_pass_complete"))
        self.assertEqual(first.count(compare.STATUS_PARSE_FAILED), 1)
        self.assertFalse(first.complete, "正文仍不可用，不许说「没变化」")

        # 首轮完成后新增页面必须通知，不能因为 A 永久解析失败而永远沉默。
        third = self.run_task(task, [xml_response(sitemap("/a/", "/c/")),
                                     html_response(""), html_response(PAGE_C)])
        new_pages = self.of_kind(third, "new_page")
        self.assertEqual(len(new_pages), 1, third.signals)
        self.assertIn("/zh-cn/c/", new_pages[0]["page"])
        self.assertFalse(third.complete, "解析失败的那一页仍不算比完")

    def test_parse_failed_entry_forces_full_fetch(self) -> None:
        entry = {"etag": '"v1"', "parse_failed_at": "2026-12-02T00:00:00+08:00"}
        self.assertEqual(compare._validators(entry), {})
        self.assertEqual(compare._validators({"etag": '"v1"'}),
                         {"If-None-Match": '"v1"'})


class ShrinkNewPageTests(CompareTestBase):
    def test_shrink_observation_does_not_swallow_new_page(self) -> None:
        task = self.docs_task()
        full = sitemap("/a/", "/b/", "/c/")
        self.run_task(task, [xml_response(full), html_response(PAGE_A),
                             html_response(PAGE_B), html_response(PAGE_C)])
        shrunk = sitemap("/a/", "/d/")
        with mock.patch.object(compare, "_SITEMAP_SHRINK_MIN_PAGES", 2):
            second = self.run_task(task, [xml_response(shrunk), html_response(PAGE_A)])
            self.assertFalse(any(s.get("kind") == "new_page" for s in second.signals))
            self.assertNotIn("https://api-docs.deepseek.com/zh-cn/d/",
                             second.baseline.objects)

            third = self.run_task(task, [xml_response(shrunk), html_response(PAGE_A),
                                         html_response(PAGE_D)])
        new_pages = self.of_kind(third, "new_page")
        self.assertTrue(any("/zh-cn/d/" in s.get("page", "") for s in new_pages),
                        third.signals)


def banner_payload(usage_texts, banner_texts=("旧横幅",)) -> dict:
    items = [{"type": "info", "content": {"zh_CN": text}} for text in banner_texts]
    notices = [{"content": {"zh_CN": text}} for text in usage_texts]
    return {"data": {"biz_data": {"settings": {
        "banner": {"value": {"items": items}},
        "notice_usage": {"value": notices},
        "notice_topup": {"value": []},
    }}}}


class BannerNoticeRegressionTests(CompareTestBase):
    def _task(self) -> dict:
        return config.task("platform.page")

    def _baseline(self) -> compare.Baseline:
        return compare.Baseline(self._task()["id"], self.data_dir)

    def _compare(self, baseline, payload):
        """跑一次横幅比对，payload 当作 fetch_json 的返回。"""
        with mock.patch.object(fetchmod, "fetch_json", return_value=payload):
            return compare._compare_banner(self._task(), baseline)

    def test_old_banner_baseline_does_not_false_report_notice(self) -> None:
        baseline = self._baseline()
        # 旧基线把公告混进了 banner_items：升级首轮必须剔除，否则会被当成「公告下线」。
        baseline.put("banner_items", ["info|旧横幅", "用量页公告|旧公告"])
        signal, ok = self._compare(baseline, banner_payload(["额度说明 A"]))
        self.assertIsNone(signal, "升级首轮不能把公告当成新增横幅")
        self.assertTrue(ok)
        self.assertEqual(baseline.get("notice_items"), ["用量页公告|额度说明 A"])

        signal, ok = self._compare(baseline, banner_payload(["额度说明 B"]))
        self.assertTrue(ok)
        self.assertIn("额度说明 B", " ".join(signal["added"]))

    def test_notice_order_change_is_not_reported(self) -> None:
        baseline = self._baseline()
        self._compare(baseline, banner_payload(["公告 A", "公告 B"]))
        signal, ok = self._compare(baseline, banner_payload(["公告 B", "公告 A"]))
        self.assertIsNone(signal)
        self.assertTrue(ok)

    def test_long_first_notice_does_not_hide_second_change(self) -> None:
        baseline = self._baseline()
        long_text = "长公告" * 1000
        self._compare(baseline, banner_payload([long_text, "旧公告"]))
        signal, ok = self._compare(baseline, banner_payload([long_text, "新公告"]))
        self.assertTrue(ok)
        self.assertIn("新公告", " ".join(signal["added"]))


class VerifyDetailTests(CompareTestBase):
    """M2/M3：核对过但内容不同 vs 没核对过，两种都不能说成「内容一致」。

    改名事实由 _asset_signals 产出（kind=file_change / action=rename）；
    rebuild=True 只在「所有改名文件都真的逐字节核对过且一致」时才出现。
    """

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

    def _renames(self, outcome) -> list:
        return [s for s in outcome.signals
                if s.get("kind") == "file_change" and s.get("action") == "rename"]

    def test_detail_says_checked_and_different(self) -> None:
        task = self.docs_task()
        self.run_task(task, [xml_response(self.SITEMAP),
                             html_response(self._page(self.OLD))])
        self.run_task(task, self._round(self.NEW, 't("登录")'))
        changed = self.run_task(task, self._round(self.THIRD, 't("登录");var x=2'))
        rename = self._renames(changed)
        self.assertEqual(len(rename), 1, changed.signals)
        self.assertIn("内容已核对且与上一版不同", rename[0]["detail"])
        self.assertNotIn("内容未核对", rename[0]["detail"])
        self.assertFalse(rename[0].get("rebuild"),
                         "内容不同就不是纯重建，不能标成内容一致")

    def test_old_baseline_without_sha_is_not_verified(self) -> None:
        task = self.docs_task()
        first = self.run_task(task, [xml_response(self.SITEMAP),
                                     html_response(self._page(self.OLD))])
        stripped = extract.strip_hash_from_url(self.OLD)
        # 旧基线只记过抽取出来的文案列表，没有可比字节指纹：不能声称内容一致。
        first.baseline.meta["asset_shas"] = {
            stripped: {"kind": "text", "text": ["登录"]},
        }
        first.baseline.save()

        changed = self.run_task(task, self._round(self.NEW, 't("登录")'))
        rename = self._renames(changed)
        self.assertEqual(len(rename), 1, changed.signals)
        self.assertFalse(rename[0].get("rebuild"), "没有上一版指纹，不能声称内容一致")
        self.assertIn("内容未核对", rename[0]["detail"])


if __name__ == "__main__":
    unittest.main()
