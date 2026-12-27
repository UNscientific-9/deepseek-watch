"""详情页「元数据对照」（payload.meta）自测：契约 .tmp/meta-contract.md 第 2 节。

保护五件事：
  1. 契约 2.1 表格里的每种信号 kind 都能产出对应行（实测不了 kind 的地方用构造信号）；
  2. 脏输入（None / 非 dict / 缺字段 / 超长）一律返回 []，绝不抛异常；
  3. 最多 12 行、label ≤ 24 字符、before / after ≤ 120 字符；
  4. 只列真的变化过的项，不变的项一律不列；
  5. 加进 payload 后 60,000 字符上限逻辑仍然生效（meta 计入体积、仍能裁）。

全程不联网、不读库：只走 build_meta / build_structured / build_payload 三个纯组装入口。
"""

from __future__ import annotations

import json
import unittest
from unittest import mock

from pipeline import publish

CREATED_AT = "2024-01-02T03:04:05+08:00"

BUILD_SIGNAL = {"kind": "build_meta", "page": "https://chat.deepseek.com/",
                "field": "commit_id", "before": "7b015d67", "after": "9c1e2ab0",
                "detail": "前端版本：7b015d67 → 9c1e2ab0"}
RENAME_SIGNAL = {"kind": "asset_url", "action": "rename", "ref_kind": "js",
                 "asset": "https://chat.deepseek.com/static/js/main.525bbccb8e.js",
                 "renamed": ["main.b2127178f0.js → main.525bbccb8e.js"]}
CONTENT_SIGNAL = {"kind": "asset_content", "ref_kind": "js",
                  "asset": "https://chat.deepseek.com/static/js/app.9ab31f02.js",
                  "before_size": 1_644_301, "after_size": 1_650_982,
                  "detail": "app.9ab31f02.js 内容变化（1.6 MB → 1.6 MB）"}
PAGE_HTML_SIGNAL = {"kind": "page_html", "page": "https://chat.deepseek.com/",
                    "html_sha": "8ce8a678073145ad6f525f86adba11d221619a877b55b5cffe45a3b067add425"}
API_SIGNAL = {"kind": "api_change", "page": "https://chat.deepseek.com/",
              "added": ["POST /api/v1/payments/export"], "removed": ["/api/v1/old"],
              "added_count": 1, "removed_count": 1}
CSS_SIGNAL = {"kind": "css_change", "asset": "https://chat.deepseek.com/static/css/a.css",
              "added": [".a{color:red}"], "removed": [".b{color:blue}", ".c{color:green}"],
              "added_count": 1, "removed_count": 2}
I18N_SIGNAL = {"kind": "i18n_change", "pack": "Chat 网页",
               "added": ["新文案"], "removed": [], "changed": ["k：旧 → 新"],
               "added_count": 1, "removed_count": 0, "changed_count": 1}
FINGERPRINT_SIGNAL = {"kind": "fingerprint_change",
                      "before": "fp_abc123456789", "after": "fp_def987654321",
                      "detail": "deepseek-chat 指纹 abc123456789… → def987654321…"}
VISIBLE_SIGNAL = {"kind": "frontend_visible",
                  "asset": "https://chat.deepseek.com/static/js/main.js",
                  "added": ["本轮用量"], "removed": ["旧提示"],
                  "added_count": 3, "removed_count": 1}


def make_event(**overrides) -> dict:
    event = {
        "id": "pipeline:chat:asset:meta:20261203",
        "source": "chat",
        "kind": "asset",
        "level": 1,
        "created_at": CREATED_AT,
    }
    event.update(overrides)
    return event


def make_analysis(evidence: list | None = None, **overrides) -> dict:
    analysis = {
        "level": 1,
        "summary_points": ["前端资源与版本有变化"],
        "analysis": {"sections": [{"title": "变化", "text": "资源文件名变了。"}]},
        "impact": "影响说明",
        "advice": "建议说明",
        "evidence": [] if evidence is None else evidence,
    }
    analysis.update(overrides)
    return analysis


