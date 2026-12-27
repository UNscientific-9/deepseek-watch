"""变化事实适配层自测（publish）。

2026-12-10 起 compare 不再产出语义信号，只产出「变化事实」：哪个文件变了、
各多少行增删、前后哈希、是否纯重建。本文件守住下游三件事：

  1. 事实能变成技术证据行（总规模 + 逐文件），排在 AI 引文前面，
     条数不超过站点上限，超出的用「另有 N 个文件」兜住总数；
  2. 事实能变成元数据对照表（文件数 / 行数 / 前后哈希 / 纯重建）；
  3. 事实能变成站点变化组，纯重建不会被写成「新增 + 移除」两件事。

旧信号（asset_content / i18n_change …）只服务库里的历史事件，也顺带守住：
它们不能被事实适配层改坏。
"""

from __future__ import annotations

import unittest

from pipeline import publish


def fact(**kw):
    """一条变化事实：默认是「一个文件内容变了」。"""
    item = {"kind": "file_change", "action": "change",
            "page": "https://chat.deepseek.com/",
            "path": "chat/static/main.js", "added": 12, "removed": 3,
            "before_sha": "a1b2c3d4e5f6", "after_sha": "e5f6a7b8c9d0",
            "before_size": 1_644_301, "after_size": 1_650_982}
    item.update(kw)
    return item


class FactEvidenceLinesTests(unittest.TestCase):
    """事实 -> 技术证据行。"""

    def test_summary_comes_first(self) -> None:
        lines = publish._technical_evidence({}, {}, [fact()])
        self.assertTrue(lines)
        self.assertIn("变化文件：1 个", lines[0])
        self.assertIn("新增 12 行", lines[0])
        self.assertIn("删除 3 行", lines[0])

    def test_each_file_line_carries_delta_and_hashes(self) -> None:
        lines = publish._technical_evidence({}, {}, [fact()])
        body = [line for line in lines if line.startswith("chat/static/main.js")]
        self.assertEqual(len(body), 1)
        self.assertIn("+12 / -3 行", body[0])
        self.assertIn("a1b2c3d4 → e5f6a7b8", body[0])

    def test_pure_rebuild_gets_its_own_line(self) -> None:
        joined = "\n".join(publish._technical_evidence({}, {}, [
            fact(action="rename", path="main.a1b2c3d4.js → main.e5f6a7b8.js",
                 rebuild=True, added=0, removed=0, before_sha="", after_sha="")]))
        self.assertIn("纯重建：1 个文件内容逐字节相同", joined)
        self.assertIn("改名 main.a1b2c3d4.js → main.e5f6a7b8.js", joined)
        # 纯重建不是「新增 + 移除」：行数一栏不该出现 +0 / -0。
        self.assertNotIn("+0", joined)

    def test_added_and_removed_files_are_named(self) -> None:
        joined = "\n".join(publish._technical_evidence({}, {}, [
            fact(action="add", path="docs/zh/new.html", added=210, removed=0,
                 before_sha="", after_sha="0f1e2d3c"),
            fact(action="remove", path="docs/zh/old.html", added=0, removed=180,
                 before_sha="11223344", after_sha="")]))
        self.assertIn("新增文件 docs/zh/new.html：+210 行", joined)
        self.assertIn("移除文件 docs/zh/old.html：-180 行", joined)

    def test_file_count_is_capped_but_total_is_kept(self) -> None:
        facts = [fact(path="chat/static/chunk-%02d.js" % index)
                 for index in range(publish._MAX_FACT_LINES + 5)]
        joined = "\n".join(publish._technical_evidence({}, {}, facts))
        self.assertIn("变化文件：15 个", joined)
        self.assertIn("另有 5 个文件变化", joined)

    def test_no_facts_no_lines(self) -> None:
        self.assertEqual(publish._technical_evidence({}, {}, []), [])
        self.assertEqual(publish._technical_evidence({}, {}, None), [])

    def test_facts_win_over_stale_structured_signals(self) -> None:
        """发布时拿到事实就用事实：事件行里那份是判读前的裁剪快照。"""
        structured = {"technical_signals": [fact(path="旧/快照.js")]}
        lines = "\n".join(publish._technical_evidence({}, structured, [fact()]))
        self.assertIn("chat/static/main.js", lines)
        self.assertNotIn("旧/快照.js", lines)

    def test_legacy_signals_still_render(self) -> None:
        """历史事件只存旧信号：它们必须还能变成证据行。"""
        lines = publish._technical_evidence({}, {}, [{
            "kind": "i18n_change", "page": "https://www.deepseek.com/",
            "pack": "整站中文", "added_count": 1, "removed_count": 0, "changed_count": 2}])
        self.assertIn("整站中文 语言包：新增 1 条、移除 0 条、改值 2 条", lines)


