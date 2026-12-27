"""余额日消耗计算自测（旧链路 webwatch/balance.py 的口径搬迁）。

保护四件事：
  1. 消耗只记在**前一次**采样那天（跨零点那段算前一天），否则一天会吃掉两天的量；
  2. 币种不同不能相减（CNY/USD 切换、赠送额度、退款冲正都会被误算成消耗）；
  3. 余额上升（充值 / 退款）不产生消耗；
  4. 告警只看「开始监控之后」的当天消耗，且同一自然日只告一次。
"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta

from pipeline import balance, compare


def at(text: str) -> datetime:
    return datetime.fromisoformat(text)


def point(text: str, amount, currency: str | None = "CNY") -> dict:
    """一行采样点；currency=None 表示缺币种的老数据。"""
    item = {"at": text, "amount": amount}
    if currency is not None:
        item["currency"] = currency
    return item


class AddPointTests(unittest.TestCase):
    def test_add_point(self) -> None:
        # 同一金额只更新时间、不追加；金额不同才追加成第二个点。
        for second, expected_len in ((8.0, 1), (7.9, 2)):
            with self.subTest(second=second):
                points = balance.add_point([], "2026-12-06T10:00:00+08:00", 8.0, "CNY")
                points = balance.add_point(points, "2026-12-06T10:10:00+08:00", second, "CNY")
                self.assertEqual(len(points), expected_len)
                if expected_len == 1:
                    self.assertEqual(points[0]["at"], "2026-12-06T10:10:00+08:00")


class BalanceSampleTests(unittest.TestCase):
    def test_numeric_zero_balance_is_kept(self) -> None:
        """接口违反 string 契约返回数字 0 时，不能把 0 当空串丢掉。"""
        currency, amount, raw = compare._balance_sample(
            {"balance_infos": [{"currency": "CNY", "total_balance": 0}]})
        self.assertEqual(currency, "CNY")
        self.assertEqual(amount, 0.0)
        self.assertEqual(raw, "0")


class DailySpendTests(unittest.TestCase):
    def test_daily_spend(self) -> None:
        cases = (
            # 23:50 → 次日 00:10 掉的 1 元算 12-05 的消耗，不能算到 12-06。
            ("drop_is_attributed_to_previous_sample_day",
             [point("2026-12-05T23:50:00+08:00", 10.0), point("2026-12-06T00:10:00+08:00", 9.0)],
             {"2026-12-05": 1.0}),
            # 余额上升（充值 / 退款）不产生消耗。
            ("increase_is_not_spend",
             [point("2026-12-06T10:00:00+08:00", 5.0), point("2026-12-06T10:10:00+08:00", 15.0)],
             {}),
            # CNY 5.0 → USD 5.0 不是「消耗 0」，更不是「消耗 5」：整对跳过。
            ("cross_currency_pair_is_skipped",
             [point("2026-12-06T10:00:00+08:00", 5.0),
              point("2026-12-06T10:10:00+08:00", 3.0, "USD")], {}),
            # 缺币种的老数据不能因为对不上就全丢。
            ("missing_currency_is_treated_as_same",
             [point("2026-12-06T10:00:00+08:00", 5.0, None),
              point("2026-12-06T10:10:00+08:00", 4.5)], {"2026-12-06": 0.5}),
            # 时间解析不了 / 金额不是数字的坏点直接跳过。
            ("bad_points_are_ignored",
             [point("not-a-time", 5.0), point("2026-12-06T10:00:00+08:00", "x"),
              point("2026-12-06T10:10:00+08:00", 4.0)], {}),
        )
        for name, points, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(balance.daily_spend(points), expected)


class SummarizeTests(unittest.TestCase):
    def _points(self) -> list[dict]:
        return [point("2026-12-05T23:30:00+08:00", 20.0),
                point("2026-12-05T23:50:00+08:00", 19.5),
                point("2026-12-06T01:00:00+08:00", 19.0),
                point("2026-12-06T02:00:00+08:00", 18.5)]

    def test_today_and_yesterday(self) -> None:
        summary = balance.summarize(self._points(), now=at("2026-12-06T12:00:00+08:00"),
                                    started_at="2026-12-05T23:00:00+08:00")
        self.assertEqual(summary["today"], "2026-12-06")
        # 19.5→19.0 这一段的前一次采样在 12-05，所以算 12-05 的消耗。
        self.assertEqual(summary["today_spend"], 0.5)      # 19.0→18.5
        self.assertEqual(summary["yesterday"], "2026-12-05")
        self.assertEqual(summary["yesterday_spend"], 1.0)  # 20.0→19.5 + 19.5→19.0
        self.assertEqual(summary["last7_spend"], 1.5)

    def test_since_watch_only_counts_pairs_after_start(self) -> None:
        """开始监控前就掉下去的那段不能算进告警依据，否则接上第一天就误报。"""
        summary = balance.summarize(self._points(), now=at("2026-12-06T12:00:00+08:00"),
                                    started_at="2026-12-06T01:30:00+08:00")
        self.assertEqual(summary["today_spend"], 0.5)
        self.assertEqual(summary["today_spend_since_watch"], 0.0)

    def test_currency_and_amount_are_passed_through(self) -> None:
        summary = balance.summarize([], now=at("2026-12-06T12:00:00+08:00"),
                                    started_at="2026-12-06T12:00:00+08:00",
                                    currency="CNY", amount=8.25)
        self.assertEqual(summary["currency"], "CNY")
        self.assertEqual(summary["amount"], 8.25)
        self.assertEqual(summary["points"], 0)


class AlertWantedTests(unittest.TestCase):
    def summary(self, spend: float, day: str = "2026-12-06") -> dict:
        return {"today": day, "today_spend_since_watch": spend}

    def test_alerts_above_threshold_once_per_day(self) -> None:
        self.assertTrue(balance.alert_wanted(self.summary(0.02), ""))
        self.assertFalse(balance.alert_wanted(self.summary(0.02), "2026-12-06"))

    def test_threshold_is_strictly_greater(self) -> None:
        self.assertFalse(balance.alert_wanted(self.summary(0.01), ""))

    def test_next_day_alerts_again(self) -> None:
        self.assertTrue(balance.alert_wanted(self.summary(0.02, day="2026-12-07"), "2026-12-06"))

    def test_bad_value_does_not_alert(self) -> None:
        self.assertFalse(balance.alert_wanted({"today": "2026-12-06",
                                               "today_spend_since_watch": "x"}, ""))


class PruneTests(unittest.TestCase):
    def test_drops_points_older_than_keep_days(self) -> None:
        now = at("2026-12-06T12:00:00+08:00")
        old = (now - timedelta(days=balance.KEEP_DAYS + 1)).isoformat()
        fresh = (now - timedelta(days=1)).isoformat()
        kept = balance.prune([point(old, 1.0), point(fresh, 2.0)], now=now)
        self.assertEqual([point["amount"] for point in kept], [2.0])

    def test_caps_point_count(self) -> None:
        now = at("2026-12-06T12:00:00+08:00")
        points = [point((now - timedelta(minutes=index)).isoformat(), float(index))
                  for index in range(20)]
        kept = balance.prune(points, now=now, max_points=5)
        self.assertEqual(len(kept), 5)


if __name__ == "__main__":
    unittest.main()
