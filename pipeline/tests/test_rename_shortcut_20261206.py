"""只有同址 304 可以复用旧内容，新地址须取回原件才能核实改名。

2026-12-10 起事实统一是 file_change：改名 = action=rename + rebuild=True（只有
所有配对都核对过且内容一致才产出这条事实）；原始哈希变了、归一化后一致 =
raw_only_change（0 级留痕，不报内容变化）。

两个场景都复用 test_compare 的 CompareTestBase / FakeConn / html_response：
第一次跑 main.aaaaaaaa.js；第二次页面 200 引用 main.bbbbbbbb.js。
"""

from __future__ import annotations

import unittest

from pipeline import config
from pipeline.tests.test_compare import CompareTestBase, FakeConn, html_response

NEW_URL = "https://chat.deepseek.com/static/js/main.bbbbbbbb.js"
PAGE = "https://chat.deepseek.com/"


def chat_page(*names: str) -> str:
    scripts = "".join(
        '<script src="https://chat.deepseek.com/static/js/' + name + '"></script>'
        for name in names)
    return ('<html><head><meta name="commit-id" content="ed0d9096"></head>'
            '<body><div id="root"></div>' + scripts + '</body></html>')


class RenameShortcutTests(CompareTestBase):
    """仅同址条件请求可用 304；改名归一化一致仍须留原始哈希变化。"""

    def _task(self) -> dict:
        task = config.task("chat.page")
        task["mirror"] = False
        return task

    def _signals(self, outcome, **want) -> list:
        """按字段筛信号：给定的每个字段都相等才算命中。"""
        return [signal for signal in outcome.signals
                if all(signal.get(key) == value for key, value in want.items())]

    def _facts(self, outcome, action: str) -> list:
        return self._signals(outcome, kind="file_change", action=action)

    def _rename_round(self, old_asset, new_asset):
        """第一轮页面引用旧脚本、第二轮引用新脚本；返回第二轮的 outcome。"""
        task = self._task()
        self.run_task(task, [html_response(chat_page("main.aaaaaaaa.js")), old_asset])
        return self.run_task(task, [html_response(chat_page("main.bbbbbbbb.js")), new_asset])

    def test_new_url_304_without_same_url_original_is_not_verified(self) -> None:
        outcome = self._rename_round(
            FakeConn(body=b'var a=1;t("x");', headers={"ETag": '"main-js"'}),
            FakeConn(status=304, headers={"ETag": '"main-js"'}))
        self.assertFalse(outcome.complete, outcome.notes)
        self.assertEqual(self._facts(outcome, "rename"), [], outcome.signals)
        self.assertFalse(any(s.get("asset") == NEW_URL for s in outcome.signals), outcome.signals)
        self.assertFalse(any(item["data"] == b"" for item in outcome.evidence_blobs
                             if isinstance(item.get("data"), bytes)))

    def test_rename_with_raw_only_asset_change_is_verified(self) -> None:
        """新文件名下正文只变了访客 IP：归一化一致也是内容没变。"""
        outcome = self._rename_round(
            FakeConn(body=b'const client_ip="1.2.3.4";var a=1;'),
            FakeConn(body=b'const client_ip="5.6.7.8";var a=1;'))
        self.assertTrue(outcome.complete, outcome.notes)
        renames = self._facts(outcome, "rename")
        self.assertEqual(len(renames), 1, outcome.signals)
        self.assertTrue(renames[0]["rebuild"],
                        "归一化后一致 = 只变了易变值，改名配对必须算内容已核对")
        raw_only = self._signals(outcome, kind="raw_only_change", asset=NEW_URL)
        self.assertEqual(len(raw_only), 1, outcome.signals)
        self.assertEqual(raw_only[0]["asset"], NEW_URL)
        self.assertNotEqual(raw_only[0]["before_sha"], raw_only[0]["after_sha"],
                            "raw_only_change 必须带上「原始哈希变了」这个事实")
        self.assertEqual(self._facts(outcome, "change"), [],
                         "只变了易变值，绝不能报前端文件内容变化")


if __name__ == "__main__":
    unittest.main()
