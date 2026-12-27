"""调度精度回归：按墙钟 interval 槽位判断，秒级早晚不跳轮、不提前重跑。

对应 2026-12-04 计时器精度重构（F-06）：systemd timer 每 5 分钟准点唤醒，
但相邻两次启动常只差 295 秒；旧的 now-last>=300 判断会整轮跳过，实际间隔
变成 9~10 分钟。这里锁住槽位语义，防止以后退回严格间隔比较。
"""

from __future__ import annotations

import unittest
from datetime import datetime
from unittest import mock

from pipeline import compare, config, run, store
from pipeline.tests.support import cleanup, temp_dir


def moment(text: str) -> datetime:
    return datetime.fromisoformat(text)


class DueTaskSlotTests(unittest.TestCase):
    """_due_tasks 只认「是否跨 interval 槽位」，不认精确秒差。"""

    TASK_5MIN = {"id": "docs.pages", "interval_seconds": 300}
    TASK_30MIN = {"id": "harness.page", "interval_seconds": 1800}
    # 基准「上次跑过」时间：12:00:04 落在 12:00 那个 5 分钟窗口里。
    LAST = "2026-12-04T12:00:04+08:00"

    def setUp(self) -> None:
        self.tmp = temp_dir("schedule-")
        self.addCleanup(cleanup, self.tmp)
        self.conn = store.open_db(self.tmp / config.DB_FILENAME)
        self.addCleanup(self.conn.close)

    def due(self, now_text: str, last: str, *, task: dict | None = None,
            force: bool = False) -> list[str]:
        """写入「上次跑过的时间」后问一次：现在该不该跑。"""
        item = task or self.TASK_5MIN
        store.state_set(self.conn, "last_run:" + item["id"], last)
        with mock.patch.object(run.config, "ALL_TASKS", (("docs", item),)):
            due = run._due_tasks(self.conn, only_sources=None, force=force,
                                 now=moment(now_text))
        return [task["id"] for _source, task in due]

    def test_slot_decisions(self) -> None:
        cases = (
            # 从来没跑过 → due。
            ("no_last_run", self.TASK_5MIN, "", "2026-12-04T12:00:00+08:00",
             False, ["docs.pages"]),
            # 上次时间解析不了 → 当作没跑过，due。
            ("invalid_last_run", self.TASK_5MIN, "not-a-time", "2026-12-04T12:00:00+08:00",
             False, ["docs.pages"]),
            # 上次 12:00:04、本次 12:05:03（只隔 299 秒）仍必须 due。这正是线上
            # 7.7~9.6 分钟一轮的根因场景：严格 300 秒比较会整轮跳过。
            ("299_seconds_across_window", self.TASK_5MIN, self.LAST,
             "2026-12-04T12:05:03+08:00", False, ["docs.pages"]),
            # 同一 5 分钟窗口内二次触发不应 due（哪怕已经接近 5 分钟）。
            ("same_five_minute_window", self.TASK_5MIN, self.LAST,
             "2026-12-04T12:04:59+08:00", False, []),
            # 30 分钟任务跨窗口 due：12:00:04 → 12:30:03 只隔 1799 秒。
            ("30min_window_changes", self.TASK_30MIN, self.LAST,
             "2026-12-04T12:30:03+08:00", False, ["harness.page"]),
            # 同一 30 分钟窗口内不 due。
            ("30min_same_window", self.TASK_30MIN, self.LAST,
             "2026-12-04T12:29:59+08:00", False, []),
            # --force 是运维显式操作：槽位没跨也要跑。
            ("force_ignores_slot", self.TASK_5MIN, self.LAST,
             "2026-12-04T12:00:05+08:00", True, ["docs.pages"]),
        )
        for name, task, last, now_text, force, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(self.due(now_text, last, task=task, force=force), expected)

    def test_slot_is_epoch_based_wall_clock(self) -> None:
        """槽位按绝对时间切块：12:04:59 与 12:00:00 同槽，12:05:00 下一槽。"""
        start = moment("2026-12-04T12:00:00+08:00")
        self.assertEqual(run._slot(start, 300), run._slot(moment("2026-12-04T12:04:59+08:00"), 300))
        self.assertEqual(run._slot(moment("2026-12-04T12:05:00+08:00"), 300), run._slot(start, 300) + 1)