class MetaRowsPerKindTests(unittest.TestCase):
    """契约 2.1 表格：每种信号 kind -> 对应行（实测不了的 kind 用构造信号证明）。"""

    def test_build_meta_fields_become_version_rows(self) -> None:
        cases = (
            ("commit_id", "版本", "7b015d67", "9c1e2ab0"),
            ("app_version", "应用版本", "2.9.0", "2.10.0"),
            ("build_time", "构建时间", "2026-12-01T10:00:00Z", "2026-12-04T10:00:00Z"),
        )
        for field, label, before, after in cases:
            with self.subTest(field=field):
                rows = publish.build_meta([{
                    "kind": "build_meta", "field": field,
                    "before": before, "after": after}])
                self.assertEqual(rows, [{"label": label, "before": before,
                                         "after": after}])

    def test_unknown_build_field_does_not_invent_a_row(self) -> None:
        """契约只认三个构建字段：别的字段名不硬编行名。"""
        self.assertEqual(publish.build_meta([
            {"kind": "build_meta", "field": "engine", "before": "a", "after": "b"}]), [])

    def test_one_signal_makes_one_row(self) -> None:
        """契约 2.1 的「信号 → 行」对照：每种 kind 一行期望。"""
        cases = (
            ("asset_rename", RENAME_SIGNAL,
             [{"label": "脚本资源", "before": "main.b2127178f0.js",
               "after": "main.525bbccb8e.js"}]),
            ("asset_content", CONTENT_SIGNAL,
             [{"label": "文件内容", "before": "app.9ab31f02.js（1,644,301 字节）",
               "after": "app.9ab31f02.js（1,650,982 字节）"}]),
            ("page_html", PAGE_HTML_SIGNAL,
             [{"label": "页面 HTML 哈希", "before": "", "after": "8ce8a678"}]),
            ("api_change", API_SIGNAL,
             [{"label": "接口", "before": "/api/v1/old",
               "after": "POST /api/v1/payments/export"}]),
            ("css_change", CSS_SIGNAL,
             [{"label": "样式规则", "before": "2 条", "after": "1 条"}]),
            ("i18n_change", I18N_SIGNAL,
             [{"label": "Chat 网页 语言包", "before": "0 条", "after": "1 条"}]),
            ("fingerprint_plaintext", FINGERPRINT_SIGNAL,
             [{"label": "指纹", "before": "fp_abc123456789", "after": "fp_def987654321"}]),
            # 没有明文值时退回 detail 里的前 12 位（契约 2.1）。
            ("fingerprint_detail_prefixes",
             {"kind": "fingerprint_change",
              "detail": "deepseek-chat 指纹 abc123456789… → def987654321…"},
             [{"label": "指纹", "before": "abc123456789", "after": "def987654321"}]),
            ("frontend_visible", VISIBLE_SIGNAL,
             [{"label": "用户可见文案", "before": "1 条", "after": "3 条"}]),
        )
        for name, signal, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(publish.build_meta([signal]), expected)

    def test_asset_rename_rows_are_capped_at_three(self) -> None:
        """同类多对则多行，最多 3 行（契约 2.1）。"""
        pairs = ["main.%08d.js → main.%08d.js" % (index, index + 100)
                 for index in range(5)]
        rows = publish.build_meta([dict(RENAME_SIGNAL, renamed=pairs)])
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertEqual(row["label"], "脚本资源")
            self.assertNotIn("、", row["before"], "一行只能放一对")

    def test_asset_add_and_remove_make_list_rows(self) -> None:
        rows = publish.build_meta([
            {"kind": "asset_url", "action": "add", "ref_kind": "js",
             "asset": "https://x/static/js/chunk.11112222.js"},
            {"kind": "asset_url", "action": "remove", "ref_kind": "css",
             "asset": "https://x/static/css/old.33334444.css"},
        ])
        self.assertEqual(rows, [
            {"label": "新增脚本资源", "before": "", "after": "chunk.11112222.js"},
            {"label": "移除样式资源", "before": "old.33334444.css", "after": ""},
        ])

    def test_asset_content_without_size_only_writes_file_name(self) -> None:
        """体积拿不到就只写文件名（契约 2.1）；两侧一样等于没变化，不列。"""
        self.assertEqual(publish.build_meta([
            {"kind": "asset_content", "asset": "https://x/static/js/a.js"}]), [])

    def test_row_order_follows_contract(self) -> None:
        """顺序：版本/构建 → 资源文件名 → 体积 → 页面哈希 → 接口 → 文案/样式/语言包。"""
        rows = publish.build_meta([
            VISIBLE_SIGNAL, CSS_SIGNAL, I18N_SIGNAL, API_SIGNAL,
            PAGE_HTML_SIGNAL, CONTENT_SIGNAL, RENAME_SIGNAL, BUILD_SIGNAL,
        ])
        labels = [row["label"] for row in rows]
        self.assertEqual(labels, [
            "版本", "脚本资源", "文件内容", "页面 HTML 哈希", "接口",
            "用户可见文案", "样式规则", "Chat 网页 语言包",
        ])


