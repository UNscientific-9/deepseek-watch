"""pipeline.publish 自测：ingest 字段契约、D5 发布门禁、重试与 token 安全。

这些用例保护的是「上站」这一段最容易出事的四件事：
  - 未判读事件绝不发布（D5）；
  - payload 的顶层字段与 watchcloud/src/ingest.js 实际读取的字段一致；
  - 4xx 不重试、5xx / 网络错误最多重试 2 次，只有服务端确认接收才写 published（D30）；
  - 日志里不能出现 INGEST_TOKEN。

所有请求都走注入的假 post，绝不联网。
"""

from __future__ import annotations

import json
import os
import shutil
import unittest
import uuid
from datetime import datetime
from pathlib import Path
from unittest import mock

from pipeline import compare, config, judge_material, publish, store

TMP_ROOT = Path(__file__).resolve().parents[2] / ".tmp" / "pipeline-tests"

# 逐条抄自 watchcloud/src/ingest.js 的 normalizeEventDetailed()：
# 它实际读取的顶层字段只有这些。测试断言集合完全相等，防止悄悄多造字段或漏字段。
INGEST_EVENT_FIELDS = set(
    "id slug source kind level level_label title summary impact action "
    "signal_count changed_ts detected_ts page_url archive_url evidence "
    "changes_detail payload search_text".split())

# watchcloud/src/render-event.js 的 KIND_LABELS：站点只认这些 kind，其它一律显示「其它变化」。
SITE_KIND_LABELS = set(
    "page_change page_text html text new_page docwatch update commit assets "
    "catalog platform_banner model_version fingerprint dsh_release dsh_commit "
    "app_release archive_entry".split())

PRICING = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"
CREATED_AT = "2024-01-02T03:04:05+08:00"
TEST_TOKEN = "test-token"


def make_event(**overrides) -> dict:
    event = {
        "id": "docs:job-42", "source": "docs", "kind": "page_text", "level": 2,
        # 故意放规则直出的旧文案：publish 不应该把它带上站（D1 / D5）。
        "title": "规则直出标题", "summary": "规则直出摘要",
        "created_at": CREATED_AT,
    }
    event.update(overrides)
    return event


def make_analysis(**overrides) -> dict:
    answer = {
        "level": 3, "regraded": True, "regrade_reason": "价格变化升到 3 级",
        "summary_points": ["输入价格从每百万 1 元上调到 2 元", "缓存命中价格保持不变"],
        "analysis": {"sections": [
            {"title": "价格", "text": "输入价格从 1 元上调到 2 元。\n\n缓存命中价格未变。"},
            {"title": "影响", "text": "调用成本上升。"},
        ]},
        "impact": "调用成本上升",
        "advice": "按新价格重新评估预算",
        "evidence": [
            {"claim": "输入价格上调", "quote": "输入价格 2 元/百万 tokens",
             "locator": f"signal:0 page:{PRICING} 第 12 行"},
            {"claim": "缓存命中价格未变", "quote": "缓存命中 0.2 元",
             "locator": f"signal:0 page:{PRICING} 第 13 行"},
        ],
        "no_change_check": {"answer": "本轮有变化，价格页输入价格上调。",
                            "basis": [f"signal:0 page:{PRICING} 第 12 行"]},
        "major_topic": {"hit": True, "kind": "价格", "why": "涉及计费价格"},
    }
    answer.update(overrides)
    return answer


class FakePost:
    """按顺序返回预设结果；元素是 (status, text) 或异常实例。"""

    def __init__(self, outcomes: list) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    def __call__(self, url: str, headers: dict, body: bytes) -> tuple[int, str]:
        self.calls.append({"url": url, "headers": dict(headers), "body": body})
        if not self.outcomes:
            raise AssertionError("假 post 没有更多预设结果")
        # 只剩最后一个结果时重复使用：方便表达「一直 5xx」「一直抛同一个异常」。
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def ok_response(count: int = 1) -> tuple[int, str]:
    return 200, json.dumps(
        {"ok": True, "event_count": count, "rejected_count": 0}, ensure_ascii=False)


def evidence_for_pages(count: int) -> list[dict]:
    """每个页面一条证据：用来钉住「48 组 / 20 条证据」这类上限。"""
    return [{
        "claim": f"第 {index} 个页面有变化",
        "quote": f"第 {index} 个页面原文",
        "locator": f"signal:{index} page:https://example.test/p/{index} 第 1 行",
    } for index in range(count)]


def dig(body: dict, path: str):
    """按 "payload.sources.0.label" 取值：断言表里直接写「站点会读哪个字段」。"""
    value = body
    for part in path.split("."):
        value = value[int(part)] if part.isdigit() else value[part]
    return value


