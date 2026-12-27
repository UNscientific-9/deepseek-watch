"""判读评测过程指标与输入指纹的真实文件测试。"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from tools import replay_batch
from tools.judge_eval import metrics, report, runner
from tools.tests.support import cleanup, temp_dir


def write_log(path: Path, items: list[dict]) -> None:
    with path.open("w", encoding="utf-8") as stream:
        for item in items:
            stream.write(json.dumps(item, ensure_ascii=False) + "\n")


class ProcessMetricTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("judge-eval-metrics-")
        self.addCleanup(cleanup, self.root)

    def test_stream_counts_real_events_trace_repeats_clipping_and_large_outputs(self) -> None:
        first = (
            "python3 tools/q.py trace SECRET_QUERY --ctx 3 && "
            "python3 tools/q.py get H1 | head -n 20 "
            "# SECRET_COMMAND_MARKER"
        )
        second = (
            "python3 -u tools/q.py find SECRET_QUERY --full | sed -n '1,20p'"
        )
        items = [
            {"type": "tool_execution_start", "toolName": "bash", "args": {"command": first}},
            {"type": "tool_execution_end", "toolName": "bash", "isError": False,
             "result": {"content": [{"type": "text", "text": "A" * 30720}]}},
            {"type": "tool_execution_start", "toolName": "bash", "args": {"command": first}},
            {"type": "tool_execution_end", "toolName": "bash", "isError": True,
             "result": {"content": [{"type": "text", "text": "B" * 30719}]}},
            {"type": "tool_execution_start", "toolName": "bash", "args": {"command": second}},
            {"type": "tool_execution_end", "toolName": "bash", "isError": False,
             "result": {"content": [{"type": "text", "text": "ok"}]}},
            {"type": "tool_execution_start", "toolName": "bash",
             "args": {"command": "python3 tools/q.py get head"}},
            {"type": "tool_execution_end", "toolName": "bash", "isError": False,
             "result": {"content": [{"type": "text", "text": "x"}]}},
            {"type": "tool_execution_start", "toolName": "bash",
             "args": {"command": "head -n 5 old/a.txt"}},
            {"type": "tool_execution_end", "toolName": "read", "isError": True,
             "result": {"content": [{"type": "text", "text": "err"}]}},
            {"type": "tool_execution_start", "toolName": "read", "args": {"path": "old/a.txt"}},
            {"type": "tool_execution_end", "toolName": "read", "isError": False,
             "result": {"content": [{"type": "text", "text": "read"}]}},
        ]
        path = self.root / "judge_agent.log"
        write_log(path, items)

        stats = metrics.stream_pi_process(path)

        self.assertEqual(stats["bash_commands"], 5)
        self.assertEqual(stats["bash_repeated"], 1)
        self.assertEqual(stats["q_calls_total"], 6)
        self.assertEqual(stats["q_subcommands"], {"trace": 2, "find": 1, "get": 3})
        self.assertEqual(stats["head_sed_calls"], 4)
        self.assertEqual(stats["q_head_sed_calls"], 3)
        self.assertEqual(stats["tool_output_bytes"], 61449)
        self.assertEqual(stats["tool_large_outputs"], 1)
        serialized = json.dumps(stats, ensure_ascii=False)
        self.assertNotIn("SECRET_COMMAND_MARKER", serialized)
        self.assertNotIn("SECRET_QUERY", serialized)
        self.assertNotIn("tools/q.py", serialized)

    def test_report_counts_search_kinds_only_when_available(self) -> None:
        path = self.root / "judge_agent.log"
        write_log(path, [{"type": "tool_execution_start", "toolName": "bash",
                          "args": {"command": "python3 -c 'print(private_example[5:15])'"}}])
        rows = [{"group": "old", "stats": {"process": {"script_total": 3}}}]
        self.assertNotIn("有细分记录", report.render_report(rows))
        rows.append({"group": "new", "stats": runner._run_stats(self.root, {})})
        output = report.render_report(rows)
        self.assertIn("有细分记录的定位脚本 1 次", output)
        self.assertIn("字符截取 1", output)
        self.assertNotIn("private_example", output)

    def test_missing_malformed_and_partial_logs_are_zero_safe(self) -> None:
        missing = metrics.stream_pi_process(self.root / "missing.log")
        self.assertEqual(missing, metrics.empty_process_metrics())

        path = self.root / "partial.log"
        path.write_text(
            "not json\n"
            + json.dumps({"type": "tool_execution_start", "toolName": "bash",
                          "args": 123}, ensure_ascii=False)
            + "\n"
            + json.dumps({"type": "tool_execution_start", "toolName": "bash",
                          "args": {"command": "python3 -u tools/q.py quote new/a.txt:1"}},
                         ensure_ascii=False)
            + "\n{\"type\":",
            encoding="utf-8",
        )
        stats = metrics.stream_pi_process(path)
        self.assertEqual(stats["bash_commands"], 2)
        self.assertEqual(stats["q_calls_total"], 1)
        self.assertEqual(stats["q_subcommands"], {"quote": 1})
        self.assertEqual(stats["tool_output_bytes"], 0)

    def test_runner_keeps_model_usage_and_adds_streamed_process_metrics(self) -> None:
        path = self.root / "judge_agent.log"
        write_log(path, [
            {"type": "turn_start"},
            {"type": "tool_execution_start", "toolName": "bash",
             "args": {"command": "python3 tools/q.py digest"}},
            {"type": "tool_execution_end", "toolName": "bash", "isError": True,
             "result": {"content": [{"type": "text", "text": "x" * 30720}]}},
            {"type": "message_end", "message": {
                "role": "assistant",
                "usage": {"input": 101, "output": 22, "cacheRead": 303,
                          "cacheWrite": 44, "cost": {"total": 0.5}},
            }},
        ])
        existing = replay_batch.parse_pi_log(path)
        stats = runner._run_stats(self.root, existing)
        self.assertEqual(stats["input"], 101)
        self.assertEqual(stats["output"], 22)
        self.assertEqual(stats["cache_read"], 303)
        self.assertEqual(stats["cache_write"], 44)
        self.assertEqual(stats["tool_errors"], 1)
        self.assertAlmostEqual(stats["cost"], 0.5)
        self.assertEqual(stats["process"]["q_subcommands"], {"digest": 1})
        self.assertEqual(stats["process"]["tool_output_bytes"], 30720)
        self.assertEqual(stats["process"]["tool_large_outputs"], 1)


class InputFingerprintTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("judge-eval-fingerprint-")
        self.addCleanup(cleanup, self.root)
        (self.root / "old" / "task").mkdir(parents=True)
        (self.root / "new" / "task").mkdir(parents=True)
        (self.root / "tools").mkdir()
        (self.root / "old" / "task" / "a.js").write_text("old\n", encoding="utf-8")
        (self.root / "new" / "task" / "a.js").write_text("new\n", encoding="utf-8")
        (self.root / "full.diff").write_text("--- old\n+++ new\n", encoding="utf-8")
        (self.root / "index.md").write_text("# index\n", encoding="utf-8")
        (self.root / "metadata.json").write_text(
            json.dumps({"generated_at": "one", "stats": {"files": 1}}), encoding="utf-8")
        (self.root / metrics.NAVIGATION_NAME).write_text("navigation\n", encoding="utf-8")
        (self.root / "tools" / "q.py").write_text("tool v1\n", encoding="utf-8")

    def test_fingerprints_cover_existing_inputs_without_reading_answer_or_logs(self) -> None:
        first = metrics.fingerprint_inputs(self.root, task_card="task card v1")
        self.assertEqual(set(first), {"tool", "materials", "task_card", "navigation"})
        self.assertTrue(all(len(value) == 64 for value in first.values()))
        self.assertEqual(first, metrics.fingerprint_inputs(self.root, task_card="task card v1"))

        (self.root / "analysis.json").write_text("SECRET ANSWER", encoding="utf-8")
        (self.root / "judge_agent.log").write_text("SECRET LOG", encoding="utf-8")
        self.assertEqual(first, metrics.fingerprint_inputs(self.root, task_card="task card v1"))

        (self.root / "metadata.json").write_text(
            json.dumps({"generated_at": "two", "stats": {"files": 1}}), encoding="utf-8")
        self.assertEqual(first, metrics.fingerprint_inputs(self.root, task_card="task card v1"))

        (self.root / "new" / "task" / "a.js").write_text("changed\n", encoding="utf-8")
        changed_material = metrics.fingerprint_inputs(self.root, task_card="task card v1")
        self.assertNotEqual(first["materials"], changed_material["materials"])
        self.assertEqual(first["tool"], changed_material["tool"])
        self.assertEqual(first["task_card"], changed_material["task_card"])
        self.assertEqual(first["navigation"], changed_material["navigation"])

        changed_card = metrics.fingerprint_inputs(self.root, task_card="task card v2")
        self.assertNotEqual(changed_material["task_card"], changed_card["task_card"])
        (self.root / metrics.NAVIGATION_NAME).write_text("navigation v2\n", encoding="utf-8")
        changed_nav = metrics.fingerprint_inputs(self.root, task_card="task card v1")
        self.assertNotEqual(first["navigation"], changed_nav["navigation"])
        (self.root / "tools" / "q.py").write_text("tool v2\n", encoding="utf-8")
        changed_tool = metrics.fingerprint_inputs(self.root, task_card="task card v1")
        self.assertNotEqual(first["tool"], changed_tool["tool"])
        (self.root / "tools" / "helper.py").write_text("helper\n", encoding="utf-8")
        added_tool = metrics.fingerprint_inputs(self.root, task_card="task card v1")
        self.assertNotEqual(changed_tool["tool"], added_tool["tool"])

if __name__ == "__main__":
    unittest.main()
