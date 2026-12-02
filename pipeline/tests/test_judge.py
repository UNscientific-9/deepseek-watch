"""pipeline.judge 自测：证据包完整 -> 切片守恒 -> 固定 JSON -> 多片合并。

这些用例保护的是 D0 两条最高原则在 AI 入口处不被破坏：
  - 交给 AI 的 signals 一条都不能少，文本截断 / 切片必须留痕；
  - AI 输出缺字段、类型不对、坏 JSON 一律打回，不补默认值；
  - 多片回答按固定策略合并，任何一片失败都让整条事件失败。
"""

from __future__ import annotations

import http.server
import json
import os
import socket
import sys
import threading
import time
import unittest
from unittest import mock

from pipeline import compare, config, judge

PRICING = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"


def page_signal(*, page: str = PRICING, before: str = "输入价格 1 元/百万 tokens",
                after: str = "输入价格 2 元/百万 tokens", **extra) -> dict:
    signal = {
        "kind": "page_text",
        "page": page,
        "before": before,
        "after": after,
        "added_lines": [after],
        "removed_lines": [before],
        "text_changed_chars": 4,
    }
    signal.update(extra)
    return signal


def make_outcome(signals: list[dict], *, complete: bool = True,
                 task_id: str = "docs.pages", source: str = "docs") -> dict:
    return {
        "task_id": task_id,
        "source": source,
        "complete": complete,
        "signals": signals,
    }


def make_decision(level: int = 3) -> dict:
    return {"level": level, "reasons": ["关键页面正文变化"], "by_level": {level: 1}}


def multi_page_package(count: int = 6) -> dict:
    signals = [
        page_signal(
            page=f"https://api-docs.deepseek.com/quick_start/pricing?p={index}",
            before="旧" + "甲" * 200,
            after="新" + "乙" * 200,
            detail=f"MARKER-{index}",
        )
        for index in range(count)
    ]
    return judge.build_package(make_outcome(signals), make_decision(3))


def plan_with_limit(package: dict, limit: int) -> list[dict]:
    with mock.patch.object(judge, "PACKAGE_MAX_CHARS", limit):
        return judge.plan_batches(package)


def make_answer(**overrides) -> dict:
    answer = {
        "level": 3,
        "summary_points": ["输入价格从每百万 1 元上调到 2 元"],
        "analysis": {"sections": [{"title": "价格", "text": "输入价格发生上调。"}]},
        "impact": "调用成本上升",
        "advice": "按新价格重新评估预算",
        "evidence": [{
            "claim": "输入价格上调",
            "quote": "输入价格 2 元/百万 tokens",
            "locator": "signal:0 page:https://example.test 第 1 行",
        }],
        "no_change_check": {
            "answer": "本轮有变化，价格页新增了新的输入价格。",
            "basis": ["signal:0 page:https://example.test 第 1 行"],
        },
        "major_topic": {"hit": True, "kind": "价格", "why": "涉及计费价格"},
    }
    answer.update(overrides)
    return answer