class BuildPayloadTests(unittest.TestCase):
    def build(self, event=None, analysis=None) -> dict:
        with mock.patch.object(publish.time, "time", return_value=1_800_000_000):
            return publish.build_payload(event or make_event(), analysis or make_analysis())

    def test_top_level_fields_exactly_match_ingest_contract(self):
        payload = self.build()
        self.assertEqual(set(payload), INGEST_EVENT_FIELDS)

    def test_signal_count_uses_recorded_raw_count(self):
        """「变化处」沿用旧链路信号数：变化组会截到 48 组，组数反推不出信号数。"""
        cases = (
            ("test_signal_count_uses_recorded_raw_count", {"signal_count": 60}, 60),
            # 老事件没有这一列（0）时回退到变化组数，并保持「至少 1」的原语义。
            ("test_signal_count_falls_back_to_change_groups", {}, 1),
            # 脏值不能让发布炸掉：按 0 处理并回退。
            ("test_signal_count_ignores_malformed_value", {"signal_count": "x"}, 1),
        )
        for name, overrides, expected in cases:
            with self.subTest(case=name):
                payload = self.build(event=make_event(**overrides))
                self.assertEqual(payload["signal_count"], expected)

    def test_kind_is_mapped_from_compare_name_to_site_label(self):
        """流水线内部用 compare 名，站点只认历史标签：出口必须映射（否则显示「其它变化」）。"""
        self.assertEqual(self.build(event=make_event(kind="app"))["kind"], "app_release")
        self.assertEqual(
            self.build(event=make_event(kind="model_versions"))["kind"], "model_version")
        self.assertEqual(self.build(event=make_event(kind="desktop"))["kind"], "dsh_release")
        # 平台公告：信号级事件种类，站点有独立的 platform_banner 标签。
        self.assertEqual(self.build(event=make_event(kind="banner"))["kind"], "platform_banner")
        # 站点已经认识的值原样透传（历史事件与已映射值都要能过）。
        self.assertEqual(self.build(event=make_event(kind="page_text"))["kind"], "page_text")

    def test_every_compare_name_maps_to_a_site_label(self):
        """config 里出现的每个 compare 值都必须映射到站点认识的 kind，否则站上就是「其它变化」。"""
        values = sorted({str(task["compare"]) for source_id in config.SOURCE_ORDER
                         for task in config.tasks_for(source_id)})
        self.assertTrue(values)
        for value in values:
            with self.subTest(compare=value):
                self.assertIn(publish.site_kind(value), SITE_KIND_LABELS)

    def test_event_identity_and_timestamps(self):
        payload = self.build()
        # 2024-01-02T03:04:05+08:00 的 epoch 秒（独立于实现的硬编码期望值）。
        for field, expected in (
            ("id", "docs:job-42"), ("source", "docs"), ("kind", "page_text"),
            ("slug", "docs-job-42"), ("changed_ts", 1704135845),
            ("detected_ts", 1_800_000_000), ("archive_url", ""),
        ):
            with self.subTest(field=field):
                self.assertEqual(payload[field], expected)

    def test_final_level_comes_from_ai_review(self):
        """事件行先按占位级别落库，AI 终审改成 3 级；上站必须是 3 级（D2 / D4）。"""
        payload = self.build()
        self.assertEqual(payload["level"], 3)
        self.assertEqual(payload["level_label"], "重要")
        self.assertTrue(all(group["level"] == 3 for group in payload["changes_detail"]))

    def test_payload_marks_quality_ok_so_site_trusts_the_level(self):
        """第 13 条：显式 quality=ok，站点不再按旧标题子串规则改写展示级别。"""
        self.assertEqual(self.build()["payload"]["quality"], "ok")

    def test_outward_copy_comes_from_ai_not_from_rule_text(self):
        """D1 / D5：事件行的初始 title / summary 不能原样上站。"""
        payload = self.build()
        self.assertEqual(payload["title"], "输入价格从每百万 1 元上调到 2 元")
        self.assertEqual(
            payload["summary"],
            "输入价格从每百万 1 元上调到 2 元；缓存命中价格保持不变",
        )
        self.assertNotEqual(payload["title"], "规则直出标题")
        self.assertEqual(payload["impact"], "调用成本上升")
        self.assertEqual(payload["action"], "按新价格重新评估预算")

    def test_analysis_is_mapped_to_the_shape_site_renders(self):
        payload = self.build()
        block = payload["payload"]
        self.assertEqual(block["analysis"]["tldr_points"], [
            "输入价格从每百万 1 元上调到 2 元",
            "缓存命中价格保持不变",
        ])
        self.assertEqual(block["analysis"]["action"], "按新价格重新评估预算")
        self.assertEqual(block["analysis"]["sections"][0], {
            "title": "价格",
            "paragraphs": ["输入价格从 1 元上调到 2 元。", "缓存命中价格未变。"],
        })
        self.assertEqual(
            block["what_changed"],
            "输入价格从每百万 1 元上调到 2 元；缓存命中价格保持不变",
        )

    def test_evidence_and_changes_keep_claim_quote_and_locator(self):
        payload = self.build()
        self.assertEqual(len(payload["evidence"]), 2)
        for fragment in ("输入价格上调", "输入价格 2 元/百万 tokens", "第 12 行"):
            self.assertIn(fragment, payload["evidence"][0])

        self.assertEqual(len(payload["changes_detail"]), 1)
        change = payload["changes_detail"][0]
        for field, expected in (("page", PRICING), ("level", 3), ("noise", False),
                                ("diff", "")):
            self.assertEqual(change[field], expected)
        self.assertIn("输入价格上调：输入价格 2 元/百万 tokens", change["bullets"])
        self.assertIn("第 12 行", change["note"])

        directory = payload["payload"]["changes"]
        self.assertEqual(directory[0]["page"], PRICING)
        self.assertFalse(directory[0]["has_diff"])
        self.assertEqual(directory[0]["diff_bytes"], 0)
        self.assertEqual(payload["signal_count"], 1)
        self.assertEqual(payload["page_url"], PRICING)

    def test_evidence_line_is_clipped_to_1000_chars(self):
        """站点单条证据上限 1000 字符：超长原文必须截断到 1000，不能整条送上去被静默截断。"""
        long_quote = "价" * 1500
        payload = self.build(analysis=make_analysis(evidence=[{
            "claim": "输入价格上调",
            "quote": long_quote,
            "locator": f"signal:0 page:{PRICING} 第 12 行",
        }]))
        self.assertEqual(len(payload["evidence"]), 1)
        line = payload["evidence"][0]
        self.assertEqual(len(line), 1000)
        self.assertTrue(line.startswith("输入价格上调"))
        self.assertTrue(line.endswith("…（已截断）"))

    def test_change_groups_are_capped_at_48_groups(self):
        """超过 48 组页面变化时只发 48 组（服务端 statement 预算），日志要说明其余未展示。"""
        with self.assertLogs("pipeline.publish", level="WARNING") as logs:
            payload = self.build(analysis=make_analysis(evidence=evidence_for_pages(49)))
        pages = [group["page"] for group in payload["changes_detail"]]
        self.assertEqual(len(pages), 48)
        self.assertEqual(pages, [f"https://example.test/p/{index}" for index in range(48)])
        self.assertIn("超过服务端 48 组上限", "\n".join(logs.output))

    def test_signal_changes_log_truncation_of_groups_and_bullets(self):
        """从比对信号重建变化组时，48 组 / 单组 8 条上限也要留日志。"""
        signals = [{"kind": "page_text", "page": "https://example.test/bullets",
                    "detail": f"要点 {index}"} for index in range(9)]
        signals += [{"kind": "page_text", "page": f"https://example.test/p/{index}",
                     "detail": f"页面 {index} 变化"} for index in range(49)]
        with self.assertLogs("pipeline.publish", level="WARNING") as logs:
            changes = publish.build_signal_changes(
                signals, level=2, event_id="docs:test")
        self.assertEqual(len(changes), publish.MAX_CHANGE_GROUPS)
        self.assertEqual(changes[0]["page"], "https://example.test/bullets")
        self.assertEqual(len(changes[0]["bullets"]), publish.MAX_CHANGE_BULLETS)
        text = "\n".join(logs.output)
        self.assertIn("9 条变化要点", text)
        self.assertIn("50 个页面", text)
        self.assertIn("docs:test", text)

    def test_technical_changes_carry_real_diff_to_site(self):
        changes = publish.build_signal_changes([
            {"kind": "page_text", "page": PRICING,
             "before": "输入价格：1 元", "after": "输入价格：2 元",
             "detail": "价格页正文变化"},
        ], level=3)
        payload = publish.build_payload(
            make_event(), make_analysis(), changes=changes)
        change = payload["changes_detail"][0]
        self.assertEqual(change["page"], PRICING)
        self.assertIn("-输入价格：1 元", change["diff"])
        self.assertIn("+输入价格：2 元", change["diff"])
        self.assertTrue(payload["payload"]["changes"][0]["has_diff"])
        self.assertGreater(payload["payload"]["changes"][0]["diff_bytes"], 0)

    def test_structured_json_is_merged_into_payload(self):
        structured = publish.build_structured([
            {"kind": "app_version", "platform": "ios", "version": "2.1.0"},
        ], kind="app_version")
        payload = self.build(event=make_event(
            structured_json=json.dumps(structured, ensure_ascii=False)))
        block = payload["payload"]
        self.assertEqual(block["platform"], "ios")
        self.assertEqual(block["version"], "2.1.0")
        self.assertEqual(block["sources"], structured["sources"])

    def test_release_structured_json_reaches_site_payload(self):
        """D1：release 事件的官方更新日志要出现在 payload.release_note（站点照搬渲染）。"""
        structured = publish.build_structured([
            {"kind": "release", "tag": "dsh-v0.3.0",
             "release_note": {"blocks": [
                 {"type": "heading", "text": "新功能"},
                 {"type": "bullet", "text": "支持更长的上下文"},
             ]}},
        ], kind="release")
        payload = self.build(event=make_event(
            source="harness", kind="dsh_release",
            structured_json=json.dumps(structured, ensure_ascii=False)))
        self.assertEqual(payload["kind"], "dsh_release")
        self.assertEqual(payload["payload"]["release_note"]["blocks"], [
            {"type": "heading", "text": "新功能"},
            {"type": "bullet", "text": "支持更长的上下文"},
        ])
        # 超长日志也不能把整条 payload 顶穿 60,000 上限（否则整条事件发不出去）。
        huge = publish.build_structured(
            [{"kind": "release", "tag": "dsh-v0.3.0",
              "release_note": {"blocks": [
                  {"type": "paragraph", "text": "长" * 500} for _ in range(100)]}}],
            kind="release")
        big = self.build(event=make_event(
            source="harness", kind="dsh_release",
            structured_json=json.dumps(huge, ensure_ascii=False)))
        self.assertIn("release_note", big["payload"])
        self.assertLessEqual(
            len(json.dumps(big["payload"], ensure_ascii=False)),
            publish.MAX_PAYLOAD_CHARS)

    def test_structured_json_never_overrides_ai_copy(self):
        payload = self.build(event=make_event(structured_json=json.dumps({
            "quality": "internal",
            "analysis": {"tldr_points": ["模型伪造的省流"]},
            "what_changed": "模型伪造的正文",
            "changes": [],
        }, ensure_ascii=False)))
        block = payload["payload"]
        self.assertEqual(block["quality"], "ok")
        self.assertEqual(block["what_changed"],
                         "输入价格从每百万 1 元上调到 2 元；缓存命中价格保持不变")
        self.assertEqual(block["analysis"]["tldr_points"][0],
                         "输入价格从每百万 1 元上调到 2 元")
        self.assertNotEqual(block["changes"], [])

    def test_invalid_structured_json_is_ignored(self):
        for raw in ("not json", "[]", json.dumps("字符串")):
            with self.subTest(raw=raw):
                payload = self.build(event=make_event(structured_json=raw))
                self.assertNotIn("version", payload["payload"])
        # 老事件行没有这一列（或直接调用 build_payload）也不能报错。
        self.assertNotIn("version", self.build()["payload"])

    def test_change_groups_respect_server_statement_limit(self):
        """ingest.js 单事件组最多 50 条 statement（主行 + DELETE + 每组 1 条）。"""
        with self.assertLogs("pipeline.publish", level="WARNING"):
            payload = self.build(analysis=make_analysis(evidence=evidence_for_pages(49)))
        self.assertEqual(len(payload["evidence"]), publish.MAX_EVIDENCE)
        self.assertEqual(len(payload["changes_detail"]), publish.MAX_CHANGE_GROUPS)
        self.assertLessEqual(publish.MAX_CHANGE_GROUPS, 48)
        # 上限必须用独立数值钉住：断言左右两边都取自同一个常量等于自证，
        # 把这个常量调大（超过服务端会整条拒收的 20）也照样绿。
        self.assertLessEqual(publish.MAX_EVIDENCE, 20)

    def test_oversized_payload_drops_repairable_duplicates_first(self):
        """payload 超限先丢可再生的 changes / what_changed，不能直接让事件发不出去。"""
        with mock.patch.object(publish, "MAX_PAYLOAD_CHARS", 300):
            with self.assertLogs("pipeline.publish", level="WARNING") as logs:
                payload = self.build()
        self.assertNotIn("changes", payload["payload"])
        self.assertIn("analysis", payload["payload"])
        self.assertIn("payload", "\n".join(logs.output))

    def test_oversized_analysis_still_fails_loudly(self):
        with mock.patch.object(publish, "MAX_PAYLOAD_CHARS", 100):
            with self.assertLogs("pipeline.publish", level="WARNING"):
                with self.assertRaises(publish.PublishPayloadError):
                    self.build()

    def test_search_text_covers_summary_analysis_and_evidence(self):
        search = self.build()["search_text"]
        self.assertIn("输入价格从每百万 1 元上调到 2 元", search)
        self.assertIn("缓存命中价格未变", search)
        self.assertIn("输入价格 2 元/百万 tokens", search)

    def test_zero_level_is_archived_as_noise(self):
        payload = self.build(analysis=make_analysis(level=0))
        self.assertEqual(payload["level"], 0)
        self.assertEqual(payload["level_label"], "噪音")
        self.assertTrue(payload["changes_detail"][0]["noise"])

    def test_regrade_details_are_not_sent_to_site(self):
        """D3：页面上不写「原判 X / 改成 Y」，改判信息只走邮件。"""
        dumped = json.dumps(self.build(), ensure_ascii=False)
        self.assertNotIn("regrade", dumped)
        self.assertNotIn("regraded", dumped)

    def test_invalid_payload_inputs_are_rejected(self):
        """字段不合法一律 PublishPayloadError：不许把坏事件发上站。"""
        cases = (
            ("summary_points_empty", None, {"summary_points": []}),
            ("summary_points_blank", None, {"summary_points": ["   "]}),
            ("summary_points_not_list", None, {"summary_points": "not-a-list"}),
            ("unknown_source", {"source": "unknown"}, None),
            ("created_at_empty", {"created_at": ""}, None),
            ("created_at_invalid", {"created_at": "not-a-time"}, None),
            ("level_out_of_range", {"level": 9}, {"level": None}),
        )
        for name, event_overrides, analysis_overrides in cases:
            with self.subTest(case=name):
                event = (make_event() if event_overrides is None
                         else make_event(**event_overrides))
                analysis = (make_analysis() if analysis_overrides is None
                            else make_analysis(**analysis_overrides))
                with self.assertRaises(publish.PublishPayloadError):
                    self.build(event=event, analysis=analysis)


