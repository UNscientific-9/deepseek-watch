"""trigger_case：只读事件 → 快照映射的离线测试。"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import unittest
from pathlib import Path

from tools.tests.support import cleanup, temp_dir

ROOT = Path(__file__).resolve().parents[2]
VISUAL_DIR = ROOT / "tools" / "frontend-visual"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(
        "frontend_visual_" + name.replace("-", "_"), VISUAL_DIR / f"{name}.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载 " + name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


trigger = _load("trigger_case")


def _event(event_id: str, commit_new: str = "46064d2f", commit_old: str = "589c8931") -> dict:
    return {
        "id": event_id,
        "source": event_id.split(":")[1] if event_id.startswith("web:") else "",
        "title": "Chat 新增本轮用量明细",
        "level": 2,
        "changed_at": "2026-11-26T11:21:04Z",
        "payload": {
            "commit_id": commit_new,
            "changes": [{"kind": "commit", "old": commit_old, "new": commit_new}],
            "analysis": {"visible_changes": ["一", "二", "三"]},
        },
    }


class MapEventTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("trigger-case-")
        for name in (
            "20261121T032814Z-74b5f95e",
            "20261123T112107Z-eec5cf91",
            "20261125T070545Z-589c8931",
            "20261126T112104Z-46064d2f",
        ):
            (self.root / "chat" / name).mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        cleanup(self.root)

    def test_exact_mapping_picks_previous_snapshot(self) -> None:
        result = trigger.map_event(_event("web:chat:20261126T112104Z-2e5c5eda"), self.root)
        self.assertEqual(result["state"], "mapped_exact")
        self.assertEqual(result["before"]["snapshot"], "20261125T070545Z-589c8931")
        self.assertEqual(result["after"]["snapshot"], "20261126T112104Z-46064d2f")
        self.assertTrue(result["commits"]["match"])
        self.assertTrue(result["commits"]["before_match"])
        self.assertEqual(result["visible_change_count"], 3)
        self.assertEqual(result["case"], {"case": "chat-home", "mode": "scenario", "scenario": "chat-home"})
        self.assertIn("--scenario chat-home", result["suggested_command"])

    def test_commit_mismatch_is_flagged(self) -> None:
        result = trigger.map_event(
            _event("web:chat:20261126T112104Z-2e5c5eda", commit_new="deadbeef"), self.root)
        self.assertEqual(result["state"], "mapped_commit_mismatch")
        self.assertFalse(result["commits"]["match"])
        self.assertEqual(result["after"]["snapshot"], "20261126T112104Z-46064d2f")

    def test_missing_commit_marks_unverified(self) -> None:
        event = _event("web:chat:20261126T112104Z-2e5c5eda")
        event["payload"] = {"analysis": {"visible_changes": ["一"]}}
        result = trigger.map_event(event, self.root)
        self.assertEqual(result["state"], "mapped_unverified")
        self.assertEqual(result["after"]["snapshot"], "20261126T112104Z-46064d2f")
        self.assertAlmostEqual(result["gap_hours"], 28.3, places=1)

    def test_missing_after_snapshot(self) -> None:
        result = trigger.map_event(_event("web:chat:20261210T000000Z-abcdef12"), self.root)
        self.assertEqual(result["state"], "missing_after_snapshot")
        self.assertIsNone(result["after"])

    def test_missing_before_snapshot(self) -> None:
        result = trigger.map_event(
            _event("web:chat:20261121T032814Z-abcdef12", commit_new="74b5f95e", commit_old=""), self.root)
        self.assertEqual(result["state"], "missing_before_snapshot")
        self.assertIsNone(result["before"])

    def test_unsupported_event_id(self) -> None:
        result = trigger.map_event(
            _event("pipeline:harness:harness.page:71c76c9775e15805:20261204"), self.root)
        self.assertEqual(result["state"], "unsupported_event_id")
        self.assertIn("web:", result["reason"])

    def test_no_snapshot_dir_for_source(self) -> None:
        result = trigger.map_event(_event("web:app:20261126T112104Z-2e5c5eda"), self.root)
        self.assertEqual(result["state"], "no_snapshot_dir")

    def test_platform_case_uses_localhost(self) -> None:
        (self.root / "platform" / "20261125T070547Z-589c8931").mkdir(parents=True)
        (self.root / "platform" / "20261126T112104Z-46064d2f").mkdir(parents=True)
        result = trigger.map_event(_event("web:platform:20261126T112104Z-2e5c5eda"), self.root)
        self.assertEqual(result["state"], "mapped_exact")
        self.assertIn("--host localhost", result["suggested_command"])

    def test_cli_reads_events_dir_and_prints_json(self) -> None:
        events_dir = self.root / "events"
        events_dir.mkdir()
        (events_dir / "web-chat-x.json").write_text(
            json.dumps(_event("web:chat:20261126T112104Z-2e5c5eda"), ensure_ascii=False),
            encoding="utf-8")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = trigger.main([
                "--event-id", "web:chat:20261126T112104Z-2e5c5eda",
                "--events-dir", str(events_dir),
                "--snapshots-root", str(self.root),
                "--json",
            ])
        self.assertEqual(code, 0)
        payload = json.loads(buffer.getvalue())
        self.assertEqual(payload["state"], "mapped_exact")
        self.assertEqual(payload["case"]["case"], "chat-home")

    def test_cli_returns_nonzero_when_unmapped(self) -> None:
        events_dir = self.root / "events"
        events_dir.mkdir()
        (events_dir / "e.json").write_text(
            json.dumps(_event("web:chat:20261210T000000Z-abcdef12"), ensure_ascii=False),
            encoding="utf-8")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = trigger.main([
                "--event-id", "web:chat:20261210T000000Z-abcdef12",
                "--events-dir", str(events_dir),
                "--snapshots-root", str(self.root),
            ])
        self.assertEqual(code, 2)
        self.assertIn("missing_after_snapshot", buffer.getvalue())


if __name__ == "__main__":
    unittest.main()
