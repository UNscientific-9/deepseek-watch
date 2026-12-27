"""tools/judge_eval 的自测：固定用例、硬指标合计与 build-only 小集成。"""

from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
for _extra in (ROOT, ROOT / "tools"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

from pipeline import evidence, judge_agent  # noqa: E402
from tools.judge_eval import report, runner, scorer  # noqa: E402
from tools.judge_eval.__main__ import main  # noqa: E402
from tools.tests.support import cleanup, temp_dir  # noqa: E402


class CaseCatalogTests(unittest.TestCase):
    def test_first_version_has_the_seven_main_groups(self) -> None:
        cases = runner.load_cases()
        self.assertEqual([case["id"] for case in cases], [
            "01-platform", "02-platform", "03-platform", "04-platform", "05-platform",
            "06-chat", "07-chat",
        ])

    def test_every_case_has_points_and_reference_level(self) -> None:
        for case in runner.load_cases():
            self.assertTrue(1 <= len(case["points"]) <= 3, case["id"])
            self.assertIn(case["reference_level"], (0, 1, 2, 3))

    def test_ids_are_unique_and_versions_differ(self) -> None:
        cases = runner.load_cases()
        self.assertEqual(len(cases), len({case["id"] for case in cases}))
        for case in cases:
            self.assertNotEqual(case["old"], case["new"])

    def test_case_to_group_carries_the_variant_in_the_tag(self) -> None:
        case = runner.load_cases()[0]
        group = runner.case_to_group(case, "B")
        self.assertEqual(group["tag"], "01-platform-B")
        self.assertEqual(group["target"], "platform")
        self.assertEqual(group["old"], case["old"])

    def test_load_cases_rejects_duplicate_id(self) -> None:
        source = json.loads(runner.CASES_PATH.read_text(encoding="utf-8"))
        source["cases"][1]["id"] = source["cases"][0]["id"]
        root = temp_dir("judge-eval-cases-")
        self.addCleanup(cleanup, root)
        path = root / "cases.json"
        path.write_text(json.dumps(source, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(ValueError):
            runner.load_cases(path)


    def test_load_cases_rejects_blank_id(self) -> None:
        source = json.loads(runner.CASES_PATH.read_text(encoding="utf-8"))
        source["cases"][0]["id"] = "  "
        root = temp_dir("judge-eval-blank-")
        self.addCleanup(cleanup, root)
        path = root / "cases.json"
        path.write_text(json.dumps(source, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(ValueError):
            runner.load_cases(path)


class ScorerTests(unittest.TestCase):
    def _rows(self) -> list[dict]:
        return [
            {"variant": "A", "group": "g", "wall_seconds": 10.0,
             "stats": {"turns": 3, "tool_calls": 2, "tool_errors": 1, "input": 100,
                       "output": 20, "cache_read": 50, "cost": 0.01},
             "qcheck": {"ok": True}, "error": ""},
            {"variant": "B", "group": "g", "wall_seconds": 20.0,
             "stats": {"turns": 4, "tool_calls": 5, "tool_errors": 0, "input": 200,
                       "output": 30, "cache_read": 60, "cost": 0.02},
             "qcheck": {"ok": False}, "error": "boom"},
        ]

    def test_hard_totals_sums_by_variant(self) -> None:
        totals = {item["variant"]: item for item in scorer.hard_totals(self._rows())}
        self.assertEqual(totals["A"]["turns"], 3)
        self.assertEqual(totals["B"]["tool_calls"], 5)
        self.assertEqual(totals["B"]["errors"], 1)
        self.assertEqual(totals["A"]["qcheck_ok"], 1)
        self.assertEqual(totals["A"]["wall_seconds"], 10.0)

    def test_score_template_lists_every_point(self) -> None:
        rows = [{"group": "01-platform", "variant": "A", "points": ["要点一", "要点二"]}]
        text = scorer.score_template(rows)
        self.assertIn("01-platform", text)
        self.assertIn("要点一", text)
        self.assertIn("命中", text)

    def test_score_template_fills_reference_level_and_delta(self) -> None:
        rows = [{"group": "01-platform", "variant": "A", "points": ["要点一"],
                 "level": 1, "reference_level": 3}]
        text = scorer.score_template(rows)
        self.assertIn("参考级别", text)
        self.assertIn("≤-2", text)
        self.assertIn("待人工填", text)

    def test_hard_totals_include_build_and_all_seconds(self) -> None:
        rows = [{"variant": "A", "group": "g", "wall_seconds": 10.0,
                 "build": {"build_seconds": 2.5}, "stats": {}, "qcheck": {"ok": True},
                 "error": ""},
                {"variant": "A", "group": "g2", "wall_seconds": None,
                 "build": {"build_seconds": 3.5}, "stats": {}, "qcheck": None,
                 "error": "build_only"}]
        total = scorer.hard_totals(rows)[0]
        self.assertEqual(total["judged"], 1)
        self.assertEqual(total["build_seconds"], 6.0)
        self.assertEqual(total["all_seconds"], 16.0)

    def test_hard_totals_sum_process_metrics_and_cache_write(self) -> None:
        rows = [
            {"variant": "A", "group": "g1", "stats": {
                "input": 10, "output": 2, "cache_read": 3, "cache_write": 4,
                "process": {
                    "bash_commands": 3, "bash_repeated": 1, "q_calls_total": 2,
                    "q_subcommands": {"digest": 1, "get": 1}, "head_sed_calls": 1,
                    "q_head_sed_calls": 1, "tool_output_bytes": 120,
                    "tool_large_outputs": 0,
                },
            }},
            {"variant": "A", "group": "g2", "stats": {
                "input": 20, "output": 5, "cache_read": 7, "cache_write": 8,
                "process": {
                    "bash_commands": 2, "bash_repeated": 2, "q_calls_total": 1,
                    "q_subcommands": {"get": 1, "find": 2}, "head_sed_calls": 2,
                    "q_head_sed_calls": 0, "tool_output_bytes": 50000,
                    "tool_large_outputs": 1,
                },
            }},
        ]
        total = scorer.hard_totals(rows)[0]
        self.assertEqual(total["cache_write"], 12)
        self.assertEqual(total["bash_commands"], 5)
        self.assertEqual(total["bash_repeated"], 3)
        self.assertEqual(total["q_calls_total"], 3)
        self.assertEqual(total["q_subcommands"], {"digest": 1, "find": 2, "get": 2})
        self.assertEqual(total["head_sed_calls"], 3)
        self.assertEqual(total["q_head_sed_calls"], 1)
        self.assertEqual(total["tool_output_bytes"], 50120)
        self.assertEqual(total["tool_large_outputs"], 1)

    def test_hard_totals_reads_legacy_large_output_field(self) -> None:
        rows = [{"variant": "A", "group": "g", "stats": {
            "cache_read": 10, "cache_write": 2,
            "process": {"tool_oversized_outputs": 3},
        }}]
        total = scorer.hard_totals(rows)[0]
        self.assertEqual(total["cache_read"], 10)
        self.assertEqual(total["cache_write"], 2)
        self.assertEqual(total["tool_large_outputs"], 3)
        self.assertEqual(total["legacy_large_outputs"], 1)


class ReportTests(unittest.TestCase):
    def test_render_report_has_rows_and_totals(self) -> None:
        rows = [{"group": "01-platform", "variant": "A", "level": 3, "wall_seconds": 10.0,
                 "stats": {"turns": 3, "tool_calls": 2, "tool_errors": 0},
                 "qcheck": {"ok": True}, "answer_written": True, "error": ""}]
        text = report.render_report(rows, {"model": "m", "thinking": "high"})
        self.assertIn("## 逐组硬指标", text)
        self.assertIn("01-platform", text)
        self.assertIn("## 分变体合计", text)
        self.assertIn("## 质量要点评分", text)

    def test_report_warns_shape_check_is_not_quality_and_shows_reference(self) -> None:
        rows = [{"group": "01-platform", "variant": "A", "level": 1, "reference_level": 3,
                 "wall_seconds": 10.0, "build": {"build_seconds": 2.0},
                 "stats": {"turns": 3, "tool_calls": 2, "tool_errors": 0,
                           "slowest": [{"kind": "model", "ms": 4005, "turn": 1}]},
                 "qcheck": {"ok": True}, "answer_written": True, "error": ""}]
        text = report.render_report(rows, {"model": "m", "thinking": "high",
                                            "cases_sha256": "abc"})
        self.assertIn("形状校验", text)
        self.assertIn("不代表判读质量合格", text)
        self.assertIn("参考级别", text)
        self.assertIn("参考级别」来自 12-14 旧 B 答案，非独立复核", text)
        self.assertIn("可能与当前材料不一致", text)
        self.assertIn("参考级别非独立真值", text)
        self.assertIn("≤-2", text)
        self.assertIn("建工作区(s)", text)
        self.assertIn("最慢步骤", text)
        self.assertIn("model", text)

    def test_report_compares_cases_and_shows_input_fingerprints(self) -> None:
        common = {
            "materials": "m" * 64,
            "task_card": "t" * 64,
            "navigation": "n" * 64,
        }
        rows = [
            {
                "group": "01-platform", "variant": "A", "wall_seconds": 10.0,
                "inputs": {**common, "tool": "a" * 64},
                "stats": {
                    "turns": 3, "tool_calls": 4, "tool_errors": 1,
                    "input": 100, "output": 20, "cache_read": 300, "cache_write": 40,
                    "process": {
                        "bash_repeated": 2, "q_calls_total": 3,
                        "q_subcommands": {"trace": 1, "digest": 1, "get": 2},
                        "head_sed_calls": 2, "q_head_sed_calls": 1,
                        "tool_output_bytes": 51000, "tool_large_outputs": 1,
                    },
                },
                "qcheck": {"ok": True}, "answer_written": True, "error": "",
            },
            {
                "group": "01-platform", "variant": "B", "wall_seconds": 8.0,
                "inputs": {**common, "tool": "b" * 64},
                "stats": {
                    "turns": 2, "tool_calls": 3, "tool_errors": 0,
                    "input": 80, "output": 15, "cache_read": 200, "cache_write": 20,
                    "process": {
                        "bash_repeated": 0, "q_calls_total": 2,
                        "q_subcommands": {"digest": 1, "get": 1},
                        "head_sed_calls": 0, "q_head_sed_calls": 0,
                        "tool_output_bytes": 4000, "tool_large_outputs": 0,
                    },
                },
                "qcheck": {"ok": True}, "answer_written": True, "error": "",
            },
        ]
        text = report.render_report(rows)
        self.assertIn("## 输入指纹", text)
        self.assertIn("## 按用例指标对照", text)
        self.assertIn("同组输入对照", text)
        self.assertIn("材料相同，任务卡/导航相同", text)
        self.assertIn("a" * 12, text)
        self.assertIn("b" * 12, text)
        self.assertIn("3 (get:2, digest:1, trace:1)", text)
        self.assertIn("51000", text)
        self.assertIn("大输出(≥30KB)", text)
        self.assertIn("缓存写", text)

    def test_report_spells_out_material_and_prompt_input_differences(self) -> None:
        base = {
            "wall_seconds": 1.0, "stats": {}, "qcheck": None,
            "answer_written": False, "error": "",
        }
        rows = [
            {**base, "group": "g1", "variant": "A",
             "inputs": {"tool": "a" * 64, "materials": "m" * 64,
                        "task_card": "t1" * 32, "navigation": "n1" * 32}},
            {**base, "group": "g1", "variant": "B",
             "inputs": {"tool": "b" * 64, "materials": "m" * 64,
                        "task_card": "t2" * 32, "navigation": "n2" * 32}},
            {**base, "group": "g2", "variant": "A",
             "inputs": {"tool": "a" * 64, "materials": "m1" * 32,
                        "task_card": "t" * 64, "navigation": "n" * 64}},
            {**base, "group": "g2", "variant": "B",
             "inputs": {"tool": "b" * 64, "materials": "m2" * 32,
                        "task_card": "t" * 64, "navigation": "n" * 64}},
        ]
        text = report.render_report(rows)
        self.assertIn("材料相同，任务卡/导航有变化", text)
        self.assertIn("材料有变化，任务卡/导航相同", text)

    def test_report_keeps_legacy_summary_fields_readable(self) -> None:
        rows = [{
            "group": "old", "variant": "A", "stats": {
                "cache_read": 10, "cache_write": 2,
                "process": {"tool_oversized_outputs": 3},
            },
        }]
        text = report.render_report(rows)
        self.assertIn("缓存读", text)
        self.assertIn("缓存写", text)
        self.assertIn("| 10 | 2 |", text)
        self.assertIn("旧:3", text)
        self.assertIn("3（含旧）", text)


class CliTests(unittest.TestCase):
    def test_list_prints_seven_cases(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = main(["list"])
        self.assertEqual(code, 0)
        self.assertIn("7 组", buf.getvalue())
        self.assertIn("01-platform", buf.getvalue())


class CliTestsExtra(unittest.TestCase):
    def test_run_without_selector_is_rejected(self) -> None:
        with self.assertRaises(SystemExit):
            main(["run", "--out", ".tmp/never-used"])

    def test_run_accepts_cases_argument(self) -> None:
        from tools.judge_eval.__main__ import _parser
        args = _parser().parse_args(["run", "--cases", "x.json", "--all", "--out", "o"])
        self.assertEqual(args.cases, "x.json")

    def test_run_returns_nonzero_when_a_case_fails(self) -> None:
        from unittest import mock
        out = temp_dir("judge-eval-exit-")
        self.addCleanup(cleanup, out)
        row = {"group": "01-platform", "variant": "candidate", "error": "boom",
               "qcheck": None, "stats": {}}
        with mock.patch.object(runner, "run_case", return_value=row), \
                mock.patch.object(report, "write_report", return_value=out / "report.md"), \
                redirect_stdout(io.StringIO()):
            code = main(["run", "--case", "01-platform", "--out", str(out / "run")])
        self.assertEqual(code, 1)

    def test_skipped_case_still_fails_from_existing_summary(self) -> None:
        """R6-2：跳过已存在用例时，退出码仍要反映 summary 里的失败记录。"""
        from unittest import mock
        out = temp_dir("judge-eval-skip-")
        self.addCleanup(cleanup, out)
        run = out / "run"
        run.mkdir()
        existing = [{"group": "01-platform", "variant": "candidate",
                     "error": "回放失败", "qcheck": {"ok": False}, "stats": {}}]
        (run / "summary.json").write_text(json.dumps(existing, ensure_ascii=False),
                                          encoding="utf-8")
        with mock.patch.object(runner, "run_case",
                               side_effect=FileExistsError("输出已存在")), \
                mock.patch.object(report, "write_report", return_value=out / "report.md"), \
                redirect_stdout(io.StringIO()):
            code = main(["run", "--case", "01-platform", "--out", str(run)])
        self.assertEqual(code, 1)
        saved = json.loads((run / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(saved[0]["error"], "回放失败")

    def _run_with_existing(self, existing: list[dict], argv: list[str],
                           row: dict | None = None) -> int:
        from unittest import mock
        out = temp_dir("judge-eval-scope-")
        self.addCleanup(cleanup, out)
        run = out / "run"
        run.mkdir()
        (run / "summary.json").write_text(json.dumps(existing, ensure_ascii=False),
                                          encoding="utf-8")
        kwargs = ({"side_effect": FileExistsError("输出已存在")} if row is None
                  else {"return_value": row})
        with mock.patch.object(runner, "run_case", **kwargs), \
                mock.patch.object(report, "write_report", return_value=out / "report.md"), \
                redirect_stdout(io.StringIO()):
            return main(argv + ["--out", str(run)])

    def test_other_variant_failure_does_not_fail_current_run(self) -> None:
        """P3-1/PM-5：A 变体的历史失败不能污染 B 变体的退出码。"""
        existing = [{"group": "01-platform", "variant": "A", "error": "boom",
                     "qcheck": {"ok": False}, "stats": {}}]
        passing = {"group": "01-platform", "variant": "B", "error": "",
                   "qcheck": {"ok": True}, "stats": {}}
        code = self._run_with_existing(
            existing, ["run", "--case", "01-platform", "--variant", "B"], row=passing)
        self.assertEqual(code, 0)

    def test_other_group_failure_does_not_fail_partial_run(self) -> None:
        """P3-1：未被本次 --case 选中的旧失败行不能污染退出码。"""
        existing = [{"group": "02-platform", "variant": "candidate", "error": "boom",
                     "qcheck": {"ok": False}, "stats": {}}]
        passing = {"group": "01-platform", "variant": "candidate", "error": "",
                   "qcheck": {"ok": True}, "stats": {}}
        code = self._run_with_existing(
            existing, ["run", "--case", "01-platform"], row=passing)
        self.assertEqual(code, 0)

    def test_build_only_is_not_failed_by_historical_error(self) -> None:
        """P3-1：--build-only 遇到历史失败记录（被跳过）不能判失败。"""
        existing = [{"group": "01-platform", "variant": "candidate", "error": "boom",
                     "qcheck": None, "stats": {}}]
        code = self._run_with_existing(
            existing, ["run", "--case", "01-platform", "--build-only"], row=None)
        self.assertEqual(code, 0)


class PendingDraftTests(unittest.TestCase):
    """待补证标记优先于旁留草稿，不能把草稿算成答案或 qcheck PASS。"""

    DRAFT = {
        "level": 3,
        "title": "旁留草稿",
        "summary_points": ["草稿要点"],
        "conclusion": "这是旁留草稿。",
        "analysis": {"sections": [{"title": "草稿", "text": "这是旁留草稿。"}]},
        "impacts": ["无需操作"],
        "evidence": [],
    }

    def setUp(self) -> None:
        self.root = temp_dir("judge-eval-pending-")
        self.addCleanup(cleanup, self.root)
        self.work = self.root / "work"
        (self.work / "tools").mkdir(parents=True)
        source = ROOT / "tools" / "judge_query.py"
        (self.work / "tools" / "q.py").write_text(
            source.read_text(encoding="utf-8"), encoding="utf-8")
        (self.work / judge_agent.ANSWER_NAME).write_text(
            json.dumps(self.DRAFT, ensure_ascii=False), encoding="utf-8")
        (self.work / judge_agent.PENDING_NAME).write_text(
            json.dumps({"status": "pending_evidence", "reason": "缺官网原文"},
                       ensure_ascii=False), encoding="utf-8")

    def test_side_draft_is_not_counted_as_answer(self) -> None:
        fields = runner._answer_fields(self.work)
        self.assertFalse(fields["answer_written"])
        self.assertIsNone(fields["level"])
        self.assertEqual(fields["title"], "")
        self.assertEqual(fields["conclusion"], "")
        self.assertEqual(fields["conclusion_chars"], 0)
        self.assertEqual(fields["evidence_count"], 0)
        self.assertEqual(fields["analysis_sections"], 0)

    def test_qcheck_does_not_pass_side_draft_when_pending(self) -> None:
        result = runner.run_qcheck(self.work)
        self.assertFalse(result["ok"])
        self.assertIn("待补证", result["tail"])

    def test_valid_answer_without_pending_is_still_counted(self) -> None:
        (self.work / judge_agent.PENDING_NAME).unlink()
        fields = runner._answer_fields(self.work)
        self.assertTrue(fields["answer_written"])
        self.assertEqual(fields["level"], 3)
        self.assertEqual(fields["title"], "旁留草稿")
        self.assertEqual(fields["conclusion_chars"], len("这是旁留草稿。"))
        self.assertEqual(fields["analysis_sections"], 1)
        result = runner.run_qcheck(self.work)
        self.assertTrue(result["ok"], result["tail"])


class BuildOnlyIntegrationTests(unittest.TestCase):
    """不调模型：用临时证据目录走 build_group 的完整路径。"""

    def setUp(self) -> None:
        self.root = temp_dir("judge-eval-build-")
        self.addCleanup(cleanup, self.root)
        self.data = self.root / "data"
        self.out = self.root / "out"
        old = "2026-01-01T00-00-00"
        new = "2026-01-02T00-00-00"
        for version, body in ((old, b"old value"), (new, b"new value")):
            files = self.data / "evidence" / "platform" / version / "files"
            files.mkdir(parents=True, exist_ok=True)
            (files / "a.js").write_bytes(body)
        self.case = {"id": "t1", "source": "platform", "old": old, "new": new,
                     "points": ["x"], "reference_level": 1}
        self.old_root = evidence.ROOT
        self.addCleanup(setattr, evidence, "ROOT", self.old_root)

    def test_build_only_makes_workspace_and_no_llm(self) -> None:
        row = runner.run_case(self.case, self.out, data_dir=self.data, build_only=True,
                              cases_digest="version-one")
        self.assertEqual(row["error"], "")
        dest = self.out / "t1" / "candidate"
        self.assertTrue((dest / "full.diff").is_file())
        self.assertGreaterEqual(row["build"].get("files") or 0, 1)
        self.assertIsNone(row["wall_seconds"])
        record, = (self.out / ".replay-retention").glob("*.json")
        saved = json.loads(record.read_text(encoding="utf-8"))
        self.assertEqual(saved["variant"], "candidate")
        self.assertEqual(saved["cases_sha256"], "version-one")
        self.assertEqual(saved["group"], "t1")
        self.assertEqual(set(row["inputs"]), {"tool", "materials", "task_card", "navigation"})
        self.assertTrue(all(len(value) == 64 for value in row["inputs"].values()))

    def test_report_verifies_custom_cases_without_guessing_which_file_changed(self) -> None:
        spec = self.root / "custom.json"
        spec.write_text(json.dumps({"cases": [self.case]}), encoding="utf-8")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["run", "--all", "--cases", str(spec), "--build-only",
                                   "--data-dir", str(self.data), "--out", str(self.out)]), 0)
            def render(*options):
                self.assertEqual(main(["report", "--out", str(self.out), *options]), 0)
                return (self.out / "report.md").read_text(encoding="utf-8")

            self.assertIn(f"{runner.cases_sha256(spec)}（一致）", render("--cases", str(spec)))
            default = render()
            self.assertIn(f"{runner.cases_sha256()}（⚠ 不一致", default)
            self.assertNotIn("用例文件已变", default)
            spec.write_bytes(spec.read_bytes() + b"\n")
            self.assertIn(f"{runner.cases_sha256(spec)}（⚠ 不一致", render("--cases", str(spec)))

    def test_force_with_invalid_variant_cannot_replace_an_unrelated_directory(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        marker = outside / "original"
        marker.write_bytes(b"untouched")
        for variant in (str(outside), "../../outside", ".."):
            with self.assertRaises(ValueError):
                runner.run_case(self.case, self.out, data_dir=self.data, variant=variant,
                                build_only=True, force=True)
            self.assertEqual(marker.read_bytes(), b"untouched")

    def test_replacing_every_row_cannot_mix_versions_or_damage_old_scores(self) -> None:
        row = {"group": "t1", "variant": "A", "level": 1,
               "conclusion": "private text", "qcheck": {"ok": True, "tail": "private text"}}
        path = runner.write_summary(self.out, [row], meta={"cases_sha256": "old"})
        before = path.read_bytes()
        self.assertNotIn(b"private text", before)
        with self.assertRaises(ValueError):
            runner.write_summary(self.out, [{"group": "t1", "variant": "A", "level": 2}],
                                 meta={"cases_sha256": "new"})
        self.assertEqual(before, path.read_bytes())

    def test_force_rebuild_preserves_scores_and_protects_evidence(self) -> None:
        originals = self.data / "evidence"
        with self.assertRaises(ValueError):
            runner.run_case(dict(self.case, id="platform"), originals,
                            data_dir=self.data, variant=self.case["old"], build_only=True, force=True)
        for force in (False, True):
            row = runner.run_case(self.case, self.out, data_dir=self.data,
                                  build_only=True, force=force)
            self.assertEqual(row["error"], "")
        self.assertEqual(len(list((self.out / ".replay-retention").glob("*.json"))), 2)

    def test_variant_settings_cannot_relabel_prior_results_even_if_all_skipped(self) -> None:
        settings = {"model": "one", "thinking": "high", "timeout_seconds": 12}
        old_meta = {"variants": {"A": settings}}
        path = runner.write_summary(self.out, [{"group": "t1", "variant": "A"}], meta=old_meta)
        meta_path = self.out / "run_meta.json"
        original = (path.read_bytes(), meta_path.read_bytes())
        for bad in ({"model": "two"}, {"thinking": "low"}, {"timeout_seconds": 42}):
            with self.assertRaisesRegex(ValueError, "变体 A"):
                runner.write_summary(self.out, [], meta={"variants": {"A": {**settings, **bad}}})
            self.assertEqual(original, (path.read_bytes(), meta_path.read_bytes()))
        runner.write_summary(self.out, [{"group": "t1", "variant": "B"}],
                             meta={"variants": {"B": {"model": "two"}}})
        self.assertEqual(len(runner.load_summary(self.out)), 2)

    def test_write_summary_merges_variants(self) -> None:
        runner.write_summary(self.out, [{"group": "t1", "variant": "A", "x": 1}])
        runner.write_summary(self.out, [{"group": "t1", "variant": "B", "x": 2}])
        rows = runner.load_summary(self.out)
        self.assertEqual([(r["group"], r["variant"]) for r in rows], [("t1", "A"), ("t1", "B")])

    def test_write_summary_will_not_swallow_broken_existing_file(self) -> None:
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / "summary.json").write_text("{broken", encoding="utf-8")
        with self.assertRaises(ValueError):
            runner.write_summary(self.out, [{"group": "t1", "variant": "A"}])

    def test_write_summary_sets_row_sha_and_rejects_mixed_cases(self) -> None:
        runner.write_summary(self.out, [{"group": "t1", "variant": "A"}],
                             meta={"cases_sha256": "aaa"})
        rows = runner.load_summary(self.out)
        self.assertEqual(rows[0]["cases_sha256"], "aaa")
        with self.assertRaises(ValueError):
            runner.write_summary(self.out, [{"group": "t1", "variant": "B"}],
                                 meta={"cases_sha256": "bbb"})

    def test_write_summary_keeps_safe_input_and_process_metrics(self) -> None:
        row = {
            "group": "t1", "variant": "A",
            "inputs": {"tool": "a" * 64, "materials": "b" * 64,
                       "task_card": "c" * 64, "navigation": "d" * 64},
            "stats": {
                "input": 10, "output": 2, "cache_read": 3, "cache_write": 4,
                "process": {
                    "bash_repeated": 1, "q_calls_total": 1,
                    "q_subcommands": {"digest": 1}, "tool_output_bytes": 123,
                    "tool_large_outputs": 0,
                },
            },
            "conclusion": "不应进入汇总的答案正文",
        }
        runner.write_summary(self.out, [row], meta={"cases_sha256": "sha"})
        saved = runner.load_summary(self.out)[0]
        self.assertEqual(saved["inputs"], row["inputs"])
        self.assertEqual(saved["stats"]["process"], row["stats"]["process"])
        self.assertNotIn("conclusion", saved)

    def test_load_cases_rejects_unknown_source_and_duplicate_points(self) -> None:
        source = json.loads(runner.CASES_PATH.read_text(encoding="utf-8"))
        source["cases"][0]["source"] = "nope"
        root = temp_dir("judge-eval-source-")
        self.addCleanup(cleanup, root)
        path = root / "cases.json"
        path.write_text(json.dumps(source, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(ValueError):
            runner.load_cases(path)
        source = json.loads(runner.CASES_PATH.read_text(encoding="utf-8"))
        source["cases"][0]["points"] = ["同上", "同上"]
        path.write_text(json.dumps(source, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(ValueError):
            runner.load_cases(path)

if __name__ == "__main__":
    unittest.main()