class VisibleCountTests(unittest.TestCase):
    """展示计数合并与元数据不读取 changed 的回归。"""

    def test_visible_counts_merge_across_signals(self):
        signals = [
            {"kind": "frontend_visible", "added": ["新1", "新2"], "added_count": 1,
             "removed": ["旧1"], "removed_count": 5},
            {"kind": "frontend_visible", "added": ["新3"], "added_count": True},
            {"kind": "css_change", "added_count": 4, "removed_count": 3},
            {"kind": "i18n_change", "pack": "下载页",
             "changed": ["键1", "键1"], "changed_count": 1, "added": ["新增"], "added_count": 2},
            {"kind": "i18n_change", "pack": "下载页", "changed": ["键1", "键2"],
             "changed_count": 10, "removed": ["移除"], "removed_count": 0},
        ]
        lines = publish._technical_evidence({}, {}, signals)
        self.assertIn("前端包用户可见文案：新增 3 条、移除 5 条", lines)
        self.assertIn("前端样式规则：新增 4 条、移除 3 条", lines)
        self.assertIn("下载页 语言包：新增 2 条、移除 1 条、改值 12 条", lines)
        self.assertEqual(
            [line for line in lines if line.startswith("下载页 语言包改值：")],
            ["下载页 语言包改值：键1", "下载页 语言包改值：新增", "下载页 语言包改值：键2"],
        )
        self.assertEqual(publish.build_meta(signals), [
            {"label": "用户可见文案", "before": "5 条", "after": "3 条"},
            {"label": "样式规则", "before": "3 条", "after": "4 条"},
            {"label": "下载页 语言包", "before": "1 条", "after": "2 条"},
        ])

    def test_meta_rows_do_not_read_i18n_changed(self):
        signals = [{"kind": "i18n_change", "pack": "坏包", "changed": 123,
                    "changed_count": 9, "added": ["新增1", "新增2"], "removed": ["移除"]}]
        self.assertEqual(publish._meta_rows(signals), [
            {"label": "坏包 语言包", "before": "1 条", "after": "2 条"},
        ])