class FactMetaRowsTests(unittest.TestCase):
    """事实 -> 详情页「元数据对照」表。"""

    def test_rows_carry_files_delta_and_hashes(self) -> None:
        rows = publish.build_meta([fact()])
        labels = [row["label"] for row in rows]
        self.assertEqual(labels[0], "变化文件")
        self.assertIn("行数变化", labels)
        self.assertIn("chat/static/main.js", labels)
        hash_row = next(row for row in rows if row["label"] == "chat/static/main.js")
        self.assertEqual(hash_row["before"], "a1b2c3d4")
        self.assertEqual(hash_row["after"], "e5f6a7b8")

    def test_rebuild_row(self) -> None:
        rows = publish.build_meta([fact(rebuild=True, action="rename")])
        joined = " ".join(row["label"] + row["after"] for row in rows)
        self.assertIn("纯重建", joined)
        self.assertIn("内容逐字节相同", joined)

    def test_table_stays_within_contract(self) -> None:
        rows = publish.build_meta([fact(path="chat/static/f%d.js" % index)
                                   for index in range(20)])
        self.assertLessEqual(len(rows), publish.MAX_META_ROWS)
        for row in rows:
            self.assertLessEqual(len(row["label"]), publish.MAX_META_LABEL_CHARS)
            self.assertLessEqual(len(row["after"]), publish.MAX_META_VALUE_CHARS)

    def test_bad_input_never_raises(self) -> None:
        self.assertEqual(publish.build_meta(None), [])
        self.assertEqual(publish.build_meta([{"kind": "file_change"}]), [])


class FactStructuredTests(unittest.TestCase):
    """事实要随事件落进 structured_json，发布时还拿得到。"""

    def test_technical_signals_keeps_facts(self) -> None:
        structured = publish.build_structured([fact()], kind="page")
        kept = structured["technical_signals"]
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["path"], "chat/static/main.js")
        self.assertEqual(kept[0]["added"], 12)

    def test_rebuild_flag_survives(self) -> None:
        structured = publish.build_structured([fact(action="rename", rebuild=True)], kind="page")
        self.assertTrue(structured["technical_signals"][0]["rebuild"])

    def test_facts_do_not_create_site_blocks(self) -> None:
        """页面类事实不该被当成发版 / App 信号，造出站点专属结构。"""
        structured = publish.build_structured([fact()], kind="page")
        self.assertEqual(set(structured), {"technical_signals"})


class FactChangesTests(unittest.TestCase):
    """事实 -> 站点「变化明细」组。"""

    def test_group_bullets_come_from_facts(self) -> None:
        changes = publish.build_signal_changes([fact()], level=2, event_id="t")
        self.assertEqual(len(changes), 1)
        group = changes[0]
        self.assertEqual(group["page"], "https://chat.deepseek.com/")
        self.assertEqual(group["level"], 2)
        self.assertIn("+12 / -3 行", group["bullets"][0])

    def test_page_html_fact_is_not_marked_as_asset(self) -> None:
        changes = publish.build_signal_changes(
            [fact(path="chat/page.html")], level=2, event_id="t")
        self.assertFalse(changes[0]["is_asset"])

    def test_asset_fact_is_marked_as_asset(self) -> None:
        changes = publish.build_signal_changes([fact()], level=2, event_id="t")
        self.assertTrue(changes[0]["is_asset"])


if __name__ == "__main__":
    unittest.main()