class FingerprintHotWindowTests(unittest.TestCase):
    """指纹任务：10 分钟常态，变化后 2 小时热窗内 5 分钟一轮（再变续期）。"""

    LAST = "2026-12-04T12:00:04+08:00"
    UNTIL = "2026-12-04T13:00:00+08:00"

    def setUp(self) -> None:
        self.tmp = temp_dir("schedule-fp-hot-")
        self.addCleanup(cleanup, self.tmp)
        self.conn = store.open_db(self.tmp / config.DB_FILENAME)
        self.addCleanup(self.conn.close)
        self.task = config.task("fingerprint.fp")

    def due(self, now_text: str, until_text: str = "") -> list[str]:
        store.state_set(self.conn, "last_run:fingerprint.fp", self.LAST)
        if until_text:
            store.state_set(self.conn, run.FINGERPRINT_HOT_UNTIL_KEY, until_text)
        else:
            store.state_delete(self.conn, run.FINGERPRINT_HOT_UNTIL_KEY)
        with mock.patch.object(run.config, "ALL_TASKS", (("fingerprint", self.task),)):
            due = run._due_tasks(self.conn, only_sources=None, force=False,
                                 now=moment(now_text))
        return [task["id"] for _source, task in due]

    def test_cold_interval_is_ten_minutes(self) -> None:
        self.assertEqual(self.task["interval_seconds"], 600)
        self.assertEqual(self.due("2026-12-04T12:05:00+08:00"), [])
        self.assertEqual(self.due("2026-12-04T12:10:00+08:00"), ["fingerprint.fp"])

    def test_hot_window_uses_five_minutes(self) -> None:
        self.assertEqual(self.due("2026-12-04T12:05:00+08:00", self.UNTIL), ["fingerprint.fp"])

    def test_hot_window_expires_back_to_ten_minutes(self) -> None:
        self.assertEqual(self.due("2026-12-04T12:05:00+08:00", "2026-12-04T12:04:59+08:00"), [])
        self.assertEqual(self.due("2026-12-04T12:10:00+08:00", "2026-12-04T12:04:59+08:00"), ["fingerprint.fp"])

    def test_change_sets_and_renews_hot_window(self) -> None:
        for cycle_at, expected in (
            ("2026-12-04T12:00:04+08:00", "2026-12-04T14:00:04+08:00"),
            ("2026-12-04T12:30:00+08:00", "2026-12-04T14:30:00+08:00"),
        ):
            outcome = compare.Outcome(task_id="fingerprint.fp", source="fingerprint",
                                      cycle_at=cycle_at)
            outcome.results.append(compare.ObjectResult(
                key="fp", status=compare.STATUS_CHANGED,
                signals=[{"kind": "fingerprint_change"}]))
            run._note_fingerprint_hot(self.conn, outcome, self.task, cycle_at)
            self.assertEqual(store.state_get(self.conn, run.FINGERPRINT_HOT_UNTIL_KEY),
                             expected)

    def test_no_change_does_not_set_hot_window(self) -> None:
        outcome = compare.Outcome(task_id="fingerprint.fp", source="fingerprint",
                                  cycle_at="2026-12-04T12:00:04+08:00")
        run._note_fingerprint_hot(self.conn, outcome, self.task, "2026-12-04T12:00:04+08:00")
        self.assertEqual(store.state_get(self.conn, run.FINGERPRINT_HOT_UNTIL_KEY), "")


if __name__ == "__main__":
    unittest.main()