class BuildStructuredTests(unittest.TestCase):
    """D31 / D32：站点详情页读取的结构化字段（只读参考 watchcloud/src/render-event.js）。"""

    def test_links_are_never_published_as_truncated_prefixes(self):
        base = "https://download.deepseek.com/dsh?file="
        exact = base.ljust(800, "x")
        for url, expected in [(exact, exact), (exact + "x", "")]:
            app = publish.build_structured([{
                "kind": "app_version", "platform": "ios", "version": "1", "url": url,
            }], kind="app_version")
            desktop = publish.build_structured([{
                "kind": "desktop_release", "platform": "win-x64", "version": "1",
                "channel": "stable", "download_url": url,
            }], kind="desktop_release")
            self.assertEqual(app["sources"][0]["url"], expected)
            self.assertEqual(desktop["desktop_files"]["stable"]["url"], expected)

    def test_malformed_official_urls_fall_back_before_ingest(self):
        for host in ("user@api-docs.deepseek.com", "api-docs.deepseek.com:99999"):
            self.assertEqual(publish._official_page_url(f"https://{host}/docs"), "")

    def test_app_structured_contract(self):
        """D31：单平台 / 多来源 / 渠道键 / 备注去重 / 多平台退化。"""
        ios = [{"kind": "app_version", "platform": "ios", "version": "2.1.0",
                "detail": "ios app-store → 2.1.0"}]
        ios_row = {"label": "iOS", "version": "2.1.0", "url": config.APP_IOS_URL}
        tencent = {"label": "腾讯应用宝", "version": "2.0.9",
                   "url": "https://sj.qq.com/appdetail/com.deepseek.chat"}
        xiaomi = {"label": "小米应用商店", "version": "2.0.9", "url": ""}
        cases = (
            # 单平台：站点按 payload.platform 小写值判断平台，字段名不能改。
            ("single", ios, {"platform": "ios", "version": "2.1.0",
                             "sources": [ios_row], "notes": []},
             {"platform", "version", "sources", "notes"}),
            # 显式 sources：标签 / 版本 / 地址原样给站点。
            ("explicit_sources", [{"kind": "app_version", "platform": "android",
                                   "version": "2.0.9", "sources": [tencent, xiaomi]}],
             {"platform": "android", "version": "2.0.9",
              "sources": [tencent, xiaomi], "notes": []}, None),
            # compare 的 sources 是 ["android/tencent"] 渠道键：要换成商店名和地址。
            ("channel_keys", [{"kind": "app_version", "platform": "android", "version": "2.0.9",
                               "sources": ["android/tencent", "android/xiaomi"]}],
             {"platform": "android", "version": "2.0.9", "sources": [
                 {"label": "腾讯应用宝", "version": "2.0.9", "url": config.APP_TENCENT_URL},
                 {"label": "小米应用商店", "version": "2.0.9", "url": config.APP_XIAOMI_URL}],
              "notes": []}, None),
            # 多个信号的备注按出现顺序去重。
            ("notes_dedup", [{"kind": "app_version", "platform": "ios", "version": "2.1.0",
                              "notes": ["新增 A", "修复 B"]},
                             {"kind": "app_version", "platform": "ios", "version": "2.1.0",
                              "notes": ["修复 B", "优化 C"]}],
             {"platform": "ios", "version": "2.1.0", "sources": [ios_row],
              "notes": ["新增 A", "修复 B", "优化 C"]}, None),
            # 两个平台挤进同一事件：退化成 platforms 列表，不能把 Android 伪装成 iOS。
            ("multiple_platforms", [
                {"kind": "app_version", "platform": "ios", "version": "2.1.0"},
                {"kind": "app_version", "platform": "android", "version": "2.0.9"}],
             {"platforms": [
                 {"platform": "ios", "version": "2.1.0", "sources": [ios_row]},
                 {"platform": "android", "version": "2.0.9", "sources": [
                     {"label": "Android", "version": "2.0.9",
                      "url": config.APP_TENCENT_URL}]}],
              "notes": []}, None),
        )
        for name, signals, expected, keys in cases:
            with self.subTest(case=name):
                structured = publish.build_structured(signals, kind="app_version")
                self.assertEqual(structured, expected)
                if keys is not None:
                    self.assertEqual(set(structured), keys)

    def test_app_channel_label_and_url_follow_catalog(self):
        """批次二：站点上的商店名 / 链接由 monitoring/catalog.json 决定。

        改清单里的 label / url 就同时改了抓取地址和事件展示，不用改 Python。
        """
        channels = ({"platform": "android", "channel": "xiaomi",
                     "label": "小米商店（清单名）",
                     "url": "https://app.mi.com/details?id=com.deepseek.chat&from=catalog"},)
        task = next(item for item in config.SOURCES["app"]["tasks"]
                    if item["id"] == "app.versions")
        with mock.patch.dict(task, {"channels": channels}):
            structured = publish.build_structured(
                [{"kind": "app_version", "platform": "android", "version": "2.0.9",
                  "sources": ["android/xiaomi"]}], kind="app_version")
        self.assertEqual(structured["sources"], [{
            "label": "小米商店（清单名）", "version": "2.0.9",
            "url": "https://app.mi.com/details?id=com.deepseek.chat&from=catalog"}])

    def test_app_structured_carries_release_day(self):
        """D31：发布日期取各渠道最早的一天；站点读 payload.released_at。"""
        signals = [
            {"kind": "app_version", "platform": "ios", "version": "2.1.0",
             "sources": ["ios/app-store"], "released_at": "2026-11-27"},
            {"kind": "app_version", "platform": "ios", "version": "2.1.0",
             "sources": ["ios/other"], "released_at": "2026-11-25"},
        ]
        structured = publish.build_structured(signals, kind="app_version")
        self.assertEqual(structured["released_at"], "2026-11-25")
        self.assertEqual(structured["version"], "2.1.0")

    def test_desktop_release_structured_contract(self):
        """D32：通道 / 下载链接 / 发布时间从 detail 推断；显式 channel 与更新日志优先。"""
        cases = (
            ("inferred_channels", [
                {"kind": "desktop_release", "platform": "win-x64", "version": "1.2.0",
                 "download_url": "https://download.deepseek.com/dsh-desk/bin/DSH-1.2.0.exe",
                 "detail": "win-x64/stable 版本 1.1.0 → 1.2.0",
                 "release_date": "2026-12-02T09:00:00Z"},
                {"kind": "desktop_release", "platform": "win-x64", "version": "1.2.0",
                 "download_url": "https://download.deepseek.com/dsh-desk/bin/DSH-nightly.exe",
                 "detail": "win-x64/nightly 版本 1.1.0 → 1.2.0"},
                {"kind": "desktop_release", "platform": "mac-arm64", "version": "1.2.0",
                 "download_url": "https://download.deepseek.com/dsh-desk/bin/DSH-1.2.0-arm64.dmg",
                 "detail": "mac-arm64/stable 版本 1.1.0 → 1.2.0"}], {
                "version": "1.2.0",
                "desktop_channels": ["stable", "nightly", "mac-arm64:stable"],
                "desktop_files": {
                    "stable": {"url": "https://download.deepseek.com/dsh-desk/bin/DSH-1.2.0.exe",
                               "version": "1.2.0"},
                    "nightly": {"url": "https://download.deepseek.com/dsh-desk/bin/DSH-nightly.exe",
                                "version": "1.2.0"},
                    "mac-arm64:stable": {
                        "url": "https://download.deepseek.com/dsh-desk/bin/DSH-1.2.0-arm64.dmg",
                        "version": "1.2.0"},
                },
                "desktop_release_dates": {"stable": "2026-12-02T09:00:00Z"},
                "release_note": {},
            }),
            ("explicit_channel", [
                {"kind": "desktop_release", "platform": "win-x64", "channel": "nightly",
                 "version": "1.3.0", "download_url": "https://download.deepseek.com/x.exe",
                 "detail": "格式变了也不影响显式字段",
                 "release_note": {"blocks": [
                     {"type": "heading", "text": "更新"},
                     {"type": "bullet", "text": "新增 A"},
                     {"type": "bullet", "text": "  "}]}}], {
                "version": "1.3.0",
                "desktop_channels": ["nightly"],
                "desktop_files": {"nightly": {
                    "url": "https://download.deepseek.com/x.exe", "version": "1.3.0"}},
                "desktop_release_dates": {},
                "release_note": {"blocks": [
                    {"type": "heading", "text": "更新"},
                    {"type": "bullet", "text": "新增 A"}]},
            }),
        )
        for name, signals, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(
                    publish.build_structured(signals, kind="desktop_release"), expected)

    def test_release_carries_tag_and_official_notes(self):
        """D1：有官方日志就带上；没有就只留 tag 当「后补说明」的回填锚点。"""
        cases = (
            ("with_body", [{"kind": "release", "tag": "dsh-v0.3.0",
                            "detail": "新版本 dsh-v0.3.0",
                            "release_note": {"blocks": [
                                {"type": "heading", "text": "新功能"},
                                {"type": "bullet", "text": "支持更长的上下文"},
                            ]}}], {
                "tag": "dsh-v0.3.0",
                "release_note": {"blocks": [
                    {"type": "heading", "text": "新功能"},
                    {"type": "bullet", "text": "支持更长的上下文"},
                ]},
            }, ()),
            ("without_body",
             [{"kind": "release", "tag": "dsh-v0.3.0", "detail": "新版本 dsh-v0.3.0"}],
             {"tag": "dsh-v0.3.0"}, ("release_note",)),
        )
        for name, signals, expected, absent in cases:
            with self.subTest(case=name):
                structured = publish.build_structured(signals, kind="release")
                self.assertEqual(structured, expected)
                for key in absent:
                    self.assertNotIn(key, structured)

    def test_release_note_is_capped_in_blocks_and_chars(self):
        """更新日志和 AI 正文共用 payload 的 60,000 上限：块数与字数都要限死。"""
        blocks = [{"type": "bullet", "text": "第 %d 条" % index} for index in range(150)]
        structured = publish.build_structured(
            [{"kind": "release", "tag": "dsh-v0.3.0",
              "release_note": {"blocks": blocks}}], kind="release")
        self.assertEqual(len(structured["release_note"]["blocks"]),
                         publish.MAX_RELEASE_NOTE_BLOCKS)
        self.assertLessEqual(publish.MAX_RELEASE_NOTE_BLOCKS, 100)

        long_block = publish.build_structured(
            [{"kind": "release", "tag": "dsh-v0.3.0",
              "release_note": {"blocks": [{"type": "paragraph", "text": "长" * 2000}]}}],
            kind="release")
        text = long_block["release_note"]["blocks"][0]["text"]
        self.assertEqual(len(text), publish.MAX_RELEASE_NOTE_CHARS)

        many = [{"type": "paragraph", "text": "长" * publish.MAX_RELEASE_NOTE_CHARS}
                for _ in range(100)]
        capped = publish.build_structured(
            [{"kind": "release", "tag": "dsh-v0.3.0",
              "release_note": {"blocks": many}}], kind="release")
        total = sum(len(block["text"]) for block in capped["release_note"]["blocks"])
        self.assertLessEqual(total, publish.MAX_RELEASE_NOTE_TOTAL_CHARS)
        self.assertLess(len(capped["release_note"]["blocks"]),
                        publish.MAX_RELEASE_NOTE_BLOCKS)

        # 同一轮多个 tag 时总字数要跨信号一起算，否则多份日志叠加同样能顶穿 payload。
        merged = publish.build_structured([
            {"kind": "release", "tag": "dsh-v0.3.0",
             "release_note": {"blocks": many}},
            {"kind": "release", "tag": "dsh-v0.3.1",
             "release_note": {"blocks": many}},
        ], kind="release")
        self.assertEqual(merged["tag"], "dsh-v0.3.0")
        merged_total = sum(len(block["text"]) for block in merged["release_note"]["blocks"])
        self.assertLessEqual(merged_total, publish.MAX_RELEASE_NOTE_TOTAL_CHARS)

    def test_unsupported_kind_or_signals_return_empty_object(self):
        """站点不认识的 kind / 空或非法信号：不造结构。"""
        cases = [
            ("kind:" + kind, [{"kind": "page_text", "detail": "变化"}], kind)
            for kind in ("page", "asset", "banner", "npm", "commits", "fingerprint",
                         "catalog", "model_versions", "page_text", "")
        ]
        cases += [
            ("empty_app", [], "app_version"),
            ("empty_desktop", [], "desktop_release"),
            ("invalid_signals", ["不是字典", {"kind": "page_text"}], "app_version"),
            # 签名要求 list；传别的类型不炸，也不硬造字段。
            ("non_list_signals", "bad", "desktop_release"),
            # 没有 tag 就既不能回填、也说不清版本：宁可不给站点造结构。
            ("test_release_without_tag_returns_empty_object",
             [{"kind": "release", "detail": "新版本"}], "release"),
        ]
        for name, signals, kind in cases:
            with self.subTest(case=name):
                self.assertEqual(publish.build_structured(signals, kind=kind), {})

    def test_task_and_site_kind_names_are_accepted(self):
        """run.py 的 _event_row 里拿到的是 task["compare"]；传站点 kind 也能用。"""
        # 先把规范名的结果写死，断死「别名 = 规范真输出」，不能被空结构骗过。
        signals = [{"kind": "app_version", "platform": "ios", "version": "2.1.0"}]
        app_expected = {"platform": "ios", "version": "2.1.0",
                        "sources": [{"label": "iOS", "version": "2.1.0",
                                     "url": config.APP_IOS_URL}], "notes": []}
        self.assertEqual(publish.build_structured(signals, kind="app_version"), app_expected)
        for kind in ("app", "app_release"):
            with self.subTest(kind=kind):
                self.assertEqual(publish.build_structured(signals, kind=kind), app_expected)
        desktop = [{"kind": "desktop_release", "platform": "win-x64",
                    "version": "1.2.0", "detail": "win-x64/stable 版本 1.1 → 1.2"}]
        desktop_expected = {"version": "1.2.0", "desktop_channels": ["stable"],
                            "desktop_files": {"stable": {"url": "",
                                                           "version": "1.2.0"}},
                            "desktop_release_dates": {}, "release_note": {}}
        self.assertEqual(publish.build_structured(desktop, kind="desktop_release"),
                         desktop_expected)
        for kind in ("desktop", "dsh_release"):
            with self.subTest(kind=kind):
                self.assertEqual(publish.build_structured(desktop, kind=kind), desktop_expected)


