"""页面预取（R13）：并发抓页面 HTML，但不改比对顺序与失败语义。

2026-12-10 14:09 那轮 docs 73 个页面串行用掉 117 秒、platform 108 秒，合计超过
整轮 240 秒预算，后面的 harness 任务全部「预算用完」。预取只改「等」，不改「比」。
"""
from __future__ import annotations

import unittest
from unittest import mock

from pipeline import compare, fetch

DOCS = "https://api-docs.deepseek.com"


class _Baseline(dict):
    """最小基线替身：_prefetch_pages 只用 get()，put() 留给比对路径。"""

    def put(self, key, value):
        self[key] = value


def _pages(count: int) -> list:
    return [DOCS + "/p" + str(i) + "/" for i in range(count)]


class PrefetchPagesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.task = {"id": "docs.pages", "allowed_hosts": (DOCS,)}

    def test_small_list_does_not_prefetch(self) -> None:
        with mock.patch.object(fetch, "fetch_many") as many:
            got = compare._prefetch_pages(self.task, _Baseline(), _pages(3), 0, full=False)
        self.assertEqual(got, {})
        many.assert_not_called()

    def test_window_carries_conditional_headers(self) -> None:
        pages = _pages(10)
        baseline = _Baseline({pages[0]: {"etag": 'W/"abc"'}})
        responses = [fetch.Response(url=url, final_url=url, status=304, body=b"", headers={})
                     for url in pages]
        with mock.patch.object(fetch, "fetch_many", return_value=responses) as many:
            got = compare._prefetch_pages(self.task, baseline, pages, 0, full=False)
        jobs = many.call_args[0][0]
        self.assertEqual(len(jobs), 10)
        self.assertEqual(jobs[0].extra_headers.get("If-None-Match"), 'W/"abc"')
        self.assertEqual(jobs[1].extra_headers, {})
        self.assertEqual(sorted(got), sorted(pages))

    def test_window_starts_at_cursor(self) -> None:
        with mock.patch.object(fetch, "fetch_many", return_value=[]) as many:
            compare._prefetch_pages(self.task, _Baseline(), _pages(30), 16, full=False)
        self.assertEqual(len(many.call_args[0][0]), 14, "只剩 14 页，窗口不能越界")


class PrefetchedFailureTests(unittest.TestCase):
    """预取阶段的失败必须和单抓失败给出同样的结论。"""

    def setUp(self) -> None:
        self.task = {"id": "docs.pages", "allowed_hosts": (DOCS,)}
        self.url = DOCS + "/p0/"

    def _compare_one(self, prefetched: dict, single_error=None):
        """跑一页比对，返回 (是否完整, 单抓 mock, 结论)；每例新建 outcome，共用会串味。"""
        outcome = compare.Outcome(
            task_id="docs.pages", source="docs", cycle_at="2026-12-11T15:00:00+08:00")
        with mock.patch.object(fetch, "fetch_with_retry",
                               side_effect=single_error) as single:
            ok = compare._compare_one_page(
                self.task, _Baseline(), outcome, self.url, full=False,
                first_pass_complete=True, verify_state={}, prefetched=prefetched)
        return ok, single, outcome.results[-1]

    def test_prefetch_error_statuses(self) -> None:
        """预取到的错误自己定结论，不再退回去单抓一次。"""
        for name, error, status in (
                ("test_fetch_error_becomes_fetch_failed",
                 fetch.FetchError(self.url, "boom"), compare.STATUS_FETCH_FAILED),
                ("test_budget_error_becomes_truncated",
                 fetch.FetchBudgetExceeded(self.url, "本轮巡检已到抓取时间预算"),
                 compare.STATUS_TRUNCATED)):
            with self.subTest(name=name):
                ok, single, result = self._compare_one({self.url: error})
                self.assertFalse(ok)
                single.assert_not_called()
                self.assertEqual(result.status, status)

    def test_missing_prefetch_falls_back_to_single_fetch(self) -> None:
        ok, single, _result = self._compare_one({}, fetch.FetchError(self.url, "x"))
        self.assertFalse(ok)
        single.assert_called_once()


if __name__ == "__main__":
    unittest.main()
