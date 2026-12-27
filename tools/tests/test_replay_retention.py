from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from pipeline import replay_retention as policy
from tools.tests.support import cleanup, temp_dir

BASE_TIME = 1_700_000_000.0
DAY_SECONDS = 86_400.0
UNLIMITED_FAILURE_BYTES = 10**12


class ReplayRetentionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = temp_dir("replay-retention-")
        self.addCleanup(cleanup, self.temp)
        self.root = self.temp / "replays"
        self.root.mkdir()

    def make_workspace(self, name: str, *, size: int = 32) -> Path:
        workdir = self.root / name
        payload = workdir / "evidence" / "files" / "material.bin"
        payload.parent.mkdir(parents=True)
        payload.write_bytes(b"x" * size)
        return workdir

    def test_interrupted_replay_recovers_before_and_after_staging_rename(self) -> None:
        program = """
import os, sys
from pathlib import Path
from pipeline import replay_retention as policy
dest = Path(sys.argv[1])
stage = dest.with_name("." + dest.name + ".build-123")
stage.mkdir()
with policy.tracking(dest, {"target": "docs", "old": "a", "new": "b"}) as track:
    track(stage)
    (stage / "full.diff").write_bytes(b"originals")
    if sys.argv[2] == "published":
        stage.rename(dest)
    os._exit(7)
"""
        for state in ("building", "published"):
            result = subprocess.run([sys.executable, "-B", "-c", program,
                                     str(self.root / state), state], timeout=20)
            self.assertEqual(result.returncode, 7)
        self.assertEqual(len(list(self.root.glob("*/full.diff"))), 2)
        now = time.time()
        self.assertEqual(policy.prune(self.root, now=now + 2 * DAY_SECONDS,
                                      dry_run=False)["removed"], 0)
        later = now + 8 * DAY_SECONDS
        self.assertEqual(policy.prune(self.root, now=later)["removed"], 2)
        self.assertEqual(policy.prune(self.root, now=later, dry_run=False)["removed"], 2)
        self.assertFalse(list(self.root.glob("*/full.diff")))
        self.assertTrue(all(not row["success"] for row in self.read_records()[1]))

    def test_live_replay_survives_zero_quota_then_exception_releases_lock(self) -> None:
        work = self.make_workspace("running")
        group = {"target": "docs", "old": "v1", "new": "v2"}
        with self.assertRaises(KeyboardInterrupt):
            with policy.tracking(work, group) as track:
                track(work)
                result = policy.prune(self.root, failure_limit=0, dry_run=False)
                self.assertEqual((result["removed"], result["errors"]), (0, 0))
                self.assertTrue(work.is_dir())
                raise KeyboardInterrupt
        self.assertEqual(policy.prune(self.root, failure_limit=0, dry_run=False)["removed"], 1)
        self.assertFalse(work.exists())

    def test_deduplication_and_last_reference_cleanup(self) -> None:
        first = self.root / "one"
        second = self.root / "two"
        files = [first / "old/a", first / "new/b", second / "new/c"]
        for file in files:
            file.parent.mkdir(parents=True)
            file.write_bytes(b"same contents")
        (first / "new/a").write_bytes(b"other content")
        self.finish(first, success=True)
        self.finish(second, success=False)
        self.assertTrue(files[0].samefile(files[1]))
        self.assertTrue(files[0].samefile(files[2]))
        self.assertFalse(files[0].samefile(first / "new/a"))
        policy.prune(self.root, now=BASE_TIME + DAY_SECONDS, dry_run=False)
        self.assertFalse(first.exists())
        self.assertEqual(files[2].read_bytes(), b"same contents")
        policy.prune(self.root, now=BASE_TIME + 7 * DAY_SECONDS, dry_run=False)
        self.assertFalse(second.exists())
        self.assertFalse(list((self.record_dir() / "objects").iterdir()))
        self.assertEqual(len(self.record_files()), 2)

    def test_reused_name_or_invalid_marker_never_authorizes_deletion(self) -> None:
        dest = self.make_workspace("run")
        self.finish(dest, success=True)
        self.assertNotEqual(policy.destination(self.root, dest.name), dest)
        (dest / policy.MARKER).unlink()
        policy.prune(self.root, now=BASE_TIME + 10 * DAY_SECONDS, dry_run=False)
        self.assertTrue(dest.exists())

    def test_parallel_destination_reservations_are_disjoint(self) -> None:
        with ThreadPoolExecutor(max_workers=3) as pool:
            paths = list(pool.map(lambda _: policy.destination(self.root, "same"), range(3)))
        self.assertEqual(len(set(paths)), 3)
        self.assertTrue(all(path.is_dir() for path in paths))

    def test_concurrent_pruners_delete_an_expired_workspace_once(self) -> None:
        dest = self.make_workspace("same")
        self.finish(dest, success=True)
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: policy.prune(
                self.root, now=BASE_TIME + DAY_SECONDS, dry_run=False), range(3)))
        self.assertEqual(sum(item["removed"] for item in results), 1)
        self.assertEqual(sum(item["errors"] for item in results), 0)
        self.assertFalse(dest.exists())

    def test_resume_breaks_links_before_new_writes_and_disables_expiry(self) -> None:
        first, second = self.root / "first", self.root / "second"
        for work in (first, second):
            (work / "new").mkdir(parents=True)
            (work / "new/shared.html").write_bytes(b"equal")
            self.finish(work, success=True)
        policy.resume(first)
        (first / "new/shared.html").write_bytes(b"later")
        self.assertEqual((second / "new/shared.html").read_bytes(), b"equal")
        policy.prune(self.root, now=BASE_TIME + DAY_SECONDS, dry_run=False)
        self.assertTrue(first.is_dir())
        self.assertFalse(second.exists())

    def test_expired_cleanup_archives_pi_log_and_analysis_before_removal(self) -> None:
        work = self.make_workspace("with-records")
        (work / "judge_agent.log").write_text("{\"type\":\"turn_start\"}\n", encoding="utf-8")
        (work / "analysis.json").write_text("{\"level\": 2}", encoding="utf-8")
        (work / "metadata.json").write_text("{\"group\": \"x\"}", encoding="utf-8")
        self.finish(work, success=True)
        policy.prune(self.root, now=BASE_TIME + DAY_SECONDS, dry_run=True)
        self.assertTrue(work.is_dir())
        self.assertFalse((self.root / policy.RECORDS).exists())
        result = policy.prune(self.root, now=BASE_TIME + DAY_SECONDS, dry_run=False)
        self.assertEqual(result["removed"], 1)
        self.assertFalse(work.exists())
        archived = list((self.root / policy.RECORDS).glob("*/judge_agent.log"))
        self.assertEqual(len(archived), 1)
        self.assertEqual(archived[0].read_text(encoding="utf-8"), "{\"type\":\"turn_start\"}\n")
        folder = archived[0].parent
        self.assertEqual((folder / "analysis.json").read_text(encoding="utf-8"), "{\"level\": 2}")
        self.assertTrue((folder / "record.json").is_file())

    def test_discover_roots_finds_nested_replay_indexes(self) -> None:
        base = self.temp / "work"
        (base / "a" / policy.INDEX).mkdir(parents=True)
        (base / "b" / "x" / policy.INDEX).mkdir(parents=True)
        (base / "plain").mkdir(parents=True)
        roots = policy.discover_roots(base)
        self.assertEqual(roots, [base / "a", base / "b" / "x"])

    def test_score_survives_interrupted_publication(self) -> None:
        dest = self.make_workspace("incomplete")
        self.finish(dest, success=True)
        record, = self.record_files()
        expected = json.loads(record.read_text(encoding="utf-8"))
        record.unlink()
        policy.prune(self.root, now=BASE_TIME + DAY_SECONDS, dry_run=False)
        self.assertFalse(dest.exists())
        self.assertEqual(json.loads(record.read_text(encoding="utf-8")), expected)

    def test_interrupted_cleanup_retries_only_the_registered_workdir(self) -> None:
        dest = self.make_workspace("interrupted")
        self.finish(dest, success=True)
        (dest / "evidence/files/material.bin").unlink()
        other = self.make_workspace("live")
        policy.prune(self.root, now=BASE_TIME + DAY_SECONDS, dry_run=False)
        self.assertFalse(dest.exists())
        self.assertTrue(other.is_dir())

    def test_parent_pointer_cannot_target_original(self) -> None:
        dest = self.make_workspace("run")
        self.finish(dest, success=True)
        outside = self.temp / "outside"
        dest.rename(outside)
        pointer = next((self.record_dir() / "active").glob("*.json"))
        data = json.loads(pointer.read_text(encoding="utf-8"))
        data["path"] = "../outside"
        pointer.write_text(json.dumps(data), encoding="utf-8")
        policy.prune(self.root, now=BASE_TIME + DAY_SECONDS, dry_run=False)
        self.assertTrue((outside / "evidence/files/material.bin").is_file())

    def test_nested_evaluation_preserves_only_score_and_versions(self) -> None:
        work = self.make_workspace("case/A")
        group = {"target": "chat", "old": "v1", "new": "v2"}
        result = {"level": 2, "answer_written": True, "conclusion": "private content",
                  "qcheck": {"ok": False, "tail": "private content"}}
        policy.register(work, group, result, root=self.root)
        raw, records = self.read_records()
        self.assertNotIn("private content", raw)
        self.assertFalse(records[0]["success"])
        self.assertEqual(records[0]["score"]["level"], 2)
        policy.prune(self.root, now=time.time() + 2 * DAY_SECONDS, dry_run=False)
        self.assertTrue(work.exists())
        policy.prune(self.root, now=time.time() + 8 * DAY_SECONDS, dry_run=False)
        self.assertFalse(work.exists())

    def finish(
        self,
        workdir: Path,
        *,
        success: bool,
        now: float | None = BASE_TIME,
        source: str = "platform",
        old: str = "2026-12-10T00-00-00",
        new: str = "2026-12-11T00-00-00",
        level: int = 3,
    ) -> None:
        if now is None:
            policy.finish(
                workdir,
                source=source,
                old=old,
                new=new,
                success=success,
                score={"level": level},
            )
            return
        policy.finish(
            workdir,
            source=source,
            old=old,
            new=new,
            success=success,
            score={"level": level},
            now=now,
        )

    def record_dir(self) -> Path:
        return self.root / ".replay-retention"

    def record_files(self) -> list[Path]:
        base = self.record_dir()
        return sorted(base.glob("*.json")) if base.is_dir() else []

    def read_records(self) -> tuple[str, list[Any]]:
        files = self.record_files()
        self.assertTrue(files)
        text_parts = []
        payloads = []
        for path in files:
            text = path.read_text(encoding="utf-8-sig")
            self.assertTrue(text.strip())
            payloads.append(json.loads(text))
            text_parts.append(path.name + "\n" + text)
        return "\n".join(text_parts), payloads

    def collect_values(self, value: Any, key: str) -> list[Any]:
        if isinstance(value, dict):
            found = [item for name, item in value.items() if name == key]
            for child in value.values():
                found.extend(self.collect_values(child, key))
            return found
        if isinstance(value, list):
            found = []
            for child in value:
                found.extend(self.collect_values(child, key))
            return found
        return []

    def assert_records_retained(
        self, markers: set[str], levels: set[int]
    ) -> None:
        text, payloads = self.read_records()
        for marker in markers:
            self.assertIn(marker, text)
        found_levels = self.collect_values(payloads, "level")
        for level in levels:
            self.assertIn(level, found_levels)

    def test_success_is_kept_until_full_day_then_removed(self) -> None:
        workdir = self.make_workspace("success")
        self.finish(workdir, success=True, now=BASE_TIME)

        policy.prune(
            self.root,
            now=BASE_TIME + DAY_SECONDS - 1,
            failure_limit=UNLIMITED_FAILURE_BYTES,
            dry_run=False,
        )
        self.assertTrue(workdir.is_dir())

        policy.prune(
            self.root,
            now=BASE_TIME + DAY_SECONDS,
            failure_limit=UNLIMITED_FAILURE_BYTES,
            dry_run=False,
        )
        self.assertFalse(workdir.exists())

    def test_failure_is_kept_until_full_week_then_removed(self) -> None:
        workdir = self.make_workspace("failure")
        self.finish(workdir, success=False, now=BASE_TIME)

        policy.prune(
            self.root,
            now=BASE_TIME + 7 * DAY_SECONDS - 1,
            failure_limit=UNLIMITED_FAILURE_BYTES,
            dry_run=False,
        )
        self.assertTrue(workdir.is_dir())

        policy.prune(
            self.root,
            now=BASE_TIME + 7 * DAY_SECONDS,
            failure_limit=UNLIMITED_FAILURE_BYTES,
            dry_run=False,
        )
        self.assertFalse(workdir.exists())

    def test_failure_byte_limit_evicts_oldest_and_dry_run_previews(self) -> None:
        newest = self.make_workspace("a-newest-failure", size=40_000)
        middle = self.make_workspace("m-middle-failure", size=60_000)
        oldest = self.make_workspace("z-oldest-failure", size=100_000)
        success = self.make_workspace("b-fresh-success", size=60_000)

        self.finish(oldest, success=False, now=BASE_TIME)
        self.finish(middle, success=False, now=BASE_TIME + 10)
        self.finish(newest, success=False, now=BASE_TIME + 20)
        self.finish(success, success=True, now=BASE_TIME + 30)

        prune_now = BASE_TIME + 3600
        policy.prune(
            self.root,
            now=prune_now,
            failure_limit=90_000,
            dry_run=True,
        )
        for workdir in (oldest, middle, newest, success):
            self.assertTrue(workdir.is_dir())

        policy.prune(
            self.root,
            now=prune_now,
            failure_limit=90_000,
            dry_run=False,
        )
        self.assertFalse(oldest.exists())
        self.assertFalse(middle.exists())
        self.assertTrue(newest.is_dir())
        self.assertTrue(success.is_dir())

    def test_failure_byte_limit_allows_total_equal_to_cap(self) -> None:
        workdir = self.make_workspace("exact-failure", size=50_000)
        self.finish(workdir, success=False, now=BASE_TIME)

        policy.prune(
            self.root,
            now=BASE_TIME + 60,
            failure_limit=50_000,
            dry_run=False,
        )
        self.assertTrue(workdir.is_dir())

        policy.prune(
            self.root,
            now=BASE_TIME + 60,
            failure_limit=49_999,
            dry_run=False,
        )
        self.assertFalse(workdir.exists())

    def test_unrecorded_directories_and_external_evidence_survive(self) -> None:
        external_root = self.temp / "raw-evidence"
        external_file = (
            external_root / "platform" / "2026-12-10T23-00-00" / "page.json"
        )
        external_file.parent.mkdir(parents=True)
        external_file.write_bytes(b"external-evidence")
        before_external = {
            path.relative_to(external_root).as_posix(): path.read_bytes()
            for path in external_root.rglob("*")
            if path.is_file()
        }

        expired = self.make_workspace("recorded-expired")
        self.finish(
            expired,
            success=True,
            now=BASE_TIME,
            source="platform",
            old="2026-12-10T23-00-00",
            new="2026-12-11T00-00-00",
        )

        unrecorded = self.root / "01-unrecorded"
        unrecorded_file = unrecorded / "evidence" / "keep.txt"
        unrecorded_file.parent.mkdir(parents=True)
        unrecorded_file.write_text("keep", encoding="utf-8")
        summary = self.root / "summary.json"
        summary.write_text("[]", encoding="utf-8")

        old_mtime = BASE_TIME - 10 * DAY_SECONDS
        for path in (
            unrecorded_file,
            unrecorded_file.parent,
            unrecorded,
            summary,
            external_file,
            external_file.parent,
            external_root,
        ):
            os.utime(path, (old_mtime, old_mtime))

        policy.prune(
            self.root,
            now=BASE_TIME + DAY_SECONDS + 60,
            failure_limit=UNLIMITED_FAILURE_BYTES,
            dry_run=False,
        )

        self.assertFalse(expired.exists())
        self.assertTrue(unrecorded.is_dir())
        self.assertEqual(unrecorded_file.read_text(encoding="utf-8"), "keep")
        self.assertEqual(summary.read_text(encoding="utf-8"), "[]")
        after_external = {
            path.relative_to(external_root).as_posix(): path.read_bytes()
            for path in external_root.rglob("*")
            if path.is_file()
        }
        self.assertEqual(after_external, before_external)
        self.assertTrue(self.record_files())

    def test_dry_run_does_not_remove_expired_runs(self) -> None:
        expired_success = self.make_workspace("expired-success")
        expired_failure = self.make_workspace("expired-failure")
        live_success = self.make_workspace("live-success")
        self.finish(expired_success, success=True, now=BASE_TIME)
        self.finish(
            expired_failure,
            success=False,
            now=BASE_TIME - 7 * DAY_SECONDS,
        )
        self.finish(live_success, success=True, now=BASE_TIME + DAY_SECONDS)

        prune_now = BASE_TIME + DAY_SECONDS + 3600
        policy.prune(
            self.root,
            now=prune_now,
            failure_limit=UNLIMITED_FAILURE_BYTES,
            dry_run=True,
        )
        for workdir in (expired_success, expired_failure, live_success):
            self.assertTrue(workdir.is_dir())

        policy.prune(
            self.root,
            now=prune_now,
            failure_limit=UNLIMITED_FAILURE_BYTES,
            dry_run=False,
        )
        self.assertFalse(expired_success.exists())
        self.assertFalse(expired_failure.exists())
        self.assertTrue(live_success.is_dir())

    def test_finish_persists_scores_and_versions_after_prune(self) -> None:
        first = self.make_workspace("first")
        second = self.make_workspace("second")
        markers = {
            "source-alpha-7f3a",
            "old-alpha-0a1b",
            "new-alpha-c2d3",
            "source-beta-4d2e",
            "old-beta-6c8f",
            "new-beta-1b7a",
        }
        self.finish(
            first,
            success=True,
            now=BASE_TIME,
            source="source-alpha-7f3a",
            old="old-alpha-0a1b",
            new="new-alpha-c2d3",
            level=3,
        )
        self.finish(
            second,
            success=True,
            now=BASE_TIME + 1,
            source="source-beta-4d2e",
            old="old-beta-6c8f",
            new="new-beta-1b7a",
            level=2,
        )

        self.assert_records_retained(markers, {3, 2})

        policy.prune(
            self.root,
            now=BASE_TIME + DAY_SECONDS + 1,
            failure_limit=UNLIMITED_FAILURE_BYTES,
            dry_run=False,
        )
        self.assertFalse(first.exists())
        self.assertFalse(second.exists())
        self.assertTrue(self.record_dir().is_dir())
        self.assert_records_retained(markers, {3, 2})

        policy.prune(
            self.root,
            now=BASE_TIME + DAY_SECONDS + 2,
            failure_limit=UNLIMITED_FAILURE_BYTES,
            dry_run=False,
        )
        self.assert_records_retained(markers, {3, 2})

    def test_finish_defaults_generation_time_to_unix_seconds(self) -> None:
        workdir = self.make_workspace("default-time")
        payload = workdir / "evidence" / "files" / "material.bin"
        os.utime(payload, (BASE_TIME, BASE_TIME))
        os.utime(workdir, (BASE_TIME, BASE_TIME))

        started = time.time()
        policy.finish(
            workdir,
            source="platform",
            old="old-default",
            new="new-default",
            success=True,
            score={"level": 3},
        )

        policy.prune(
            self.root,
            now=started + DAY_SECONDS - 3600,
            failure_limit=UNLIMITED_FAILURE_BYTES,
            dry_run=False,
        )
        self.assertTrue(workdir.is_dir())

        policy.prune(
            self.root,
            now=started + DAY_SECONDS + 3600,
            failure_limit=UNLIMITED_FAILURE_BYTES,
            dry_run=False,
        )
        self.assertFalse(workdir.exists())


if __name__ == "__main__":
    unittest.main()
