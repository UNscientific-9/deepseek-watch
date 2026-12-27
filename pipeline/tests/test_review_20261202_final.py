"""2026-12-02 最终复核的回归用例。

覆盖：
- 有基线后子 sitemap 变空：不得把该子站旧页面判 gone / 从基线删除；
  其他健康子 sitemap 里的新页面仍要正常报 new_page。
- 公告键缺失 / 横幅单项结构异常：保留旧基线，不得误报下线。
- 重建核对「一个相同 + 一个没核对」：不得写成「已核对且与上一版不同」，
  核对失败还必须记成一条正式结果（只写 note 本轮仍会宣布「完整」）。
- 永久解析失败页：不得每轮改动基线记录（否则整份基线反复重写）。

2026-12-10 信号抽取层下线：RSC 正文抽取（extract.page_text）随抽取层删除，
断言它的用例整类删掉；重建核对改成 _verify_rebuild 的两元组返回值口径
（内容一致 / 是否核对过），改名事实改成 file_change（action=rename）。
"""

from __future__ import annotations

import unittest
from unittest import mock

from pipeline import compare, config, extract, fetch as fetchmod
from pipeline.tests.test_compare import CompareTestBase, FakeConn, html_response
from pipeline.tests.test_review_20261202 import PAGE_A, PAGE_B, PAGE_C, sitemap, xml_response

A_URL = "https://api-docs.deepseek.com/zh-cn/a/"
CHILD_A = "https://api-docs.deepseek.com/a-sitemap.xml"
CHILD_B = "https://api-docs.deepseek.com/b-sitemap.xml"


def sitemap_index(*children: str) -> str:
    return ("<sitemapindex>" + "".join(
        "<sitemap><loc>" + child + "</loc></sitemap>" for child in children
    ) + "</sitemapindex>")


class EmptyChildSitemapTests(CompareTestBase):
    def test_empty_child_after_baseline_keeps_known_pages(self) -> None:
        task = self.docs_task()
        first = self.run_task(task, [xml_response(sitemap_index(CHILD_A, CHILD_B)),
                                     xml_response(sitemap("/a/")),
                                     xml_response(sitemap("/b/")),
                                     html_response(PAGE_A), html_response(PAGE_B)])
        self.assertTrue(first.baseline.meta.get("first_pass_complete"))
        self.assertIn(A_URL, first.baseline.objects)

        second = self.run_task(task, [xml_response(sitemap_index(CHILD_A, CHILD_B)),
                                      xml_response("<urlset></urlset>"),
                                      xml_response(sitemap("/b/", "/c/")),
                                      html_response(PAGE_B), html_response(PAGE_C)])
        # A 所在子 sitemap 为空：不能判 A 消失，也不能删基线。
        self.assertEqual(self.of_kind(second, "gone_page"), [], second.signals)
        self.assertIn(A_URL, second.baseline.objects)
        self.assertFalse(second.complete, "清单不完整时不许说「没变化」")
        # 另一个健康子 sitemap 里的新页面仍要正常报出来。
        new_pages = self.of_kind(second, "new_page")
        self.assertTrue(any("/c/" in s.get("page", "") for s in new_pages), second.signals)