class BuildPackageTests(unittest.TestCase):
    def test_keeps_all_signals_without_dropping_any(self):
        signals = [
            page_signal(),
            {"kind": "release", "detail": "新版本 v1.2.3"},
            {"kind": "asset_url", "asset": "https://cdn.test/main.abcdef12.js",
             "action": "rename", "content_verified": True},
            {"kind": "fingerprint_change", "before": "fp_a", "after": "fp_b",
             "detail": "指纹变化"},
            {"kind": "app_version", "detail": "iOS → 1.2.3", "platform": "ios",
             "version": "1.2.3"},
        ]
        package = judge.build_package(make_outcome(signals), make_decision(3))

        self.assertEqual(package["signals"], signals)
        self.assertEqual(package["task_id"], "docs.pages")
        self.assertEqual(package["source"], "docs")
        self.assertTrue(package["complete"])
        self.assertEqual(package["rule"], make_decision(3))

    def test_incomplete_cycle_is_passed_through(self):
        package = judge.build_package(
            make_outcome([page_signal()], complete=False), make_decision(2))
        self.assertFalse(package["complete"])

    def test_incomplete_results_and_notes_are_included(self):
        outcome = make_outcome([page_signal()], complete=False)
        outcome["results"] = [
            {"key": PRICING, "status": "fetch_failed", "detail": "抓取超时"},
            {"key": "ok", "status": "unchanged", "detail": ""},
        ]
        outcome["notes"] = ["预算用完，下一轮续跑"]
        package = judge.build_package(outcome, make_decision(2))

        self.assertEqual(package["incomplete"], [{
            "key": PRICING, "status": "fetch_failed", "detail": "抓取超时"}])
        self.assertEqual(package["notes"], ["预算用完，下一轮续跑"])

    def test_texts_give_full_and_line_level_locators(self):
        before = "旧价 1 元\n旧行二"
        after = "新价 2 元\n新行二"
        package = judge.build_package(
            make_outcome([page_signal(before=before, after=after)]), make_decision(3))
        texts = package["texts"]

        full = f"signal:0 page:{PRICING}"
        self.assertEqual(texts[full], after)
        self.assertEqual(texts[full + " 旧"], before)
        self.assertEqual(texts[full + " 第 1 行"], "新价 2 元")
        self.assertEqual(texts[full + " 第 2 行"], "新行二")
        self.assertEqual(texts[full + " 旧 第 1 行"], "旧价 1 元")
        self.assertEqual(texts[full + " 旧 第 2 行"], "旧行二")

    def test_texts_include_frontend_visible_strings(self):
        signal = {
            "kind": "frontend_visible",
            "asset": "https://chat.deepseek.com/main.abcdef12.js",
            "detail": "用户可见文案变化",
            "added": ["新的中文文案", "第二句新文案"],
            "removed": ["旧的中文文案"],
        }
        package = judge.build_package(make_outcome([signal]), make_decision(2))
        values = list(package["texts"].values())

        self.assertIn("新的中文文案", values)
        self.assertIn("第二句新文案", values)
        self.assertIn("旧的中文文案", values)
        self.assertIn("用户可见文案变化", values)

    def test_texts_include_detail_for_non_page_signals(self):
        signal = {"kind": "release", "detail": "npm latest → 1.2.3"}
        package = judge.build_package(make_outcome([signal]), make_decision(3))
        self.assertIn("npm latest → 1.2.3", package["texts"].values())

    def test_long_text_is_truncated_without_losing_entries(self):
        before = "旧" + "甲" * 30
        after = "新" + "乙" * 30
        outcome = make_outcome([page_signal(before=before, after=after)])
        full_package = judge.build_package(outcome, make_decision(3))

        with mock.patch.object(judge, "TEXT_ENTRY_MAX_CHARS", 10):
            truncated_package = judge.build_package(outcome, make_decision(3))

        # 条目一个不少，只是超长条目的值被截断。
        self.assertEqual(set(full_package["texts"]), set(truncated_package["texts"]))
        self.assertTrue(all(len(value) <= 10 for value in truncated_package["texts"].values()))
        recorded = {item["locator"]: item for item in truncated_package["truncated"]}
        full_locator = f"signal:0 page:{PRICING}"
        self.assertEqual(recorded[full_locator]["original_chars"], len(after))
        self.assertEqual(recorded[full_locator]["kept_chars"], 10)

    def test_visible_changes_and_tech_only_are_derived_from_signals(self):
        package = judge.build_package(
            make_outcome([page_signal()]), make_decision(3))
        self.assertTrue(package["visible_changes"])
        self.assertIn("价格", package["visible_changes"][0])
        self.assertFalse(package["tech_only"])

    def test_verified_pure_rebuild_is_tech_only(self):
        signals = [
            {"kind": "asset_url", "asset": "https://cdn.test/main.abcdef12.js",
             "action": "rename", "content_verified": True},
            {"kind": "page_html", "page": PRICING, "refs_only": True,
             "content_verified": True},
        ]
        package = judge.build_package(make_outcome(signals), make_decision(0))
        self.assertEqual(package["visible_changes"], [])
        self.assertTrue(package["tech_only"])

    def test_asset_content_change_is_not_tech_only(self):
        # 内容真的变了（asset_content）不是纯重建：哪怕没抽到中文，也至少 1 级。
        signal = {"kind": "asset_content", "asset": "https://cdn.test/style.abcdef12.css",
                  "before_sha": "a", "after_sha": "b"}
        package = judge.build_package(make_outcome([signal]), make_decision(1))
        self.assertFalse(package["tech_only"])

    def test_unverified_rebuild_is_not_tech_only(self):
        signal = {"kind": "asset_url", "asset": "https://cdn.test/main.abcdef12.js",
                  "action": "rename", "content_verified": False}
        package = judge.build_package(make_outcome([signal]), make_decision(1))
        self.assertFalse(package["tech_only"])

    def test_added_or_removed_asset_is_not_tech_only(self):
        signal = {"kind": "asset_url", "asset": "https://cdn.test/new.abcdef12.js",
                  "action": "add"}
        package = judge.build_package(make_outcome([signal]), make_decision(1))
        self.assertFalse(package["tech_only"])

    def test_image_or_other_rename_is_not_tech_only(self):
        # compare._verify_rebuild 只核对 script/style；img / other 的
        # content_verified 是空跑出来的，rules 也不给它们 0 级。
        for ref_kind in ("img", "other"):
            with self.subTest(ref_kind=ref_kind):
                signal = {"kind": "asset_url",
                          "asset": "https://cdn.test/banner.abcdef12.png",
                          "action": "rename", "ref_kind": ref_kind,
                          "content_verified": True}
                package = judge.build_package(make_outcome([signal]), make_decision(1))
                self.assertFalse(package["tech_only"])

    def test_parse_failed_page_is_not_tech_only(self):
        signal = {"kind": "page_html", "page": PRICING, "parse_failed": True,
                  "detail": "页面结构可能大改，本次正文抽取失败"}
        package = judge.build_package(make_outcome([signal]), make_decision(2))
        self.assertFalse(package["tech_only"])

    def test_no_signals_is_not_tech_only(self):
        package = judge.build_package(make_outcome([]), make_decision(0))
        self.assertFalse(package["tech_only"])
        self.assertEqual(package["visible_changes"], [])
        self.assertEqual(package["texts"], {})

    def test_accepts_compare_outcome_dataclass(self):
        outcome = compare.Outcome(
            task_id="docs.pages", source="docs", cycle_at="2026-12-02T00:00:00+08:00",
            results=[
                compare.ObjectResult(key=PRICING, status="changed",
                                     signals=[page_signal()]),
                compare.ObjectResult(key="other", status="fetch_failed",
                                     detail="抓取超时"),
            ],
            complete=False)
        package = judge.build_package(outcome, make_decision(3))
        self.assertEqual(package["signals"], [page_signal()])
        self.assertFalse(package["complete"])
        self.assertEqual(package["incomplete"][0]["key"], "other")
        self.assertEqual(package["incomplete"][0]["status"], "fetch_failed")


