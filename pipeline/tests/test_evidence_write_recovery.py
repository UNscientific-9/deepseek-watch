from __future__ import annotations

import base64
import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any

from pipeline import compare, config, evidence, fetch, judge_material, run, store
from tools.equiv import outlet, tape


CHAT_PAGE_URL = "https://chat.deepseek.com/"
CHAT_ASSET_URL = "https://chat.deepseek.com/static/js/main.aaaa1111.js"
CHAT_HTML = (
    '<html><body><div id="root"></div>'
    '<script src="' + CHAT_ASSET_URL + '"></script>'
    "</body></html>"
).encode("utf-8")
OLD_BODY = b"var answer = 1;"
NEW_BODY = b"var answer = 2;"
PRIME_CYCLE = "2026-12-16T09:00:00+08:00"
FAIL_CYCLE = "2026-12-16T09:05:00+08:00"
RECOVERY_CYCLE = "2026-12-16T09:10:00+08:00"


def _body_b64(payload: bytes) -> str:
    return base64.b64encode(payload).decode("ascii")


def _entry(url: str, payload: bytes, accept: str, content_type: str) -> tape.Entry:
    return tape.Entry(
        seq=0,
        method="GET",
        url=url,
        accept=accept,
        referer="",
        conditional={},
        other_names=[],
        channel="http",
        task="chat.page",
        status=200,
        final_url=url,
        redirects=0,
        headers={"content-type": content_type},
        body_b64=_body_b64(payload),
    )


def _chat_entries(asset_body: bytes) -> list[tape.Entry]:
    return [
        _entry(CHAT_PAGE_URL, CHAT_HTML, fetch.ACCEPT_HTML, "text/html; charset=utf-8"),
        _entry(CHAT_ASSET_URL, asset_body, fetch.ACCEPT_ANY,
               "application/javascript; charset=utf-8"),
    ]


