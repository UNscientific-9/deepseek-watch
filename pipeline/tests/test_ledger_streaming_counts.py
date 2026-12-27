"""流式日报总账保留既有可读行、优先级和整个文件读坏的语义。"""

import gzip
import unittest
from pathlib import Path

from pipeline import daily_report, ledger, store
from pipeline.tests.support import cleanup, temp_dir


class LedgerStreamingTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = temp_dir("ledger-stream-")
        self.addCleanup(cleanup, temporary)
        self.data_dir = str(temporary)
        self.day = "2026-12-05"
        self.plain = ledger.ledger_path(self.data_dir, self.day)
        self.packed = ledger.packed_path(self.data_dir, self.day)
        self.plain.parent.mkdir(parents=True, exist_ok=True)

    def test_valid_rows_plain_and_gzip(self) -> None:
        self.plain.write_text(
            '\u00a0{"changed": true}\u3000\r\nbad line\r'
            '{"changed": 1}\u2028{"changed": false}\u0085{"key": "没有字段"}\n'
            '[1, 2]\n\n{"changed": "yes"}\n{"changed": true}',
            encoding="utf-8",
        )
        first = ledger.read_day(self.data_dir, self.day)
        self.assertEqual(daily_report._ledger_stats(self.data_dir, self.day), (6, 2))
        self.assertEqual(ledger.compress_day(self.plain), self.packed)
        self.assertEqual(ledger.read_day(self.data_dir, self.day), first)
        self.assertEqual(daily_report._ledger_stats(self.data_dir, self.day), (6, 2))

    def test_corrupt_tail_discards_counts_and_does_not_fall_back_from_plain(self) -> None:
        valid = b'{"changed": true}\n' * 8192
        packed = gzip.compress(valid)
        self.packed.write_bytes(packed)
        self.assertEqual(daily_report._ledger_stats(self.data_dir, self.day), (8192, 8192))
        self.plain.write_bytes(valid + b'\xe4\xb8')
        self.assertEqual(daily_report._ledger_stats(self.data_dir, self.day), (0, 0))
        self.assertEqual(ledger.read_day(self.data_dir, self.day), [])
        self.plain.unlink()
        for damaged in (packed[:-7], packed[:-8] + b'\x00' * 8):
            with self.subTest(suffix=damaged[-8:]):
                self.packed.write_bytes(damaged)
                self.assertEqual(daily_report._ledger_stats(self.data_dir, self.day), (0, 0))
                self.assertEqual(ledger.read_day(self.data_dir, self.day), [])

    def test_missing_day_through_report_entry(self) -> None:
        root = Path(self.data_dir)
        store.open_db(root / 'pipeline.sqlite3').close()
        output = root / 'report.md'
        self.assertEqual(daily_report.main([
            '--data-dir', self.data_dir, '--day', self.day, '--out', str(output),
        ]), 0)
        self.assertEqual(daily_report._ledger_stats(self.data_dir, self.day), (0, 0))
        self.assertIn(self.day, output.read_text(encoding='utf-8'))
