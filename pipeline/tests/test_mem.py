"""内存归还（mem.release）：平台或 libc 有差异也不能把整轮带崩。"""
from __future__ import annotations

import unittest
from unittest import mock

from pipeline import mem


class ReleaseTests(unittest.TestCase):
    def test_release_returns_none_after_churn(self) -> None:
        junk = [str(index) * 64 for index in range(20000)]
        self.assertEqual(len(junk), 20000)
        self.assertIsNone(mem.release())

    def test_skipped_when_libc_missing(self) -> None:
        with mock.patch.object(mem, "_libc", None):
            self.assertIsNone(mem.release())

    def test_broken_malloc_trim_does_not_raise(self) -> None:
        broken = mock.Mock()
        broken.malloc_trim.side_effect = AttributeError("no malloc_trim")
        with mock.patch.object(mem, "_libc", broken):
            self.assertIsNone(mem.release())
