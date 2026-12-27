"""任务级预算（R15）：一个慢任务不该把整轮预算吃光。

2026-12-10 14:09 那轮 docs 用掉 117 秒、platform 108 秒，整轮 240 秒预算见底，
同轮 4 个 harness 任务 2 毫秒就报「预算用完」，报告里还和真的抓失败混成一个数字。
"""
from __future__ import annotations

import unittest
from unittest import mock

from pipeline import compare, config, contract, fetch, run


class TaskDeadlineTests(unittest.TestCase):
    def tearDown(self) -> None:
        fetch.clear_round_deadline()

    def test_bounded_timeout(self) -> None:
        """没预算就用请求自己的超时；任务份额比整轮短时按份额算。"""
        fetch.clear_round_deadline()
        self.assertIsNone(fetch.task_remaining())
        self.assertEqual(fetch._bounded_timeout("https://x/", 30.0), 30.0)
        fetch.set_round_deadline(600)
        fetch.set_task_deadline(0.05)
        # 单请求超时下限是 1 秒：份额再小也只压到 1 秒，但已经比整轮的 600 秒小得多。
        self.assertEqual(fetch._bounded_timeout("https://x/", 30.0), 1.0,
                         "任务份额比整轮短时，超时要按任务份额算")
        # 清整轮预算也要把任务预算一起清掉，否则下一轮会带着上一轮的份额。
        fetch.clear_round_deadline()
        self.assertIsNone(fetch.task_remaining())

    def test_budget_message_is_distinguishable(self) -> None:
        cases = (("task_budget", fetch.set_task_deadline, "本任务已到抓取时间预算"),
                 ("round_budget", fetch.set_round_deadline, "本轮巡检已到抓取时间预算"))
        for name, set_deadline, needle in cases:
            with self.subTest(case=name):
                # 第一次取时间设预算，第二次取时间时已经超了 1 秒。
                with mock.patch.object(fetch.time, "monotonic", side_effect=[100.0, 106.0]):
                    set_deadline(5)
                    with self.assertRaises(fetch.FetchBudgetExceeded) as ctx:
                        fetch._bounded_timeout("https://x/", 30.0)
                self.assertIn(needle, str(ctx.exception))
                self.assertTrue(fetch.is_budget_detail(str(ctx.exception)), name)

    def test_task_budget_share(self) -> None:
        cases = (
            # 剩余时间按「还没跑的任务数」平分。
            ("split_remaining_time_by_tasks_left", 120.0, 3, 30.0),
            ("no_tasks_left", 120.0, 0, 120.0),
            # 快没时间了也要给每个任务留一个下限，不能分到 0。
            ("floor_when_almost_out_of_time", 0.4, 9, run.TASK_BUDGET_FLOOR_SECONDS),
            # 整轮没预算 → 任务也没有预算。
            ("no_round_budget_means_no_task_budget", None, 5, 0.0),
        )
        for name, remaining, tasks_left, expected in cases:
            with self.subTest(case=name):
                with mock.patch.object(fetch, "round_remaining", return_value=remaining):
                    self.assertAlmostEqual(run._task_budget_share(tasks_left), expected)

    def test_task_budget_share_honours_task_floor(self) -> None:
        """重任务可以自带更高的下限；均分更大时不压低，没配就维持原样。"""
        cases = (
            # docs 73 页：9 个任务均分只给 27.8 秒，自带下限把它抬到 90 秒。
            ("own_floor_raises_share", 250.0, 8, {"budget_seconds": 90}, 90.0),
            # 均分已经比自带下限大：按均分，不能被下限压小。
            ("even_split_wins_when_larger", 900.0, 0, {"budget_seconds": 90}, 900.0),
            # 没有这个字段 / 写成 0：行为和加字段之前完全一致。
            ("no_field_keeps_even_split", 120.0, 3, {"id": "x"}, 30.0),
            ("zero_field_ignored", 120.0, 3, {"budget_seconds": 0}, 30.0),
        )
        for name, remaining, tasks_left, task, expected in cases:
            with self.subTest(case=name):
                with mock.patch.object(fetch, "round_remaining", return_value=remaining):
                    self.assertAlmostEqual(
                        run._task_budget_share(tasks_left, task), expected)


class TaskBudgetConfigTests(unittest.TestCase):
    """重任务的预算下限写在配置里，不是散在代码里。"""

    def test_heavy_tasks_declare_a_budget_floor(self) -> None:
        floors = {task["id"]: task.get("budget_seconds") for _sid, task in config.ALL_TASKS}
        self.assertGreaterEqual(floors["docs.pages"] or 0, 60,
                                "docs 73 个页面，均分不够用")
        self.assertGreaterEqual(floors["harness.page"] or 0, 40,
                                "harness 要解运行时清单 + 20 多个 chunk")

    def test_budget_does_not_change_compare_contract(self) -> None:
        """调预算不该改口径指纹：否则调一次时间就要迁移一遍基线。"""
        task = config.task("docs.pages")
        before = contract.fingerprint(task)
        task["budget_seconds"] = 999
        self.assertEqual(contract.fingerprint(task), before)


class BudgetCountersTests(unittest.TestCase):
    def _make_outcome(self, *results) -> compare.Outcome:
        outcome = compare.Outcome(task_id="harness.release", source="harness",
                                  cycle_at="2026-12-11T15:00:00+08:00")
        outcome.results.extend(results)
        return outcome

    def test_budget_counters_and_report(self) -> None:
        outcome = self._make_outcome(
            compare.ObjectResult(key="a", status=compare.STATUS_FETCH_FAILED,
                                 detail="http: https://x/ — HTTP 502 Bad Gateway"),
            compare.ObjectResult(key="b", status=compare.STATUS_FETCH_FAILED,
                                 detail="budget: https://y/ — 本任务已到抓取时间预算"),
            compare.ObjectResult(key="c", status=compare.STATUS_TRUNCATED,
                                 detail="budget: https://z/ — 本轮巡检已到抓取时间预算"),
        )
        counters = outcome.counters
        self.assertEqual(counters["failed_hard"], 1, "只有真失败算抓失败")
        self.assertEqual(counters["budget"], 2, "两种预算用完都要数进去")
        self.assertEqual(counters["failed"], 2, "原始 failed 口径保持兼容")
        # 报告里预算要单独成一项，不能混进「抓失败」。
        single = self._make_outcome(compare.ObjectResult(
            key="b", status=compare.STATUS_FETCH_FAILED,
            detail="budget: https://y/ — 本任务已到抓取时间预算"))
        text = run._format_report(single, {"decision": "incomplete", "reason": "预算"})
        self.assertIn("抓失败 0", text)
        self.assertIn("预算用完 1", text)


if __name__ == "__main__":
    unittest.main()
