"""2026-12-02 最终复核的回归用例。

覆盖：
- 有基线后子 sitemap 变空：不得把该子站旧页面判 gone / 从基线删除；
  其他健康子 sitemap 里的新页面仍要正常报 new_page。
- 公告键缺失 / 横幅单项结构异常：保留旧基线，不得误报下线。
- 同一 script 多个 push、push 后带分号：RSC 正文不能被整段丢弃。
- 可见正文很短而 RSC 更短：不能用 RSC 覆盖真实正文。
- 重建核对「一个相同 + 一个没核对」：不得写成「已核对且与上一版不同」。
- 永久解析失败页：不得每轮刷新 parse_failed_at（避免整份基线反复重写）。
"""

from __future__ import annotations

import json
import unittest
from unittest import mock

from pipeline import compare, config, extract, fetch as fetchmod
from pipeline.tests.test_compare import CompareTestBase, FakeConn, html_response
from pipeline.tests.test_review_20261202 import PAGE_A, PAGE_B, PAGE_C, sitemap, xml_response

A_URL = "https://api-docs.deepseek.com/zh-cn/a/"
B_URL = "https://api-docs.deepseek.com/zh-cn/b/"
C_URL = "https://api-docs.deepseek.com/zh-cn/c/"
CHILD_A = "https://api-docs.deepseek.com/a-sitemap.xml"
CHILD_B = "https://api-docs.deepseek.com/b-sitemap.xml"


def sitemap_index(*children: str) -> str:
    return ("<sitemapindex>" + "".join(
        "<sitemap><loc>" + child + "</loc></sitemap>" for child in children
    ) + "</sitemapindex>")


class EmptyChildSitemapTests(CompareTestBase):
    def test_empty_child_after_baseline_keeps_known_pages(self) -> None:
        task = self.docs_task()
        first = self.run_task(task, [
            xml_response(sitemap_index(CHILD_A, CHILD_B)),
            xml_response(sitemap("/a/")),
            xml_response(sitemap("/b/")),
            html_response(PAGE_A),
            html_response(PAGE_B),
        ])
        self.assertTrue(first.baseline.meta.get("first_pass_complete"))
        self.assertIn(A_URL, first.baseline.objects)

        second = self.run_task(task, [
            xml_response(sitemap_index(CHILD_A, CHILD_B)),
            xml_response("<urlset></urlset>"),
            xml_response(sitemap("/b/", "/c/")),
            html_response(PAGE_B),
            html_response(PAGE_C),
        ])
        # A 所在子 sitemap 为空：不能判 A 消失，也不能删基线。
        self.assertFalse(any(s.get("kind") == "gone_page" for s in second.signals),
                         second.signals)
        self.assertIn(A_URL, second.baseline.objects)
        self.assertFalse(second.complete, "清单不完整时不许说「没变化」")
        # 另一个健康子 sitemap 里的新页面仍要正常报出来。
        new_pages = [s for s in second.signals if s.get("kind") == "new_page"]
        self.assertTrue(any("/c/" in s.get("page", "") for s in new_pages),
                        second.signals)


class BannerStructureTests(CompareTestBase):
    def _task(self) -> dict:
        return config.task("platform.page")

    def _payload(self, notices, banner_items=None) -> dict:
        items = banner_items if banner_items is not None else [
            {"type": "info", "content": {"zh_CN": "旧横幅"}}]
        settings = {"banner": {"value": {"items": items}}}
        if notices is not None:
            settings["notice_usage"] = {"value": [
                {"content": {"zh_CN": text}} for text in notices]}
            settings["notice_topup"] = {"value": []}
        return {"data": {"biz_data": {"settings": settings}}}

    def test_missing_notice_key_does_not_report_removal(self) -> None:
        task = self._task()
        baseline = compare.Baseline(task["id"], self.data_dir)
        with mock.patch.object(fetchmod, "fetch_json",
                               return_value=self._payload(["旧公告"])):
            signal, ok = compare._compare_banner(task, baseline)
        self.assertIsNone(signal)
        self.assertTrue(ok)

        # 接口暂时只返回 banner、notice_usage 键缺失：旧公告不能被当成下线。
        with mock.patch.object(fetchmod, "fetch_json",
                               return_value=self._payload(None)):
            signal, ok = compare._compare_banner(task, baseline)
        self.assertIsNone(signal)
        self.assertFalse(ok)
        self.assertEqual(baseline.get("notice_items"), ["用量页公告|旧公告"])

        # 键恢复且内容没变：仍然不能报新增/下线。
        with mock.patch.object(fetchmod, "fetch_json",
                               return_value=self._payload(["旧公告"])):
            signal, ok = compare._compare_banner(task, baseline)
        self.assertIsNone(signal)
        self.assertTrue(ok)

    def test_malformed_banner_item_does_not_report_removal(self) -> None:
        task = self._task()
        baseline = compare.Baseline(task["id"], self.data_dir)
        with mock.patch.object(fetchmod, "fetch_json",
                               return_value=self._payload(["旧公告"])):
            compare._compare_banner(task, baseline)

        # 横幅项缺 content：结构异常，保留旧基线，不能把旧横幅当成删除。
        with mock.patch.object(fetchmod, "fetch_json",
                               return_value=self._payload(
                                   ["旧公告"], banner_items=[{"type": "info"}])):
            signal, ok = compare._compare_banner(task, baseline)
        self.assertIsNone(signal)
        self.assertFalse(ok)
        self.assertEqual(baseline.get("banner_items"), ["info|旧横幅"])


