"""页面清单排除 / 重新加回 / 陈旧 dropped 标记的防误报测试。"""
from __future__ import annotations

import json
import unittest

from pipeline import compare, config
from pipeline.tests.test_compare import (NEWS_PAGE, PAGE_A, PAGE_B, SITEMAP,
                                         CompareTestBase, html_response,
                                         xml_response)

PAGE_A_URL = "https://api-docs.deepseek.com/zh-cn/a/"
PAGE_B_URL = "https://api-docs.deepseek.com/zh-cn/b/"
NEWS_URL = "https://www.deepseek.com/news/"


class ManagedPageTests(CompareTestBase):
    def _save_meta(self, meta_patch: dict) -> None:
        path = config.data_paths(self.data_dir).baseline / "docs.pages.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["meta"].update(meta_patch)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def test_exclude_extra_page_does_not_report_gone(self) -> None:
        task = self.docs_task()
        task["extra_pages"] = (NEWS_URL,)
        self.run_task(task, [xml_response(SITEMAP), html_response(PAGE_A),
                             html_response(PAGE_B), html_response(NEWS_PAGE)])
        excluded = self.docs_task()
        excluded["exclude_pages"] = (NEWS_URL,)
        self.run_task(excluded, [xml_response(SITEMAP), html_response(PAGE_A),
                                 html_response(PAGE_B)])
        outcome = self.run_task(excluded, [xml_response(SITEMAP), html_response(PAGE_A),
                                           html_response(PAGE_B)])
        self.assertEqual(outcome.count(compare.STATUS_GONE), 0, outcome.notes)
        self.assertEqual(outcome.total, 2)
        self.assertNotIn(NEWS_URL, outcome.baseline.objects)

    def test_exclude_sitemap_page_does_not_report_gone(self) -> None:
        task = self.docs_task()
        self.run_task(task, self.docs_round())
        excluded = self.docs_task()
        excluded["exclude_pages"] = (PAGE_B_URL,)
        self.run_task(excluded, [xml_response(SITEMAP), html_response(PAGE_A)])
        outcome = self.run_task(excluded, [xml_response(SITEMAP), html_response(PAGE_A)])
        self.assertEqual(outcome.count(compare.STATUS_GONE), 0, outcome.notes)
        self.assertEqual(outcome.total, 1)

    def test_re_add_excluded_page_does_not_report_new(self) -> None:
        first = self.docs_task()
        first["exclude_pages"] = (PAGE_B_URL,)
        self.run_task(first, [xml_response(SITEMAP), html_response(PAGE_A)])
        second = self.docs_task()
        outcome = self.run_task(second, self.docs_round())
        self.assertEqual([s for s in outcome.signals if s.get("kind") == "new_page"], [])
        self.assertIn(PAGE_B_URL, outcome.baseline.objects)

    def test_stale_dropped_marker_is_cleared_when_page_is_present(self) -> None:
        task = self.docs_task()
        self.run_task(task, self.docs_round())
        # 模拟旧版本留下的陈旧标记：A 明明还在 sitemap 里，却被记成「配置摘除」。
        self._save_meta({"config_pages_dropped": [PAGE_A_URL]})
        self.run_task(task, self.docs_round())
        only_b = ("<urlset><url><loc>https://api-docs.deepseek.com/b/</loc></url></urlset>")
        self.run_task(task, [xml_response(only_b), html_response(PAGE_B)])
        outcome = self.run_task(task, [xml_response(only_b), html_response(PAGE_B)])
        self.assertEqual(outcome.count(compare.STATUS_GONE), 1, outcome.notes)

    def test_exclude_page_uses_normalized_key(self) -> None:
        cases = (
            ("https://api-docs.deepseek.com/news/",
             "https://api-docs.deepseek.com/zh-cn/news/"),
            ("https://api-docs.deepseek.com/zh-cn/news/",
             "https://api-docs.deepseek.com/news/"),
            ("https://www.deepseek.com/news", "https://www.deepseek.com/news/"),
        )
        for extra, exclude in cases:
            with self.subTest(extra=extra, exclude=exclude):
                task = self.docs_task()
                task.pop("sitemap", None)
                task["extra_pages"] = (extra,)
                task["exclude_pages"] = (exclude,)
                outcome = compare.Outcome(
                    "docs.pages", "docs", "2026-12-13T00:00:00+08:00")
                pages, ok, _empty = compare._page_list(task, outcome)
                self.assertTrue(ok)
                self.assertEqual(pages, [])


if __name__ == "__main__":
    unittest.main()
