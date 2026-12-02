"""2026-12-02 第 1 批复核回归用例（只修关键项）。

覆盖：
- H1/L1/L2：RSC 构建数据不再当正文，转义引号不再丢载荷
- H2：解析失败 + 304 不再永久阻塞首轮完成
- H3：sitemap 收缩观察轮不再吞掉同批新增页面
- H4：pop 不存在的键不再把整份基线标脏
- H5/M4：旧基线公告迁移不误报；公告逐条比较，顺序/长文截断不再漏报
- H6/M1：子 sitemap 重复页面去重；空子 sitemap 不再让任务永久不完整
- M2/M3：核对过但内容不同 vs 未核对；旧基线没有 sha 不得声称一致
"""

from __future__ import annotations

import json
import unittest
from unittest import mock

from pipeline import compare, config, extract, fetch as fetchmod, rules
from pipeline.tests.test_compare import CompareTestBase, FakeConn, html_response
from pipeline.tests.test_review_20261202 import (
    PAGE_A,
    PAGE_B,
    PAGE_C,
    sitemap,
    xml_response,
)

PAGE_D = "<html><body><p>第四个页面，也足够长足够长足够长足够长足够长。</p></body></html>"


class RscNoiseTests(unittest.TestCase):
    def _page(self, build_id: str) -> str:
        body = "DeepSeek 官方正文" + "很长的内容" * 30
        rsc = json.dumps({
            "buildId": build_id,
            "chunks": ["static/chunks/main-abc.js"],
            "body": body,
        }, ensure_ascii=False)
        arg = json.dumps([1, rsc], ensure_ascii=False)
        return '<div>首页 文档 API 价格</div><script>self.__next_f.push(' + arg + ')</script>'

    def test_build_metadata_is_not_page_text(self) -> None:
        text = extract.page_text(self._page("BUILD_ID_ABC123"))
        self.assertIn("DeepSeek 官方正文", text)
        self.assertNotIn("BUILD_ID_ABC123", text)
        self.assertNotIn("static/chunks", text)

    def test_two_builds_same_body_have_same_text(self) -> None:
        self.assertEqual(extract.page_text(self._page("build-a")),
                         extract.page_text(self._page("build-b")))

    def test_escaped_quotes_are_parsed(self) -> None:
        rsc = json.dumps({"children": '他说"你好"，然后继续正文内容足够长足够长足够长'},
                         ensure_ascii=False)
        arg = json.dumps([1, rsc], ensure_ascii=False)
        html = '<script>self.__next_f.push(' + arg + ')</script>'
        text = extract.page_text(html)
        self.assertIn("继续正文", text)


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
        outcome = self.run_task(task, [
            xml_response(index),
            xml_response(sitemap("/a/")),
            xml_response(sitemap("/zh-cn/a/")),
            html_response(PAGE_A),
        ])
        self.assertEqual(outcome.total, 1)
        page_results = [r for r in outcome.results if r.key.endswith("/a/")]
        self.assertEqual(len(page_results), 1)

    def test_empty_child_sitemap_does_not_block_first_pass(self) -> None:
        task = self.docs_task()
        index = ("<sitemapindex>"
                 "<sitemap><loc>https://api-docs.deepseek.com/empty.xml</loc></sitemap>"
                 "<sitemap><loc>https://api-docs.deepseek.com/pages.xml</loc></sitemap>"
                 "</sitemapindex>")
        outcome = self.run_task(task, [
            xml_response(index),
            xml_response("<urlset></urlset>"),
            xml_response(sitemap("/a/")),
            html_response(PAGE_A),
        ])
        self.assertFalse(any(r.key == "sitemap" and r.status == compare.STATUS_TRUNCATED
                             for r in outcome.results), outcome.notes)
        self.assertTrue(outcome.baseline.meta.get("first_pass_complete"))


class ParseFailedFirstPassTests(CompareTestBase):
    def test_parse_failed_304_does_not_block_first_pass(self) -> None:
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
        self.assertTrue(second.baseline.meta.get("first_pass_complete"))
        self.assertFalse(second.complete, "正文仍不可用，不许说「没变化」")

        # 首轮完成后新增页面必须通知，不能因为 A 永久解析失败而永远沉默。
        third = self.run_task(task, [
            xml_response(sitemap("/a/", "/c/")),
            FakeConn(status=304, body=b"", headers={"ETag": '"v1"'}),
            html_response(PAGE_C),
        ])
        new_pages = [s for s in third.signals if s.get("kind") == "new_page"]
        self.assertTrue(any("/zh-cn/c/" in s.get("page", "") for s in new_pages),
                        third.signals)

    def test_parse_failed_entry_forces_full_fetch(self) -> None:
        entry = {"etag": '"v1"', "parse_failed_at": "2026-12-02T00:00:00+08:00"}
        self.assertEqual(compare._validators(entry), {})
        self.assertEqual(compare._validators({"etag": '"v1"'}),
                         {"If-None-Match": '"v1"'})