class BannerStructureTests(CompareTestBase):
    def _task(self) -> dict:
        return config.task("platform.page")

    def _payload(self, notices, banner_items=None) -> dict:
        items = banner_items if banner_items is not None else [
            {"type": "info", "content": {"zh_CN": "旧横幅"}}]
        settings = {"banner": {"value": {"items": items}}}
        if notices is not None:
            settings["notice_usage"] = {"value": [{"content": {"zh_CN": text}}
                                                 for text in notices]}
            settings["notice_topup"] = {"value": []}
        return {"data": {"biz_data": {"settings": settings}}}

    def _banner(self, task, baseline, payload):
        """跑一次横幅比对，payload 当作 fetch_json 的返回。"""
        with mock.patch.object(fetchmod, "fetch_json", return_value=payload):
            return compare._compare_banner(task, baseline)

    def test_missing_notice_key_does_not_report_removal(self) -> None:
        task = self._task()
        baseline = compare.Baseline(task["id"], self.data_dir)
        signal, ok = self._banner(task, baseline, self._payload(["旧公告"]))
        self.assertIsNone(signal)
        self.assertTrue(ok)

        # 接口暂时只返回 banner、notice_usage 键缺失：旧公告不能被当成下线。
        signal, ok = self._banner(task, baseline, self._payload(None))
        self.assertIsNone(signal)
        self.assertFalse(ok)
        self.assertEqual(baseline.get("notice_items"), ["用量页公告|旧公告"])

        # 键恢复且内容没变：仍然不能报新增/下线。
        signal, ok = self._banner(task, baseline, self._payload(["旧公告"]))
        self.assertIsNone(signal)
        self.assertTrue(ok)

    def test_malformed_banner_item_does_not_report_removal(self) -> None:
        task = self._task()
        baseline = compare.Baseline(task["id"], self.data_dir)
        self._banner(task, baseline, self._payload(["旧公告"]))

        # 横幅项缺 content：结构异常，保留旧基线，不能把旧横幅当成删除。
        signal, ok = self._banner(task, baseline, self._payload(
            ["旧公告"], banner_items=[{"type": "info"}]))
        self.assertIsNone(signal)
        self.assertFalse(ok)
        self.assertEqual(baseline.get("banner_items"), ["info|旧横幅"])


class VerifyWordingTests(CompareTestBase):
    """重建核对：核对过但相同 / 没核对，都不能写成「已核对且与上一版不同」。"""

    def test_checked_same_plus_fetch_failure_is_not_reported_as_different(self) -> None:
        task = config.task("docs.pages")
        baseline = compare.Baseline(task["id"], self.data_dir)
        stored = compare._asset_shas(baseline)
        new_main = "https://api-docs.deepseek.com/zh-cn/assets/main.22222222.js"
        new_style = "https://api-docs.deepseek.com/zh-cn/assets/style.22222222.css"
        body = 't("登录")'.encode()
        stored[extract.strip_hash_from_url(new_main)] = {
            "kind": "sha", "sha": extract.sha256_hex(body),
            "sha_norm": extract.sha256_hex(body), "lines": 1}
        outcome = compare.Outcome(task_id=task["id"], source="docs",
                                  cycle_at="2026-12-02T00:00:00+08:00")

        with mock.patch.object(fetchmod, "fetch_with_retry", side_effect=[
                FakeConn(body=body), fetchmod.FetchError(new_style, "boom")]):
            verified, different = compare._verify_rebuild(
                {new_main: "script", new_style: "style"},
                {new_main, new_style}, baseline, task, outcome, {})
        self.assertFalse(verified)
        self.assertFalse(different)
        note = compare._rebuild_note(True, verified, different)
        self.assertNotIn("已核对且与上一版不同", note)
        self.assertIn("内容未核对", note)
        # 没核对上必须是一条正式结果：只写 note 的话本轮仍会宣布「完整」（D24）。
        failed = [result for result in outcome.results
                  if result.status == compare.STATUS_FETCH_FAILED]
        self.assertEqual(len(failed), 1, outcome.results)
        self.assertEqual(failed[0].key, new_style + "#verify")


class ParseFailedBaselineTests(CompareTestBase):
    def test_repeated_parse_failure_keeps_baseline_untouched(self) -> None:
        """永久解析失败的页面不得每轮改动基线记录（否则整份基线反复重写）。"""
        task = self.docs_task()
        one = sitemap("/a/")
        first = self.run_task(task, [xml_response(one), html_response("")])
        entry = dict(first.baseline.get(A_URL))
        self.assertNotIn("html_sha", entry, "空响应不是可用于下轮比对的页面原件")
        self.assertFalse(first.complete, "抓到的页面是空的，不许说「没变化」")
        path = self.data_dir / "baseline" / "docs.pages.json"
        before = path.read_text(encoding="utf-8")

        second = self.run_task(task, [xml_response(one), html_response("")])
        self.assertEqual(dict(second.baseline.get(A_URL)), entry,
                         "解析失败不能每轮改动基线记录")
        self.assertEqual(path.read_text(encoding="utf-8"), before,
                         "基线没变就不许整份重写")
        self.assertFalse(second.complete, "正文仍不可用，不许说「没变化」")


if __name__ == "__main__":
    unittest.main()