class PublishDbCase(unittest.TestCase):
    """发布相关用例的公共夹具：独立临时库 + 假重试延迟 + 干净的 ingest 环境。"""

    def setUp(self):
        self.dir = TMP_ROOT / uuid.uuid4().hex
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db = store.open_db(self.dir / "test.db")
        self.enterContext(mock.patch.object(publish, "RETRY_DELAYS", (0, 0)))
        self.enterContext(mock.patch.dict(os.environ, {
            "INGEST_TOKEN": TEST_TOKEN,
            "INGEST_URL": "",
            "INGEST_ALLOWED_HOST": "",
        }, clear=False))

    def tearDown(self):
        try:
            self.db.close()
        finally:
            shutil.rmtree(self.dir, ignore_errors=True)


class PublishEventTests(PublishDbCase):
    EVENT_ID = "docs:job-42"

    def add_event(self, analysis: dict | None = None, **overrides) -> dict:
        event = make_event(**overrides)
        store.upsert_event(self.db, event)
        if analysis is not None:
            answer = analysis
            store.set_analysis(
                self.db, self.EVENT_ID, answer, int(answer["level"]),
                regraded=bool(answer.get("regraded")),
            )
        return event

    def run_publish(self, post, *, dry_run: bool = False) -> bool:
        return publish.publish_event(
            self.db, self.EVENT_ID, post=post, dry_run=dry_run)

    def run_logged(self, post, level: str = "INFO", *, env=None,
                   dry_run: bool = False) -> tuple[bool, str]:
        """跑一轮发布并把日志收成一段文本；env 只在本轮生效。"""
        with mock.patch.dict(os.environ, env or {}):
            with self.assertLogs("pipeline.publish", level=level) as logs:
                ok = self.run_publish(post, dry_run=dry_run)
        return ok, "\n".join(logs.output)

    def test_unjudged_event_is_never_published(self):
        """门禁看的是 judged_at，不是 analysis_json 是否存在（D5）。"""
        cases = (
            # 没判读：连 analysis_json 都没有。
            ("no_analysis", False),
            # 有心写进去的 analysis_json，但 judged_at 仍为空：一样拦。
            ("analysis_json_only", True),
        )
        for name, with_analysis_json in cases:
            with self.subTest(case=name):
                self.add_event(analysis=None)
                if with_analysis_json:
                    self.db.execute(
                        "UPDATE events SET analysis_json = ? WHERE id = ?",
                        (json.dumps(make_analysis(), ensure_ascii=False), self.EVENT_ID),
                    )
                    self.db.commit()
                post = FakePost([ok_response()] if with_analysis_json else [])
                ok, output = self.run_logged(post, "ERROR")
                self.assertFalse(ok)
                self.assertEqual(post.calls, [])
                if not with_analysis_json:
                    self.assertEqual(
                        store.get_event(self.db, self.EVENT_ID)["published"], 0)
                self.assertIn("judged_at", output)

    def test_missing_event_returns_false_without_request(self):
        post = FakePost([ok_response()])
        with self.assertLogs("pipeline.publish", level="ERROR") as logs:
            ok = publish.publish_event(self.db, "nope", post=post)
        self.assertFalse(ok)
        self.assertEqual(post.calls, [])
        self.assertIn("不存在", "\n".join(logs.output))

    def test_success_marks_published_and_sends_one_event(self):
        self.add_event(make_analysis())
        post = FakePost([ok_response()])
        ok, output = self.run_logged(post)
        self.assertTrue(ok)
        self.assertEqual(len(post.calls), 1)
        self.assertEqual(store.get_event(self.db, self.EVENT_ID)["published"], 1)
        call = post.calls[0]
        self.assertEqual(call["url"], publish.DEFAULT_INGEST_URL)
        self.assertEqual(call["headers"]["Authorization"], "Bearer " + TEST_TOKEN)
        body = json.loads(call["body"])
        self.assertEqual([event["id"] for event in body["events"]], [self.EVENT_ID])
        self.assertIn("发布成功", output)

    def test_publish_receipt_does_not_mark_a_newly_merged_revision(self):
        self.add_event(make_analysis())
        calls = []

        def post(url, headers, body):
            calls.append({"url": url, "headers": dict(headers), "body": body})
            if len(calls) == 1:
                store.merge_event_round(
                    self.db,
                    self.EVENT_ID,
                    changes_json=json.dumps([{"page": PRICING, "bullets": ["新变化"]}]),
                    evidence_json=json.dumps({"round": "new"}),
                    signal_count=2,
                    judge_input=json.dumps({"rev": "new-rev"}),
                )
            return ok_response()

        with self.assertLogs("pipeline.publish", level="WARNING") as logs:
            self.assertTrue(self.run_publish(post))

        pending = store.get_event(self.db, self.EVENT_ID)
        self.assertIsNone(pending["judged_at"])
        self.assertEqual(pending["published"], 0)
        self.assertIn("旧版本已上站", "\n".join(logs.output))
        self.assertEqual(store.state_get(
            self.db, store.PUBLISH_ATTEMPTS_PREFIX + self.EVENT_ID, ""), "")

        store.set_analysis(self.db, self.EVENT_ID, make_analysis(
            summary_points=["新修订已判读"]), 3)
        self.assertTrue(self.run_publish(post), "重判后的新修订应可再次上站")
        self.assertEqual(store.get_event(self.db, self.EVENT_ID)["published"], 1)
        self.assertEqual(len(calls), 2)
        second = json.loads(calls[1]["body"])["events"][0]
        self.assertEqual(second["title"], "新修订已判读")

    def test_event_changes_json_is_sent_as_diff(self):
        changes = publish.build_signal_changes([
            {"kind": "page_text", "page": PRICING,
             "before": "旧价格 1 元", "after": "新价格 2 元"},
        ], level=3)
        self.add_event(make_analysis(),
                       changes_json=json.dumps(changes, ensure_ascii=False))
        post = FakePost([ok_response()])
        self.assertTrue(self.run_publish(post))
        body = json.loads(post.calls[0]["body"])["events"][0]
        self.assertIn("-旧价格 1 元", body["changes_detail"][0]["diff"])
        self.assertTrue(body["payload"]["changes"][0]["has_diff"])

    def test_desktop_structured_json_reaches_site_payload(self):
        """D32：桌面端结构化字段（通道 / 下载地址 / 发布时间）要原样出现在站点 payload 里。"""
        self.assert_site_payload(
            [{"kind": "desktop_release", "platform": "win-x64", "version": "1.2.0",
              "download_url": "https://download.deepseek.com/dsh-desk/bin/DSH-1.2.0.exe",
              "detail": "win-x64/stable 版本 1.1.0 → 1.2.0",
              "release_date": "2026-12-02T09:00:00Z"}],
            "desktop_release", {"source": "harness", "kind": "desktop"},
            {"kind": "dsh_release", "payload.version": "1.2.0",
             "payload.desktop_channels": ["stable"],
             "payload.desktop_files.stable.url":
                 "https://download.deepseek.com/dsh-desk/bin/DSH-1.2.0.exe",
             "payload.desktop_release_dates": {"stable": "2026-12-02T09:00:00Z"}})

    def test_app_structured_json_reaches_site_payload(self):
        """D31：App 商店结构化字段（平台 / 版本 / 来源标签）要原样出现在站点 payload 里。"""
        self.assert_site_payload(
            [{"kind": "app_version", "platform": "ios", "version": "2.1.0"}],
            "app_version", {"source": "app", "kind": "app"},
            {"kind": "app_release", "payload.platform": "ios",
             "payload.version": "2.1.0", "payload.sources.0.label": "iOS"})

    def assert_site_payload(self, signals, structured_kind, overrides, expected) -> None:
        """跑一轮发布，按路径核对站点真正读到的事件字段。"""
        structured = publish.build_structured(signals, kind=structured_kind)
        self.add_event(make_analysis(), **overrides, structured_json=json.dumps(
            structured, ensure_ascii=False))
        post = FakePost([ok_response()])
        self.assertTrue(self.run_publish(post))
        body = json.loads(post.calls[0]["body"])["events"][0]
        for path, value in expected.items():
            with self.subTest(field=path):
                self.assertEqual(dig(body, path), value)

    def test_server_accepted_alias_counts_as_success(self):
        """STEP-05 用 accepted 表述；实际 ingest.js 返回 event_count，两种都认。"""
        self.add_event(make_analysis())
        post = FakePost([(200, json.dumps({"ok": True, "accepted": 1}))])
        self.assertTrue(self.run_publish(post))
        self.assertEqual(store.get_event(self.db, self.EVENT_ID)["published"], 1)

    def test_4xx_is_not_retried_and_not_marked(self):
        self.add_event(make_analysis())
        post = FakePost([(400, '{"ok": false, "error": "invalid slug"}')])
        ok, output = self.run_logged(post, "ERROR")
        self.assertFalse(ok)
        self.assertEqual(len(post.calls), 1)
        self.assertEqual(store.get_event(self.db, self.EVENT_ID)["published"], 0)
        self.assertIn(self.EVENT_ID, output)
        self.assertIn("HTTP 400", output)
        self.assertIn("尝试 1 次", output)

    def test_429_is_retried_and_succeeds(self):
        """429 是站点限流，不是内容失败：按 Retry-After 等窗口重置后重试。"""
        self.add_event(make_analysis())
        post = FakePost([(429, "Too Many Requests", "0"), ok_response()])
        ok, _output = self.run_logged(post)
        self.assertTrue(ok)
        self.assertEqual(len(post.calls), 2)
        self.assertEqual(store.get_event(self.db, self.EVENT_ID)["published"], 1)

    def test_413_is_not_retried(self):
        """413 是 payload 超过站点 4MB 上限，重试也不会变小。"""
        self.add_event(make_analysis())
        post = FakePost([(413, "payload too large")])
        ok, output = self.run_logged(post, "ERROR")
        self.assertFalse(ok)
        self.assertEqual(len(post.calls), 1)
        self.assertIn("HTTP 413", output)

    def test_retryable_failure_is_retried_then_succeeds(self):
        """5xx 与网络错误同属可重试失败：第二次成功就标记 published。"""
        cases = (
            # 第三种元素是期望日志片段；None 表示该路径不该有任何重试日志要断言。
            ("http_5xx", [(503, "temporarily unavailable"), ok_response()], "尝试 2 次"),
            ("network_error", [TimeoutError("timed out"), ok_response()], None),
        )
        for name, outcomes, log_fragment in cases:
            with self.subTest(case=name):
                self.add_event(make_analysis())
                # 每个 case 独立从「未发布」开始，避免上一个 case 的状态串味。
                self.db.execute(
                    "UPDATE events SET published = 0 WHERE id = ?", (self.EVENT_ID,))
                self.db.commit()
                post = FakePost(outcomes)
                ok, output = self.run_logged(post)
                if log_fragment is not None:
                    self.assertIn(log_fragment, output)
                self.assertTrue(ok)
                self.assertEqual(len(post.calls), 2)
                self.assertEqual(
                    store.get_event(self.db, self.EVENT_ID)["published"], 1)

    def test_retry_exhaustion_returns_false(self):
        self.add_event(make_analysis())
        post = FakePost([(500, "boom")])
        ok, output = self.run_logged(post, "ERROR")
        self.assertFalse(ok)
        self.assertEqual(len(post.calls), publish.MAX_ATTEMPTS)
        self.assertEqual(store.get_event(self.db, self.EVENT_ID)["published"], 0)
        self.assertIn("尝试 3 次", output)
        self.assertIn(self.EVENT_ID, output)

    def test_2xx_without_accepted_events_is_a_failure(self):
        """服务端 2xx 但没确认接收（0 条 / 非 JSON / ok:false）都要当失败，且不重试。"""
        cases = (
            ("zero_accepted", (200, json.dumps({
                "ok": True, "event_count": 0, "rejected_count": 1,
                "rejected": [{"reason": "invalid changed_ts"}]})),
             "invalid changed_ts"),
            ("invalid_json", (200, "not json"), "不是合法 JSON"),
            # 服务端明说 ok:false 是拒收，不能当已接收：否则事件再也不会重发（D30 漏报）。
            ("ok_false", (200, '{"ok": false, "accepted": 0}'), None),
        )
        for name, outcome, log_fragment in cases:
            with self.subTest(case=name):
                self.add_event(make_analysis())
                self.db.execute(
                    "UPDATE events SET published = 0 WHERE id = ?", (self.EVENT_ID,))
                self.db.commit()
                post = FakePost([outcome])
                ok, output = self.run_logged(post, "ERROR")
                self.assertFalse(ok)
                self.assertEqual(len(post.calls), 1)
                self.assertEqual(
                    store.get_event(self.db, self.EVENT_ID)["published"], 0)
                if log_fragment:
                    self.assertIn(log_fragment, output)

    def test_preflight_refusals_send_no_request(self):
        """发请求前的本地判定：token / 地址 / payload / dry-run 一个请求都不许发出去。"""
        # 每行：名称 / 环境覆盖 / 判读覆盖 / dry-run / 期望成功 / 日志必含。
        cases = (
            # 没有 token 就不发请求，且日志点名 INGEST_TOKEN（不能只说「鉴权失败」）。
            ("test_missing_token_sends_no_request", {"INGEST_TOKEN": ""}, {}, False,
             False, ("INGEST_TOKEN",)),
            # 非 https 的 ingest 地址一律拒绝，否则 token 会明文外发。
            ("test_non_https_ingest_url_sends_no_request",
             {"INGEST_URL": "http://example.test/internal/ingest"}, {}, False,
             False, ("https",)),
            # payload 不合法在本地就拦下，绝不把坏事件发上站。
            ("test_invalid_payload_is_rejected_before_any_request", {},
             {"summary_points": []}, False, False, ("summary_points",)),
            # dry-run 只演练：不需要 token、不发请求，但要把正文打进日志。
            ("test_dry_run_sends_nothing_and_does_not_need_token", {"INGEST_TOKEN": ""},
             {}, True, True, ("dry-run", "输入价格从每百万 1 元上调到 2 元")),
        )
        for name, env, analysis_overrides, dry_run, expected_ok, fragments in cases:
            with self.subTest(case=name):
                self.add_event(make_analysis(**analysis_overrides))
                post = FakePost([ok_response()])
                ok, output = self.run_logged(
                    post, "INFO" if expected_ok else "ERROR", env=env, dry_run=dry_run)
                self.assertEqual(ok, expected_ok)
                self.assertEqual(post.calls, [])
                self.assertEqual(store.get_event(self.db, self.EVENT_ID)["published"], 0)
                for fragment in fragments:
                    self.assertIn(fragment, output)

    def test_token_never_appears_in_failure_logs(self):
        self.add_event(make_analysis())
        token = "super-secret-token-xyz"
        post = FakePost([RuntimeError(f"boom {token}")])
        ok, output = self.run_logged(post, "ERROR", env={"INGEST_TOKEN": token})
        self.assertFalse(ok)
        self.assertNotIn(token, output)
        self.assertIn("[REDACTED]", output)