class ShrinkNewPageTests(CompareTestBase):
    def test_shrink_observation_does_not_swallow_new_page(self) -> None:
        task = self.docs_task()
        full = sitemap("/a/", "/b/", "/c/")
        self.run_task(task, [
            xml_response(full), html_response(PAGE_A),
            html_response(PAGE_B), html_response(PAGE_C),
        ])
        shrunk = sitemap("/a/", "/d/")
        with mock.patch.object(compare, "_SITEMAP_SHRINK_MIN_PAGES", 2):
            second = self.run_task(task, [xml_response(shrunk), html_response(PAGE_A)])
            self.assertFalse(any(s.get("kind") == "new_page" for s in second.signals))
            self.assertNotIn("https://api-docs.deepseek.com/zh-cn/d/",
                             second.baseline.objects)

            third = self.run_task(task, [
                xml_response(shrunk), html_response(PAGE_A), html_response(PAGE_D),
            ])
        new_pages = [s for s in third.signals if s.get("kind") == "new_page"]
        self.assertTrue(any("/zh-cn/d/" in s.get("page", "") for s in new_pages),
                        third.signals)


def banner_payload(usage_texts, banner_texts=("旧横幅",)) -> dict:
    return {"data": {"biz_data": {"settings": {
        "banner": {"value": {"items": [
            {"type": "info", "content": {"zh_CN": text}} for text in banner_texts
        ]}},
        "notice_usage": {"value": [
            {"content": {"zh_CN": text}} for text in usage_texts
        ]},
        "notice_topup": {"value": []},
    }}}}


class BannerNoticeRegressionTests(CompareTestBase):
    def _task(self) -> dict:
        return config.task("platform.page")

    def _baseline(self) -> compare.Baseline:
        return compare.Baseline(self._task()["id"], self.data_dir)

    def test_old_banner_baseline_does_not_false_report_notice(self) -> None:
        baseline = self._baseline()
        # 旧基线把公告混进了 banner_items：升级首轮必须剔除，否则会被当成「公告下线」。
        baseline.put("banner_items", ["info|旧横幅", "用量页公告|旧公告"])
        with mock.patch.object(fetchmod, "fetch_json",
                               return_value=banner_payload(["额度说明 A"])):
            signal, ok = compare._compare_banner(self._task(), baseline)
        self.assertIsNone(signal, "升级首轮不能把公告当成新增横幅")
        self.assertTrue(ok)
        self.assertEqual(baseline.get("notice_items"), ["用量页公告|额度说明 A"])

        with mock.patch.object(fetchmod, "fetch_json",
                               return_value=banner_payload(["额度说明 B"])):
            signal, ok = compare._compare_banner(self._task(), baseline)
        self.assertTrue(ok)
        self.assertIn("额度说明 B", " ".join(signal["added"]))

    def test_notice_order_change_is_not_reported(self) -> None:
        baseline = self._baseline()
        with mock.patch.object(fetchmod, "fetch_json",
                               return_value=banner_payload(["公告 A", "公告 B"])):
            compare._compare_banner(self._task(), baseline)
        with mock.patch.object(fetchmod, "fetch_json",
                               return_value=banner_payload(["公告 B", "公告 A"])):
            signal, ok = compare._compare_banner(self._task(), baseline)
        self.assertIsNone(signal)
        self.assertTrue(ok)

    def test_long_first_notice_does_not_hide_second_change(self) -> None:
        baseline = self._baseline()
        long_text = "长公告" * 1000
        with mock.patch.object(fetchmod, "fetch_json",
                               return_value=banner_payload([long_text, "旧公告"])):
            compare._compare_banner(self._task(), baseline)
        with mock.patch.object(fetchmod, "fetch_json",
                               return_value=banner_payload([long_text, "新公告"])):
            signal, ok = compare._compare_banner(self._task(), baseline)
        self.assertTrue(ok)
        self.assertIn("新公告", " ".join(signal["added"]))


class VerifyDetailTests(CompareTestBase):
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

    def test_detail_says_checked_and_different(self) -> None:
        task = self.docs_task()
        self.run_task(task, [xml_response(self.SITEMAP),
                             html_response(self._page(self.OLD))])
        self.run_task(task, self._round(self.NEW, 't("登录")'))
        changed = self.run_task(task, self._round(self.THIRD, 't("登录");var x=2'))
        html_signal = [s for s in changed.signals if s.get("kind") == "page_html"][0]
        self.assertIn("内容已核对且与上一版不同", html_signal["detail"])
        self.assertNotIn("内容未核对", html_signal["detail"])

    def test_old_baseline_without_sha_is_not_verified(self) -> None:
        task = self.docs_task()
        first = self.run_task(task, [xml_response(self.SITEMAP),
                                     html_response(self._page(self.OLD))])
        stripped = extract.strip_hash_from_url(self.OLD)
        first.baseline.meta["asset_strings"] = {
            stripped: {"kind": "text", "text": ["登录"]},
        }
        first.baseline.save()

        changed = self.run_task(task, self._round(self.NEW, 't("登录")'))
        html_signal = [s for s in changed.signals if s.get("kind") == "page_html"][0]
        self.assertFalse(html_signal["content_verified"])
        self.assertIn("内容未核对", html_signal["detail"])
        self.assertEqual(rules.signal_level(html_signal)[0], 1)


if __name__ == "__main__":
    unittest.main()
