"""tools/replay_batch.py 的自测：日志摊平与版本发现。

回放驱动器本身不产生判读结果，它只做两件容易错的事：
一、从 judge_agent.log 的 JSONL 里数出轮次 / 工具 / 用量（数错了整张汇总表就是假的）；
二、按时间找出相邻两版（找错了就会拿同一版和自己比，白跑一次）。
这两件事都能离线验，不必真的启 judge_agent。
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
for extra in (ROOT, ROOT / "tools"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import replay_batch  # noqa: E402
from pipeline import judge_agent  # noqa: E402
from tools.tests.support import cleanup, temp_dir  # noqa: E402


class SelectTests(unittest.TestCase):
    """挑组：随机必须在截断之前抽，否则样本永远只落在前 N 组。"""

    def groups(self, count: int = 20) -> list[dict]:
        return [{"tag": "%02d-t" % (index + 1), "target": "t"} for index in range(count)]

    def test_only_filters_by_group_number(self) -> None:
        picked = replay_batch.select(self.groups(), only="03,07")
        self.assertEqual([group["tag"] for group in picked], ["03-t", "07-t"])

    def test_seed_controls_group_selection(self) -> None:
        first = replay_batch.select(self.groups(), pick=5, seed=7)
        self.assertEqual(first, replay_batch.select(self.groups(), pick=5, seed=7))
        self.assertNotEqual(first, replay_batch.select(self.groups(), pick=5, seed=8))

    def test_random_is_drawn_before_limit(self) -> None:
        """只留 3 组时，抽中的组不能全落在前 3 个里。"""
        tags = set()
        for seed in range(40):
            picked = replay_batch.select(self.groups(), pick=3, seed=seed, limit=3)
            tags.update(group["tag"] for group in picked)
        self.assertGreater(len(tags), 3)

    def test_pick_larger_than_available_keeps_all(self) -> None:
        picked = replay_batch.select(self.groups(4), pick=10, seed=1)
        self.assertEqual(len(picked), 4)

    def test_picked_groups_keep_original_order(self) -> None:
        picked = replay_batch.select(self.groups(), pick=8, seed=3)
        tags = [group["tag"] for group in picked]
        self.assertEqual(tags, sorted(tags))


class ReplayBatchTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("replay_batch_")
        self.addCleanup(cleanup, self.root)

    def write_log(self, events) -> Path:
        path = self.root / "judge_agent.log"
        path.write_text(
            "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n",
            encoding="utf-8")
        return path


class RootManifestPairTests(ReplayBatchTestBase):
    def test_root_manifest_has_its_own_channel(self) -> None:
        same, old, new = b'{"file_count": 1}', b'{"bytes": 1}', b'{"bytes": 2}'
        for before, after in ((same, same), (old, new), (None, b"{}"), (b"{}", None)):
            with self.subTest(before=before, after=after):
                dirs = (self.root / "old", self.root / "new")
                for directory, data in zip(dirs, (before, after)):
                    directory.mkdir(exist_ok=True)
                    path = directory / "manifest.json"
                    if data is None:
                        path.unlink(missing_ok=True)
                    else:
                        path.write_bytes(data)
                expected = ([("manifest.json", "manifest.json", before, after)]
                            if before is not None and after is not None and before != after else [])
                self.assertEqual(replay_batch.root_manifest_pair(*dirs), expected)


class AnswerLoadingTests(ReplayBatchTestBase):
    def _workspace(self, *, answer=None, pending=None) -> Path:
        dest = self.root / "work"
        dest.mkdir(parents=True, exist_ok=True)
        if answer is not None:
            (dest / judge_agent.ANSWER_NAME).write_text(
                json.dumps(answer, ensure_ascii=False), encoding="utf-8")
        if pending is not None:
            (dest / judge_agent.PENDING_NAME).write_text(
                json.dumps(pending, ensure_ascii=False), encoding="utf-8")
        return dest

    def assert_no_answer(self, summary: dict) -> None:
        self.assertFalse(summary["answer_written"])
        self.assertIsNone(summary["level"])
        self.assertEqual(summary["conclusion_chars"], 0)
        self.assertEqual(summary["evidence"], 0)

    def test_pending_marker_blocks_side_draft(self) -> None:
        draft = {
            "level": 3,
            "title": "旁留草稿",
            "summary_points": ["草稿要点"],
            "conclusion": "草稿结论。",
            "analysis": {"sections": [{"title": "草稿", "text": "草稿内容。"}]},
            "impacts": ["无"],
            "evidence": [],
        }
        dest = self._workspace(
            answer=draft,
            pending={"status": "pending_evidence", "reason": "缺官网原文"})
        with self.assertRaises(judge_agent.PendingEvidenceError):
            judge_agent.read_answer(dest)
        self.assertEqual(replay_batch.load_answer(dest), {})
        self.assert_no_answer(replay_batch.answer_summary(dest, failed=False))
        self.assert_no_answer(replay_batch.answer_summary(dest, failed=True))

    def test_malformed_pending_marker_also_blocks_side_draft(self) -> None:
        dest = self._workspace(answer={"level": 2, "conclusion": "草稿"}, pending={})
        self.assertEqual(replay_batch.load_answer(dest), {})
        self.assert_no_answer(replay_batch.answer_summary(dest, failed=False))

    def test_failed_run_ignores_side_draft_without_pending(self) -> None:
        dest = self._workspace(answer={"level": 2, "conclusion": "草稿", "evidence": [{}]})
        self.assert_no_answer(replay_batch.answer_summary(dest, failed=True))

    def test_valid_answer_is_loaded_without_pending(self) -> None:
        answer = {
            "level": 2,
            "title": "有效答案",
            "summary_points": ["要点"],
            "conclusion": "结论。",
            "analysis": {"sections": [{"title": "段", "text": "内容。"}]},
            "impacts": ["无"],
            "evidence": [],
        }
        dest = self._workspace(answer=answer)
        self.assertEqual(replay_batch.load_answer(dest), answer)
        summary = replay_batch.answer_summary(dest, failed=False)
        self.assertTrue(summary["answer_written"])
        self.assertEqual(summary["level"], 2)
        self.assertEqual(summary["conclusion_chars"], len("结论。"))
        self.assertEqual(summary["evidence"], 0)


class ParsePiLogTests(ReplayBatchTestBase):
    def test_counts_turns_tools_and_usage(self):
        path = self.write_log([
            {"type": "session", "id": "x"},
            {"type": "turn_start"},
            {"type": "tool_execution_start", "toolName": "bash"},
            {"type": "tool_execution_end", "toolName": "bash", "isError": False,
             "durationMs": 1200},
            {"type": "message_end", "message": {
                "role": "assistant",
                "usage": {"input": 100, "output": 20, "cacheRead": 900,
                          "cacheWrite": 0, "cost": {"total": 0.5}}, "durationMs": 4005}},
            {"type": "turn_start"},
            {"type": "tool_execution_start", "toolName": "read"},
            {"type": "tool_execution_end", "toolName": "read", "isError": True,
             "durationMs": 300},
            {"type": "message_end", "message": {
                "role": "assistant",
                "usage": {"input": 50, "output": 10, "cacheRead": 100,
                          "cost": {"total": 0.25}}}},
        ])
        stats = replay_batch.parse_pi_log(path)
        self.assertEqual(stats["turns"], 2)
        self.assertEqual(stats["tool_calls"], 2)
        self.assertEqual(stats["tool_errors"], 1)
        self.assertEqual(stats["input"], 150)
        self.assertEqual(stats["output"], 30)
        self.assertEqual(stats["cache_read"], 1000)
        self.assertAlmostEqual(stats["cost"], 0.75)
        self.assertEqual(stats["by_tool"], {"bash": 1, "read": 1})
        self.assertEqual(stats["slowest"][0], {"kind": "model", "ms": 4005, "turn": 1})
        self.assertIn({"kind": "tool", "tool": "bash", "ms": 1200}, stats["slowest"])

    def test_ignores_tool_message_usage(self):
        """工具结果的 message_end 没有 usage，不能被当成一次模型用量。"""
        path = self.write_log([
            {"type": "message_end", "message": {
                "role": "toolResult", "toolName": "bash", "usage": None}},
            {"type": "message_end", "message": {
                "role": "assistant", "usage": {"input": 7, "output": 3}}},
        ])
        stats = replay_batch.parse_pi_log(path)
        self.assertEqual(stats["input"], 7)
        self.assertEqual(stats["output"], 3)

    def test_missing_file_is_zeroed(self):
        stats = replay_batch.parse_pi_log(self.root / "nope.log")
        self.assertEqual(stats["turns"], 0)
        self.assertEqual(stats["tool_calls"], 0)
        self.assertEqual(stats["cost"], 0.0)

    def test_garbage_lines_do_not_raise(self):
        path = self.root / "judge_agent.log"
        path.write_text(
            "not json\n{\"type\":\"turn_start\"}\n{broken\n"
            "{\"type\":\"message_end\",\"message\":{\"role\":\"assistant\","
            "\"usage\":{\"input\":1}}}\n",
            encoding="utf-8")
        stats = replay_batch.parse_pi_log(path)
        self.assertEqual(stats["turns"], 1)
        self.assertEqual(stats["input"], 1)


class DiscoverTests(ReplayBatchTestBase):
    def test_adjacent_versions_only(self):
        base = self.root / "evidence" / "platform"
        for name in ("2026-12-06T11-54-37", "2026-12-07T19-11-25",
                     "2026-12-08T23-00-00", "2026-12-08T23-00-00-10",
                     "2026-12-08T23-00-00-9", "pending"):
            (base / name).mkdir(parents=True, exist_ok=True)
        (base / "latest.json").write_text("{}", encoding="utf-8")
        groups = replay_batch.discover(self.root, ["platform"])
        self.assertEqual([(g["old"], g["new"]) for g in groups], [
            ("2026-12-06T11-54-37", "2026-12-07T19-11-25"),
            ("2026-12-07T19-11-25", "2026-12-08T23-00-00"),
            ("2026-12-08T23-00-00", "2026-12-08T23-00-00-9"),
            ("2026-12-08T23-00-00-9", "2026-12-08T23-00-00-10"),
        ])

    def test_missing_target_is_skipped(self):
        groups = replay_batch.discover(self.root, ["platform", "nope"])
        self.assertEqual(groups, [])


class ReplayModelTests(ReplayBatchTestBase):
    def test_parser_defaults_to_replay_model_and_allows_override(self) -> None:
        parser = replay_batch._build_parser()
        self.assertEqual(parser.parse_args([]).model, replay_batch.REPLAY_MODEL)
        self.assertEqual(
            parser.parse_args(["--model", "custom/replay-model"]).model,
            "custom/replay-model")

    def test_real_run_pi_rejects_existing_answer_and_records_selected_model(self) -> None:
        group = {
            "tag": "01-platform",
            "target": "platform",
            "old": "2026-01-01T00-00-00",
            "new": "2026-01-02T00-00-00",
        }
        cases = (
            ({}, replay_batch.REPLAY_MODEL),
            ({"model": None}, replay_batch.REPLAY_MODEL),
            ({"model": replay_batch.REPLAY_MODEL}, replay_batch.REPLAY_MODEL),
            ({"model": "custom/replay-model"}, "custom/replay-model"),
        )
        for index, (options, expected) in enumerate(cases):
            with self.subTest(options=options):
                dest = self.root / f"work-{index}"
                dest.mkdir()
                (dest / judge_agent.ANSWER_NAME).write_text("{}", encoding="utf-8")
                result = replay_batch.run_group(
                    group, dest, 0.0, defer_retention=True, **options)
                self.assertEqual(result["requested_model"], expected)
                self.assertIn("工作区已有前次判读结果", result["error"])


if __name__ == "__main__":
    unittest.main()
