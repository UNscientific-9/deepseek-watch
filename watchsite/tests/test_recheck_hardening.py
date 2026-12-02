from __future__ import annotations

import json
import os
import re
import stat
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from watchsite import recheck, recheck_agent
from watchsite.tests.support import cleanup, temp_dir

REPO_ROOT = Path(__file__).resolve().parents[2]


def make_symlink(test: unittest.TestCase, target: Path, link: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError) as exc:  # Windows 没开开发者模式常见
        test.skipTest(f"当前平台不能创建符号链接：{exc}")


class EventWriteSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("recheck-hardening-write-")
        self.addCleanup(cleanup, self.root)
        self.events = self.root / "events"
        self.events.mkdir()
        self.state = self.root / "state"
        self.state.mkdir()
        env = mock.patch.dict(
            os.environ,
            {
                "RECHECK_EVENTS_DIR": str(self.events),
                "RECHECK_STATE_DIR": str(self.state),
                "RECHECK_AGENT_HOME_CONFIG": "none",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def test_rejects_when_events_dir_is_symlink(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        link = self.root / "events-link"
        make_symlink(self, outside, link)
        target = link / "x.json"
        with mock.patch.dict(os.environ, {"RECHECK_EVENTS_DIR": str(link)}):
            with self.assertRaises(OSError):
                recheck.write_event_preserving(target, {"id": "x"})
        self.assertFalse((outside / "x.json").exists())

    def test_rejects_symlink_events_dir_even_if_lstat_says_link(self) -> None:
        # Windows 没开开发者模式时无法真建符号链接；用 lstat 模拟覆盖判断分支。
        fake = mock.Mock(st_mode=stat.S_IFLNK | 0o777)
        with mock.patch.object(recheck.os, "lstat", return_value=fake):
            with self.assertRaises(OSError):
                recheck.write_event_preserving(self.events / "x.json", {"id": "x"})

    def test_rejects_target_outside_events_dir(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        with self.assertRaises(OSError):
            recheck.write_event_preserving(outside / "x.json", {"id": "x"})
        self.assertFalse((outside / "x.json").exists())

    def test_rejects_symlinked_parent_inside_events_dir(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        nested = self.events / "nested"
        make_symlink(self, outside, nested)
        with self.assertRaises(OSError):
            recheck.write_event_preserving(nested / "x.json", {"id": "x"})
        self.assertFalse((outside / "x.json").exists())

    def test_rejects_symlinked_event_file(self) -> None:
        outside = self.root / "outside.json"
        outside.write_text("original", encoding="utf-8")
        target = self.events / "x.json"
        make_symlink(self, outside, target)
        with self.assertRaises(OSError):
            recheck.write_event_preserving(target, {"id": "x"})
        self.assertEqual(outside.read_text(encoding="utf-8"), "original")

    def test_normal_write_uses_random_temp_and_leaves_no_residue(self) -> None:
        target = self.events / "x.json"
        recheck.write_event_preserving(target, {"id": "x", "title": "新标题"})
        self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["title"], "新标题")
        leftovers = [path.name for path in self.events.iterdir() if ".recheck-" in path.name]
        self.assertEqual(leftovers, [])

    @unittest.skipUnless(os.name == "posix", "Windows 的 chmod 不保留 0o640")
    def test_preserves_mode_and_owner(self) -> None:
        target = self.events / "x.json"
        target.write_text(json.dumps({"id": "x"}), encoding="utf-8")
        os.chmod(target, 0o640)
        before = target.stat()
        recheck.write_event_preserving(target, {"id": "x", "title": "y"})
        after = target.stat()
        self.assertEqual(stat.S_IMODE(after.st_mode), 0o640)
        self.assertEqual((after.st_uid, after.st_gid), (before.st_uid, before.st_gid))


class FailedTerminalAlertTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("recheck-hardening-alert-")
        self.addCleanup(cleanup, self.root)
        self.state = self.root / "state"
        self.state.mkdir()
        self.events = self.root / "events"
        self.events.mkdir()
        self.env = mock.patch.dict(
            os.environ,
            {
                "RECHECK_EVENTS_DIR": str(self.events),
                "RECHECK_STATE_DIR": str(self.state),
                "RECHECK_MAX_ATTEMPTS": "1",
                "RECHECK_AGENT_HOME_CONFIG": "none",
            },
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def _queue(self) -> recheck.Queue:
        queue = recheck.Queue(self.state / "queue.db")
        self.addCleanup(queue.close)
        queue.insert(
            "e1",
            event_path=self.events / "x.json",
            event_hash_value="hash",
            source="chat",
            quality="ok",
            status="queued",
            now=datetime(2026, 11, 24, 3, 0, tzinfo=timezone.utc),
        )
        return queue

    def test_mark_failed_terminal_emits_alert(self) -> None:
        queue = self._queue()
        now = datetime(2026, 11, 24, 3, 0, tzinfo=timezone.utc)
        self.assertEqual(queue.claim_next(now)["attempts"], 1)
        with mock.patch.object(recheck, "_alert") as alert:
            status = queue.mark_failed("e1", now=now, error="verdict 缺失")
        self.assertEqual(status, "failed")
        alert.assert_called_once()
        key, message = alert.call_args.args
        self.assertEqual(key, "复核失败终态")
        self.assertIn("e1", message)

    def test_retryable_failure_does_not_alert(self) -> None:
        queue = self._queue()
        now = datetime(2026, 11, 24, 3, 0, tzinfo=timezone.utc)
        queue.claim_next(now)
        with mock.patch.dict(os.environ, {"RECHECK_MAX_ATTEMPTS": "3"}):
            with mock.patch.object(recheck, "_alert") as alert:
                status = queue.mark_failed("e1", now=now, error="暂时失败")
        self.assertEqual(status, "queued")
        alert.assert_not_called()


class StaleThresholdTests(unittest.TestCase):
    def test_default_is_below_service_timeout(self) -> None:
        service = (REPO_ROOT / "deploy" / "deepseek-recheck.service").read_text(encoding="utf-8")
        match = re.search(r"^TimeoutStartSec=(\d+)$", service, re.MULTILINE)
        self.assertIsNotNone(match)
        timeout = int(match.group(1))
        self.assertEqual(timeout, 4200)
        self.assertLess(recheck.stale_running_seconds(), timeout)

    def test_env_cannot_raise_above_clamp(self) -> None:
        with mock.patch.dict(os.environ, {"RECHECK_STALE_RUNNING_SECONDS": "99999"}):
            self.assertEqual(
                recheck.stale_running_seconds(), recheck.MAX_STALE_RUNNING_SECONDS
            )
        self.assertLess(recheck.MAX_STALE_RUNNING_SECONDS, 4200)


class ClaimNextAtomicTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("recheck-hardening-claim-")
        self.addCleanup(cleanup, self.root)
        self.state = self.root / "state"
        self.state.mkdir()
        self.now = datetime(2026, 11, 24, 3, 0, tzinfo=timezone.utc)

    def _queue(self) -> recheck.Queue:
        queue = recheck.Queue(self.state / "queue.db")
        self.addCleanup(queue.close)
        return queue

    def test_two_connections_cannot_claim_same_row(self) -> None:
        first = self._queue()
        first.insert(
            "e1",
            event_path=self.root / "e1.json",
            event_hash_value="hash",
            source="chat",
            quality="ok",
            status="queued",
            now=self.now,
        )
        second = self._queue()
        record = first.claim_next(self.now)
        self.assertIsNotNone(record)
        self.assertEqual(record["attempts"], 1)
        self.assertIsNone(second.claim_next(self.now))
        self.assertEqual(first.get("e1")["status"], "running")
        self.assertEqual(first.get("e1")["attempts"], 1)

    def test_claim_next_returns_none_on_empty_queue(self) -> None:
        queue = self._queue()
        self.assertIsNone(queue.claim_next(self.now))


class OtherAgentDetectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("recheck-hardening-probe-")
        self.addCleanup(cleanup, self.root)
        self.state = self.root / "state"
        self.state.mkdir()
        env = mock.patch.dict(
            os.environ, {"RECHECK_STATE_DIR": str(self.state)}, clear=False
        )
        env.start()
        self.addCleanup(env.stop)

    def test_unrelated_pi_process_no_longer_blocks(self) -> None:
        fake = mock.Mock(returncode=0, stdout="4242 /opt/pi-agent/bin/pi some-task\n")
        with mock.patch.object(recheck, "_IS_POSIX", True), mock.patch.object(
            recheck.subprocess, "run", return_value=fake
        ) as run:
            self.assertFalse(recheck.other_agent_running())
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], "systemctl")
        self.assertIn("list-units", argv)
        self.assertNotIn("pgrep", " ".join(argv))

    def test_own_transient_unit_blocks(self) -> None:
        fake = mock.Mock(
            returncode=0,
            stdout=(
                "deepseek-recheck-agent-job-123.service loaded active running "
                "DeepSeek recheck agent\n"
            ),
        )
        with mock.patch.object(recheck, "_IS_POSIX", True), mock.patch.object(
            recheck.subprocess, "run", return_value=fake
        ):
            self.assertTrue(recheck.other_agent_running())


class RunOnceFailedVisibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("recheck-hardening-run-")
        self.addCleanup(cleanup, self.root)
        self.events = self.root / "events"
        self.state = self.root / "state"
        self.events.mkdir()
        self.state.mkdir()
        env = mock.patch.dict(
            os.environ,
            {
                "RECHECK_EVENTS_DIR": str(self.events),
                "RECHECK_STATE_DIR": str(self.state),
                "RECHECK_VAULT_DIR": str(self.root / "vault"),
                "RECHECK_REQUIRE_PUSHED": "0",
                "RECHECK_AGENT_HOME_CONFIG": "none",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def test_failed_terminal_is_not_silent(self) -> None:
        queue = recheck.Queue(self.state / "queue.db")
        recheck.scan(queue, self.events, now=datetime(2026, 11, 24, 3, 0, tzinfo=timezone.utc))
        queue.close()
        (self.events / "chat-e1.json").write_text(
            json.dumps({"id": "e1", "source": "chat"}, ensure_ascii=False), encoding="utf-8"
        )
        with mock.patch.object(
            recheck, "process_one", return_value={"status": "failed", "error": "verdict missing"}
        ):
            stats = recheck.run_once(
                runner=object(),
                now=datetime(2026, 11, 24, 3, 0, tzinfo=timezone.utc),
                agent_probe=lambda: False,
            )
        self.assertEqual(stats["error"], "recheck failed: verdict missing")
        state = json.loads((self.state / "state.json").read_text(encoding="utf-8"))
        self.assertIn("recheck failed", state.get("last_error") or "")


class AgentSandboxHardeningTests(unittest.TestCase):
    def test_sandbox_properties_include_proc_and_egress_limits(self) -> None:
        root = temp_dir("recheck-hardening-sandbox-")
        self.addCleanup(cleanup, root)
        job = root / "job"
        (job / "out").mkdir(parents=True)
        auth = root / "auth"
        auth.mkdir()
        (auth / "settings.json").write_text("{}", encoding="utf-8")
        with mock.patch.object(recheck_agent, "_systemd_available", return_value=True), \
                mock.patch.object(recheck_agent, "resolve_uid_gid", return_value=(1000, 1000)):
            argv = recheck_agent.build_sandbox_command(
                job_dir=job, auth_root=auth, prompt="hello"
            )
        properties = [item for item in argv if item.startswith("--property=")]
        for expected in (
            "--property=CapabilityBoundingSet=",
            "--property=AmbientCapabilities=",
            "--property=ProtectProc=invisible",
            "--property=ProcSubset=pid",
            "--property=IPAddressAllow=localhost",
            "--property=IPAddressDeny=any",
        ):
            self.assertIn(expected, properties)
        joined = "\n".join(argv)
        self.assertTrue(
            any(
                item.startswith(f"--property=BindReadOnlyPaths={auth}:")
                for item in properties
            )
        )
        self.assertTrue(
            any(
                item.startswith(
                    f"--property=BindReadOnlyPaths={auth / 'settings.json'}:"
                )
                for item in properties
            )
        )
        self.assertNotIn(f"BindPaths={auth}", joined)


if __name__ == "__main__":
    unittest.main()
