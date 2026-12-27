"""jsonio 的边界用例：JSONL 读取必须保留旧 ledger.read_day 的逐行 strip 语义。"""

from __future__ import annotations

import unittest

from pipeline import jsonio
from pipeline.tests.support import cleanup, temp_dir


class ReadJsonLinesTests(unittest.TestCase):
    def test_read_json_lines(self) -> None:
        # NBSP / 全角空格包裹的合法 JSON 行：旧 ledger.read_day 能读，新入口也要能读。
        data_dir = temp_dir("jsonio-")
        self.addCleanup(cleanup, data_dir)
        wrapped = data_dir / "wrapped.jsonl"
        wrapped.write_text(
            "\u00a0{\"a\": 1}\u00a0\n"
            "\u2003{\"b\": 2}\u2003\n"
            "\u3000{\"c\": 3}\u3000\n"
            "\u00a0坏行\u00a0\n",
            encoding="utf-8",
        )
        # 账本被中断写坏留下残缺 UTF-8 时，日报不能整份崩掉；缺文件同样安静返回空。
        broken = data_dir / "broken.jsonl"
        broken.write_bytes(b'{"a": 1}\n\xff\xfe')
        cases = (("unicode_whitespace", wrapped, [{"a": 1}, {"b": 2}, {"c": 3}]),
                 ("missing_file", data_dir / "missing.jsonl", []),
                 ("broken_utf8", broken, []))
        for name, path, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(jsonio.read_json_lines(path), expected)


if __name__ == "__main__":
    unittest.main()