class PlanBatchesTests(unittest.TestCase):
    def test_small_package_returns_single_element(self):
        package = multi_page_package(1)
        batches = judge.plan_batches(package)
        self.assertEqual(len(batches), 1)
        self.assertIs(batches[0], package)

    def test_token_budget_slices_even_when_chars_are_under_limit(self):
        """只看字符数不够：中文 1 字≈1 token，字符没到上限但 token 可能已经超了。"""
        package = multi_page_package(6)
        self.assertLess(judge._serialized_length(package), judge.PACKAGE_MAX_CHARS)
        with mock.patch.object(judge, "PROMPT_TOKEN_BUDGET", 300):
            # 实现若只按字符判断，这里仍然返回 1 片（等于超上下文不切片）。
            self.assertGreater(len(judge.plan_batches(package)), 1)

    def test_token_estimate_counts_cjk_per_character(self):
        self.assertGreaterEqual(judge.estimate_tokens("中文内容" * 100), 400)
        self.assertLessEqual(judge.estimate_tokens("abcd" * 100), 110)

    def test_slicing_preserves_every_signal_once(self):
        package = multi_page_package(6)
        batches = plan_with_limit(package, 4000)

        self.assertGreater(len(batches), 1)
        pages = [signal["page"] for batch in batches for signal in batch["signals"]]
        self.assertCountEqual(pages, [signal["page"] for signal in package["signals"]])
        self.assertTrue(all(batch["signals"] for batch in batches))
        for batch in batches:
            self.assertLessEqual(
                len(json.dumps(batch, ensure_ascii=False)), 4000)

    def test_every_batch_carries_global_summary_and_rule(self):
        package = multi_page_package(6)
        package["complete"] = False
        package["incomplete"] = [{"key": "x", "status": "fetch_failed", "detail": "超时"}]
        package["notes"] = ["预算用完"]
        batches = plan_with_limit(package, 4000)

        for batch in batches:
            summary = batch["global_summary"]
            self.assertEqual(summary["rule_level"], 3)
            self.assertEqual(summary["signal_count"], 6)
            self.assertEqual(len(summary["objects"]), 6)
            self.assertFalse(summary["complete"])
            self.assertEqual(summary["incomplete"], package["incomplete"])
            self.assertEqual(summary["notes"], package["notes"])
            self.assertEqual(batch["rule"], package["rule"])
            self.assertEqual(batch["batch"]["total"], len(batches))

    def test_batch_texts_belong_to_its_signals(self):
        package = multi_page_package(6)
        batches = plan_with_limit(package, 4000)

        for batch in batches:
            values = list(batch["texts"].values())
            for signal in batch["signals"]:
                self.assertIn(signal["detail"], values)

    def test_user_visible_key_page_is_sliced_first(self):
        low = {"kind": "asset_url", "asset": "https://cdn.test/main.abcdef12.js",
               "action": "add", "detail": "低优先级" * 40}
        high = page_signal(page=PRICING, before="旧价", after="新价", detail="高优先级")
        package = judge.build_package(make_outcome([low, high]), make_decision(3))

        batches = plan_with_limit(package, 900)

        self.assertEqual(batches[0]["signals"][0]["kind"], "page_text")

    def test_batch_limit_is_recorded_without_losing_signals(self):
        signals = [
            {"kind": "release", "detail": f"EYE-{index}-" + "x" * 600}
            for index in range(30)
        ]
        package = judge.build_package(make_outcome(signals), make_decision(3))

        batches = plan_with_limit(package, 1000)

        self.assertEqual(len(batches), judge.MAX_BATCHES)
        flattened = [signal for batch in batches for signal in batch["signals"]]
        self.assertEqual(len(flattened), 30)
        traces = [item for item in batches[-1]["truncated"]
                  if item.get("kind") == "batch_limit"]
        self.assertTrue(traces)
        self.assertEqual(traces[0]["limit"], judge.MAX_BATCHES)
        self.assertTrue(all(batch["global_summary"]["signal_count"] == 30
                            for batch in batches))

    def test_single_oversized_signal_is_kept_and_recorded(self):
        package = judge.build_package(
            make_outcome([{"kind": "release", "detail": "x" * 5000}]),
            make_decision(3))

        batches = plan_with_limit(package, 500)

        self.assertEqual(len(batches), 1)
        self.assertEqual(len(batches[0]["signals"]), 1)
        traces = [item for item in batches[0]["truncated"]
                  if item.get("kind") == "oversized_batch"]
        self.assertTrue(traces)