class MetaDirtyInputTests(unittest.TestCase):
    """脏输入一律 []，绝不抛异常：多一行证据不能让事件发不出去。"""

    def test_non_list_inputs_return_empty(self) -> None:
        for value in (None, "", 0, 42, {}, {"kind": "build_meta"},
                      (BUILD_SIGNAL,), "build_meta"):
            with self.subTest(value=value):
                self.assertEqual(publish.build_meta(value), [])

    def test_empty_or_non_dict_items_return_empty(self) -> None:
        for value in ([], [None], ["字符串"], [1, 2, 3], [[BUILD_SIGNAL]],
                      [{}], [{"kind": ""}], [{"kind": None}]):
            with self.subTest(value=value):
                self.assertEqual(publish.build_meta(value), [])

    def test_missing_or_wrong_typed_fields_never_raise(self) -> None:
        """缺字段 / 类型错乱（dict、list、None、布尔）都要安静跳过。"""
        broken = [
            {"kind": "build_meta"},
            {"kind": "build_meta", "field": "commit_id"},
            {"kind": "build_meta", "field": "commit_id",
             "before": {"坏": 1}, "after": ["坏"]},
            {"kind": "asset_url"},
            {"kind": "asset_url", "action": "rename"},
            {"kind": "asset_url", "action": "rename", "asset": None,
             "renamed": [None, 123, "", "没有箭头的名字"]},
            {"kind": "asset_url", "action": "add", "asset": 12345},
            {"kind": "asset_content"},
            {"kind": "asset_content", "asset": "https://x/a.js",
             "before_size": "很大", "after_size": {"坏": 1}},
            {"kind": "asset_content", "asset": "https://x/a.js",
             "before_size": True, "after_size": 0},
            {"kind": "page_html"},
            {"kind": "page_html", "html_sha": "不是哈希"},
            {"kind": "api_change"},
            {"kind": "api_change", "added": {"坏": 1}, "removed": "坏"},
            {"kind": "css_change", "added": None, "removed": [1, 2]},
            {"kind": "i18n_change"},
            {"kind": "i18n_change", "pack": 123, "added_count": "很多"},
            {"kind": "fingerprint_change"},
            {"kind": "fingerprint_change", "detail": "没有箭头"},
            {"kind": "fingerprint_change", "before": {"坏": 1}, "after": None},
            {"kind": "frontend_visible", "added_count": None},
            {"kind": "不认识的 kind", "before": "a", "after": "b"},
        ]
        rows = publish.build_meta(broken)
        self.assertIsInstance(rows, list)
        self.assertEqual(rows, [])

    def test_unchanged_items_are_skipped(self) -> None:
        """只列真的变化过的项：前后一样 / 两侧都空一律不列。"""
        self.assertEqual(publish.build_meta([
            dict(BUILD_SIGNAL, before="7b015d67", after="7b015d67"),
            dict(PAGE_HTML_SIGNAL, before_html_sha=PAGE_HTML_SIGNAL["html_sha"]),
            dict(API_SIGNAL, added=[], removed=[]),
            {"kind": "asset_content", "asset": "https://x/a.js",
             "before_size": 10, "after_size": 10},
        ]), [])


class MetaLimitTests(unittest.TestCase):
    """硬约束：最多 12 行、label ≤ 24、before / after ≤ 120。"""

    def test_rows_are_capped_at_twelve(self) -> None:
        signals = [
            {"kind": "asset_content", "asset": "https://x/static/js/a%d.js" % index,
             "before_size": 1000 + index, "after_size": 2000 + index}
            for index in range(20)
        ]
        rows = publish.build_meta(signals)
        self.assertEqual(len(rows), publish.MAX_META_ROWS)
        self.assertEqual(publish.MAX_META_ROWS, 12)

    def test_label_and_values_are_clipped(self) -> None:
        rows = publish.build_meta([
            {"kind": "i18n_change", "pack": "包" * 80,
             "added_count": 2, "removed_count": 1},
            {"kind": "build_meta", "field": "commit_id",
             "before": "旧" * 500, "after": "新" * 500},
        ])
        self.assertTrue(rows)
        for row in rows:
            self.assertLessEqual(len(row["label"]), publish.MAX_META_LABEL_CHARS)
            self.assertLessEqual(len(row["before"]), publish.MAX_META_VALUE_CHARS)
            self.assertLessEqual(len(row["after"]), publish.MAX_META_VALUE_CHARS)
        self.assertEqual(publish.MAX_META_LABEL_CHARS, 24)
        self.assertEqual(publish.MAX_META_VALUE_CHARS, 120)

    def test_rows_are_plain_json_for_ingest(self) -> None:
        """行必须是 {label, before, after} 三个字符串键（站点按 JSON 存 payload）。"""
        rows = publish.build_meta([BUILD_SIGNAL, RENAME_SIGNAL, API_SIGNAL])
        for row in rows:
            self.assertEqual(set(row), {"label", "before", "after"})
            for value in row.values():
                self.assertIsInstance(value, str)
        json.dumps(rows, ensure_ascii=False)


