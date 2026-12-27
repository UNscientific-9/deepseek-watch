"""pipeline.judge 自测：证据包完整 -> 切片守恒 -> 固定 JSON -> 多片合并。

这些用例保护的是 D0 两条最高原则在 AI 入口处不被破坏：
  - 交给 AI 的 signals 一条都不能少，文本截断 / 切片必须留痕；
  - AI 输出缺字段、类型不对、坏 JSON 一律打回，不补默认值；
  - 多片回答按固定策略合并，任何一片失败都让整条事件失败。
"""

from __future__ import annotations

import unittest
from unittest import mock

from pipeline import compare, judge, validate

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


def file_fact(**extra) -> dict:
    """一条比对层事实（2026-12-10 起唯一的变化形态）：哪个文件变了、怎么变。"""
    signal = {
        "kind": "file_change", "action": "change", "page": PRICING,
        "asset": "https://api-docs.deepseek.com/_next/static/chunks/1486.abcdef01.js",
        "path": "i18n/1486.js",
        "detail": "块号 1486 · Harness 中文",
        "before_sha": "a" * 64, "after_sha": "b" * 64,
        "before_size": 16960, "after_size": 16983,
        "before_lines": 1, "after_lines": 2,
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


def package_of(signals: list[dict], *, level: int = 3, complete: bool = True) -> dict:
    """一条事件包：用例只关心 signals 时用它，省掉 outcome / decision 样板。"""
    return judge.build_package(make_outcome(signals, complete=complete), make_decision(level))


# 80~220 字的结论（口径 D34）：多片合并 / 校验相关用例要能直接过 validate。
CONCLUSION = (
    "这是一次价格变化：价格页的输入价格上调，属于计费口径变化，不涉及模型能力调整。"
    "变化面限于输入价格这一项，输出价格、缓存价格与免费额度本轮都没有变化。"
    "本轮没有新增或下线接口，也没有新的硬性限制，现有调用方式不受影响。"
)


def make_answer(**overrides) -> dict:
    """按省流条数自动补齐一一对应的分析段与影响，避免用例自己漏字段。"""
    points = list(overrides.get("summary_points")
                  or ["输入价格从每百万 1 元上调到 2 元"])
    answer = {
        "level": 3,
        "title": "价格页输入价格从每百万 1 元上调到 2 元",
        "summary_points": points,
        "conclusion": CONCLUSION,
        "analysis": {"sections": [
            {"title": f"价格页第 {index} 项", "text": "价格页正文出现新的价格。"}
            for index in range(1, len(points) + 1)
        ]},
        "impacts": ["调用方按新价格核对预算" for _ in points],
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
        package = package_of(signals)

        self.assertEqual(package["signals"], signals)
        self.assertEqual(package["task_id"], "docs.pages")
        self.assertEqual(package["source"], "docs")
        self.assertTrue(package["complete"])
        self.assertEqual(package["rule"], make_decision(3))

    def test_incomplete_cycle_is_passed_through(self):
        package = package_of([page_signal()], level=2, complete=False)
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

    def test_queue_and_agent_do_not_build_unused_line_indexes(self):
        outcome = make_outcome([page_signal(before="甲\n乙", after="乙\n丙")])
        outcome.update(notes=["采集备注"], results=[{"key": "x", "status": "fetch_failed"}])
        full = judge.build_package(outcome, make_decision(2))
        with mock.patch.object(judge, "_collect_texts", side_effect=AssertionError("重复建索引")):
            lean = judge.build_package(outcome, make_decision(2), include_texts=False)
            with mock.patch.object(judge, "_model_answer", return_value=make_answer()) as model:
                judge.finalize(None, outcome, make_decision(2))
        self.assertEqual(lean, {k: v for k, v in full.items()
                                if k not in {"texts", "truncated", "visible_changes"}})
        self.assertEqual(model.call_args.args[0], lean)

    def test_texts_give_full_and_line_level_locators(self):
        before = "旧价 1 元\n旧行二"
        after = "新价 2 元\n新行二"
        texts = package_of([page_signal(before=before, after=after)])["texts"]

        full = f"signal:0 page:{PRICING}"
        for suffix, expected in (("", after), (" 旧", before), (" 第 1 行", "新价 2 元"),
                                 (" 第 2 行", "新行二"), (" 旧 第 1 行", "旧价 1 元"),
                                 (" 旧 第 2 行", "旧行二")):
            with self.subTest(suffix=suffix):
                self.assertEqual(texts[full + suffix], expected)

    def test_long_body_drops_block_copy_but_keeps_lines(self):
        """B-08：超长正文不再同时登记整段与逐行，逐行仍可逐字引用。"""
        before = "\n".join("旧第 " + str(i) + " 行，这里补足长度让它超过阈值"
                            for i in range(1, 201))
        after = "\n".join("新第 " + str(i) + " 行，这里补足长度让它超过阈值"
                           for i in range(1, 201))
        package = package_of([page_signal(before=before, after=after)])
        texts = package["texts"]

        full = f"signal:0 page:{PRICING}"
        self.assertNotIn(full, texts, "超长正文不再整段登记，避免和逐行重复")
        self.assertNotIn(full + " 旧", texts)
        self.assertIn("整段正文共 200 行", texts[full + " 整段说明"])
        self.assertIn("引文请用", texts[full + " 整段说明"])
        self.assertTrue(texts[full + " 第 200 行"].startswith("新第 200 行"))
        self.assertTrue(texts[full + " 旧 第 200 行"].startswith("旧第 200 行"))
        # 模型仍能在 signals 里看到完整原文，只是不能拿它当整段引文
        self.assertEqual(package["signals"][0]["after"], after)

    def test_new_page_title_and_body_are_citable(self):
        """新增页面不能只给 URL：标题和正文都要有可逐字引用的 locator（D0-2）。"""
        page = "https://api-docs.deepseek.com/zh-cn/news/news261113/"
        body = "DeepSeek 发布全家桶应用 API\n搜索 5 元 / 千次"
        package = package_of([{"kind": "new_page", "page": page,
                               "title": "DeepSeek 发布全家桶应用 API", "text": body}])
        self.assertEqual(package["texts"][f"signal:0 page:{page}"], body)
        self.assertEqual(package["texts"][f"signal:0 page:{page} 标题"],
                         "DeepSeek 发布全家桶应用 API")
        # 事实行只给「新增页面 + 地址」：正文在 texts 与原文里，摘要不替模型挑。
        self.assertEqual(package["visible_changes"][0], "新增页面：" + page)

    def test_texts_include_signal_strings(self):
        """texts 要把信号里的可见文案 / detail 都收进来（一行按值的集合断言）。"""
        cases = (
            ("frontend_visible",
             {"kind": "frontend_visible",
              "asset": "https://chat.deepseek.com/main.abcdef12.js",
              "detail": "用户可见文案变化",
              "added": ["新的中文文案", "第二句新文案"],
              "removed": ["旧的中文文案"]},
             ["新的中文文案", "第二句新文案", "旧的中文文案", "用户可见文案变化"], 2),
            ("release_detail",
             {"kind": "release", "detail": "npm latest → 1.2.3"},
             ["npm latest → 1.2.3"], 3),
        )
        for name, signal, expected_values, rule_level in cases:
            with self.subTest(name=name):
                values = list(package_of([signal], level=rule_level)["texts"].values())
                for value in expected_values:
                    self.assertIn(value, values)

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
        self.assertEqual(recorded[full_locator]["kind"], "text_entry_truncated")
        # signals 才是模型看到的完整原文；texts 只是逐字引文副本，必须让排查者知道这点。
        self.assertTrue(recorded[full_locator]["full_text_in_signals"])

    def test_long_text_remains_complete_in_signals_when_texts_truncated(self):
        before = "旧" + "甲" * 9_000
        after = "新" + "乙" * 9_000
        with mock.patch.object(judge, "TEXT_ENTRY_MAX_CHARS", 100):
            package = package_of([page_signal(before=before, after=after)])
        # 超长正文只登记逐行（B-08），引文副本落在「第 1 行」上并被截到 100 字；
        # signals 里仍是 9000+ 字的完整原文（agent 从工作区读原文，这份只是留档）。
        locator = f"signal:0 page:{PRICING} 第 1 行"
        self.assertNotIn(f"signal:0 page:{PRICING}", package["texts"])
        self.assertEqual(package["texts"][locator], after[:100])
        self.assertEqual(package["signals"][0]["after"], after)
        self.assertEqual(package["signals"][0]["before"], before)
        record = next(item for item in package["truncated"]
                      if item["locator"] == locator)
        self.assertTrue(record["full_text_in_signals"])

    def test_line_locators_remain_citable_when_whole_entry_truncated(self):
        # 行数控制在 10 行：整段仍会登记（B-08 只对 2000 字以上的正文去掉整段副本），
        # 这样才测得到「整段被截断、逐行仍完整」这个组合。
        after = "\n".join("第 " + str(index) + " 行 " + "乙" * 60
                          for index in range(1, 11))
        with mock.patch.object(judge, "TEXT_ENTRY_MAX_CHARS", 100):
            package = package_of([page_signal(after=after)])
        locator = f"signal:0 page:{PRICING}"
        # 整段文本被截到 100 字，但每一行仍是独立、完整的 locator，可逐字引用。
        self.assertEqual(len(package["texts"][locator]), 100)
        last_line = package["texts"][locator + " 第 10 行"]
        self.assertIn("乙" * 60, last_line)
        self.assertLess(len(last_line), 100)

    def test_visible_changes_are_fact_lines(self):
        """visible_changes 只陈述事实：哪个文件变了、行数 / 字节 / 哈希怎么变。"""
        package = package_of([file_fact()], level=1)
        self.assertEqual(len(package["visible_changes"]), 1, package["visible_changes"])
        line = package["visible_changes"][0]
        for needle in ("i18n/1486.js", "块号 1486", "行数 1→2", "字节 16960→16983",
                       "哈希 " + "a" * 8 + "…→" + "b" * 8 + "…"):
            with self.subTest(needle=needle):
                self.assertIn(needle, line)
        self.assertFalse(package["tech_only"])

    def test_fact_line_skips_unchanged_numbers(self):
        """行数 / 字节没变就不写：压缩后的语言包前后都是 1 行，写出来只是噪音。"""
        signal = file_fact(before_lines=1, after_lines=1,
                           before_size=16960, after_size=16960)
        line = package_of([signal], level=1)["visible_changes"][0]
        self.assertNotIn("行数", line)
        self.assertNotIn("字节", line)
        self.assertIn("哈希", line)

    def test_visible_changes_cover_every_fact_kind(self):
        """五种事实各出一行；认不出的 kind 退回 detail，不静默丢。"""
        signals = [
            file_fact(),
            {"kind": "new_page", "page": PRICING},
            {"kind": "gone_page", "page": PRICING},
            {"kind": "banner", "detail": "新增 1 条、移除 0 条"},
            {"kind": "raw_only_change", "page": PRICING,
             "detail": "页面 HTML 仅注释变化"},
            {"kind": "page_html", "page": PRICING, "parse_failed": True,
             "detail": "抓到的页面是空响应"},
            {"kind": "future_fact", "page": PRICING, "detail": "以后新加的事实"},
        ]
        lines = package_of(signals, level=1)["visible_changes"]
        self.assertEqual(len(lines), len(signals), lines)
        self.assertTrue(any("新增页面" in line for line in lines), lines)
        self.assertTrue(any("页面从清单消失" in line for line in lines), lines)
        self.assertTrue(any("公告变化" in line for line in lines), lines)
        self.assertTrue(any("以后新加的事实" in line for line in lines), lines)

    def test_raw_only_change_is_tech_only(self):
        """只有「归一化后与上一版一致」这条被证明过的事实才算纯技术变化。"""
        package = package_of([
            {"kind": "raw_only_change", "page": PRICING, "before_sha": "a",
             "after_sha": "b", "detail": "页面 HTML 仅注释变化"}], level=0)
        self.assertTrue(package["tech_only"])
        self.assertEqual(len(package["visible_changes"]), 1)

    def test_content_change_is_not_tech_only(self):
        """内容真的变了就不是纯技术变化（一行一个反例）。"""
        cases = (
            ("file_change", file_fact()),
            ("new_page", {"kind": "new_page", "page": PRICING}),
            ("banner", {"kind": "banner", "detail": "公告变化"}),
            ("parse_failed_page",
             {"kind": "page_html", "page": PRICING, "parse_failed": True,
              "detail": "抓到的页面是空响应"}),
        )
        for name, signal in cases:
            with self.subTest(name=name):
                self.assertFalse(package_of([signal], level=1)["tech_only"])

    def test_mixed_raw_only_and_content_change_is_not_tech_only(self):
        package = package_of([{"kind": "raw_only_change", "page": PRICING,
                               "detail": "仅注释变化"}, file_fact()], level=1)
        self.assertFalse(package["tech_only"])

    def test_no_signals_is_not_tech_only(self):
        package = package_of([], level=0)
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


class FinalizeFingerprintTests(unittest.TestCase):
    def _fingerprint_outcome(self) -> dict:
        return make_outcome(
            [{"kind": "fingerprint_change",
              "detail": "deepseek-chat 指纹 fp_a18b46594c… → fp_v41f_0908…",
              "before": "fp_a18b46594c", "after": "fp_v41f_0908"}],
            task_id="fingerprint.fp", source="fingerprint")

    def test_fingerprint_change_skips_ai_and_keeps_level_three(self):
        answer = judge.finalize(None, self._fingerprint_outcome(), make_decision(3))
        self.assertEqual(answer["level"], 3)
        self.assertEqual(len(answer["summary_points"]), 1)
        self.assertIn("指纹", answer["summary_points"][0])
        self.assertTrue(answer["evidence"])
        self.assertEqual(len(answer["analysis"]["sections"]), 1)
        # 新口径（D34 2026-12-03）：标题要含具体对象，结论、逐项影响都要有。
        self.assertIn("deepseek-chat", answer["title"])
        self.assertEqual(len(answer["impacts"]), 1)
        self.assertIn("deepseek-chat", answer["impacts"][0])
        self.assertNotIn("impact", answer)
        validate.count_summary_chars(answer["conclusion"])

    def test_fingerprint_change_never_falls_to_zero(self):
        # 规则异常给出 0 级时也必须兜底到 3 级：换模型不允许被静默成噪音。
        answer = judge.finalize(None, self._fingerprint_outcome(), make_decision(0))
        self.assertEqual(answer["level"], 3)


class LocatorHumanizationTests(unittest.TestCase):
    def test_agent_range_locator_is_humanized_before_store(self):
        package = {"signals": []}
        answer = {
            "level": 1, "title": "x", "summary_points": ["x"],
            "conclusion": "x", "analysis": {"sections": [{"text": "x"}]},
            "impacts": [], "evidence": [{"claim": "x", "quote": "q",
                                        "locator": "new/assets/a.js:1234-1240"}],
            "no_change_check": {"answer": "x", "basis": ["new/assets/a.js:1234-1240"]},
            "major_topic": {"hit": False, "kind": "none", "why": "x"},
        }
        got = judge._humanize_answer(answer, package)
        self.assertIn("1234-1240", got["evidence"][0]["locator"])
        self.assertNotIn("new/", got["evidence"][0]["locator"])
        self.assertIn("1234-1240", got["no_change_check"]["basis"][0])


class RawOnlyWithoutMaterialTests(unittest.TestCase):
    def _raw_only_outcome(self):
        return make_outcome([
            {"kind": "raw_only_change", "page": PRICING,
             "before_sha": "a" * 64, "after_sha": "b" * 64,
             "detail": "仅注释变化"},
        ])

    def test_raw_only_without_material_stays_unjudged(self):
        """D46：raw-only 不再由代码固定判 0 级；没有材料就保持未判读，下轮重试。"""
        outcome = self._raw_only_outcome()
        with mock.patch.object(judge, "_record_error") as record_error:
            answer = judge.finalize(None, outcome, make_decision(0))
        self.assertIsNone(answer)
        record_error.assert_called_once()
        self.assertIn("判读材料不可用", str(record_error.call_args.args[2]))

    def test_raw_only_is_still_given_to_agent(self):
        """即使只有 raw-only 信号，也必须交给模型看 diff，而不是代码直接定级。"""
        outcome = self._raw_only_outcome()
        bundle = ["pair"]
        with mock.patch.object(judge, "_model_answer", return_value=make_answer()) as model:
            answer = judge.finalize(None, outcome, make_decision(0),
                                    load_material=lambda: (bundle, ["提示"]))
        self.assertIsNotNone(answer)
        self.assertEqual(model.call_args.args[1], bundle)
        self.assertEqual(model.call_args.kwargs["hints"], ["提示"])