class ParseAnswerTests(unittest.TestCase):
    def test_plain_json(self):
        answer = make_answer()
        self.assertEqual(judge.parse_answer(json.dumps(answer, ensure_ascii=False)), answer)

    def test_fenced_json(self):
        raw = "```json\n" + json.dumps(make_answer(), ensure_ascii=False) + "\n```"
        self.assertEqual(judge.parse_answer(raw)["level"], 3)

    def test_prose_around_json(self):
        raw = "这是判读结果：\n" + json.dumps(make_answer(), ensure_ascii=False) + "\n以上。"
        self.assertEqual(judge.parse_answer(raw)["level"], 3)

    def test_takes_first_parsable_object(self):
        raw = '{"note": 1}\n' + json.dumps(make_answer(), ensure_ascii=False)
        with self.assertRaises(judge.JudgeParseError) as ctx:
            judge.parse_answer(raw)
        self.assertIn("缺少字段", str(ctx.exception))

    def test_bad_json_raises(self):
        with self.assertRaises(judge.JudgeParseError):
            judge.parse_answer("这不是 JSON")

    def test_deeply_nested_json_raises_parse_error(self):
        # json.loads 对深嵌套会抛 RecursionError，必须转成 JudgeParseError。
        with self.assertRaises(judge.JudgeParseError):
            judge.parse_answer("[" * 10000 + "]" * 10000)

    def test_deeply_nested_object_after_prose_raises_parse_error(self):
        # 前面有说明文字时走 raw_decode 扫描分支，同样不能漏 RecursionError。
        raw = "判读结果如下：\n" + '{"a":' * 10000 + "1" + "}" * 10000
        with self.assertRaises(judge.JudgeParseError):
            judge.parse_answer(raw)

    def test_top_level_list_is_rejected(self):
        with self.assertRaises(judge.JudgeParseError) as ctx:
            judge.parse_answer("[1, 2]")
        self.assertIn("JSON 对象", str(ctx.exception))

    def test_empty_is_rejected(self):
        with self.assertRaises(judge.JudgeParseError):
            judge.parse_answer("   ")

    def test_non_string_is_rejected(self):
        with self.assertRaises(judge.JudgeParseError):
            judge.parse_answer(None)  # type: ignore[arg-type]

    def test_missing_field_names_the_field(self):
        answer = make_answer()
        del answer["impact"]
        with self.assertRaises(judge.JudgeParseError) as ctx:
            judge.parse_answer(json.dumps(answer, ensure_ascii=False))
        self.assertIn("impact", str(ctx.exception))

    def test_wrong_types_are_rejected_with_field_path(self):
        cases = [
            ("level", "3", "level"),
            ("level", True, "level"),
            ("level", 4, "level"),
            ("summary_points", "x", "summary_points"),
            ("summary_points", ["正常", 3], "summary_points[1]"),
            ("analysis", [], "analysis"),
            ("analysis", {"sections": "x"}, "analysis.sections"),
            ("analysis", {"sections": [{"title": "x"}]}, "text"),
            ("impact", None, "impact"),
            ("advice", 1, "advice"),
            ("evidence", "x", "evidence"),
            ("evidence", [{"claim": "x", "quote": "y"}], "locator"),
            ("evidence", [{"claim": "x", "quote": "y", "locator": 3}], "locator"),
            ("no_change_check", {"answer": "x", "basis": "y"}, "basis"),
            ("no_change_check", {"answer": "x", "basis": ["ok", 2]}, "basis[1]"),
            ("major_topic", {"hit": "yes", "kind": "", "why": ""}, "major_topic.hit"),
            ("major_topic", {"hit": True, "kind": 1, "why": ""}, "major_topic.kind"),
        ]
        for field, value, expected in cases:
            with self.subTest(field=field, value=value):
                answer = make_answer()
                answer[field] = value
                with self.assertRaises(judge.JudgeParseError) as ctx:
                    judge.parse_answer(json.dumps(answer, ensure_ascii=False))
                self.assertIn(expected, str(ctx.exception))


class MergeAnswersTests(unittest.TestCase):
    def test_level_is_max_of_all_answers(self):
        low = make_answer(level=1)
        high = make_answer(level=3)
        merged = judge.merge_answers([low, high])
        self.assertEqual(merged["level"], 3)

    def test_summary_points_are_merged_and_deduped(self):
        first = make_answer(summary_points=["变化点甲", "变化点乙"])
        second = make_answer(summary_points=["变化点乙", "变化点丙"])
        merged = judge.merge_answers([first, second])
        self.assertEqual(merged["summary_points"], ["变化点甲", "变化点乙", "变化点丙"])

    def test_analysis_sections_follow_batch_order(self):
        first = make_answer(analysis={"sections": [{"title": "A", "text": "1"}]})
        second = make_answer(analysis={"sections": [{"title": "B", "text": "2"}]})
        merged = judge.merge_answers([first, second])
        self.assertEqual([section["title"] for section in merged["analysis"]["sections"]],
                         ["A", "B"])

    def test_evidence_is_merged_and_deduped(self):
        first_item = {"claim": "甲", "quote": "q1", "locator": "l1"}
        second_item = {"claim": "乙", "quote": "q2", "locator": "l2"}
        first = make_answer(evidence=[first_item])
        second = make_answer(evidence=[first_item, second_item])
        merged = judge.merge_answers([first, second])
        self.assertEqual([item["claim"] for item in merged["evidence"]], ["甲", "乙"])

    def test_major_topic_any_hit_and_texts_join(self):
        first = make_answer(major_topic={"hit": False, "kind": "none", "why": "不涉及"})
        second = make_answer(major_topic={"hit": True, "kind": "价格", "why": "涉及价格"})
        merged = judge.merge_answers([first, second])
        self.assertTrue(merged["major_topic"]["hit"])
        self.assertIn("价格", merged["major_topic"]["kind"])
        self.assertIn("涉及价格", merged["major_topic"]["why"])

    def test_scalar_texts_merge_without_duplicates(self):
        first = make_answer(impact="影响一", advice="建议一",
                            no_change_check={"answer": "依据一", "basis": ["l1"]})
        second = make_answer(impact="影响一", advice="建议二",
                             no_change_check={"answer": "依据一", "basis": ["l1", "l2"]})
        merged = judge.merge_answers([first, second])
        self.assertEqual(merged["impact"], "影响一")
        self.assertEqual(merged["advice"], "建议一\n建议二")
        self.assertEqual(merged["no_change_check"]["answer"], "依据一")
        self.assertEqual(merged["no_change_check"]["basis"], ["l1", "l2"])

    def test_empty_answers_raise(self):
        with self.assertRaises(judge.JudgeError):
            judge.merge_answers([])

    def test_non_dict_answer_raises(self):
        with self.assertRaises(judge.JudgeError):
            judge.merge_answers([make_answer(), "not-a-dict"])  # type: ignore[list-item]


