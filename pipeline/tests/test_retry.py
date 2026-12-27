"""retry.delay_for / retry.linear 的测试：重试间隔的唯一口径。

两个函数本身很短，但调用方依赖它们的边界语义：publish / notify 靠 delay_for
的「超出表长沿用最后一个」，judge / fetch 靠 linear 的「基数 × 次数」。
"""

from __future__ import annotations

import unittest

from pipeline import retry


class DelayForTests(unittest.TestCase):
    """按表取等待秒数（publish / notify 的口径）。"""

    def test_delay_for(self):
        cases = (
            (1, (2.0, 5.0), 2.0), (2, (2.0, 5.0), 5.0),
            # 补发不能越等越久：表用完之后一直用最后一个值。
            (3, (2.0, 5.0), 5.0), (99, (2.0, 5.0), 5.0),
            (1, (1.5,), 1.5), (5, (1.5,), 1.5),
            # 测试常把整张表替换成 (0, 0) 压掉等待，结果必须还是 0。
            (1, (0, 0), 0.0), (2, (0, 0), 0.0),
            # 次数 < 1 时按第一次算。
            (0, (2.0, 5.0), 2.0),
        )
        for attempt, table, expected in cases:
            with self.subTest(attempt=attempt, table=table):
                self.assertEqual(retry.delay_for(attempt, table), expected)


class LinearTests(unittest.TestCase):
    """线性退避（judge / fetch 的口径）。"""

    def test_multiplies_base_by_attempt(self):
        self.assertEqual(retry.linear(1, 1.0), 1.0)
        self.assertEqual(retry.linear(3, 1.0), 3.0)
        self.assertEqual(retry.linear(2, 2.0), 4.0)

    def test_zero_base_or_zero_attempt_is_zero(self):
        self.assertEqual(retry.linear(1, 0), 0.0)
        self.assertEqual(retry.linear(0, 1.0), 0.0)
