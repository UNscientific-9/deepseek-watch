from __future__ import annotations

import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from watchsite import push, recheck, recheck_agent
from watchsite.collect import _fit_payload
from watchsite.tests.support import cleanup, temp_dir
from watchsite.tests.test_recheck import make_event, make_verdict


def _json_size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


class FitPayloadTests(unittest.TestCase):
    def test_100kb_frontend_still_exists_and_is_marked_truncated(self) -> None:
        totals = {"manifest": 683, "added": 0, "removed": 0, "changed": 1, "unchanged": 682}
        main_js = {"old_url": "main.old.js", "new_url": "main.new.js", "old_size": 1600000, "new_size": 1600100}
        main_css = {"old_url": "main.old.css", "new_url": "main.new.css", "old_size": 300000, "new_size": 300001}
        frontend = {
            "totals": totals,
            "main_js": main_js,
            "main_css": main_css,
            "file_diffs": [
                {"path": f"static/chunk-{index}.js", "diff": "diff line " * 3000}
                for index in range(10)
            ],
            "snippets": ["snippet " * 2000 for _ in range(20)],
            "changed_files": [{"key": f"chunk-{index}.js"} for index in range(40)],
        }
        payload = {
            "quality": "partial",
            "frontend": frontend,
            "what_changed": "页面脚本有变化。",
        }
        self.assertGreater(_json_size(payload), 100_000)
        fitted = _fit_payload(payload)
        self.assertLessEqual(_json_size(fitted), 60_000)
        self.assertIn("frontend", fitted)
        fitted_frontend = fitted["frontend"]
        self.assertIsInstance(fitted_frontend, dict)
        self.assertIs(fitted_frontend.get("frontend_truncated"), True)
        self.assertEqual(fitted_frontend["totals"], totals)
        self.assertEqual(fitted_frontend["main_js"], main_js)
        self.assertEqual(fitted_frontend["main_css"], main_css)
        self.assertEqual(fitted["quality"], "partial")
        self.assertLess(len(fitted_frontend.get("file_diffs") or []), 10)


class PipelineStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("pipeline-fixes-")
        self.addCleanup(cleanup, self.root)
        self.events = self.root / "events"
        self.state = self.root / "state"
        self.vault = self.root / "vault"
        self.push_dir = self.root / "push"
        self.events.mkdir()
        self.state.mkdir()
        self.vault.mkdir()
        self.push_dir.mkdir()
        env = mock.patch.dict(
            os.environ,
            {
                "RECHECK_EVENTS_DIR": str(self.events),
                "RECHECK_STATE_DIR": str(self.state),
                "RECHECK_VAULT_DIR": str(self.vault),
                "RECHECK_PUSH_STATE_DIR": str(self.push_dir),
                "RECHECK_REQUIRE_PUSHED": "0",
                "RECHECK_APPLY_LEVEL": "0",
                "RECHECK_LEVEL_MIN_GAP": "2",
                "RECHECK_AGENT_HOME_CONFIG": "none",
                "RECHECK_MAX_ATTEMPTS": "3",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        for target, value in (
            ("watchsite.recheck._alert", lambda *args, **kwargs: None),
            ("watchsite.recheck_notify._qq_enabled", lambda: False),
            ("watchsite.recheck_notify._mail_enabled", lambda: False),
        ):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.now = datetime(2026, 11, 24, 3, 0, tzinfo=timezone.utc)

    def write_event(self, event: dict) -> "object":
        path = self.events / f"{event.get('slug') or event.get('id')}.json"
        path.write_text(json.dumps(event, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return path

    def queue(self) -> recheck.Queue:
        queue = recheck.Queue(self.state / "queue.db")
        self.addCleanup(queue.close)
        return queue

    def enqueue(self, event: dict):
        path = self.write_event(event)
        queue = self.queue()
        recheck.scan(queue, self.events, now=self.now, baseline=False)
        return queue, path

    def fake_job(self):
        """绕过真实 job 构建：让 process_one 走 runner 路径（context=complete）。"""
        def build(job_dir, event, **kwargs):
            job = Path(job_dir)
            (job / "out").mkdir(parents=True, exist_ok=True)
            return {
                "bytes": 123,
                "digest": "0123456789abcdef",
                "vault_available": False,
                "context_status": "complete",
                "context_digest": "context-digest",
            }

        return mock.patch.object(recheck.recheck_job, "build_job", side_effect=build)

    def test_mark_done_uses_real_finish_time(self) -> None:
        event = make_event("e1")
        queue, path = self.enqueue(event)
        runner = recheck_agent.FakeRunner(
            lambda job_dir, value: make_verdict(value, title="复核后的标题")
        )
        finish = self.now + timedelta(seconds=7)
        with self.fake_job():
            with mock.patch.object(recheck, "_now", side_effect=[self.now, finish]):
                result = recheck.process_one(queue, runner, now=self.now)
        self.assertEqual(result["status"], "done")
        record = queue.get("e1")
        self.assertEqual(record["status"], "done")
        started = datetime.fromisoformat(str(record["started_at"]).replace("Z", "+00:00"))
        finished = datetime.fromisoformat(str(record["finished_at"]).replace("Z", "+00:00"))
        self.assertGreater(finished, started)
        self.assertGreaterEqual((finished - started).total_seconds(), 7)
        updated = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(
            updated["payload"]["recheck"]["at"],
            finish.isoformat().replace("+00:00", "Z"),
        )

    def test_file_diffs_change_triggers_requeue(self) -> None:
        event = make_event("e1")
        queue, path = self.enqueue(event)
        runner = recheck_agent.FakeRunner(
            lambda job_dir, value: make_verdict(value, title="复核后的标题")
        )
        with self.fake_job():
            self.assertEqual(recheck.process_one(queue, runner, now=self.now)["status"], "done")
        changed = json.loads(path.read_text(encoding="utf-8"))
        changed["payload"]["frontend"]["file_diffs"] = [
            {"path": "static/main.js", "diff": "+ 新的提示文案"}
        ]
        path.write_text(json.dumps(changed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        stats = recheck.scan(queue, self.events, now=self.now + timedelta(minutes=1))
        self.assertEqual(stats["requeued"], 1)
        self.assertEqual(queue.get("e1")["status"], "queued")

    def test_content_hash_covers_new_evidence_fields(self) -> None:
        event = make_event("e1")
        base = recheck.content_hash(event)
        for field, value in (
            ("file_diffs", [{"path": "main.js", "diff": "+ x"}]),
            ("removed_code_snippets", ["- 旧提示"]),
            ("removed_i18n_refs", ["deleteAccountNoMoneyBackTitle"]),
            ("added_i18n_refs", ["newKey"]),
            ("truncation_reasons", ["budget"]),
            ("diff_report", {"main.js": {"added": 19, "removed": 24}}),
            ("evidence_version", "ev-2"),
        ):
            changed = json.loads(json.dumps(event))
            changed["payload"]["frontend"][field] = value
            self.assertNotEqual(recheck.content_hash(changed), base, field)

    def test_seen_tombstone_content_change_requeues(self) -> None:
        event = make_event("e1")
        path = self.write_event(event)
        queue = self.queue()
        queue.touch_seen(
            "e1",
            event_path=path,
            event_hash_value=recheck.content_hash(event),
            now=self.now,
        )
        unchanged = recheck.scan(queue, self.events, now=self.now, baseline=False)
        self.assertEqual(unchanged["enqueued"], 0)
        self.assertIsNone(queue.get("e1"))

        changed = json.loads(path.read_text(encoding="utf-8"))
        changed["payload"]["frontend"]["removed_i18n_refs"] = ["deleteAccountNoMoneyBackTitle"]
        path.write_text(json.dumps(changed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        stats = recheck.scan(queue, self.events, now=self.now + timedelta(minutes=1), baseline=False)
        self.assertEqual(stats["requeued"], 1)
        self.assertEqual(queue.get("e1")["status"], "queued")
        self.assertIsNone(queue.seen("e1"))

    def test_blocked_context_stops_before_agent_and_is_visible(self) -> None:
        event = make_event("e1")
        path = self.write_event(event)
        queue = self.queue()
        recheck.scan(queue, self.events, now=self.now, baseline=False)
        job_dir = recheck.job_dir_for(event, recheck.content_hash(event))
        job_dir.mkdir(parents=True, exist_ok=True)
        context_report = {
            "status": "blocked",
            "gaps": [{"code": "MAIN_JS_MISSING", "detail": "旧版 main.js 缺失"}],
        }
        context_report_path = job_dir / "context_report.json"
        context_report_path.write_text(
            json.dumps(context_report, ensure_ascii=False), encoding="utf-8"
        )
        job_info = {
            "bytes": 123,
            "digest": "0123456789abcdef",
            "vault_available": False,
            "context_status": "blocked",
            "context_digest": "context-digest",
        }
        runner = recheck_agent.FakeRunner(lambda job_dir, value: make_verdict(value))
        with mock.patch.object(recheck.recheck_job, "build_job", return_value=job_info):
            with mock.patch.object(recheck.recheck_agent, "prepare_job_permissions"):
                result = recheck.process_one(queue, runner, now=self.now)
        self.assertEqual(result["status"], "context_blocked")
        self.assertEqual(runner.calls, [])
        self.assertIn("MAIN_JS_MISSING", result["error"])
        record = queue.get("e1")
        self.assertEqual(record["status"], "blocked")
        self.assertEqual(record["attempts"], 1)
        self.assertIn("context_blocked", record["last_error"])
        self.assertEqual(queue.meta("context_blocked_count"), "1")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), event)
        # 只读闸门不能改写 context_report.json。
        self.assertEqual(
            json.loads(context_report_path.read_text(encoding="utf-8")), context_report
        )

    def test_blocked_context_does_not_block_next_event(self) -> None:
        e1 = make_event("e1")
        e2 = make_event("e2")
        self.write_event(e1)
        self.write_event(e2)
        queue = self.queue()
        recheck.scan(queue, self.events, now=self.now, baseline=False)

        def build(job_dir, event, **kwargs):
            job = Path(job_dir)
            (job / "out").mkdir(parents=True, exist_ok=True)
            status = "blocked" if event.get("id") == "e1" else "complete"
            return {
                "bytes": 123,
                "digest": "0123456789abcdef",
                "vault_available": False,
                "context_status": status,
                "context_digest": "context-digest",
            }

        runner = recheck_agent.FakeRunner(lambda job_dir, value: make_verdict(value))
        with mock.patch.object(recheck.recheck_job, "build_job", side_effect=build):
            with mock.patch.object(recheck.recheck_agent, "prepare_job_permissions"):
                first = recheck.process_one(queue, runner, now=self.now)
                second = recheck.process_one(queue, runner, now=self.now + timedelta(seconds=1))

        self.assertEqual(first["status"], "context_blocked")
        self.assertEqual(queue.get("e1")["status"], "blocked")
        self.assertEqual(second["status"], "done")
        self.assertEqual(queue.get("e2")["status"], "done")
        self.assertEqual(len(runner.calls), 1)

    def test_run_once_context_blocked_is_not_silent(self) -> None:
        queue = self.queue()
        recheck.scan(queue, self.events, now=self.now)
        queue.close()
        self.write_event(make_event("e1"))
        with mock.patch.object(
            recheck,
            "process_one",
            return_value={"status": "context_blocked", "error": "MAIN_JS_MISSING"},
        ):
            stats = recheck.run_once(runner=object(), now=self.now, agent_probe=lambda: False)
        self.assertNotIn("error", stats)
        self.assertEqual(stats["blocked"]["status"], "context_blocked")
        state = json.loads((self.state / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["last_job"]["status"], "context_blocked")
        self.assertIn("context_blocked", state.get("last_error") or "")

    def test_busy_probe_records_visible_count_without_attempts(self) -> None:
        queue = self.queue()
        recheck.scan(queue, self.events, now=self.now)
        queue.close()
        self.write_event(make_event("e1"))
        runner = recheck_agent.FakeRunner(lambda job_dir, value: make_verdict(value))
        stats = recheck.run_once(runner=runner, now=self.now, agent_probe=lambda: True)
        self.assertEqual(stats["job"]["status"], "busy")
        self.assertEqual(stats["job"]["busy_count"], 1)
        self.assertEqual(stats["job"]["busy_streak"], 1)
        self.assertEqual(runner.calls, [])
        queue = self.queue()
        record = queue.get("e1")
        self.assertEqual(record["status"], "queued")
        self.assertEqual(record["attempts"], 0)
        self.assertEqual(queue.meta("busy_count"), "1")

        second = recheck.run_once(
            runner=runner, now=self.now + timedelta(minutes=5), agent_probe=lambda: True
        )
        self.assertEqual(second["job"]["busy_count"], 2)
        self.assertEqual(second["job"]["busy_streak"], 2)
        state = json.loads((self.state / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state.get("busy_count"), 2)
        self.assertEqual(state.get("busy_streak"), 2)


class PushLockTests(unittest.TestCase):
    def test_only_one_holder_can_acquire(self) -> None:
        root = temp_dir("push-lock-")
        self.addCleanup(cleanup, root)
        path = root / "push.lock"
        first = push._acquire_lock(path)
        self.assertIsNotNone(first)
        try:
            self.assertIsNone(push._acquire_lock(path))
        finally:
            push._release_lock(first)
        second = push._acquire_lock(path)
        self.assertIsNotNone(second)
        push._release_lock(second)

    def test_missing_sent_versions_is_reported(self) -> None:
        event = {"id": "a", "title": "A", "level": 1}
        missing: list[str] = []
        out = push._new_events([event], ["a"], {}, missing)
        self.assertEqual(out, [])
        self.assertEqual(missing, ["a"])

    def test_main_skips_when_another_pusher_holds_lock(self) -> None:
        root = temp_dir("push-lock-main-")
        self.addCleanup(cleanup, root)
        held = push._acquire_lock(root / "push.lock")
        self.assertIsNotNone(held)
        try:
            with mock.patch.dict(os.environ, {"PUSH_STATE_DIR": str(root)}, clear=False):
                with mock.patch.object(push, "build_batch") as builder:
                    self.assertEqual(push.main(["--once"]), 0)
                    builder.assert_not_called()
        finally:
            push._release_lock(held)


if __name__ == "__main__":
    unittest.main()