class HeartbeatTests(PublishDbCase):
    """第 4 条：每轮心跳把来源状态与模型目录快照推给站点，events 为空。"""

    def _seed(self) -> None:
        store.set_source_status(self.db, "docs", "ok",
                                detail={"complete": True,
                                        "task_statuses": {"docs.pages": "ok"}})
        store.set_source_status(self.db, "chat", "error", error="HTTP 500")
        store.upsert_event(self.db, {
            "id": "docs:job-42", "source": "docs", "kind": "page_text",
            "level": 2, "title": "标题", "summary": "摘要",
        })
        catalog = compare.Baseline("fingerprint.catalog", self.dir)
        catalog.put("models", ["deepseek-chat", "deepseek-reasoner"])
        catalog.meta["first_seen"] = {"deepseek-chat": "2026-12-01T00:00:00+08:00"}
        catalog.save()
        fp = compare.Baseline("fingerprint.fp", self.dir)
        fp.put("probes", {"deepseek-chat": "fp_abc123"})
        fp.save()
        store.state_set(self.db, "last_run:fingerprint.catalog",
                        "2026-12-02T10:00:00+08:00")
        store.state_set(self.db, "last_run:fingerprint.fp",
                        "2026-12-02T09:30:00+08:00")

    def run_heartbeat(self, post, level: str = "INFO", *, env=None):
        """跑一轮心跳，返回 (ok, 请求体, 日志文本)。"""
        with mock.patch.dict(os.environ, env or {}):
            with self.assertLogs("pipeline.publish", level=level) as logs:
                ok = publish.publish_heartbeat(self.db, data_dir=self.dir, post=post)
        body = json.loads(post.calls[0]["body"]) if post.calls else None
        return ok, body, "\n".join(logs.output)

    def test_heartbeat_carries_statuses_and_models_snapshot(self) -> None:
        self._seed()
        post = FakePost([(200, '{"ok": true, "event_count": 0}')])
        ok, body, _ = self.run_heartbeat(post)

        self.assertTrue(ok)
        self.assertEqual(len(post.calls), 1)
        self.assertEqual(body["events"], [])
        statuses = {item["source"]: item for item in body["statuses"]}
        self.assertEqual(set(statuses), {
            "docs", "chat", "platform", "harness", "app", "fingerprint"})
        self.assertEqual(statuses["docs"]["status"], "ok")
        self.assertEqual(statuses["chat"]["status"], "error")
        self.assertEqual(statuses["chat"]["detail"], "HTTP 500")
        self.assertIsNotNone(statuses["docs"]["last_event_ts"])

        snapshot = body["meta"]["models_snapshot"]
        self.assertEqual(snapshot["checked_at"], "2026-12-02T10:00:00+08:00")
        rows = {row["id"]: row for row in snapshot["models"]}
        self.assertEqual(rows["deepseek-chat"]["fingerprint"], "fp_abc123")
        self.assertEqual(rows["deepseek-chat"]["first_seen"],
                         "2026-12-01T00:00:00+08:00")
        self.assertTrue(rows["deepseek-chat"]["in_catalog"])
        self.assertTrue(rows["deepseek-reasoner"]["in_catalog"])

        # D30：状态页的采集与推送计数也必须随心跳刷新，不能只带模型快照。
        self.assertEqual(body["meta"]["event_count"], 1)
        self.assertEqual(body["meta"]["pushed_count"], 0)
        self.assertEqual(body["meta"]["backlog_count"], 1)
        self.assertEqual(body["meta"]["source_counts"], {"docs": 1})

    def test_heartbeat_without_catalog_omits_snapshot(self) -> None:
        ok, body, _ = self.run_heartbeat(
            FakePost([(200, '{"ok": true, "event_count": 0}')]))
        self.assertTrue(ok)
        self.assertNotIn("models_snapshot", body["meta"])
        self.assertEqual(len(body["statuses"]), 6)

    def test_heartbeat_failure_is_retried_and_returns_false(self) -> None:
        post = FakePost([(500, "oops")])
        ok, _, output = self.run_heartbeat(post, "ERROR")
        self.assertFalse(ok)
        self.assertEqual(len(post.calls), 3)
        self.assertIn("心跳失败", output)

    def test_heartbeat_without_token_does_not_send(self) -> None:
        post = FakePost([])
        ok, _, output = self.run_heartbeat(post, "ERROR", env={"INGEST_TOKEN": ""})
        self.assertFalse(ok)
        self.assertEqual(post.calls, [])
        self.assertIn("INGEST_TOKEN", output)

    def test_heartbeat_counts_use_indexed_glob_and_grouped_events(self) -> None:
        prefix = store.PUBLISH_ATTEMPTS_PREFIX
        self.assertEqual(publish._state_count(self.db, prefix), 0)
        plan = self.db.execute("EXPLAIN QUERY PLAN SELECT value FROM state WHERE key GLOB ?",
                               (prefix + "*",)).fetchone()[3]
        self.assertIn("SEARCH state USING", plan)
        self.db.executemany("INSERT INTO state VALUES (?, ?)", [
            ("publish_attempts:1", "1"), ("publish_attempts:2", "2"),
            ("publish_attempts:bad", "oops"), ("publish_attempts:neg", "-1"),
            ("publish_attempts_extra:1", "1"), ("publish_dead:1", "1"),
            ("x*:1", "1"), ("x?:1", "1"), ("x[:1", "1"), ("xy:1", "1"),
        ])
        self.assertEqual(publish._state_count(self.db, prefix, minimum=1, maximum=2), 2)
        self.assertEqual(publish._state_count(self.db, prefix), 3)
        for raw_prefix in ("x*:", "x?:", "x[:"):
            with self.subTest(prefix=raw_prefix):
                self.assertEqual(publish._state_count(self.db, raw_prefix), 1)
        today = datetime.now().astimezone().date().isoformat()
        self.db.executemany(
            "INSERT INTO events (id, source, kind, level, created_at, updated_at, published) "
            "VALUES (?, ?, 'page', 1, ?, ?, ?)", [
                ("a1", "a", today + "T00:00:00", today, 0),
                ("a2", "a", today + "T01:00:00", today, 1),
                ("b1", "b", "2000-01-01T00:00:00", "2000-01-01T00:00:00", 1)])
        meta = publish._delivery_meta(self.db)
        self.assertEqual(
            (meta["event_count"], meta["new_event_count"], meta["pushed_count"],
             meta["backlog_count"], meta["source_counts"], meta["rejected_count"],
             meta["dead_letter_count"]), (3, 2, 2, 1, {"a": 2, "b": 1}, 2, 1))