class JudgeEventTests(unittest.TestCase):
    def test_non_callable_chat_is_rejected(self):
        # 非 None 但不可调用时必须明确报错，不能悄悄退回真实网关。
        package = judge.build_package(make_outcome([page_signal()]), make_decision(3))
        with mock.patch.object(judge, "_call_gateway",
                               side_effect=AssertionError("不允许调用真实网关")):
            with self.assertRaises(judge.JudgeError) as ctx:
                judge.judge_event(package, chat=123)  # type: ignore[arg-type]
        self.assertIn("可调用", str(ctx.exception))

    def test_single_batch_returns_parsed_answer(self):
        package = judge.build_package(make_outcome([page_signal()]), make_decision(3))
        answer = make_answer()

        result = judge.judge_event(
            package, chat=lambda prompt: json.dumps(answer, ensure_ascii=False))

        self.assertEqual(result, answer)

    def test_multi_batch_calls_chat_per_batch_and_merges(self):
        package = multi_page_package(3)

        prompts: list[str] = []

        def chat(prompt: str) -> str:
            index = len(prompts)
            prompts.append(prompt)
            answer = make_answer(
                level=1 if index % 2 == 0 else 3,
                summary_points=[f"第 {index + 1} 片变化点"],
                evidence=[{"claim": f"claim{index}", "quote": "q",
                           "locator": f"loc{index}"}],
            )
            return json.dumps(answer, ensure_ascii=False)

        with mock.patch.object(judge, "PACKAGE_MAX_CHARS", 2500):
            batches = judge.plan_batches(package)
            self.assertGreater(len(batches), 1)
            result = judge.judge_event(package, chat=chat)

        self.assertEqual(len(prompts), len(batches))
        self.assertEqual(result["level"], 3)
        self.assertEqual(len(result["summary_points"]), len(batches))
        self.assertEqual(len(result["evidence"]), len(batches))

    def test_any_batch_failure_fails_the_whole_event(self):
        # 不许用前几片的答案凑一条事件（D0-2）：第二片失败，整条判读失败。
        package = multi_page_package(3)
        calls: list[str] = []

        def chat(prompt: str) -> str:
            calls.append(prompt)
            if len(calls) == 2:
                raise RuntimeError("gateway down")
            return json.dumps(make_answer(), ensure_ascii=False)

        with mock.patch.object(judge, "PACKAGE_MAX_CHARS", 2500):
            self.assertGreater(len(judge.plan_batches(package)), 1)
            with self.assertRaises(judge.JudgeError) as ctx:
                judge.judge_event(package, chat=chat)

        self.assertIn("RuntimeError", str(ctx.exception))
        self.assertEqual(len(calls), 2)

    def test_chat_failure_wrapped_without_leaking_message(self):
        package = judge.build_package(make_outcome([page_signal()]), make_decision(3))

        def chat(prompt: str) -> str:
            raise RuntimeError("secret-token-123")

        with self.assertRaises(judge.JudgeError) as ctx:
            judge.judge_event(package, chat=chat)
        message = str(ctx.exception)
        self.assertIn("RuntimeError", message)
        self.assertNotIn("secret-token-123", message)

    def test_chat_returning_non_string_raises_parse_error(self):
        package = judge.build_package(make_outcome([page_signal()]), make_decision(3))
        with self.assertRaises(judge.JudgeParseError):
            judge.judge_event(package, chat=lambda prompt: 123)  # type: ignore[return-value]

    def test_chat_returning_bad_json_raises_parse_error(self):
        package = judge.build_package(make_outcome([page_signal()]), make_decision(3))
        with self.assertRaises(judge.JudgeParseError):
            judge.judge_event(package, chat=lambda prompt: "not json")


class FinalizeFingerprintTests(unittest.TestCase):
    def _fingerprint_outcome(self) -> dict:
        return make_outcome(
            [{"kind": "fingerprint_change",
              "detail": "deepseek-chat 指纹 fp_a18b46594c… → fp_v41f_0908…",
              "before": "fp_a18b46594c", "after": "fp_v41f_0908"}],
            task_id="fingerprint.fp", source="fingerprint")

    @staticmethod
    def _no_chat(prompt: str) -> str:
        raise AssertionError("指纹事件不应调用 AI")

    def test_fingerprint_change_skips_ai_and_keeps_level_three(self):
        answer = judge.finalize(None, self._fingerprint_outcome(), make_decision(3),
                                chat=self._no_chat)
        self.assertEqual(answer["level"], 3)
        self.assertEqual(len(answer["summary_points"]), 1)
        self.assertIn("指纹", answer["summary_points"][0])
        self.assertTrue(answer["evidence"])
        self.assertTrue(answer["analysis"]["sections"])
        self.assertTrue(answer["impact"])
        self.assertTrue(answer["advice"])

    def test_fingerprint_change_never_falls_to_zero(self):
        # 规则异常给出 0 级时也必须兜底到 3 级：换模型不允许被静默成噪音。
        answer = judge.finalize(None, self._fingerprint_outcome(), make_decision(0),
                                chat=self._no_chat)
        self.assertEqual(answer["level"], 3)