class MetaPayloadIntegrationTests(unittest.TestCase):
    """发布链路：信号 -> structured_json -> payload.meta；以及体积上限。"""

    def _payload(self, signals: list, analysis: dict | None = None) -> dict:
        structured = publish.build_structured(signals, kind="asset")
        event = make_event(structured_json=json.dumps(structured, ensure_ascii=False))
        with mock.patch.object(publish.time, "time", return_value=1_800_000_000):
            return publish.build_payload(event, analysis or make_analysis())

    def test_publish_event_path_keeps_meta_inputs(self) -> None:
        """生产环境 publish_event 不传原始信号：改名清单 / 体积必须留在 structured_json。"""
        structured = publish.build_structured(
            [RENAME_SIGNAL, CONTENT_SIGNAL, FINGERPRINT_SIGNAL], kind="asset")
        kinds = {item["kind"] for item in structured["technical_signals"]}
        self.assertIn("asset_content", kinds)
        self.assertIn("fingerprint_change", kinds)
        rename = next(item for item in structured["technical_signals"]
                      if item.get("action") == "rename")
        self.assertEqual(rename["renamed"], RENAME_SIGNAL["renamed"])
        content = next(item for item in structured["technical_signals"]
                       if item["kind"] == "asset_content")
        self.assertEqual(content["before_size"], 1_644_301)

    def test_payload_carries_meta_from_structured_json(self) -> None:
        payload = self._payload([BUILD_SIGNAL, RENAME_SIGNAL, CONTENT_SIGNAL])
        self.assertEqual(payload["payload"]["meta"], [
            {"label": "版本", "before": "7b015d67", "after": "9c1e2ab0"},
            {"label": "脚本资源", "before": "main.b2127178f0.js",
             "after": "main.525bbccb8e.js"},
            {"label": "文件内容", "before": "app.9ab31f02.js（1,644,301 字节）",
             "after": "app.9ab31f02.js（1,650,982 字节）"},
        ])

    def test_payload_keeps_raw_signals_when_given(self) -> None:
        """直接传原始信号（测试 / 调试路径）时同样生成 meta。"""
        with mock.patch.object(publish.time, "time", return_value=1_800_000_000):
            payload = publish.build_payload(
                make_event(), make_analysis(), signals=[BUILD_SIGNAL])
        self.assertEqual(payload["payload"]["meta"][0]["label"], "版本")

    def test_payload_without_signals_has_no_meta_key(self) -> None:
        """没有技术信号就不写 meta：站点按「键是否存在」决定渲不渲染。"""
        with mock.patch.object(publish.time, "time", return_value=1_800_000_000):
            payload = publish.build_payload(make_event(), make_analysis())
        self.assertNotIn("meta", payload["payload"])

    def test_meta_is_counted_in_payload_size(self) -> None:
        block = self._payload([BUILD_SIGNAL, RENAME_SIGNAL, API_SIGNAL])["payload"]
        self.assertIn("meta", block)
        with_meta = publish._json_chars(block)
        without_meta = publish._json_chars(
            {key: value for key, value in block.items() if key != "meta"})
        self.assertGreaterEqual(with_meta - without_meta,
                                publish._json_chars(block["meta"]))

    def test_payload_limit_still_trims_after_meta_is_added(self) -> None:
        """meta 计入体积后，_fit_payload_block 仍要能裁掉可再生的字段。"""
        evidence = [
            {"claim": "证据" + str(index), "quote": "原文" + "甲" * 480,
             "locator": "signal:%d page:https://chat.deepseek.com/ 第 1 行" % index}
            for index in range(8)
        ]
        analysis = make_analysis(evidence=evidence,
                                 summary_points=["省流" + "乙" * 1500])
        block = self._payload([BUILD_SIGNAL, RENAME_SIGNAL, API_SIGNAL,
                               CONTENT_SIGNAL], analysis=analysis)["payload"]
        self.assertIn("meta", block)
        limit = publish._json_chars(
            {key: value for key, value in block.items() if key != "meta"})
        # 夹具前提：变化明细比 meta 大，裁掉它就能放回上限内。
        self.assertGreater(publish._json_chars(block["changes"]),
                           publish._json_chars(block["meta"]))
        self.assertGreater(publish._json_chars(block), limit)
        with mock.patch.object(publish, "MAX_PAYLOAD_CHARS", limit):
            with self.assertLogs("pipeline.publish", level="WARNING") as logs:
                payload = self._payload([BUILD_SIGNAL, RENAME_SIGNAL, API_SIGNAL,
                                         CONTENT_SIGNAL], analysis=analysis)
        fitted = payload["payload"]
        self.assertIn("meta", fitted, "meta 不是可再生字段，不该被裁掉")
        self.assertNotIn("changes", fitted, "超限必须先裁可再生的 changes")
        self.assertLessEqual(publish._json_chars(fitted), limit)
        self.assertIn("payload 超过", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
