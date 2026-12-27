"""2026-12-06 三个证据缺口的验收用例（A 构建重组改名 / B 灰度开关 / D 请求头）。

2026-12-10 起信号抽取层下线，B（flag_change）与 D（instrument_change / 请求头）
这两类语义信号连同 `frontend_evidence` / `bundle_semantics` 模块一起删除，对应
测试类一并删掉；A（构建重组改名）的口径没变，只是产出从「asset_url 信号」
变成「变化事实」（kind=file_change / action=rename）。

只跑离线纯函数与两轮假响应，不联网。A 的集成用例复用 test_compare 的
CompareTestBase（同一套假 fetch / 基线 / sqlite 垫片），避免再抄一份。
"""

from __future__ import annotations

import unittest
from unittest import mock

from pipeline import compare, config, fetch as fetchmod, publish
from pipeline.tests.test_compare import CompareTestBase, FakeConn, html_response

CHAT_URL = "https://chat.deepseek.com/"


def chat_page(*names: str) -> str:
    scripts = "".join('<script src="https://chat.deepseek.com/static/js/'
                      + name + '"></script>' for name in names)
    return ('<html><head><meta name="commit-id" content="ed0d9096"></head>'
            '<body><div id="root"></div>' + scripts + '</body></html>')


class RenamePairTests(unittest.TestCase):
    """A1：_rename_pairs 结构化配对；同 stem 多候选不猜。"""

    def test_unique_stems_pair_and_leftovers_are_returned(self) -> None:
        added = {"https://x/js/main.bbbbbbbb.js"}
        removed = {"https://x/js/main.aaaaaaaa.js", "https://x/js/gone.11111111.js"}
        pairs, left_old, left_new = compare._rename_pairs(added, removed)
        self.assertEqual(pairs, [("https://x/js/main.aaaaaaaa.js",
                                  "https://x/js/main.bbbbbbbb.js")])
        self.assertEqual(left_old, ["https://x/js/gone.11111111.js"])
        self.assertEqual(left_new, [])

    def test_same_stem_multiplicity_is_never_paired(self) -> None:
        removed = {"https://x/js/chunk.aaaaaaaa.js",
                   "https://x/js/chunk.bbbbbbbb.js"}
        added = {"https://x/js/chunk.cccccccc.js",
                 "https://x/js/chunk.dddddddd.js"}
        pairs, left_old, left_new = compare._rename_pairs(added, removed)
        self.assertEqual(pairs, [], "两边同 stem 都多值时不配对")
        self.assertEqual(sorted(left_old), sorted(removed))
        self.assertEqual(sorted(left_new), sorted(added))


def facts(outcome: compare.Outcome, action: str) -> list[dict]:
    """从一轮结果里挑出指定 action 的变化事实。"""
    return [s for s in outcome.signals
            if s.get("kind") == "file_change" and s.get("action") == action]