class RenderPromptTests(unittest.TestCase):
    def _package(self, *, complete: bool = True) -> dict:
        return judge.build_package(
            make_outcome([page_signal()], complete=complete), make_decision(3))

    def test_includes_rule_decision(self):
        prompt = judge.render_prompt(self._package())
        self.assertIn("规则初判", prompt)
        self.assertIn("3 级", prompt)
        self.assertIn("关键页面正文变化", prompt)
        self.assertIn("各级信号数", prompt)

    def test_includes_d27_question(self):
        prompt = judge.render_prompt(self._package())
        self.assertIn("这轮真的没有变化吗？依据是什么？", prompt)
        self.assertIn("no_change_check", prompt)

    def test_includes_all_major_topics_for_d42(self):
        prompt = judge.render_prompt(self._package())
        for topic in ("新模型发布", "价格", "计费", "额度", "限流",
                      "接口契约变更", "功能下线"):
            with self.subTest(topic=topic):
                self.assertIn(topic, prompt)
        # 机械校验按这些裸词做子串匹配；提示词必须原样告诉 AI，避免普通文案
        # 出现「接口 / 发布」时被打回重判。
        for keyword in ("新模型", "发布", "价格", "计费", "额度", "限流",
                        "rate limit", "接口", "契约", "下线", "废弃",
                        "deprecat", "breaking"):
            with self.subTest(keyword=keyword):
                self.assertIn(keyword, prompt)

    def test_includes_d34_limits(self):
        prompt = judge.render_prompt(self._package())
        self.assertIn("1~20", prompt)
        self.assertIn("10~30", prompt)
        self.assertIn("不设字数硬限", prompt)

    def test_includes_every_answer_field(self):
        prompt = judge.render_prompt(self._package())
        for field in judge.ANSWER_FIELDS:
            with self.subTest(field=field):
                self.assertIn(field, prompt)

    def test_includes_verbatim_evidence_requirement(self):
        prompt = judge.render_prompt(self._package())
        self.assertIn("逐字", prompt)
        self.assertIn("quote", prompt)
        self.assertIn("locator", prompt)
        self.assertIn("texts", prompt)

    def test_includes_fuzzy_word_ban(self):
        prompt = judge.render_prompt(self._package())
        self.assertIn("绝对禁止的空话", prompt)
        for word in ("可能", "大概", "无法确认"):
            with self.subTest(word=word):
                self.assertIn(word, prompt)

    def test_incomplete_cycle_forbids_no_change(self):
        prompt = judge.render_prompt(self._package(complete=False))
        self.assertIn("complete=false", prompt)
        self.assertIn("禁止回答「没有变化」", prompt)
        self.assertIn("global_summary.incomplete", prompt)

    def test_batch_prompt_mentions_slice(self):
        package = self._package()
        package["batch"] = {"index": 2, "total": 3}
        prompt = judge.render_prompt(package)
        self.assertIn("第 2/3 片", prompt)
        self.assertIn("不要在单片里断言", prompt)
        self.assertIn("global_summary", prompt)

    def test_single_oversized_batch_is_not_described_as_a_slice(self):
        # 超限但只装出一片时仍包含全部信号，不能说成「不是完整证据包」；
        # complete=false 的指引也不能假设顶层一定有 incomplete / notes。
        package = judge.build_package(
            make_outcome([{"kind": "release", "detail": "x" * 5000}], complete=False),
            make_decision(1))
        batches = plan_with_limit(package, 500)
        self.assertEqual(len(batches), 1)

        prompt = judge.render_prompt(batches[0])
        self.assertNotIn("不是完整证据包", prompt)
        self.assertNotIn("第 1/1 片", prompt)
        self.assertNotIn("单包时见证据包顶层", prompt)
        self.assertIn("global_summary.incomplete", prompt)

    def test_prompt_carries_the_actual_texts(self):
        prompt = judge.render_prompt(self._package())
        self.assertIn("输入价格 2 元/百万 tokens", prompt)
        self.assertIn("输入价格 1 元/百万 tokens", prompt)

    def test_tech_only_instruction_is_limited_to_verified_rebuild(self):
        prompt = judge.render_prompt(self._package())
        self.assertIn("已核对过的纯重建", prompt)
        self.assertIn("asset_content", prompt)
        self.assertIn("至少 1 级", prompt)

    def test_visible_changes_forbid_no_visible_claim(self):
        prompt = judge.render_prompt(self._package())
        self.assertIn("绝对不许说「无可见变化」", prompt)

    def test_prompt_has_no_local_paths(self):
        prompt = judge.render_prompt(self._package())
        self.assertNotIn("/home/", prompt)
        self.assertNotIn("C:\\", prompt)


def _json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def _anthropic_body(text: str) -> bytes:
    return _json_bytes({"content": [{"type": "text", "text": text}]})


def _openai_body(text: str) -> bytes:
    return _json_bytes({"choices": [{"message": {"content": text}}]})


def _answer_text() -> str:
    return json.dumps(make_answer(), ensure_ascii=False)