class ParagraphSplitTests(unittest.TestCase):
    """站点按段落渲染，模型写成一整坨时要兜一层。"""

    def test_blank_line_split(self) -> None:
        self.assertEqual(len(publish._split_paragraphs("甲。\n\n乙。\n\n丙。")), 3)

    def test_sentence_fallback(self) -> None:
        text = "第一句。第二句。第三句。第四句。第五句。第六句。"
        self.assertGreaterEqual(len(publish._split_paragraphs(text)), 2)

    def test_short_text_stays_one(self) -> None:
        self.assertEqual(len(publish._split_paragraphs("只有一句话。")), 1)


class MaterialToSiteTests(unittest.TestCase):
    """站点要能看到和模型同一份完整差异。"""

    def _signal(self, material: str = "") -> dict:
        signal = {"kind": "asset_content", "page": "https://x/page",
                  "asset": "https://x/a.js", "detail": "内容变化"}
        if material:
            signal["semantic"] = {"diff_material": {"material": material}}
        return signal

    MATERIAL = (
        "### 脚本 完整差异\n\n"
        "| 项目 | 变化前 | 变化后 |\n|---|---|---|\n| 大小 | 10 | 12 |\n\n"
        "| # | 位置（切分后行号） | 新增 | 删除 | 该处第一行内容 | 所在位置（外层结构） |\n"
        "|---|---|---|---|---|---|\n"
        "| 1 | 第 3–9 行 | +1 | -1 | return 1; | function f() { |\n"
        "| 2 | 第 20–26 行 | +2 | -0 | disabled: o, | (0, e8.jsx)(oT, { |\n\n"
        "差异内容（'-' 是变化前）：\n\n"
        "@@ -1,5 +1,5 @@\n var a = 1;\n-function f() {\n+function g() {\n"
    )

    def test_diff_body_starts_at_hunk(self) -> None:
        body = publish._material_diff_body(self.MATERIAL)
        self.assertTrue(body.startswith("@@ "))
        self.assertNotIn("| 项目 |", body, "表格被塞进了 diff，站点会渲染成一堆竖线")

    def test_diff_body_stops_before_trailing_markdown(self) -> None:
        """材料尾部的「达到上限」提示不是文件内容，不能混进左右对照。"""
        material = self.MATERIAL + "\n> 材料达到长度上限（400000 字符），后面的差异没有展开。\n"
        body = publish._material_diff_body(material)
        self.assertNotIn("材料达到长度上限", body)
        self.assertTrue(body.endswith("+function g() {"))

    def test_index_note_lists_positions(self) -> None:
        note = publish._material_index_note(self.MATERIAL)
        self.assertIn("第 3–9 行", note)
        self.assertIn("disabled: o,", note)
        self.assertIn("切分后的文件", note, "没说明行号口径，用户会以为能去线上按行号找")

    def test_signal_diff_prefers_material(self) -> None:
        """有材料就用材料，不能再拿 before/after 重新拼一份 n=3 的。"""
        signal = self._signal(self.MATERIAL)
        signal["before"] = "old"
        signal["after"] = "new"
        diff = publish._signal_diff(signal)
        self.assertIn("@@ -1,5 +1,5 @@", diff)
        self.assertNotIn("-old", diff)

    def test_signal_diff_falls_back_without_material(self) -> None:
        signal = self._signal("")
        signal["before"] = "a\nb"
        signal["after"] = "a\nc"
        diff = publish._signal_diff(signal)
        self.assertIn("-b", diff)
        self.assertIn("+c", diff)

    def test_renumbered_asset_groups_are_merged(self) -> None:
        """换编号的资源并成一组：读者不会把「移除旧文件 / 新增新文件」当成两件事。"""
        old = "https://fe-static.deepseek.com/platform/static/7767.ab3cd6dc8d.js"
        new = "https://fe-static.deepseek.com/platform/static/3995.a7cdce206c.js"
        groups = publish.build_signal_changes([
            {"kind": "asset_url", "asset": old, "detail": "前端资源不再被页面引用"},
            {"kind": "asset_url", "asset": new, "detail": "新增前端资源"},
            {"kind": "frontend_visible", "asset": new, "renamed_from": old,
             "detail": "前端包用户可见文案变化：新增 1 条、移除 0 条"},
        ], level=3)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["page"], new)
        self.assertIn("换编号", groups[0]["bullets"][0])
        self.assertIn("7767", groups[0]["bullets"][0])

    def test_change_group_carries_material(self) -> None:
        groups = publish.build_signal_changes([self._signal(self.MATERIAL)], level=3)
        self.assertEqual(len(groups), 1)
        self.assertIn("@@ ", groups[0]["diff"])
        self.assertIn("变化位置", groups[0]["note"])

    def test_page_body_budget_keeps_summaries_and_directory(self):
        groups = [{"page": f"https://example.test/{i}", "bullets": ["摘要"],
                   "diff": "😀" * 20_000} for i in range(60)]
        payload = publish.build_payload(make_event(), make_analysis(), changes=groups)
        self.assertLessEqual(len(publish._event_body(payload)), 4_000_000)
        self.assertEqual(len(payload["changes_detail"]), 60)
        self.assertTrue(payload["changes_detail"][0]["diff"])
        self.assertFalse(payload["changes_detail"][-1]["diff"])
        self.assertIn("超过站点单条事件 4 MB 上限", payload["changes_detail"][-1]["note"])
        self.assertNotIn("note", payload["changes_detail"][0])
        for detail, entry in zip(payload["changes_detail"], payload["payload"]["changes"], strict=True):
            self.assertEqual(detail["bullets"], ["摘要"])
            self.assertNotIn("diff", entry)
            self.assertEqual(entry["diff_bytes"], len(detail["diff"].encode()))
            self.assertEqual(entry["has_diff"], bool(detail["diff"]))
            self.assertEqual(entry.get("note", ""), detail.get("note", ""))

    def test_omission_notes_cannot_push_directory_over_character_limit(self):
        groups = [{"page": f"https://example.test/{i}", "bullets": ["😀" * 500] * 2,
                   "note": "", "diff": "😀" * 20_000} for i in range(48)]
        initial = publish.build_payload(make_event(), make_analysis(), changes=groups)
        available = publish.MAX_PAYLOAD_CHARS - publish._json_chars(initial["payload"])
        size, extra = divmod(available, len(groups))
        for index, group in enumerate(groups):
            group["note"] = "注" * (size + (index < extra))
        payload = publish.build_payload(make_event(), make_analysis(), changes=groups)
        block = payload["payload"]
        self.assertEqual(publish._json_chars(block), publish.MAX_PAYLOAD_CHARS)
        body = publish._event_body(payload)
        event = json.loads(body)["events"][0]
        self.assertLessEqual(len(body), publish.MAX_INGEST_BYTES)
        self.assertLessEqual(publish._json_chars(event["payload"]), publish.MAX_PAYLOAD_CHARS)
        self.assertIn("analysis", event["payload"])
        self.assertEqual(len(event["changes_detail"]), len(groups))
        self.assertTrue(all(row["diff"] for row in event["changes_detail"][:-1]))
        self.assertIn("已省略", event["changes_detail"][-1]["note"])

    def test_fill_change_diffs_from_evidence_restores_page_diff(self) -> None:
        page = "https://api-docs.deepseek.com/zh-cn/api/search/"
        changes = [{
            "page": page, "level": 3, "is_asset": False, "is_error": False, "noise": False,
            "bullets": ["页面外壳"], "asset_urls": [], "note": "", "diff": "",
        }]
        signals = [{
            "kind": "file_change", "action": "change", "path": "page.html",
            "page": page, "asset": page, "before_sha": "a", "after_sha": "b",
        }]
        with (
            mock.patch.object(judge_material, "files_root", return_value=Path("round")),
            mock.patch.object(
                publish, "_verified_page",
                side_effect=["<p>limit <code>128</code></p>", "<p>limit <code>10000</code></p>"],
            ),
        ):
            out = publish.fill_change_diffs_from_evidence(
                changes,
                refs={"source": "docs", "task": "docs.pages",
                      "base_version": "old", "round": "new"},
                signals=signals,
            )
        self.assertIs(out, changes)
        self.assertIn("-<p>limit <code>128</code></p>", out[0]["diff"])
        self.assertIn("+<p>limit <code>10000</code></p>", out[0]["diff"])


if __name__ == "__main__":
    unittest.main()