class AssetRebuildRenameTests(CompareTestBase):
    """A2/A3：前端包纯重建 -> 一条改名事实；改名 + 内容变 -> 内容变化事实，不降级。"""

    def setUp(self) -> None:
        super().setUp()
        # 前端文件是并发预取的（fetch.fetch_many）：假响应按顺序返回，必须固定
        # 单线程，否则「哪个响应给哪个文件」会随线程调度变。
        self.enterContext(mock.patch.object(fetchmod, "FETCH_WORKERS", 1))

    def _task(self) -> dict:
        task = config.task("chat.page")
        task["mirror"] = False
        return task

    def run_round(self, *names: str, bodies: tuple = ()) -> compare.Outcome:
        """一轮假响应：页面引用 names 里的脚本，每个脚本配一份假正文。"""
        responses = [html_response(chat_page(*names))]
        responses += [FakeConn(body=body) for body in bodies]
        return self.run_task(self._task(), responses)

    def test_clean_rebuild_is_one_verified_rename_fact(self) -> None:
        body = b'var a=1;t("x");'
        self.run_round("main.aaaaaaaa.js", bodies=(body,))
        outcome = self.run_round("main.bbbbbbbb.js", bodies=(body,))
        renames = facts(outcome, "rename")
        self.assertEqual(len(renames), 1, outcome.signals)
        signal = renames[0]
        self.assertTrue(signal["rebuild"], "逐字节核对过才写纯重建")
        self.assertEqual(signal["renamed_count"], 1)
        self.assertEqual(signal["renamed"], ["main.aaaaaaaa.js → main.bbbbbbbb.js"])
        self.assertEqual((facts(outcome, "add"), facts(outcome, "remove")),
                         ([], []), "配对过的地址不能再报成新增 / 移除")
        # 页面外壳只是换了个带哈希的文件名：正文节点与结构都没变，按 0 级留痕，
        # 不许报成「页面内容变化」。
        shell = [s for s in outcome.signals if s.get("kind") == "raw_only_change"]
        self.assertEqual(len(shell), 1, outcome.signals)
        self.assertEqual(shell[0]["page"], CHAT_URL)
        self.assertNotEqual(shell[0]["before_sha"], shell[0]["after_sha"])
        self.assertEqual([s for s in outcome.signals
                          if s.get("kind") == "file_change" and s.get("page")],
                         [], "纯重建不许把页面外壳报成内容变化")

    def test_rename_with_changed_content_stays_content_change_and_never_downgrades(
            self) -> None:
        self.run_round("main.aaaaaaaa.js", bodies=(b'var a=1;var b=2;',))
        outcome = self.run_round("main.bbbbbbbb.js", bodies=(b'var a=1;var b=3;',))
        self.assertEqual(facts(outcome, "rename"), [],
                         "内容不一致时不许当纯改名")
        content = facts(outcome, "change")
        self.assertEqual(len(content), 1, outcome.signals)
        # 改名只作附加字段：path 写「旧名 → 新名」，级别按内容变化算。
        self.assertEqual(content[0]["path"], "main.aaaaaaaa.js → main.bbbbbbbb.js")
        # 内容真的变了：事实里的前后哈希必须不同。
        self.assertNotEqual(content[0]["before_sha"], content[0]["after_sha"])
        self.assertEqual((content[0]["before_lines"], content[0]["after_lines"]),
                         (1, 1))
        lines = publish._technical_evidence({}, {}, outcome.signals)
        self.assertTrue(any("main.aaaaaaaa.js → main.bbbbbbbb.js" in line
                            for line in lines), lines)

    def test_rename_with_real_add_and_remove_keeps_them_separate(self) -> None:
        self.run_round("main.aaaaaaaa.js", "chunk.11111111.js",
                       bodies=(b'var a=1;', b'var c=1;'))
        outcome = self.run_round("main.bbbbbbbb.js", "chunk.22222222.js",
                                 "extra.33333333.js",
                                 bodies=(b'var a=1;', b'var c=1;', b'var e=1;'))
        renames = facts(outcome, "rename")
        self.assertEqual(len(renames), 1, outcome.signals)
        self.assertEqual(renames[0]["renamed_count"], 2)
        adds = facts(outcome, "add")
        self.assertEqual(len(adds), 1, outcome.signals)
        self.assertTrue(str(adds[0].get("asset") or "").endswith("extra.33333333.js"))
        self.assertFalse(any(str(s.get("asset") or "").endswith("chunk.22222222.js")
                             for s in adds), "配对成功的新地址不能再算新增")
        self.assertEqual(facts(outcome, "remove"), [], "配对成功的旧地址不能再算移除")

    def test_one_old_two_new_same_stem_is_not_paired(self) -> None:
        """新侧同 stem 两条、旧侧一条：两边不都唯一，也不能把两条新文件配给同一条旧文件。"""
        body = b'var a=1;'
        self.run_round("chunk.aaaaaaaa.js", bodies=(body,))
        outcome = self.run_round("chunk.bbbbbbbb.js", "chunk.cccccccc.js",
                                 bodies=(body, body))
        self.assertEqual(facts(outcome, "rename"), [], "一个旧文件不能同时配两个新文件")
        self.assertEqual((len(facts(outcome, "add")), len(facts(outcome, "remove"))),
                         (2, 1), outcome.signals)

    def test_same_stem_chunks_are_not_paired_and_real_deletes_survive(self) -> None:
        self.run_round("chunk.aaaaaaaa.js", "chunk.bbbbbbbb.js",
                       bodies=(b'var a=1;', b'var b=1;'))
        outcome = self.run_round("chunk.cccccccc.js", bodies=(b'var a=1;',))
        self.assertEqual(facts(outcome, "rename"), [])
        self.assertEqual(len(facts(outcome, "remove")), 2,
                         "同 stem 的旧文件不能被「stem 集合」吞掉：两个都是真移除")
        self.assertEqual(len(facts(outcome, "add")), 1)


class RenamePublishTests(unittest.TestCase):
    """A4：publish 的改名证据行必须写「旧 → 新」，纯重建要单独成行。"""

    def test_rename_line_uses_pair_list(self) -> None:
        fact = {"kind": "file_change", "action": "rename", "ref_kind": "js",
                "asset": "https://chat.deepseek.com/static/js/main.bbbbbbbb.js",
                "path": "main.aaaaaaaa.js → main.bbbbbbbb.js",
                "rebuild": True, "renamed_count": 1,
                "renamed": ["main.aaaaaaaa.js → main.bbbbbbbb.js"]}
        joined = "\n".join(publish._technical_evidence({}, {}, [fact]))
        self.assertIn("变化文件：1 个", joined)
        self.assertIn("纯重建：1 个文件内容逐字节相同", joined)
        self.assertIn("改名 main.aaaaaaaa.js → main.bbbbbbbb.js", joined)

    def test_unverified_rename_is_not_called_pure_rebuild(self) -> None:
        """只比了文件名、内容没核对：行里必须还是「旧 → 新」，但不许写「纯重建」。"""
        fact = {"kind": "file_change", "action": "rename", "ref_kind": "js",
                "asset": "https://chat.deepseek.com/static/js/main.bbbbbbbb.js",
                "path": "main.aaaaaaaa.js → main.bbbbbbbb.js",
                "detail": "前端资源改名 1 个：main.aaaaaaaa.js → main.bbbbbbbb.js"
                          "（仅资源文件名，内容未核对）",
                "renamed": ["main.aaaaaaaa.js → main.bbbbbbbb.js"],
                "renamed_count": 1}
        joined = "\n".join(publish._technical_evidence({}, {}, [fact]))
        self.assertIn("改名 main.aaaaaaaa.js → main.bbbbbbbb.js", joined)
        self.assertNotIn("纯重建", joined, "没核对过内容就不能写「纯重建」")

    def test_content_change_line_keeps_old_name(self) -> None:
        fact = {"kind": "file_change", "action": "change",
                "asset": "https://chat.deepseek.com/static/js/main.bbbbbbbb.js",
                "path": "main.aaaaaaaa.js → main.bbbbbbbb.js",
                "before_sha": "1" * 64, "after_sha": "2" * 64,
                "before_size": 100, "after_size": 120,
                "before_lines": 4, "after_lines": 5}
        lines = publish._technical_evidence({}, {}, [fact])
        # 一行里要同时给出「哪个文件（保留旧名）」「行数变化」「前后哈希」。
        self.assertIn(
            "main.aaaaaaaa.js → main.bbbbbbbb.js：行数 4 → 5，"
            "哈希 11111111 → 22222222", lines)


if __name__ == "__main__":
    unittest.main()