class _FakeGatewayHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        self._respond(self.rfile.read(length))

    def do_GET(self) -> None:
        # 3xx 被错误跟随时会走到这里；记录成一次新请求，测试才能断言「没有跟随」。
        self._respond(b"")

    def _respond(self, raw: bytes) -> None:
        record = {
            "method": self.command,
            "path": self.path,
            "headers": {key.lower(): value for key, value in self.headers.items()},
            "body": json.loads(raw.decode("utf-8")) if raw else {},
        }
        self.server.requests.append(record)
        status, payload = self.server.responder(record, len(self.server.requests))
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if 300 <= status < 400:
            self.send_header("Location", "/v1/messages")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


class _FakeGateway(http.server.ThreadingHTTPServer):
    """本地假 AI 网关：随机端口、记录每次请求、按注入的函数返回响应。"""

    daemon_threads = True

    def __init__(self, responder) -> None:
        super().__init__(("127.0.0.1", 0), _FakeGatewayHandler)
        self.requests: list[dict] = []
        self.responder = responder
        self._thread = threading.Thread(
            target=lambda: self.serve_forever(poll_interval=0.01), daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> "_FakeGateway":
        self._thread.start()
        return self

    def stop(self) -> None:
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=2)

    def handle_error(self, request, client_address) -> None:
        # 超时用例里客户端先断开，服务线程稍后写回会 BrokenPipe，属预期。
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)


class GatewayTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.gateway = _FakeGateway(self.responder).start()
        self.addCleanup(self.gateway.stop)
        self.configure()
        # 测试不依赖外部环境里是否配了真实 token；需要 token 的用例自己 set_token。
        self.set_token("")

    def responder(self, record: dict, attempt: int) -> tuple[int, bytes]:
        return 200, _anthropic_body(_answer_text())

    def configure(self, *, retries: int = 0, timeout: float = 2.0,
                  base_url: str | None = None) -> None:
        self.enterContext(mock.patch.multiple(
            config,
            PIPELINE_JUDGE_URL=(base_url if base_url is not None
                             else self.gateway.base_url),
            JUDGE_RETRIES=retries,
            JUDGE_TIMEOUT=timeout,
        ))
        self.enterContext(mock.patch.object(judge, "_RETRY_BACKOFF_SECONDS", 0))

    def set_token(self, value: str) -> None:
        self.enterContext(mock.patch.dict(os.environ, {"PIPELINE_JUDGE_TOKEN": value}))

    def package(self) -> dict:
        return judge.build_package(make_outcome([page_signal()]), make_decision(3))