class EvidenceWriteRecoveryTests(unittest.TestCase):
    """真实录像、SQLite、证据目录的离线集成回归，不联网、不 mock。"""

    def setUp(self) -> None:
        tmp = Path(__file__).resolve().parents[2] / ".tmp"
        tmp.mkdir(exist_ok=True)
        self.data_dir = Path(tempfile.mkdtemp(dir=tmp, prefix="evidence-recovery-"))
        evidence.configure(self.data_dir)
        self.conn = store.open_db(self.data_dir / config.DB_FILENAME)

    def tearDown(self) -> None:
        self.conn.close()
        evidence.configure(config.DEFAULT_DATA_DIR)
        shutil.rmtree(self.data_dir, ignore_errors=True)

    def _run_chat(self, asset_body: bytes, *, cycle: str, full: bool = False,
                  dry_run: bool = False, deferred=None):
        entries = _chat_entries(asset_body)
        with outlet.Replayer(entries) as replay:
            result = run._run_task(
                self.conn,
                "chat",
                config.task("chat.page"),
                data_dir=self.data_dir,
                cycle_at=cycle,
                full=full,
                dry_run=dry_run,
                deferred=deferred,
            )
        self.assertEqual(replay.misses, [])
        return result

    def _prime_chat_baseline(self) -> str:
        outcome, _decision, event_ids, evidence_ok = self._run_chat(
            OLD_BODY, cycle=PRIME_CYCLE, full=True
        )
        self.assertTrue(evidence_ok, outcome.notes)
        self.assertIsNone(event_ids)
        results = evidence.finalize_sources(PRIME_CYCLE, {"chat": True}, conn=self.conn)
        self.assertEqual(results["chat"]["status"], "promoted", results)
        return str(results["chat"]["version"])

    def _baseline_path(self) -> Path:
        return compare.Baseline("chat.page", self.data_dir).path

    def test_full_commit_waits_for_snapshot_and_keeps_rollback_event(self) -> None:
        self._prime_chat_baseline()
        self._run_chat(NEW_BODY, cycle=FAIL_CYCLE)
        baseline = self._baseline_path().read_bytes()
        for cycle, conflict in ((RECOVERY_CYCLE, True), ("2026-12-16T09:15:00+08:00", False)):
            queue = []
            outcome, _, ids, _ = self._run_chat(OLD_BODY, cycle=cycle, full=True, deferred=queue)
            self.assertTrue(ids)
            self.assertEqual(len(queue), 1)
            self.assertEqual(self._baseline_path().read_bytes(), baseline)
            if conflict:
                (evidence.candidate_dir("chat", cycle) / "manifest.json").mkdir()
            run._finalize_full_evidence(
                self.conn, [outcome], cycle, mailer=None, deferred=queue)
            if conflict:
                self.assertFalse(outcome.complete)
                self.assertEqual(self._baseline_path().read_bytes(), baseline)
                self.assertEqual(store.state_get(self.conn, "last_run:chat.page"), FAIL_CYCLE)
            else:
                self.assertTrue(outcome.complete)
                self.assertNotEqual(self._baseline_path().read_bytes(), baseline)
                self.assertEqual(evidence.latest_version("chat"), evidence._stamp(cycle))
                self.assertEqual(store.state_get(self.conn, "last_run:chat.page"), cycle)

    def test_incomplete_source_saves_completed_task_observation_not_full_snapshot(self) -> None:
        latest = self._prime_chat_baseline()
        baseline = self._baseline_path().read_bytes()
        queue = []
        outcome, _decision, event_ids, _evidence_ok = self._run_chat(
            NEW_BODY, cycle=RECOVERY_CYCLE, full=True, deferred=queue
        )
        self.assertTrue(event_ids)
        self.assertEqual(len(queue), 1)
        incomplete = compare.Outcome(
            task_id="chat.secondary",
            source="chat",
            cycle_at=RECOVERY_CYCLE,
            results=[compare.ObjectResult(
                key="chat.secondary",
                status=compare.STATUS_FETCH_FAILED,
                detail="fetch failed",
            )],
            complete=False,
            total=1,
            covered=0,
        )
        store.state_set(self.conn, "cursor:chat.secondary", "7")

        run._finalize_full_evidence(
            self.conn,
            [outcome, incomplete],
            RECOVERY_CYCLE,
            mailer=None,
            deferred=queue,
        )

        self.assertTrue(outcome.complete)  # 这一个任务已抓齐，不等于整个来源完整。
        self.assertFalse(outcome.observations["snapshot_complete"])
        self.assertEqual(evidence.latest_version("chat"), latest)
        self.assertNotEqual(baseline, self._baseline_path().read_bytes())
        self.assertEqual(store.state_get(self.conn, "last_run:chat.page"), RECOVERY_CYCLE)
        self.assertEqual(store.state_get(self.conn, "cursor:chat.secondary"), "7")
        self.assertIsNotNone(store.get_event(self.conn, event_ids[0]))

    def _event_count(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) FROM events").fetchone()
        return int(row[0])

    def _task_status(self) -> dict[str, Any]:
        status = store.get_task_status(self.conn, "chat.page")
        self.assertIsNotNone(status)
        return status

    def _write_conflict(self, cycle: str, *, full: bool) -> tuple[Path, Path]:
        stamp = evidence._stamp(cycle)
        root = self.data_dir / "evidence" / "chat"
        round_dir = root / (("candidate-" + stamp) if full else "pending/" + stamp)
        conflict = round_dir / "files" / "chat.page" / "page.html"
        conflict.mkdir(parents=True, exist_ok=True)
        return round_dir, conflict

    def _assert_recovered_event(self, event_ids: list[str] | None, *, base_version: str) -> None:
        self.assertIsNotNone(event_ids)
        self.assertEqual(len(event_ids or []), 1)
        event = store.get_event(self.conn, event_ids[0])
        self.assertIsNotNone(event)
        refs = json.loads(event["evidence_json"])
        self.assertEqual(refs.get("base_version"), base_version)
        self.assertTrue(refs.get("round"))
        self.assertTrue(refs.get("files"))
        resolved = evidence.resolve_ref(refs)
        self.assertEqual(len(resolved), len(refs["files"]))
        self.assertTrue(all(item["found"] for item in resolved), resolved)

    def test_lightweight_chat_evidence_failure_blocks_event_and_baseline_then_recovers_once(self) -> None:
        version = self._prime_chat_baseline()
        baseline_before = self._baseline_path().read_bytes()
        last_run_before = store.state_get(self.conn, "last_run:chat.page", "")
        round_dir, conflict = self._write_conflict(FAIL_CYCLE, full=False)

        outcome, _decision, event_ids, evidence_ok = self._run_chat(
            NEW_BODY, cycle=FAIL_CYCLE, full=False
        )

        self.assertFalse(evidence_ok)
        self.assertFalse(outcome.complete)
        self.assertIsNone(event_ids)
        self.assertEqual(self._event_count(), 0)
        self.assertEqual(self._baseline_path().read_bytes(), baseline_before)
        self.assertEqual(
            store.state_get(self.conn, "last_run:chat.page", ""), last_run_before
        )
        self.assertEqual(self._task_status()["status"], "error")
        self.assertTrue(conflict.is_dir())
        self.assertEqual(list(round_dir.rglob("*main.aaaa1111.js")), [])

        outcome2, _decision2, event_ids2, evidence_ok2 = self._run_chat(
            NEW_BODY, cycle=RECOVERY_CYCLE, full=False
        )

        self.assertTrue(evidence_ok2, outcome2.notes)
        self._assert_recovered_event(event_ids2, base_version=version)
        event = store.get_event(self.conn, event_ids2[0])
        pairs = judge_material.material_for_refs(
            json.loads(event["evidence_json"]), json.loads(event["changes_json"])
        )
        asset_rel = compare._asset_evidence_rel("chat.page", CHAT_ASSET_URL, "js")
        self.assertIn((asset_rel, asset_rel, OLD_BODY, NEW_BODY), pairs)
        self.assertEqual(self._event_count(), 1)
        self.assertEqual(store.state_get(self.conn, "last_run:chat.page", ""), RECOVERY_CYCLE)
        self.assertEqual(self._task_status()["status"], "ok")
        baseline = compare.Baseline("chat.page", self.data_dir).load()
        entry = baseline.get(CHAT_PAGE_URL)
        self.assertIsInstance(entry, dict)
        asset = (entry.get("assets") or {}).get(CHAT_ASSET_URL) or {}
        self.assertEqual(asset.get("sha"), hashlib.sha256(NEW_BODY).hexdigest())

        _outcome3, _decision3, event_ids3, evidence_ok3 = self._run_chat(
            NEW_BODY, cycle="2026-12-16T09:15:00+08:00", full=False
        )
        self.assertTrue(evidence_ok3)
        self.assertIsNone(event_ids3)
        self.assertEqual(self._event_count(), 1)

    def test_full_chat_evidence_failure_blocks_event_and_baseline_then_recovers_once(self) -> None:
        version = self._prime_chat_baseline()
        baseline_before = self._baseline_path().read_bytes()
        last_run_before = store.state_get(self.conn, "last_run:chat.page", "")
        round_dir, conflict = self._write_conflict(FAIL_CYCLE, full=True)

        outcome, _decision, event_ids, evidence_ok = self._run_chat(
            NEW_BODY, cycle=FAIL_CYCLE, full=True
        )

        self.assertFalse(evidence_ok)
        self.assertFalse(outcome.complete)
        self.assertIsNone(event_ids)
        self.assertEqual(self._event_count(), 0)
        self.assertEqual(self._baseline_path().read_bytes(), baseline_before)
        self.assertEqual(
            store.state_get(self.conn, "last_run:chat.page", ""), last_run_before
        )
        self.assertEqual(self._task_status()["status"], "error")
        self.assertTrue(conflict.is_dir())
        self.assertEqual(list(round_dir.rglob("*main.aaaa1111.js")), [])

        self.assertEqual(
            run._evidence_complete_by_source([outcome], {"chat"}), {"chat": False}
        )
        results = evidence.finalize_sources(FAIL_CYCLE, {"chat": False}, conn=self.conn)
        self.assertEqual(results["chat"]["status"], "incomplete", results)
        self.assertFalse(round_dir.exists())
        self.assertEqual(evidence.latest_version("chat"), version)

        outcome2, _decision2, event_ids2, evidence_ok2 = self._run_chat(
            NEW_BODY, cycle=RECOVERY_CYCLE, full=True
        )

        self.assertTrue(evidence_ok2, outcome2.notes)
        self._assert_recovered_event(event_ids2, base_version=version)
        self.assertEqual(self._event_count(), 1)
        self.assertEqual(store.state_get(self.conn, "last_run:chat.page", ""), RECOVERY_CYCLE)
        results = evidence.finalize_sources(RECOVERY_CYCLE, {"chat": True}, conn=self.conn)
        self.assertEqual(results["chat"]["status"], "promoted", results)
        self.assertEqual(evidence.latest_version("chat"), results["chat"]["version"])
        self._assert_recovered_event(event_ids2, base_version=version)

    def test_full_promotion_same_second_version_conflict_retargets_event_round(self) -> None:
        self._assert_promotion_collision(PRIME_CYCLE, late=False)

    def test_full_promotion_late_occupied_version_retargets_event_round(self) -> None:
        self._assert_promotion_collision(RECOVERY_CYCLE, late=True)

    def _assert_promotion_collision(self, cycle: str, *, late: bool) -> None:
        base = self._prime_chat_baseline()
        rel = compare._asset_evidence_rel("chat.page", CHAT_ASSET_URL, "js")
        queue = []
        outcome, _, ids, ok = self._run_chat(NEW_BODY, cycle=cycle, full=True, deferred=queue)
        self.assertTrue(ok, outcome.notes)
        event_id, = ids
        stamp = evidence._stamp(cycle)
        event, data = store.judge_snapshot(self.conn, event_id)
        if late:
            occupied = evidence.source_dir("chat") / stamp / "files" / rel
            occupied.parent.mkdir(parents=True)
            occupied.write_bytes(b"late occupant")
        else:
            before = json.loads(event["evidence_json"])
            self.assertNotEqual(before["round"], base)
            self.assertEqual(judge_material.bundle_for_refs(before, [], []).new_files[rel], NEW_BODY)

        run._finalize_full_evidence(self.conn, [outcome], cycle, mailer=None, deferred=queue)
        self.assertTrue(outcome.complete, outcome.notes)
        promoted = evidence.latest_version("chat")
        self.assertEqual(promoted, stamp + "-2")
        self.assertEqual(outcome.evidence_refs["round"], promoted)
        event, current = store.judge_snapshot(self.conn, event_id)
        refs = json.loads(event["evidence_json"])
        self.assertEqual((refs["round"], refs["base_version"]), (promoted, base))
        self.assertEqual(evidence.read_file("chat", rel, base), OLD_BODY)
        self.assertEqual(evidence.read_file("chat", rel, promoted), NEW_BODY)
        pairs = judge_material.material_for_refs(refs, json.loads(event["changes_json"]))
        self.assertIn((rel, rel, OLD_BODY, NEW_BODY), pairs)
        if late:
            self.assertEqual(occupied.read_bytes(), b"late occupant")
            self.assertNotEqual(data["rev"], current["rev"])

    def test_partial_stage_failure_leaves_no_pending_and_recovery_material_keeps_old(self) -> None:
        asset_rel = compare._asset_evidence_rel("chat.page", CHAT_ASSET_URL, "js")
        second_rel = "chat.page/data.json"
        evidence.stage_candidate("chat", PRIME_CYCLE, [(asset_rel, OLD_BODY)])
        promoted = evidence.finalize_source("chat", PRIME_CYCLE, complete=True)
        self.assertEqual(promoted["status"], "promoted", promoted)

        second_payload = b'{"new": true}'
        second_digest = hashlib.sha256(second_payload).hexdigest()
        blob_conflict = (
            self.data_dir / "evidence" / "blobs" / second_digest[:2] / second_digest
        )
        blob_conflict.mkdir(parents=True, exist_ok=True)
        pending_fail = (
            self.data_dir / "evidence" / "chat" / "pending"
            / evidence._stamp(FAIL_CYCLE)
        )

        with self.assertRaises(OSError):
            evidence.stage_pending("chat", FAIL_CYCLE, [
                (asset_rel, NEW_BODY), (second_rel, second_payload)
            ])

        first_digest = hashlib.sha256(NEW_BODY).hexdigest()
        self.assertTrue(
            (self.data_dir / "evidence" / "blobs" / first_digest[:2] / first_digest).is_file(),
            "第一个文件应先成功写入",
        )

        shutil.rmtree(blob_conflict)
        staged = evidence.stage_pending("chat", RECOVERY_CYCLE, [
            (asset_rel, NEW_BODY), (second_rel, second_payload)
        ])
        refs = {
            "source": "chat",
            "round": staged["round"],
            "base_version": str(promoted["version"]),
            "stage": "pending",
            "task": "chat.page",
            "files": [],
        }
        pairs = judge_material.material_for_refs(refs, [])
        self.assertIn((asset_rel, asset_rel, OLD_BODY, NEW_BODY), pairs)
        self.assertFalse(pending_fail.exists(), "失败轮不能留下部分 pending")

    def test_same_second_pending_collision_preserves_existing_evidence_and_retries(self) -> None:
        existing_rel = "chat.page/keep.txt"
        added_rel = "chat.page/added.txt"
        retry_rel = "chat.page/retry.txt"
        evidence.stage_pending("chat", FAIL_CYCLE, [(existing_rel, b"existing")])
        stamp = evidence._stamp(FAIL_CYCLE)
        root = self.data_dir / "evidence" / "chat"
        round_dir = root / "pending" / stamp
        existing_path = round_dir / "files" / existing_rel
        self.assertEqual(existing_path.read_bytes(), b"existing")

        merged = evidence.stage_pending("chat", FAIL_CYCLE, [
            (existing_rel, b"existing"), (added_rel, b"added")
        ])
        self.assertEqual(merged["round"], stamp)
        self.assertEqual(existing_path.read_bytes(), b"existing")
        self.assertEqual((round_dir / "files" / added_rel).read_bytes(), b"added")

        with self.assertRaises(OSError):
            evidence.stage_pending("chat", FAIL_CYCLE, [
                (retry_rel, b"retry"), (existing_rel, b"replacement")
            ])
        self.assertEqual(existing_path.read_bytes(), b"existing")
        self.assertEqual((round_dir / "files" / added_rel).read_bytes(), b"added")
        self.assertFalse((round_dir / "files" / retry_rel).exists())
        self.assertEqual(list(root.glob(".stage-*")), [])

        retried = evidence.stage_pending("chat", RECOVERY_CYCLE, [
            (retry_rel, b"retry"), (existing_rel, b"replacement")
        ])
        retry_dir = root / "pending" / retried["round"]
        self.assertEqual((retry_dir / "files" / existing_rel).read_bytes(), b"replacement")
        self.assertEqual((retry_dir / "files" / retry_rel).read_bytes(), b"retry")
        self.assertEqual(existing_path.read_bytes(), b"existing")

    def test_same_second_candidate_collision_preserves_existing_evidence(self) -> None:
        existing_rel = "chat.page/page.html"
        retry_rel = "chat.page/retry.txt"
        evidence.stage_candidate("chat", FAIL_CYCLE, [(existing_rel, b"existing")])
        root = self.data_dir / "evidence" / "chat"
        cand = evidence.candidate_dir("chat", FAIL_CYCLE)
        existing_path = cand / "files" / existing_rel
        self.assertEqual(existing_path.read_bytes(), b"existing")

        with self.assertRaises(OSError):
            evidence.stage_candidate("chat", FAIL_CYCLE, [
                (retry_rel, b"retry"), (existing_rel, b"replacement")
            ])
        self.assertEqual(existing_path.read_bytes(), b"existing")
        self.assertFalse((cand / "files" / retry_rel).exists())
        self.assertEqual(list(root.glob(".stage-*")), [])

        retried = evidence.stage_candidate("chat", RECOVERY_CYCLE, [
            (existing_rel, b"replacement"), (retry_rel, b"retry")
        ])
        retry_dir = evidence.candidate_dir("chat", RECOVERY_CYCLE)
        self.assertNotEqual(retried["candidate"], cand.name)
        self.assertEqual((retry_dir / "files" / existing_rel).read_bytes(), b"replacement")
        self.assertEqual((retry_dir / "files" / retry_rel).read_bytes(), b"retry")
        self.assertEqual(existing_path.read_bytes(), b"existing")

    def test_partial_publish_failure_rolls_back_file_and_new_dirs(self) -> None:
        root = self.data_dir / "evidence" / "chat"
        round_dir = root / "pending" / evidence._stamp(FAIL_CYCLE)
        blocker = round_dir / "files" / "chat.page" / "blocker"
        blocker.parent.mkdir(parents=True, exist_ok=True)
        blocker.write_bytes(b"blocker")

        with self.assertRaises(OSError):
            evidence.stage_pending("chat", FAIL_CYCLE, [
                ("chat.page/newdir/first.txt", b"first"),
                ("chat.page/blocker/second.txt", b"second"),
            ])

        self.assertEqual(blocker.read_bytes(), b"blocker")
        self.assertFalse((round_dir / "files" / "chat.page" / "newdir").exists())
        self.assertEqual(list(root.glob(".stage-*")), [])

        recovered = evidence.stage_pending("chat", RECOVERY_CYCLE, [
            ("chat.page/newdir/first.txt", b"first"),
            ("chat.page/second.txt", b"second"),
        ])
        retry_dir = root / "pending" / recovered["round"]
        self.assertEqual((retry_dir / "files" / "chat.page" / "newdir" / "first.txt").read_bytes(),
                         b"first")
        self.assertEqual((retry_dir / "files" / "chat.page" / "second.txt").read_bytes(), b"second")
        self.assertEqual(blocker.read_bytes(), b"blocker")

    def test_unchanged_chat_and_dry_run_do_not_create_events(self) -> None:
        self._prime_chat_baseline()
        baseline_before = self._baseline_path().read_bytes()

        outcome, _decision, event_ids, evidence_ok = self._run_chat(
            OLD_BODY, cycle=FAIL_CYCLE, full=False, dry_run=True
        )

        self.assertTrue(evidence_ok, outcome.notes)
        self.assertTrue(outcome.complete, outcome.notes)
        self.assertIsNone(event_ids)
        self.assertEqual(self._event_count(), 0)
        self.assertEqual(self._baseline_path().read_bytes(), baseline_before)
        self.assertEqual(self._task_status()["status"], "ok")

    def test_other_source_dry_run_without_evidence_is_unaffected(self) -> None:
        outcome, _decision, event_ids, evidence_ok = run._run_task(
            self.conn,
            "fingerprint",
            config.task("fingerprint.fp"),
            data_dir=self.data_dir,
            cycle_at=FAIL_CYCLE,
            full=False,
            dry_run=True,
        )

        self.assertTrue(evidence_ok, outcome.notes)
        self.assertTrue(outcome.complete, outcome.notes)
        self.assertIsNone(event_ids)
        self.assertEqual(self._event_count(), 0)
        self.assertEqual(
            store.get_task_status(self.conn, "fingerprint.fp")["status"], "warn"
        )


if __name__ == "__main__":
    unittest.main()