class RscRegressionTests(unittest.TestCase):
    @staticmethod
    def _push(*texts: str) -> str:
        parts = []
        for text in texts:
            chunk = '"' + text + '"'
            parts.append("self.__next_f.push("
                         + json.dumps([1, chunk], ensure_ascii=False) + ")")
        return "<script>" + ";".join(parts) + "</script>"

    def test_multiple_pushes_in_one_script_are_all_parsed(self) -> None:
        html = self._push("DeepSeek 官方正文第一段足够长足够长",
                          "第二段正文也足够长足够长足够长")
        text = extract.page_text(html)
        self.assertIn("第一段", text)
        self.assertIn("第二段", text)

    def test_short_visible_text_is_not_replaced_by_shorter_rsc(self) -> None:
        html = ("<html><body><p>服务正常，当前无故障。</p></body>"
                + self._push("首页"))
        text = extract.page_text(html)
        self.assertIn("服务正常", text)
        self.assertNotEqual(text.strip(), "首页")


class VerifyWordingTests(CompareTestBase):
    def test_checked_same_plus_fetch_failure_is_not_reported_as_different(self) -> None:
        task = config.task("docs.pages")
        baseline = compare.Baseline(task["id"], self.data_dir)
        stored = compare._asset_strings(baseline)
        new_main = "https://api-docs.deepseek.com/zh-cn/assets/main.22222222.js"
        new_style = "https://api-docs.deepseek.com/zh-cn/assets/style.22222222.css"
        body = 't("登录")'.encode()
        stored[extract.strip_hash_from_url(new_main)] = {
            "kind": "text", "text": ["登录"], "sha": extract.sha256_hex(body)}
        outcome = compare.Outcome(task_id=task["id"], source="docs",
                                  cycle_at="2026-12-02T00:00:00+08:00")

        with mock.patch.object(fetchmod, "fetch_with_retry", side_effect=[
                FakeConn(body=body), fetchmod.FetchError(new_style, "boom")]):
            verified, _changes, different = compare._verify_rebuild(
                {new_main: "script", new_style: "style"},
                {new_main, new_style}, baseline, task, outcome, {})
        self.assertFalse(verified)
        self.assertFalse(different)
        note = compare._rebuild_note(True, verified, different)
        self.assertNotIn("已核对且与上一版不同", note)
        self.assertIn("内容未核对", note)


class ParseFailedBaselineTests(CompareTestBase):
    def test_repeated_parse_failure_keeps_original_timestamp(self) -> None:
        task = self.docs_task()
        empty = "<html><body><script>var x=1</script></body></html>"
        first = self.run_task(task, [xml_response(sitemap("/a/")),
                                     html_response(empty)])
        entry = dict(first.baseline.get(A_URL))
        self.assertTrue(entry.get("parse_failed_at"))
        entry["parse_failed_at"] = "2026-01-01T00:00:00+08:00"
        first.baseline.put(A_URL, entry)
        first.baseline.save()

        second = self.run_task(task, [xml_response(sitemap("/a/")),
                                      html_response(empty)])
        self.assertEqual(second.baseline.get(A_URL).get("parse_failed_at"),
                         "2026-01-01T00:00:00+08:00")


if __name__ == "__main__":
    unittest.main()