class GatewayTransportTests(GatewayTestCase):
    def test_default_chat_posts_anthropic_request_and_reads_reply(self):
        package = self.package()
        result = judge.judge_event(package)

        self.assertEqual(result, make_answer())
        self.assertEqual(len(self.gateway.requests), 1)
        record = self.gateway.requests[0]
        self.assertEqual(record["path"], "/v1/messages")
        self.assertEqual(record["headers"]["anthropic-version"], "2023-06-01")
        self.assertTrue(record["headers"]["content-type"].startswith("application/json"))
        self.assertEqual(record["body"]["model"], config.PIPELINE_JUDGE_MODEL)
        self.assertGreaterEqual(record["body"]["max_tokens"], 4000)
        self.assertEqual(record["body"]["messages"][0]["role"], "user")
        self.assertEqual(record["body"]["messages"][0]["content"],
                         judge.render_prompt(package))

    def test_openai_compatible_reply_is_accepted(self):
        self.gateway.responder = lambda record, attempt: (200, _openai_body(_answer_text()))

        self.assertEqual(judge.judge_event(self.package()), make_answer())

    def test_500_is_retried_once_and_then_succeeds(self):
        self.configure(retries=1)
        self.gateway.responder = lambda record, attempt: (
            (500, b'{"error": "busy"}') if attempt == 1
            else (200, _anthropic_body(_answer_text())))

        with self.assertLogs("pipeline.judge", level="WARNING") as captured:
            result = judge.judge_event(self.package())

        self.assertEqual(result["level"], 3)
        self.assertEqual(len(self.gateway.requests), 2)
        self.assertIn("重试", "\n".join(captured.output))

    def test_429_and_5xx_are_retried_with_increasing_backoff(self):
        self.configure(retries=2)
        statuses = [429, 500]
        self.gateway.responder = lambda record, attempt: (
            (statuses[attempt - 1], b"{}") if attempt <= len(statuses)
            else (200, _anthropic_body(_answer_text())))
        delays: list[float] = []

        with mock.patch.object(judge, "_RETRY_BACKOFF_SECONDS", 1.0), \
                mock.patch.object(judge.time, "sleep", side_effect=delays.append):
            with self.assertLogs("pipeline.judge", level="WARNING"):
                result = judge.judge_event(self.package())

        self.assertEqual(result["level"], 3)
        self.assertEqual(len(self.gateway.requests), 3)
        self.assertEqual(len(delays), 2)
        self.assertGreater(delays[1], delays[0])

    def test_retry_exhaustion_records_attempts_and_last_error(self):
        self.configure(retries=1)
        self.gateway.responder = lambda record, attempt: (503, b"{}")

        with self.assertLogs("pipeline.judge", level="WARNING"):
            with self.assertRaises(judge.JudgeGatewayError) as ctx:
                judge.judge_event(self.package())

        exc = ctx.exception
        self.assertEqual(exc.attempts, 2)
        self.assertTrue(exc.retryable)
        self.assertEqual(exc.status, 503)
        self.assertIn("503", exc.last_error)
        self.assertEqual(len(self.gateway.requests), 2)

    def test_401_is_not_retried_and_never_leaks_token(self):
        self.configure(retries=3)
        secret = "fake-gateway-token"
        self.set_token(secret)
        self.gateway.responder = lambda record, attempt: (
            401, _json_bytes({"error": "invalid key " + secret}))

        with self.assertLogs("pipeline.judge", level="DEBUG") as captured:
            with self.assertRaises(judge.JudgeGatewayError) as ctx:
                judge.judge_event(self.package())

        exc = ctx.exception
        self.assertEqual(exc.attempts, 1)
        self.assertFalse(exc.retryable)
        self.assertEqual(exc.status, 401)
        self.assertEqual(len(self.gateway.requests), 1)
        output = str(exc) + "\n".join(captured.output)
        self.assertNotIn(secret, output)
        self.assertNotIn("/home/", output)

    def test_redirect_is_not_followed(self):
        # 跟随 3xx 会把 x-api-key 带到跳转目标；网关只接受直接响应。
        self.configure(retries=3)
        self.set_token("redirect-token")
        self.gateway.responder = lambda record, attempt: (302, b"")

        with self.assertLogs("pipeline.judge", level="WARNING"):
            with self.assertRaises(judge.JudgeGatewayError) as ctx:
                judge.judge_event(self.package())

        self.assertEqual(ctx.exception.status, 302)
        self.assertFalse(ctx.exception.retryable)
        self.assertEqual(len(self.gateway.requests), 1)
        self.assertEqual(self.gateway.requests[0]["method"], "POST")

    def test_bad_json_reply_fails_without_retry(self):
        self.configure(retries=3)
        self.gateway.responder = lambda record, attempt: (200, b"not json")

        with self.assertLogs("pipeline.judge", level="WARNING"):
            with self.assertRaises(judge.JudgeGatewayError) as ctx:
                judge.judge_event(self.package())

        self.assertEqual(ctx.exception.attempts, 1)
        self.assertFalse(ctx.exception.retryable)
        self.assertEqual(len(self.gateway.requests), 1)

    def test_reply_without_text_fails(self):
        self.gateway.responder = lambda record, attempt: (200, b'{"foo": 1}')

        with self.assertLogs("pipeline.judge", level="WARNING"):
            with self.assertRaises(judge.JudgeGatewayError) as ctx:
                judge.judge_event(self.package())

        self.assertFalse(ctx.exception.retryable)

    def test_timeout_is_retryable(self):
        self.configure(retries=0, timeout=0.2)

        def responder(record: dict, attempt: int) -> tuple[int, bytes]:
            time.sleep(1.0)
            return 200, _anthropic_body(_answer_text())

        self.gateway.responder = responder

        with self.assertLogs("pipeline.judge", level="WARNING"):
            with self.assertRaises(judge.JudgeGatewayError) as ctx:
                judge.judge_event(self.package())

        self.assertTrue(ctx.exception.retryable)
        self.assertEqual(ctx.exception.attempts, 1)
        self.assertIn("连接失败", ctx.exception.last_error)

    def test_connection_refused_is_retryable(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.configure(retries=0, base_url=f"http://127.0.0.1:{port}")

        with self.assertLogs("pipeline.judge", level="WARNING"):
            with self.assertRaises(judge.JudgeGatewayError) as ctx:
                judge.judge_event(self.package())

        self.assertTrue(ctx.exception.retryable)
        self.assertIn("连接失败", ctx.exception.last_error)

    def test_invalid_base_url_is_not_retried(self):
        # 漏写协议 / URL 带空格属于确定性配置错误，不能当网络抖动重试。
        for base_url in ("localhost:3425", self.gateway.base_url + "/v1 messages"):
            with self.subTest(base_url=base_url):
                self.configure(retries=3, base_url=base_url)
                with self.assertLogs("pipeline.judge", level="WARNING"):
                    with self.assertRaises(judge.JudgeGatewayError) as ctx:
                        judge.judge_event(self.package())

                self.assertEqual(ctx.exception.attempts, 1)
                self.assertFalse(ctx.exception.retryable)

    def test_unencodable_prompt_is_a_non_retryable_gateway_error(self):
        # 孤立代理字符会让请求体 UTF-8 编码失败；必须仍以 JudgeGatewayError
        # 带上 attempts / last_error 结束，不能只剩一个裸 JudgeError（D30）。
        package = judge.build_package(
            make_outcome([{"kind": "release", "detail": "bad \ud800 surrogate"}]),
            make_decision(1))

        with self.assertLogs("pipeline.judge", level="WARNING"):
            with self.assertRaises(judge.JudgeGatewayError) as ctx:
                judge.judge_event(package)

        self.assertEqual(ctx.exception.attempts, 1)
        self.assertFalse(ctx.exception.retryable)
        self.assertEqual(len(self.gateway.requests), 0)

    def test_token_header_is_only_added_when_configured(self):
        secret = "tok-header-abc"
        self.set_token(secret)

        judge.judge_event(self.package())
        self.assertEqual(self.gateway.requests[0]["headers"].get("x-api-key"), secret)

        self.gateway.requests.clear()
        self.set_token("")
        judge.judge_event(self.package())
        self.assertNotIn("x-api-key", self.gateway.requests[0]["headers"])


if __name__ == "__main__":
    unittest.main()
