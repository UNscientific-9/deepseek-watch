"""缺件记录 / 原件恢复重判 / 同签名补证的离线测试（仅模拟系统读故障）。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import unittest
from unittest import mock

from pipeline import compare, config, evidence, evidence_gaps, judge_material, run, store
from pipeline.tests.support import cleanup, temp_dir


def _write(path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class EvidenceGapsHelperTests(unittest.TestCase):
    def test_describe_lists_concrete_gaps_and_changes_with_bundle(self) -> None:
        bundle = judge_material.MaterialBundle(
            [("a.js", "a.js", b"old", b"new"),
             ("b.js", "b.js", None, b"new")],
            {"old-only.js": b"x"}, {}, ["旧侧资源补取失败：c.js（HTTP 500）；该文件旧侧仍缺"])
        desc = evidence_gaps.describe(bundle)
        self.assertIn("missing_old:b.js", desc["items"])
        self.assertEqual(desc["items"], ["missing_old:b.js"])
        self.assertTrue(desc["retry_network"])
        restored = judge_material.MaterialBundle(
            [("a.js", "a.js", b"old", b"new"),
             ("b.js", "b.js", b"old", b"new")],
            {"old-only.js": b"x"}, {}, [])
        desc2 = evidence_gaps.describe(restored)
        self.assertNotEqual(desc["signature"], desc2["signature"])
        self.assertNotIn("missing_old:b.js", desc2["items"])

    def test_one_sided_and_unpaired_originals_are_available(self) -> None:
        for full in (False, True):
            with self.subTest(full=full):
                bundle = judge_material.build_material(
                    {"old.txt": b"removed", "other.html": b"only in old"},
                    {"new.js": b"added"}, dropped=["old.txt"], full_versions=full)
                desc = evidence_gaps.describe(bundle)
                self.assertEqual(desc["items"], [])
                self.assertIn("old:old.txt", desc["available"])
                self.assertIn("new:new.js", desc["available"])
                if full:
                    self.assertIn("old:other.html", desc["available"])

    def test_recovery_requires_originals_not_a_change_in_pairing_or_notes(self) -> None:
        first = judge_material.MaterialBundle([], {"a": b"x"}, {"b": b"y"}, [])
        second = judge_material.MaterialBundle([("a", "b", b"x", b"y")], {}, {}, ["新提示"])
        before = evidence_gaps.describe(first)
        self.assertFalse(evidence_gaps.recovered(before, evidence_gaps.describe(second)))
        second.pairs.append(("c", "c", None, b"new"))
        self.assertTrue(evidence_gaps.recovered(before, evidence_gaps.describe(second)))

    def test_has_new_evidence_only_counts_real_new_originals(self) -> None:
        old = {"source": "docs", "round": "r1", "base_version": "v1",
               "files": [{"path": "docs/a.html", "sha256": "a" * 64, "size": 3}]}
        self.assertFalse(evidence_gaps.has_new_evidence(old, dict(old)))
        self.assertFalse(evidence_gaps.has_new_evidence(old, {}))
        self.assertTrue(evidence_gaps.has_new_evidence(old, {
            "source": "docs", "round": "r2", "base_version": "v1",
            "files": old["files"]}))
        self.assertTrue(evidence_gaps.has_new_evidence(old, {
            "source": "docs", "round": "r1", "base_version": "v2",
            "files": old["files"]}))
        self.assertTrue(evidence_gaps.has_new_evidence(old, {
            "source": "docs", "round": "r1", "base_version": "v1",
            "files": [{"path": "docs/a.html", "sha256": "b" * 64, "size": 3}]}))
        self.assertTrue(evidence_gaps.has_new_evidence({}, old))

    def test_new_timestamp_alone_is_not_a_recovery(self) -> None:
        before = {"round": "one", "stage": "none", "files": [], "base_version": ""}
        self.assertFalse(evidence_gaps.has_new_evidence(before, dict(before, round="two")))
        self.assertFalse(evidence_gaps.has_new_evidence({}, before))

    def test_answer_is_partial_reads_narrative_not_evidence_quotes(self) -> None:
        self.assertTrue(evidence_gaps.answer_is_partial(
            {"summary_points": ["已确认 A 变化"],
             "analysis": {"sections": [{"title": "B", "text": "待核实：旧版原文缺失"}]}}))
        self.assertFalse(evidence_gaps.answer_is_partial(
            {"conclusion": "页面改了。",
             "evidence": [{"quote": "原文里恰好有 待核实 三个字"}]}))
        self.assertFalse(evidence_gaps.answer_is_partial(
            {"conclusion": "证据完整，无需待核实。", "analysis": "没有待核实项"}))
        for phrase in ("影响待核实，缺旧版", "待核实（旧版缺失）", "待核实(旧版缺失)"):
            self.assertEqual(evidence_gaps.partial_reason({"analysis": phrase}),
                             phrase[phrase.index("待核实"):])
        self.assertFalse(evidence_gaps.answer_is_partial({"title": "无需待核实（原件已齐）"}))
        self.assertEqual(evidence_gaps.partial_reason(
            {"analysis": {"title": "待核实", "text": "待核实：旧版缺失"}}), "待核实：旧版缺失")


class EvidenceGapRecoveryTests(unittest.TestCase):
    SOURCE = "fingerprint"
    TASK = "fingerprint.fp"
    EVENT_ID = "pipeline:fingerprint:fingerprint.fp:abc123:20261216"
    BASE = "base-1"
    ROUND = "round-1"

    def setUp(self) -> None:
        self.tmp = temp_dir("evidence-gaps-")
        self.addCleanup(cleanup, self.tmp)
        self.data_dir = self.tmp
        evidence.configure(self.data_dir)
        self.conn = store.open_db(self.data_dir / config.DB_FILENAME)
        self.addCleanup(self.conn.close)
        self.source_dir = evidence.source_dir(self.SOURCE)
        self.new_bytes = b"<html>new page</html>"
        _write(self.source_dir / "pending" / self.ROUND / "files" / self.TASK / "page.html",
               self.new_bytes)
        self.refs = {
            "source": self.SOURCE,
            "round": self.ROUND,
            "base_version": self.BASE,
            "version": "v1",
            "stage": "pending",
            "task": self.TASK,
            "files": [{"path": self.TASK + "/page.html",
                         "sha256": _sha(self.new_bytes),
                         "size": len(self.new_bytes)}],
        }

    def _restore_old_file(self) -> None:
        _write(self.source_dir / self.BASE / "files" / self.TASK / "page.html",
               b"<html>old page</html>")

    def _judge_input(self, rev: str = "rev-1") -> dict:
        return {
            "task_id": self.TASK,
            "source": self.SOURCE,
            "complete": True,
            "signals": [{"kind": "fingerprint_change", "detail": "fp changed",
                          "before": "fp_a", "after": "fp_b"}],
            "rule": {"level": 0, "reasons": [], "by_level": {}},
            "notes": [],
            "incomplete": [],
            "rev": rev,
        }

    def _seed_event(self, *, judged: bool = False, pushed: bool = False) -> None:
        row = {
            "id": self.EVENT_ID,
            "source": self.SOURCE,
            "kind": "fingerprint",
            "level": 0,
            "title": "指纹事件",
            "summary": "",
            "changes_json": "[]",
            "structured_json": "{}",
            "signal_count": 1,
            "evidence_json": json.dumps(self.refs, ensure_ascii=False),
        }
        store.upsert_event(self.conn, row)
        store.state_set(self.conn, run.JUDGE_INPUT_PREFIX + self.EVENT_ID,
                        json.dumps(self._judge_input(), ensure_ascii=False))
        if judged:
            answer = {
                "level": 1,
                "title": "部分结论",
                "summary_points": ["已确认一项变化"],
                "conclusion": "已确认的变化先发布，另有一项待核实。",
                "analysis": {"sections": [{"title": "待核实", "text": "待核实：旧版缺失"}]},
                "impacts": ["调用方待核实"],
            }
            store.set_analysis(self.conn, self.EVENT_ID, answer, 1,
                               title="部分结论", summary="已确认", expected_rev="rev-1")
        if pushed:
            store.mark_published(self.conn, self.EVENT_ID)
            store.mark_pushed(self.conn, self.EVENT_ID)

    def _bundle(self):
        event = store.get_event(self.conn, self.EVENT_ID)
        data = run._load_judge_input(self.conn, self.EVENT_ID)
        bundle, _hints = run._agent_material_for_event(event, data)
        return bundle

    def _record_gap(self, *, pending: bool) -> dict:
        bundle = self._bundle()
        desc = evidence_gaps.describe(bundle, self.refs)
        token = evidence_gaps.evidence_token(self.refs)
        evidence_gaps.save(self.conn, self.EVENT_ID, pending=pending,
                           reason="旧版原文缺失", **desc,
                           token=token)
        return desc

    def test_material_gap_changes_after_old_original_restored(self) -> None:
        self._seed_event()
        before = self._bundle()
        desc_before = evidence_gaps.describe(before, self.refs)
        self.assertIn("missing_base:" + self.BASE, desc_before["items"])
        token_before = evidence_gaps.evidence_token(self.refs)
        self._restore_old_file()
        after = self._bundle()
        desc_after = evidence_gaps.describe(after, self.refs)
        self.assertNotEqual(desc_before["signature"], desc_after["signature"])
        self.assertNotEqual(token_before, evidence_gaps.evidence_token(self.refs))
        self.assertFalse(any(item == "missing_old:" + self.TASK + "/page.html"
                             for item in desc_after["items"]))

    def test_missing_new_file_is_not_satisfied_by_same_path_in_base(self) -> None:
        self._seed_event()
        self._restore_old_file()
        self._new_path().unlink()
        desc = evidence_gaps.describe(self._bundle(), self.refs)
        self.assertIn("missing_file:" + self.TASK + "/page.html", desc["items"])

    def test_previous_round_and_corrupt_bytes_cannot_replace_current_original(self) -> None:
        self._restore_old_file()
        self.refs["rounds"] = ["prior", self.ROUND]
        self._seed_event(judged=True, pushed=True)
        rel = self.TASK + "/page.html"
        _write(self.source_dir / "pending/prior/files" / rel, b"earlier")
        self._new_path().unlink()
        desc = self._record_gap(pending=False)
        self.assertIn("missing_file:" + rel, desc["items"])
        _write(self._new_path(), b"damaged")
        self.assertIn("missing_file:" + rel, evidence_gaps.describe(self._bundle(), self.refs)["items"])
        self.assertEqual(run._judge_pending(self.conn), ([], []))
        _write(self._new_path(), self.new_bytes)
        self.assertEqual(run._judge_pending(self.conn), ([self.EVENT_ID], []))

    def test_restore_same_size_and_timestamp_reopens_verified_file(self) -> None:
        self._seed_event(judged=True, pushed=True)
        self._restore_old_file()
        path = self._new_path()
        _write(path, b"x" * len(self.new_bytes))
        timestamp = path.stat().st_mtime_ns
        self._record_gap(pending=False)
        self.assertEqual(run._judge_pending(self.conn), ([], []))
        self.assertEqual(run._judge_pending(self.conn), ([], []))
        _write(path, self.new_bytes)
        os.utime(path, ns=(timestamp, timestamp))
        self.assertEqual(run._judge_pending(self.conn), ([self.EVENT_ID], []))

    def test_unverified_file_does_not_hide_independent_good_pairs(self) -> None:
        self._restore_old_file()
        rel = self.TASK + "/other.html"
        _write(self.source_dir / self.BASE / "files" / rel, b"old")
        _write(self.source_dir / "pending" / self.ROUND / "files" / rel, b"new")
        self.refs["files"].append({"path": rel, "sha256": _sha(b"new"), "size": 3})
        self._seed_event()
        _write(self._new_path(), b"corrupt")
        bundle = self._bundle()
        self.assertEqual(bundle.new_files, {rel: b"new"})
        self.assertIn("校验失败", " ".join(bundle.notes))
        self.assertEqual(bundle.missing_files, (self.TASK + "/page.html",))

    def test_gone_page_needs_only_its_original(self) -> None:
        page = "https://platform.deepseek.com/gone"
        ref = dict(self.refs, round="no-new-files", stage="none", files=[])
        signals = [{"kind": "gone_page", "page": page}]
        before = evidence_gaps.describe(judge_material.bundle_for_refs(ref, [], signals), ref)
        self.assertIn("missing_old_original", before["items"])
        rel = compare._page_evidence_base(page) + ".html"
        _write(self.source_dir / self.BASE / "files" / self.TASK / rel, b"original")
        after = evidence_gaps.describe(judge_material.bundle_for_refs(ref, [], signals), ref)
        self.assertEqual(after["items"], [])
        self.assertTrue(evidence_gaps.recovered(before, after))

    def _new_path(self):
        return self.source_dir / "pending" / self.ROUND / "files" / self.TASK / "page.html"

    def test_losing_more_files_must_not_reopen_published_event(self) -> None:
        self._seed_event(judged=True, pushed=True)
        self._record_gap(pending=False)
        self._new_path().unlink()
        self.assertEqual(run._judge_pending(self.conn), ([], []))
        event = store.get_event(self.conn, self.EVENT_ID)
        self.assertEqual((event["title"], event["published"], event["pushed"]), ("部分结论", 1, 1))
        self.assertIsNotNone(evidence_gaps.load(self.conn, self.EVENT_ID))
        _write(self._new_path(), self.new_bytes)
        self._restore_old_file()
        self.assertEqual(run._judge_pending(self.conn), ([self.EVENT_ID], []))

    def test_pending_without_a_missing_original_retries_and_can_finish(self) -> None:
        self._seed_event()
        self._restore_old_file()
        self.assertFalse(self._record_gap(pending=True)["items"])
        self.assertEqual(run._judge_pending(self.conn), ([self.EVENT_ID], []))
        self.assertIsNone(evidence_gaps.load(self.conn, self.EVENT_ID))

    def test_pending_without_material_or_concrete_gap_has_a_hard_limit(self) -> None:
        self.refs.update(files=[], round="")
        self._seed_event()
        self._restore_old_file()
        data = dict(self._judge_input(), source="docs", task_id="docs.pages",
                    signals=[{"kind": "page_text", "before": "a", "after": "b"}])
        store.state_set(self.conn, run.JUDGE_INPUT_PREFIX + self.EVENT_ID, json.dumps(data))
        evidence_gaps.save(self.conn, self.EVENT_ID, pending=True, signature="old", items=[],
                           token=evidence_gaps.evidence_token(self.refs))
        for _ in range(config.JUDGE_MAX_ATTEMPTS + 1):
            judged, failures = run._judge_pending(self.conn)
            self.assertFalse(judged)
            self.assertIsNone(evidence_gaps.load(self.conn, self.EVENT_ID))
        self.assertTrue(failures[0]["exhausted"])
        self.assertEqual(store.state_get(self.conn, run.JUDGE_ATTEMPTS_PREFIX + self.EVENT_ID),
                         str(config.JUDGE_MAX_ATTEMPTS))
        self.assertFalse(store.list_publishable(self.conn))

    def test_concrete_gap_does_not_consume_last_model_attempt(self) -> None:
        self._seed_event()
        self._restore_old_file()
        self._new_path().unlink()
        data = dict(self._judge_input(), source="docs", task_id="docs.pages",
                    signals=[{"kind": "page_text", "before": "a", "after": "b"}])
        store.state_set(self.conn, run.JUDGE_INPUT_PREFIX + self.EVENT_ID, json.dumps(data))
        key = run.JUDGE_ATTEMPTS_PREFIX + self.EVENT_ID
        budget = str(config.JUDGE_MAX_ATTEMPTS - 1)
        store.state_set(self.conn, key, budget)
        with (mock.patch.object(run.judge, "_agent_env_ok", return_value=True),
              mock.patch.object(run.judge, "_judge_with_agent", return_value={
                  "level": 1, "title": "已核验", "summary_points": ["原件已补齐"],
              }) as model):
            judged, failures = run._judge_pending(self.conn)
            self.assertFalse(judged)
            self.assertFalse(failures[0].get("exhausted", False))
            model.assert_not_called()
            self.assertEqual(store.state_get(self.conn, key), budget)
            _write(self._new_path(), self.new_bytes)
            self.assertEqual(run._judge_pending(self.conn), ([self.EVENT_ID], []))
            model.assert_called_once()

    def test_fifth_failure_stays_exhausted_when_file_returns(self) -> None:
        self._seed_event()
        self._record_gap(pending=True)
        count = run.JUDGE_ATTEMPTS_PREFIX + self.EVENT_ID
        alerted = run.JUDGE_EXHAUSTED_PREFIX + self.EVENT_ID
        store.state_set(self.conn, count, str(config.JUDGE_MAX_ATTEMPTS))
        store.state_set(self.conn, alerted, "sent")
        self._restore_old_file()
        judged, failures = run._judge_pending(self.conn)
        self.assertFalse(judged)
        self.assertTrue(failures[0]["exhausted"])
        self.assertEqual(store.state_get(self.conn, alerted), "sent")
        self.assertEqual(store.state_get(self.conn, count), str(config.JUDGE_MAX_ATTEMPTS))
        self.assertTrue(evidence_gaps.load(self.conn, self.EVENT_ID)["pending"])

    def test_missing_round_reopens_even_if_another_file_is_still_missing(self) -> None:
        self._seed_event(judged=True, pushed=True)
        self._restore_old_file()
        self._new_path().unlink()
        before = self._record_gap(pending=False)
        self.assertIn("missing_round:" + self.ROUND, before["items"])
        _write(self._new_path().parent / "new.js", b"new resource")
        self.assertEqual(run._judge_pending(self.conn), ([self.EVENT_ID], []))
        self.assertEqual(store.get_event(self.conn, self.EVENT_ID)["pushed"], 1)

    def test_touch_cannot_restore_a_gap_after_a_concurrent_merge(self) -> None:
        self._seed_event()
        self._record_gap(pending=True)
        stale = evidence_gaps.load(self.conn, self.EVENT_ID)
        writer = store.open_db(self.data_dir / config.DB_FILENAME)
        self.addCleanup(writer.close)
        store.merge_event_round(writer, self.EVENT_ID, changes_json="[]", signal_count=2,
                                evidence_json=json.dumps(self.refs),
                                judge_input=json.dumps(self._judge_input("rev-2")))
        with self.assertRaises(store.JudgeInputChanged):
            evidence_gaps.touch(self.conn, self.EVENT_ID, expected_rev="rev-1",
                                gap=stale, token="stale")
        self.assertIsNone(evidence_gaps.load(self.conn, self.EVENT_ID))
        self.assertEqual(run._judge_pending(self.conn), ([self.EVENT_ID], []))

    def _assert_read_retry(self, attempts: str, gap: dict | None) -> None:
        # 扫描暂时失败不等于模型失败，也不能解除原件保护。
        with mock.patch.object(evidence, "iter_files", side_effect=PermissionError):
            for _ in range(config.JUDGE_MAX_ATTEMPTS):
                judged, failures = run._judge_pending(self.conn)
                self.assertFalse(judged)
                self.assertIn("PermissionError", failures[0]["reason"])
        self.assertEqual(store.state_get(self.conn, run.JUDGE_ATTEMPTS_PREFIX + self.EVENT_ID), attempts)
        self.assertEqual(evidence_gaps.load(self.conn, self.EVENT_ID), gap)
        self.assertIn(self.ROUND, evidence.referenced_rounds(self.conn))

    def test_persistent_read_failure_is_bounded_and_preserves_gap(self) -> None:
        self._seed_event()
        self._record_gap(pending=True)
        before = evidence_gaps.load(self.conn, self.EVENT_ID)
        for count in range(1, 2 * config.JUDGE_MAX_ATTEMPTS + 1):
            attempts = store.record_read_failure(
                self.conn, self.EVENT_ID, "rev-1", "证据暂时不可读：PermissionError")
            self.assertEqual(attempts, max(0, count - config.JUDGE_MAX_ATTEMPTS))
        self.assertEqual(evidence_gaps.load(self.conn, self.EVENT_ID), before)
        self.assertIn("PermissionError", store.state_get(
            self.conn, store.JUDGE_ERROR_PREFIX + self.EVENT_ID))
        self.assertTrue(run._judge_pending(self.conn)[1][0]["exhausted"])
        store.merge_event_round(self.conn, self.EVENT_ID, changes_json="[]", signal_count=2,
                                evidence_json=json.dumps(self.refs),
                                judge_input=json.dumps(self._judge_input("rev-2")))
        with self.assertRaises(store.JudgeInputChanged):
            store.record_read_failure(self.conn, self.EVENT_ID, "rev-1", "stale")
        self.assertFalse(store.state_get(self.conn, store.READ_FAILURE_PREFIX + self.EVENT_ID))

    def test_pending_event_skips_model_until_missing_original_returns(self) -> None:
        self._seed_event()
        self._record_gap(pending=True)
        store.state_set(self.conn, run.JUDGE_ERROR_PREFIX + self.EVENT_ID,
                        "待补证：旧版原文缺失")
        store.state_set(self.conn, run.JUDGE_ATTEMPTS_PREFIX + self.EVENT_ID, "1")
        judged, failures = run._judge_pending(self.conn)
        self.assertEqual(judged, [])
        self.assertEqual(len(failures), 1)
        self.assertIn("待补证", failures[0]["reason"])
        event = store.get_event(self.conn, self.EVENT_ID)
        self.assertIsNone(event["judged_at"])
        self.assertEqual(store.state_get(self.conn, run.JUDGE_ATTEMPTS_PREFIX + self.EVENT_ID), "1")
        gap = evidence_gaps.load(self.conn, self.EVENT_ID)
        self.assertIsNotNone(gap)
        self._assert_read_retry("1", gap)
        # 原件恢复后：材料签名变化，自动重新判读同一条事件。
        self._restore_old_file()
        judged, failures = run._judge_pending(self.conn)
        self.assertEqual(judged, [self.EVENT_ID])
        self.assertEqual(failures, [])
        event = store.get_event(self.conn, self.EVENT_ID)
        self.assertIsNotNone(event["judged_at"])
        self.assertIsNone(evidence_gaps.load(self.conn, self.EVENT_ID))
        self.assertEqual(store.state_get(self.conn, run.JUDGE_ATTEMPTS_PREFIX + self.EVENT_ID), "")
        self.assertEqual(store.state_get(self.conn, run.JUDGE_INPUT_PREFIX + self.EVENT_ID, ""), "")

    def test_partial_judged_event_reopens_only_after_original_returns(self) -> None:
        self._seed_event(judged=True, pushed=True)
        self._record_gap(pending=False)
        store.state_set(self.conn, run.JUDGE_ATTEMPTS_PREFIX + self.EVENT_ID, "3")
        before = store.get_event(self.conn, self.EVENT_ID)
        judged, failures = run._judge_pending(self.conn)
        self.assertEqual((judged, failures), ([], []))
        still = store.get_event(self.conn, self.EVENT_ID)
        self.assertEqual(still["judged_at"], before["judged_at"])
        self.assertIsNotNone(evidence_gaps.load(self.conn, self.EVENT_ID))
        # 原件恢复：重开原事件 id 重判；pushed 保留（不重复通知），published 置 0 等重新上站。
        self._restore_old_file()
        judged, failures = run._judge_pending(self.conn)
        self.assertEqual(judged, [self.EVENT_ID])
        self.assertEqual(failures, [])
        event = store.get_event(self.conn, self.EVENT_ID)
        self.assertIsNotNone(event["judged_at"])
        self.assertNotEqual(event["title"], "部分结论")
        self.assertEqual(int(event["pushed"]), 1)
        self.assertEqual(int(event["published"]), 0)
        self.assertIsNone(evidence_gaps.load(self.conn, self.EVENT_ID))
        self.assertEqual(store.state_get(self.conn, run.JUDGE_ATTEMPTS_PREFIX + self.EVENT_ID), "")

    def test_gap_event_refs_are_protected_from_prune(self) -> None:
        self._seed_event(judged=True)
        self._record_gap(pending=False)
        rounds, versions = evidence.referenced_names(self.conn)
        self.assertIn(self.ROUND, rounds)
        self.assertIn(self.BASE, versions)
        store.state_delete(self.conn, evidence_gaps.PREFIX + self.EVENT_ID)
        rounds, versions = evidence.referenced_names(self.conn)
        self.assertNotIn(self.ROUND, rounds)
        self.assertNotIn(self.BASE, versions)

    def test_previous_incremental_is_part_of_the_old_version(self) -> None:
        base = "2026-12-16T01-00-00"
        prior = "2026-12-16T02-00-00"
        event_round = "2026-12-16T03-00-00"
        self.refs.update(base_version=base, round=event_round)
        root = self.source_dir / "pending"
        _write(root / event_round / "files" / self.TASK / "page.html", self.new_bytes)
        _write(self.source_dir / base / "files" / self.TASK / "other.html", b"other")
        self._seed_event(judged=True, pushed=True)
        self._record_gap(pending=False)
        _write(root / prior / "files" / self.TASK / "page.html", b"old")
        self.assertIn(prior, evidence.referenced_rounds(self.conn))
        self.assertEqual(run._judge_pending(self.conn), ([self.EVENT_ID], []))

    def test_stale_recovery_keeps_published_result(self) -> None:
        self._seed_event(judged=True, pushed=True)
        self._record_gap(pending=False)
        with self.assertRaises(store.JudgeInputChanged):
            store.set_analysis(self.conn, self.EVENT_ID, {"title": "旧材料结论"}, 1,
                               expected_rev="rev-0")
        event = store.get_event(self.conn, self.EVENT_ID)
        self.assertTrue(event["judged_at"])
        self.assertEqual(event["published"], 1)
        self.assertIsNotNone(evidence_gaps.load(self.conn, self.EVENT_ID))

    def test_failed_rejudge_keeps_last_confirmed_answer_and_can_retry(self) -> None:
        self._seed_event(judged=True, pushed=True)
        self._record_gap(pending=False)
        self._restore_old_file()
        self.conn.execute("""CREATE TRIGGER reject_update BEFORE UPDATE OF analysis_json ON events
            BEGIN SELECT RAISE(ABORT, 'analysis'); END""")
        judged, failures = run._judge_pending(self.conn)
        self.assertFalse(judged)
        self.assertEqual(len(failures), 1)
        event = store.get_event(self.conn, self.EVENT_ID)
        self.assertTrue(event["judged_at"])
        self.assertEqual((event["published"], event["pushed"], event["title"]), (1, 1, "部分结论"))
        self.assertIsNotNone(evidence_gaps.load(self.conn, self.EVENT_ID))
        self.conn.execute("DROP TRIGGER reject_update")
        self.assertEqual(run._judge_pending(self.conn), ([self.EVENT_ID], []))
        event = store.get_event(self.conn, self.EVENT_ID)
        self.assertEqual((event["published"], event["pushed"]), (0, 1))

    def test_exhausted_rejudge_keeps_confirmed_answer_and_originals(self) -> None:
        self._seed_event(judged=True, pushed=True)
        self._record_gap(pending=False)
        self._restore_old_file()
        store.state_set(self.conn, run.JUDGE_ATTEMPTS_PREFIX + self.EVENT_ID,
                        str(config.JUDGE_MAX_ATTEMPTS))
        judged, failures = run._judge_pending(self.conn)
        self.assertFalse(judged)
        self.assertIn("上限", failures[0]["reason"])
        self.assertIsNotNone(evidence_gaps.load(self.conn, self.EVENT_ID))
        event = store.get_event(self.conn, self.EVENT_ID)
        self.assertEqual((event["published"], event["title"]), (1, "部分结论"))
        self.assertIn(self.BASE, evidence.referenced_versions(self.conn))

    def test_partial_result_rolls_back_if_gap_write_fails(self) -> None:
        self._seed_event()
        self.conn.execute("""CREATE TRIGGER fail_gap BEFORE INSERT ON state
            WHEN NEW.key GLOB 'evidence_gaps:*' BEGIN SELECT RAISE(ABORT, 'gap'); END""")
        gap = evidence_gaps.serialize(pending=False, signature="s", items=["missing_old:a"])
        with self.assertRaises(sqlite3.IntegrityError):
            store.set_analysis(self.conn, self.EVENT_ID, {"title": "部分结论"}, 1,
                               expected_rev="rev-1", evidence_gap=gap)
        self.assertFalse(store.get_event(self.conn, self.EVENT_ID)["judged_at"])
        self.assertIsNotNone(run._load_judge_input(self.conn, self.EVENT_ID))

    def test_old_pending_answer_cannot_block_merged_evidence(self) -> None:
        self._seed_event()
        self._record_gap(pending=True)
        new_refs = dict(self.refs, round="round-2")
        store.merge_event_round(
            self.conn, self.EVENT_ID, changes_json="[]", signal_count=2,
            evidence_json=json.dumps(new_refs), judge_input=json.dumps(self._judge_input("rev-2")))
        event, data = store.judge_snapshot(self.conn, self.EVENT_ID)
        self.assertEqual(json.loads(event["evidence_json"])["round"], "round-2")
        self.assertEqual(data["rev"], "rev-2")
        with self.assertRaises(store.JudgeInputChanged):
            store.record_judge_failure(self.conn, self.EVENT_ID, "rev-1", gap="{}", partial=False,
                                       attempts=1)
        self.assertIsNone(evidence_gaps.load(self.conn, self.EVENT_ID))

    def test_missing_page_enters_pending_without_starting_an_agent(self) -> None:
        self._seed_event()
        self._new_path().unlink()
        data = dict(self._judge_input(), source="docs", task_id="docs.pages",
                    signals=[{"kind": "page_text", "before": "旧说明", "after": "新说明"}])
        store.state_set(self.conn, run.JUDGE_INPUT_PREFIX + self.EVENT_ID, json.dumps(data))
        self._assert_read_retry("", None)
        judged, failures = run._judge_pending(self.conn)
        self.assertFalse(judged)
        self.assertIn("待补证", failures[0]["reason"])
        gap = evidence_gaps.load(self.conn, self.EVENT_ID)
        self.assertTrue(gap["pending"])
        self.assertIn("missing_file:" + self.TASK + "/page.html", gap["items"])
        self.assertEqual(run._judge_pending(self.conn), (judged, failures))
        self.assertFalse(store.list_publishable(self.conn))

    def test_exhausted_network_retry_still_accepts_local_recovery(self) -> None:
        self._seed_event(judged=True, pushed=True)
        desc = self._record_gap(pending=False)
        evidence_gaps.save(self.conn, self.EVENT_ID, pending=False,
                           signature=desc["signature"], items=desc["items"],
                           retry_network=True, token=evidence_gaps.evidence_token(self.refs))
        for _ in range(config.JUDGE_MAX_ATTEMPTS):
            evidence_gaps.touch(self.conn, self.EVENT_ID, expected_rev="rev-1",
                                gap=evidence_gaps.load(self.conn, self.EVENT_ID), token="")
        gap = evidence_gaps.load(self.conn, self.EVENT_ID)
        self.assertFalse(gap["retry_network"])
        self.assertTrue(gap["network_exhausted"])
        self._restore_old_file()
        self.assertEqual(run._judge_pending(self.conn), ([self.EVENT_ID], []))


class SameSignatureMergeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = temp_dir("same-signature-")
        self.addCleanup(cleanup, self.tmp)
        self.data_dir = self.tmp
        evidence.configure(self.data_dir)
        self.conn = store.open_db(self.data_dir / config.DB_FILENAME)
        self.addCleanup(self.conn.close)
        self.task = {"id": "docs.pages", "label": "Docs", "compare": "pages"}

    def _make_outcome(self, refs: dict) -> compare.Outcome:
        signals = [{"kind": "page_text",
                    "page": "https://api-docs.deepseek.com/zh-cn/guide/faq/",
                    "before": "旧版说明文字", "after": "新版说明文字"}]
        outcome = compare.Outcome(task_id="docs.pages", source="docs",
                                  cycle_at="2026-12-16T10:00:00+08:00")
        outcome.results.append(compare.ObjectResult(
            key="docs.pages", status=compare.STATUS_CHANGED, signals=signals))
        outcome.total = 1
        outcome.covered = 1
        outcome.finalize()
        outcome.evidence_refs = dict(refs)
        return outcome

    def _refs(self, round_name: str) -> dict:
        return {"source": "docs", "round": round_name, "base_version": "v1",
                "version": "", "stage": "pending", "task": "docs.pages",
                "files": [{"path": "docs.pages/a.html", "sha256": "a" * 64,
                            "size": 10}]}

    def test_unjudged_same_signature_merges_new_round_into_original_event(self) -> None:
        decision = {"level": 0, "reasons": [], "by_level": {}}
        first = self._make_outcome(self._refs("round-1"))
        event_id = run._store_one_event(
            self.conn, first, decision, self.task, "2026-12-16T10:00:00+08:00")
        evidence_gaps.save(self.conn, event_id, pending=True, signature="sig",
                           items=["missing_old:docs.pages/a.html"],
                           reason="旧版缺失", token="old-token")
        second = self._make_outcome(self._refs("round-2"))
        merged_id = run._store_one_event(
            self.conn, second, decision, self.task, "2026-12-16T10:05:00+08:00")
        self.assertEqual(merged_id, event_id)
        row = store.get_event(self.conn, event_id)
        refs = json.loads(row["evidence_json"])
        self.assertEqual(refs.get("rounds"), ["round-1", "round-2"])
        self.assertIsNone(row["judged_at"])
        self.assertIsNone(evidence_gaps.load(self.conn, event_id))
        data = run._load_judge_input(self.conn, event_id)
        self.assertIsNotNone(data)
        self.assertTrue(data.get("rev"))

    def test_merge_after_full_round_keeps_original_before_and_latest_after(self) -> None:
        decision = {"level": 0, "reasons": [], "by_level": {}}
        root = evidence.source_dir("docs")
        _write(root / "v1/files/docs.pages/a.html", b"before")
        _write(root / "round-1/files/docs.pages/a.html", b"first")
        _write(root / "pending/round-2/files/docs.pages/a.html", b"second")
        first = self._make_outcome(self._refs("round-1"))
        first.evidence_refs["files"][0].update(sha256=_sha(b"first"), size=5)
        event_id = run._store_one_event(
            self.conn, first, decision, self.task, "2026-12-16T10:00:00+08:00")
        second = self._make_outcome(dict(self._refs("round-2"), base_version="round-1"))
        second.evidence_refs["files"][0].update(sha256=_sha(b"second"), size=6)
        run._merge_page_round(self.conn, event_id, second, decision)
        event, data = store.judge_snapshot(self.conn, event_id)
        bundle, _ = run._agent_material_for_event(event, data)
        self.assertEqual(bundle.old_files["docs.pages/a.html"], b"before")
        self.assertEqual(bundle.new_files["docs.pages/a.html"], b"second")

    def test_earlier_round_is_verified_after_merge(self) -> None:
        decision = {"level": 0, "reasons": [], "by_level": {}}
        root = evidence.source_dir("docs")
        old = root / "pending/round-1/files/docs.pages/a.html"
        _write(root / "v1/files/docs.pages/a.html", b"base")
        _write(old, b"first")
        _write(root / "pending/round-2/files/docs.pages/b.html", b"second")
        first = self._make_outcome(self._refs("round-1"))
        first.evidence_refs["files"][0].update(sha256=_sha(b"first"), size=5)
        event_id = run._store_one_event(
            self.conn, first, decision, self.task, "2026-12-16T10:00:00+08:00")
        second = self._make_outcome(self._refs("round-2"))
        second.evidence_refs["files"][0].update(path="docs.pages/b.html",
                                              sha256=_sha(b"second"), size=6)
        run._merge_page_round(self.conn, event_id, second, decision)
        event, data = store.judge_snapshot(self.conn, event_id)
        _write(old, b"wrong")
        bundle, _ = run._agent_material_for_event(event, data)
        self.assertEqual(bundle.missing_files, ("docs.pages/a.html",))
        self.assertEqual(bundle.new_files, {"docs.pages/b.html": b"second"})
        _write(old, b"first")
        restored, _ = run._agent_material_for_event(event, data)
        self.assertEqual(restored.new_files["docs.pages/a.html"], b"first")

    def test_same_bytes_still_present_do_not_restart_missing_old_judgment(self) -> None:
        decision = {"level": 0, "reasons": [], "by_level": {}}
        root = evidence.source_dir("docs")
        body = b"new"
        files = [{"path": "docs.pages/a.html", "sha256": _sha(body), "size": len(body)}]
        for name in ("round-1", "round-2"):
            _write(root / "pending" / name / "files/docs.pages/a.html", body)
        first = self._make_outcome(dict(self._refs("round-1"), files=files))
        event_id = run._store_one_event(
            self.conn, first, decision, self.task, "2026-12-16T10:00:00+08:00")
        evidence_gaps.save(self.conn, event_id, pending=True, signature="sig",
                           items=["missing_old:docs.pages/a.html"])
        second = self._make_outcome(dict(self._refs("round-2"), files=files))
        run._store_one_event(self.conn, second, decision, self.task, "2026-12-16T10:05:00+08:00")
        self.assertIsNotNone(evidence_gaps.load(self.conn, event_id))

    def test_complete_judged_event_keeps_existing_behavior(self) -> None:
        decision = {"level": 0, "reasons": [], "by_level": {}}
        first = self._make_outcome(self._refs("round-1"))
        event_id = run._store_one_event(
            self.conn, first, decision, self.task, "2026-12-16T10:00:00+08:00")
        data = run._load_judge_input(self.conn, event_id)
        store.set_analysis(self.conn, event_id, {"level": 1, "title": "已判读"}, 1,
                           expected_rev=str(data.get("rev") or ""))
        before = store.get_event(self.conn, event_id)
        second = self._make_outcome(self._refs("round-2"))
        same_id = run._store_one_event(
            self.conn, second, decision, self.task, "2026-12-16T10:05:00+08:00")
        self.assertEqual(same_id, event_id)
        after = store.get_event(self.conn, event_id)
        self.assertEqual(after["judged_at"], before["judged_at"])
        self.assertEqual(after["evidence_json"], before["evidence_json"])
        self.assertEqual(json.loads(after["evidence_json"]).get("rounds"), None)


if __name__ == "__main__":
    unittest.main()
