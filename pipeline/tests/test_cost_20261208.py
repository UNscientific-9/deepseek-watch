"""2026-12-08 开销记录：每轮跑了多久、抓了几次、多少是 304。

以前系统里只有「这一轮比了几项」，看不出「这一轮花了多少」。这组用例钉住三件事：
  1. fetch 层的计数器按轮清零、成功 / 304 / 失败分别记；
  2. run 层把差值算成每个任务的开销，写进 cycle_reports 的 detail_json；
  3. 日报把一天的 cycle_reports 汇总成「平均每轮耗时 / 请求数 / 304 比例」。
"""

from __future__ import annotations

import json
import sqlite3
import unittest

from pipeline import daily_report, fetch, run


COST = {"rounds": 288, "avg_seconds": 17.2, "requests": 20736, "not_modified": 20000,
        "failed": 0, "bytes": 20 * 1048576, "share": 96,
        "slowest_task": "docs.pages", "slowest_seconds": 7.4}


def _row(cycle_at: str, detail: str) -> sqlite3.Row:
    """一行 cycle_reports：用内存库造，不依赖真表结构。"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT ? AS cycle_at, ? AS detail", (cycle_at, detail)).fetchone()
    finally:
        conn.close()


def make_response(status: int = 200, body: bytes = b"") -> fetch.Response:
    return fetch.Response(url="https://example.test/a", final_url="https://example.test/a",
                          status=status, body=body, headers={}, elapsed_ms=12)


class FetchStatsTests(unittest.TestCase):
    def setUp(self) -> None:
        fetch.stats_snapshot(reset=True)
        self.addCleanup(fetch.stats_snapshot, reset=True)

    def test_snapshot_counts_200_and_304(self):
        fetch._finish(make_response(200, b"hello"))
        fetch._finish(make_response(304))
        stats = fetch.stats_snapshot()
        expected = {"requests": 2, "ok": 1, "not_modified": 1, "bytes": 5}
        for field, want in expected.items():
            with self.subTest(field=field):
                self.assertEqual(stats[field], want)
        # 按轮清零：下一轮从 0 开始数。
        fetch.stats_snapshot(reset=True)
        zeroed = fetch.stats_snapshot()
        self.assertEqual(zeroed["requests"], 0)
        self.assertEqual(zeroed["bytes"], 0)

    def test_final_failure_is_counted_once(self):
        def boom():
            raise fetch.FetchError("https://example.test/a", "连不上")

        with self.assertRaises(fetch.FetchError):
            fetch._with_retry(boom, retries=0, backoff=0.0)
        self.assertEqual(fetch.stats_snapshot()["failed"], 1)


class TaskCostTests(unittest.TestCase):
    def test_task_stats_start_from_zero_after_previous_task(self):
        fetch.stats_snapshot(reset=True)
        self.addCleanup(fetch.stats_snapshot, reset=True)
        fetch._bump(requests=100, bytes=1000)
        before = run._reset_task_stats()
        self.assertEqual(before["requests"], 0, "上一个任务的计数不能扣到本任务头上")
        self.assertEqual(before["bytes"], 0)
        fetch._bump(requests=3, bytes=40)
        cost = run._task_cost(0.0, before, fetch.stats_snapshot())
        self.assertEqual(cost["requests"], 3)
        self.assertEqual(cost["bytes"], 40)

    def test_cost_is_the_delta_between_two_snapshots(self):
        before = {"requests": 10, "not_modified": 4, "failed": 0, "bytes": 100, "elapsed_ms": 900}
        after = {"requests": 13, "not_modified": 7, "failed": 1, "bytes": 400, "elapsed_ms": 1500}
        cost = run._task_cost(0.0, before, after)
        expected = {"requests": 3, "not_modified": 3, "failed": 1, "bytes": 300,
                    "fetch_ms": 600}
        for field, want in expected.items():
            with self.subTest(field=field):
                self.assertEqual(cost[field], want)
        self.assertGreaterEqual(cost["duration_ms"], 0)

    def test_cost_never_goes_negative_when_counters_were_reset(self):
        # 计数器在任务之间会清零：万一快照顺序反了，也不能写出负数。
        before = {"requests": 5, "not_modified": 5, "failed": 0, "bytes": 50, "elapsed_ms": 10}
        after = {"requests": 1, "not_modified": 0, "failed": 0, "bytes": 0, "elapsed_ms": 5}
        cost = run._task_cost(0.0, before, after)
        self.assertEqual(cost["requests"], 0)
        self.assertEqual(cost["bytes"], 0)


class DailyCostStatsTests(unittest.TestCase):
    def _cycle(self, cycle_at: str, task: str, duration_ms: int, requests: int,
               not_modified: int, bytes_: int = 1000) -> sqlite3.Row:
        cost = {"duration_ms": duration_ms, "requests": requests,
                "not_modified": not_modified, "failed": 0, "bytes": bytes_,
                "fetch_ms": duration_ms - 100}
        return _row(cycle_at, json.dumps({"task": task, "cost": cost}, ensure_ascii=False))

    def test_aggregates_per_round_and_finds_slowest_task(self):
        cycles = [
            self._cycle("2026-12-08T10:00:00+08:00", "docs.pages", 7000, 71, 71),
            self._cycle("2026-12-08T10:00:00+08:00", "chat.page", 3000, 4, 2),
            self._cycle("2026-12-08T10:05:00+08:00", "docs.pages", 9000, 71, 70),
            self._cycle("2026-12-08T10:05:00+08:00", "chat.page", 2000, 4, 4),
        ]
        stats = daily_report._cost_stats(cycles)
        # 每轮 10 秒 / 11 秒 → 平均 10.5 秒
        expected = {"rounds": 2, "avg_seconds": 10.5, "requests": 150,
                    "not_modified": 147, "share": 98, "slowest_task": "docs.pages",
                    "slowest_seconds": 8.0}
        for field, want in expected.items():
            with self.subTest(field=field):
                self.assertEqual(stats[field], want)

    def test_rows_without_cost_are_ignored(self):
        stats = daily_report._cost_stats([_row("2026-12-08T10:00:00+08:00", "{}")])
        self.assertEqual(stats["rounds"], 0)
        self.assertEqual(stats["requests"], 0)
        self.assertEqual(stats["share"], 0)


class DailyReportRenderTests(unittest.TestCase):
    def _data(self) -> dict:
        return {"day": "2026-12-08", "events": [], "cycles": [], "status": [],
                "incomplete": [], "suspects": [], "ledger_total": 0, "ledger_changed": 0,
                "failed": 0, "parse_failed": 0, "cost": COST}

    def test_markdown_shows_cost_rows(self):
        text = daily_report.render_markdown(self._data())
        self.assertIn("平均每轮耗时", text)
        self.assertIn("17.2 秒", text)
        self.assertIn("304", text)
        self.assertIn("docs.pages", text)

    def test_email_shows_cost_block(self):
        _subject, plain, html = daily_report.render_email(self._data())
        # 纯文本部分就是 markdown：开销在「总览」表里，不单独起小节。
        self.assertIn("平均每轮耗时", plain)
        self.assertIn("运行开销", html)
        self.assertIn("17.2 秒", html)
        self.assertIn("96%", html)

    def test_no_cost_section_when_day_has_no_data(self):
        data = self._data()
        data["cost"] = {"rounds": 0, "avg_seconds": 0.0, "requests": 0, "not_modified": 0,
                        "failed": 0, "bytes": 0, "share": 0, "slowest_task": "",
                        "slowest_seconds": 0.0}
        self.assertNotIn("运行开销", daily_report.render_markdown(data))
        _subject, plain, html = daily_report.render_email(data)
        self.assertNotIn("运行开销", plain)
        self.assertNotIn("运行开销", html)
