"""deploy/workspace_check.py 的离线单元测试。"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

DEPLOY_DIR = Path(__file__).resolve().parents[1]
if str(DEPLOY_DIR) not in sys.path:
    sys.path.insert(0, str(DEPLOY_DIR))

import workspace_check as wc  # noqa: E402
from deploy.tests.support import cleanup, temp_dir


class TempDirMixin(unittest.TestCase):
    def setUp(self) -> None:
        self.path = temp_dir("deploy-wc-")
        self.addCleanup(cleanup, self.path)


class NameTests(unittest.TestCase):
    def test_secret_names(self) -> None:
        for name in ("cloudflare-token.txt", "api_key.env", "my-secret.json", "auth.json"):
            self.assertTrue(wc.is_secret_name(name), name)
        self.assertFalse(wc.is_secret_name("normal.md"))

    def test_plan_names(self) -> None:
        for name in ("HANDOFF-features.md", "RESULT-archive.md", "PLAN.md", "计划.md"):
            self.assertTrue(wc.is_plan_name(name), name)
        self.assertFalse(wc.is_plan_name("readme.md"))


class ParseTests(TempDirMixin):
    def test_parse_tasks_only_reads_active_table(self) -> None:
        path = self.path / "TASKS.md"
        path.write_text(
            "# 任务台账\n\n"
            "| 任务 | 状态 | 主工作区 | 负责人 | 基线提交 | 云端目录 | 计划/交接 | 结果 | 清理状态 |\n"
            "|---|---|---|---|---|---|---|---|---|\n"
            "| A | 执行中 | 本地 | lead | abc | 无 | p | r | pending |\n"
            "\n"
            "## 待清理\n\n"
            "| 目录 | 状态 | 处理规则 |\n"
            "|---|---|---|\n"
            "| /srv/deepseek-watch/work/old | 待核实 | 删除 |\n",
            encoding="utf-8",
        )
        rows = wc.parse_tasks(path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["任务"], "A")
        self.assertEqual(rows[0]["主工作区"], "本地")

    def test_parse_table_row_keeps_escaped_and_code_span_pipes(self) -> None:
        row = "| `deepseek-pipeline.timer|timer` | a \\| b | c |"
        self.assertEqual(
            wc.parse_table_row(row),
            ["`deepseek-pipeline.timer|timer`", "a \\| b", "c"],
        )
        self.assertEqual(
            wc.parse_table_row("| ``a`|b`` | d |"),
            ["``a`|b``", "d"],
        )
        self.assertEqual(
            wc.parse_table_row("| a | b \\|"),
            ["a", "b \\|"],
        )

    def test_parse_tasks_handles_escaped_and_code_span_pipes(self) -> None:
        path = self.path / "TASKS.md"
        path.write_text(
            "| 任务 | 状态 | 主工作区 | 负责人 | 基线提交 | 云端目录 | 计划/交接 | 结果 | 清理状态 |\n"
            "|---|---|---|---|---|---|---|---|---|\n"
            "| A | 执行中 | 本地 | lead | abc | `deepseek-pipeline.timer|timer` "
            "| p \\| q | r | pending |\n"
            "| B | 执行中 | 本地 | lead | abc | 无 | p | r |\n",
            encoding="utf-8",
        )
        rows = wc.parse_tasks(path)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["云端目录"], "`deepseek-pipeline.timer|timer`")
        self.assertEqual(rows[0]["计划/交接"], "p \\| q")
        self.assertEqual(len(rows[0]), 9)
        self.assertEqual(rows[1]["结果"], "r")
        self.assertEqual(rows[1]["清理状态"], "")

    def test_parse_doc_status(self) -> None:
        path = self.path / "x.md"
        path.write_text("> 状态：待确认 · 最后更新：2026-11-16\n", encoding="utf-8")
        self.assertEqual(wc.parse_doc_status(path), "待确认")
        self.assertEqual(wc.parse_doc_updated(path), "2026-11-16")
        path.write_text("# 无状态\n", encoding="utf-8")
        self.assertEqual(wc.parse_doc_status(path), "")


class ScanTests(TempDirMixin):
    def test_scan_temp_flags_secret_and_plan(self) -> None:
        (self.path / "cloudflare-token.txt").write_text("do-not-read", encoding="utf-8")
        (self.path / "HANDOFF-x.md").write_text("plan", encoding="utf-8")
        (self.path / "normal.bin").write_bytes(b"x" * 1024)
        result = wc.scan_temp(self.path, max_temp_mb=0.0001, max_age_days=7)
        self.assertIn("cloudflare-token.txt", result["secret_files"])
        self.assertIn("HANDOFF-x.md", result["plan_files"])
        self.assertTrue(any("密钥" in warning for warning in result["warnings"]))
        self.assertTrue(any("计划" in warning for warning in result["warnings"]))

    def test_scan_docs_warns_missing_status_and_stale_pending(self) -> None:
        old = self.path / "old.md"
        # 用文件头日期而不是 mtime 判断「待确认」是否过期。
        old.write_text("> 状态：待确认 · 最后更新：2020-01-01\n", encoding="utf-8")
        (self.path / "missing.md").write_text("# 没有状态\n", encoding="utf-8")
        (self.path / "done.md").write_text("> 状态：已完成 · 最后更新：2026-11-16\n", encoding="utf-8")
        (self.path / "bad-status.md").write_text("> 状态：随便写写 · 最后更新：2026-11-16\n", encoding="utf-8")
        result = wc.scan_docs(self.path, max_age_days=7)
        self.assertTrue(any("old.md" in warning for warning in result["warnings"]))
        self.assertTrue(any("missing.md" in warning for warning in result["warnings"]))
        self.assertTrue(any("bad-status.md" in warning for warning in result["warnings"]))

    def test_scan_docs_uses_project_management_status_enum(self) -> None:
        for index, status in enumerate(("执行中", "生效中", "已完成", "历史快照", "已作废")):
            (self.path / f"valid-{index}.md").write_text(
                f"> 状态：{status} · 最后更新：2026-12-18\n", encoding="utf-8")
        result = wc.scan_docs(self.path, max_age_days=7)
        self.assertEqual(result["warnings"], [])
        (self.path / "invalid.md").write_text(
            "> 状态：进行中 · 最后更新：2026-12-18\n", encoding="utf-8")
        result = wc.scan_docs(self.path, max_age_days=7)
        self.assertTrue(
            any("invalid.md" in warning and "白名单" in warning
                for warning in result["warnings"]),
            result["warnings"],
        )


class SyncStatusTests(unittest.TestCase):
    def test_sync_exit_status(self) -> None:
        # SSH 不通仅表示未知，不能和真的版本不一致混为一谈。
        for code, stdout, stderr, status, ok in (
            (3, "", "ssh-error Connection refused", "unknown", True),
            (1, "not-synced local=aa server=bb", "", "not-synced", False),
            (0, "synced abc", "", "synced", True),
            (2, "", "invalid input", "error", False),
        ):
            with self.subTest(code=code):
                process = subprocess.CompletedProcess(["python"], code, stdout, stderr)
                with mock.patch.object(wc, "_run", return_value=process):
                    result = wc.check_sync()
                self.assertEqual(result["ok"], ok)
                self.assertEqual(result["status"], status)
                self.assertEqual(result["returncode"], code)

    def test_collect_report_does_not_warn_for_unknown_sync(self) -> None:
        unknown = {"ok": True, "status": "unknown", "output": "ssh-error", "returncode": 3}
        with mock.patch.object(wc, "check_sync", return_value=unknown), \
                mock.patch.object(wc, "check_git", return_value={"ok": True, "dirty": False, "status": "", "head": "abc"}), \
                mock.patch.object(wc, "scan_temp", return_value={"warnings": []}), \
                mock.patch.object(wc, "scan_stray_temp", return_value={"entries": [], "warnings": []}), \
                mock.patch.object(wc, "scan_docs", return_value={"documents": [], "warnings": []}), \
                mock.patch.object(wc, "parse_tasks", return_value=[]):
            report = wc.collect_report()
        self.assertFalse(any("sync_server --check" in warning for warning in report["warnings"]))
        self.assertEqual(report["sync"]["status"], "unknown")


class MaskedUnitTests(unittest.TestCase):
    def test_masked_timer_and_service_are_reported(self) -> None:
        output = (
            "===WATCH===\n"
            "WATCH\tdeepseek-watch-push.timer\tinactive\tmasked\t120\n"
            "WATCH\tdeepseek-webwatch.timer\tactive\tenabled\t120\n"
            "WATCH\tdocwatch-v2.timer\tactive\tenabled\t120\n"
            "WATCH_SERVICE\tdeepseek-watch-push.service\tinactive\tmasked\tmasked\n"
        )
        with mock.patch.object(wc, "_run", return_value=subprocess.CompletedProcess(["ssh"], 0, output, "")):
            result = wc.scan_cloud(tasks=[])
        self.assertTrue(any("masked" in warning for warning in result["warnings"]))
        self.assertEqual(result["watch_timers"]["deepseek-watch-push.timer"]["enabled"], "masked")
        self.assertEqual(result["watch_service"]["enabled"], "masked")


class CloudScanTests(unittest.TestCase):
    NOW = 1_800_000_000

    def _scan(self, tasks: list[dict[str, str]], task_lines: list[str]) -> dict:
        output = "\n".join(task_lines + [
            "===WATCH===",
            "WATCH\tdocwatch-v2.timer\tinactive\tdisabled\t0",
            "WATCH\tdeepseek-webwatch.timer\tinactive\tdisabled\t0",
            "WATCH\tdeepseek-watch-push.timer\tinactive\tdisabled\t0",
            f"WATCH\tdeepseek-pipeline.timer\tactive\tenabled\t{self.NOW - 60}",
            f"WATCH\tdeepseek-pipeline-full.timer\tactive\tenabled\t{self.NOW - 60}",
            f"WATCH\tdeepseek-pipeline-daily.timer\tactive\tenabled\t{self.NOW - 60}",
            f"WATCH\tdeepseek-judge.timer\tactive\tenabled\t{self.NOW - 60}",
        ]) + "\n"
        process = subprocess.CompletedProcess(["ssh"], 0, output, "")
        with mock.patch.object(wc, "_run", return_value=process), \
                mock.patch.object(wc.time, "time", return_value=self.NOW):
            return wc.scan_cloud(tasks=tasks)

    def test_cloud_script_scans_non_hidden_dirs_and_marks_task_like(self) -> None:
        script = wc._cloud_script()
        self.assertIn('case "$name" in .*) continue ;; esac', script)
        self.assertNotIn('case "$name" in deepseek-*)', script)
        self.assertIn("judge_agent.log", script)
        self.assertIn("task=yes", script)

    def test_cloud_dir_regex_strips_chinese_annotation(self) -> None:
        match = wc.CLOUD_DIR_RE.search(
            "/srv/deepseek-watch/work/judge-speedup-20261215（隔离临时，保留对照证据）")
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "judge-speedup-20261215")
        match = wc.CLOUD_DIR_RE.search("/srv/deepseek-watch/work/plain-dir（临时，已清理）/")
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "plain-dir")

    def test_registered_cloud_dir_with_annotation_is_not_unregistered(self) -> None:
        tasks = [{
            "云端目录": "/srv/deepseek-watch/work/judge-speedup-20261215（隔离临时，保留对照证据）",
            "状态": "已完成",
            "清理状态": "",
        }]
        result = self._scan(tasks, [
            f"TASK\tjudge-speedup-20261215\t{self.NOW}\tyes\tyes\tabc\tno",
        ])
        self.assertEqual(result["warnings"], [])
        self.assertTrue(result["tasks"][0]["registered"])

    def test_unregistered_dir_only_warns_when_task_like(self) -> None:
        result = self._scan([], [
            f"TASK\tplain-dir\t{self.NOW}\tno\tno\t\tno",
            f"TASK\ttask-dir\t{self.NOW}\tno\tno\t\tno",
            f"TASK\treal-task\t{self.NOW}\tyes\tno\t\tyes",
        ])
        self.assertFalse(any("plain-dir" in warning for warning in result["warnings"]))
        self.assertFalse(any("task-dir" in warning for warning in result["warnings"]))
        self.assertTrue(any("real-task" in warning and "未登记" in warning
                            for warning in result["warnings"]), result["warnings"])

    def test_six_column_legacy_task_rows_still_parse(self) -> None:
        result = self._scan(
            [{"云端目录": "/srv/deepseek-watch/work/registered-dir", "状态": "已完成", "清理状态": ""}],
            [
                f"TASK\tregistered-dir\t{self.NOW}\tyes\tno\tabc",
                f"TASK\tlegacy-plain\t{self.NOW}\tno\tno\t",
                f"TASK\tlegacy-task\t{self.NOW}\tyes\tno\t",
            ],
        )
        self.assertTrue(any("legacy-task" in warning and "未登记" in warning
                            for warning in result["warnings"]), result["warnings"])
        self.assertFalse(any("legacy-plain" in warning for warning in result["warnings"]))
        self.assertFalse(any("registered-dir" in warning for warning in result["warnings"]))

    def test_cleaned_annotation_in_cloud_dir_suppresses_missing_warning(self) -> None:
        result = self._scan(
            [{"云端目录": "/srv/deepseek-watch/work/old-task（临时，已清理）",
              "状态": "已完成", "清理状态": ""}],
            [],
        )
        self.assertFalse(any("old-task" in warning for warning in result["warnings"]))
        result = self._scan(
            [{"云端目录": "/srv/deepseek-watch/work/missing-task",
              "状态": "已完成", "清理状态": ""}],
            [],
        )
        self.assertTrue(any("missing-task" in warning and "不存在" in warning
                            for warning in result["warnings"]), result["warnings"])


class TimerTransitionTests(unittest.TestCase):
    """切换窗口：旧 timer 停了 / 删了，自检不能拿旧口径一直报警。"""

    # 与下面的 systemctl 样例使用同一时钟，避免样例时间过期。
    NOW = 1_800_000_000

    def scan(self, output: str) -> dict:
        if "deepseek-judge.timer" not in output:
            output += f"WATCH\tdeepseek-judge.timer\tactive\tenabled\t{self.NOW - 60}\n"
        process = subprocess.CompletedProcess(["ssh"], 0, output, "")
        with mock.patch.object(wc, "_run", return_value=process), \
                mock.patch.object(wc.time, "time", return_value=self.NOW):
            return wc.scan_cloud(tasks=[])

    def test_pipeline_running_means_legacy_timers_are_not_required(self) -> None:
        """切换后：旧 timer 停掉、新 timer 在跑 → 不该报旧 timer。"""
        output = (
            "===WATCH===\n"
            "WATCH\tdocwatch-v2.timer\tinactive\tdisabled\t0\n"
            "WATCH\tdeepseek-webwatch.timer\tinactive\tdisabled\t0\n"
            "WATCH\tdeepseek-watch-push.timer\tinactive\tdisabled\t0\n"
            "WATCH\tdeepseek-pipeline.timer\tactive\tenabled\t1800000000\n"
            "WATCH\tdeepseek-pipeline-full.timer\tactive\tenabled\t1800000000\n"
            "WATCH\tdeepseek-pipeline-daily.timer\tactive\tenabled\t1800000000\n"
        )
        result = self.scan(output)
        self.assertEqual([w for w in result["warnings"] if "timer" in w], [])

    def test_removed_legacy_timers_fall_back_to_pipeline_checks(self) -> None:
        """旧 timer 删掉以后：要开始按新 timer 检查，不能因为「读不到旧 timer」而静默。"""
        output = (
            "===WATCH===\n"
            "WATCH\tdeepseek-pipeline.timer\tinactive\tdisabled\t0\n"
            "WATCH\tdeepseek-pipeline-full.timer\tinactive\tdisabled\t0\n"
            "WATCH\tdeepseek-pipeline-daily.timer\tinactive\tdisabled\t0\n"
        )
        result = self.scan(output)
        warnings = [w for w in result["warnings"] if "timer" in w]
        self.assertTrue(any("deepseek-pipeline.timer" in w for w in warnings), warnings)

    def test_today_legacy_group_is_still_checked(self) -> None:
        """今天：旧 timer 在跑、新 timer 只安装未启用 → 仍按旧口径检查。"""
        output = (
            "===WATCH===\n"
            "WATCH\tdocwatch-v2.timer\tinactive\tdisabled\t0\n"
            "WATCH\tdeepseek-webwatch.timer\tactive\tenabled\t1800000000\n"
            "WATCH\tdeepseek-watch-push.timer\tactive\tenabled\t1800000000\n"
            "WATCH\tdeepseek-pipeline.timer\tinactive\tdisabled\t0\n"
            "WATCH\tdeepseek-pipeline-full.timer\tinactive\tdisabled\t0\n"
            "WATCH\tdeepseek-pipeline-daily.timer\tinactive\tdisabled\t0\n"
        )
        result = self.scan(output)
        self.assertTrue(any("docwatch-v2.timer" in w for w in result["warnings"]))

    def test_switch_window_reports_missing_full_timer_not_legacy_noise(self) -> None:
        """切换后漏启用全量轮：报缺的那条，不能回落到旧链报 9 条假告警。"""
        output = (
            "===WATCH===\n"
            "WATCH\tdocwatch-v2.timer\tinactive\tdisabled\t0\n"
            "WATCH\tdeepseek-webwatch.timer\tinactive\tdisabled\t0\n"
            "WATCH\tdeepseek-watch-push.timer\tinactive\tdisabled\t0\n"
            "WATCH\tdeepseek-pipeline.timer\tactive\tenabled\t1800000000\n"
            "WATCH\tdeepseek-pipeline-full.timer\tinactive\tdisabled\t0\n"
            "WATCH\tdeepseek-pipeline-daily.timer\tactive\tenabled\t1800000000\n"
        )
        result = self.scan(output)
        warnings = [w for w in result["warnings"] if "timer" in w]
        self.assertTrue(any("deepseek-pipeline-full.timer" in w for w in warnings), warnings)
        self.assertFalse(
            any(name in w for w in warnings
                for name in ("docwatch-v2.timer", "deepseek-webwatch.timer",
                             "deepseek-watch-push.timer")),
            warnings,
        )

    def test_removed_legacy_units_use_real_systemctl_output(self) -> None:
        """旧 timer 删掉后 systemctl 给的是 inactive / not-found，不是空串。"""
        output = (
            "===WATCH===\n"
            "WATCH\tdocwatch-v2.timer\tinactive\tnot-found\t0\n"
            "WATCH\tdeepseek-webwatch.timer\tinactive\tnot-found\t0\n"
            "WATCH\tdeepseek-watch-push.timer\tinactive\tnot-found\t0\n"
            "WATCH\tdeepseek-pipeline.timer\tactive\tenabled\t1800000000\n"
            "WATCH\tdeepseek-pipeline-full.timer\tinactive\tdisabled\t0\n"
            "WATCH\tdeepseek-pipeline-daily.timer\tactive\tenabled\t1800000000\n"
        )
        result = self.scan(output)
        warnings = [w for w in result["warnings"] if "timer" in w]
        self.assertTrue(any("deepseek-pipeline-full.timer" in w for w in warnings), warnings)
        self.assertFalse(any("not-found" in w for w in warnings), warnings)

    def test_pipeline_timer_health_by_cadence(self) -> None:
        # 只改动目标 timer；全量和日报的过期阈值是 26 小时，轻量轮是 2 小时。
        disabled = "inactive\tdisabled\t0"
        legacy = ("docwatch-v2.timer", "deepseek-webwatch.timer", "deepseek-watch-push.timer")
        light, full = "deepseek-pipeline.timer", "deepseek-pipeline-full.timer"
        daily, judge = "deepseek-pipeline-daily.timer", "deepseek-judge.timer"
        for name, age_hours, expected in (
            (full, 15, None),
            (daily, 15, None),
            (daily, None, "不是 active"),
            (judge, None, "不是 active"),
            (daily, 27, "未触发"),
            (light, 3, "未触发"),
        ):
            with self.subTest(timer=name, age_hours=age_hours):
                rows = dict.fromkeys(legacy, disabled)
                rows.update(dict.fromkeys((light, full, daily), f"active\tenabled\t{self.NOW - 300}"))
                rows[name] = (disabled if age_hours is None
                              else f"active\tenabled\t{self.NOW - age_hours * 3600}")
                output = "===WATCH===\n" + "".join(f"WATCH\t{key}\t{row}\n" for key, row in rows.items())
                warnings = [w for w in self.scan(output)["warnings"] if "timer" in w]
                if expected is None:
                    self.assertEqual(warnings, [])
                else:
                    self.assertTrue(any(name in w and expected in w for w in warnings), warnings)


class StrayTempTests(TempDirMixin):
    def test_scan_stray_temp_reports_nonempty_dirs(self) -> None:
        (self.path / ".verify_tmp").mkdir()
        (self.path / ".verify_tmp" / "probe.py").write_text("x", encoding="utf-8")
        (self.path / "deploy" / "tests" / ".tmp-abc").mkdir(parents=True)
        (self.path / "deploy" / "tests" / ".tmp-abc" / "t.py").write_text("x", encoding="utf-8")
        (self.path / "deploy" / "tests" / ".tmp-def").mkdir(parents=True)
        (self.path / "deploy" / "tests" / ".tmp-def" / "u.py").write_text("x", encoding="utf-8")
        result = wc.scan_stray_temp(self.path)
        self.assertEqual(len(result["entries"]), 3)
        self.assertEqual(len(result["warnings"]), 3)

    def test_scan_stray_temp_ignores_empty_dirs(self) -> None:
        (self.path / ".verify_tmp").mkdir()
        result = wc.scan_stray_temp(self.path)
        self.assertEqual(result["entries"], [])
        self.assertEqual(result["warnings"], [])


if __name__ == "__main__":
    unittest.main()
