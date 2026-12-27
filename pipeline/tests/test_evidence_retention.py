"""证据接线回归测试（D39 / 第一 P0 口径）。

锁定 run.py 的接线口径：
  - 轻量轮写 pending/<轮次>/，全量轮写 candidate-<轮次>/；
  - 全量轮按来源验原件：完整才转正，不完整只留下已核验的观测增量；
  - D26 对账：全量说变了、当天轻量轮没报过 → 记为漏报。
"""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest import mock

from pipeline import compare, config, evidence, fetch, judge_material, run, store
from pipeline.tests import test_compare as fixtures
from pipeline.tests.support import cleanup, temp_dir

CYCLE = "2026-12-03T23:00:00+08:00"


class _EvidenceRootCase(unittest.TestCase):
    """evidence.ROOT 指到一次性临时目录；库文件也落在同一个临时目录里。"""

    def setUp(self) -> None:
        self._tmp = temp_dir("evidence-")
        self.addCleanup(cleanup, self._tmp)
        self.root = self._tmp / "evidence"
        self.enterContext(mock.patch.object(evidence, "ROOT", self.root))


class SaveEvidenceWiringTests(_EvidenceRootCase):
    def save(self, blobs, *, full=False):
        outcome = compare.Outcome("docs.pages", "docs", CYCLE, evidence_blobs=blobs)
        self.assertTrue(run._save_evidence(outcome, full=full))
        return outcome.evidence_refs

    def test_staged_files_and_references_agree(self):
        page = {"path": "docs.pages/pages/a.txt", "data": b"hello"}
        asset = {"path": "docs.pages/assets/js/app.js", "data": b"bundle-bytes"}
        stamp = evidence._stamp(CYCLE)
        for full, stage in ((False, "pending"), (True, "candidate")):
            with self.subTest(stage=stage):
                evidence.configure(self._tmp / stage)
                root = evidence.source_dir("docs")
                refs = self.save([page, asset, asset], full=full)
                self.assertEqual(refs["stage"], stage)
                self.assertEqual(refs["round"], stamp)
                self.assertCountEqual([f["path"] for f in refs["files"]], [page["path"], asset["path"]])
                self.assertEqual((root / "pending").exists(), not full)
                folder = root / ("candidate-" + stamp if full else "pending/" + stamp)
                for blob in (page, asset):
                    self.assertEqual((folder / "files" / blob["path"]).read_bytes(), blob["data"])
                self.assertEqual(evidence.versions("docs"), [])

    def test_blob_without_path_falls_back_to_category_label(self) -> None:
        self.save([{"label": "app.js", "data": b"x", "category": "js"}])
        self.assertTrue((self.root / "docs" / "pending" / evidence._stamp(CYCLE)
                         / "files" / "js" / "app.js").is_file())

    def test_prune_evidence_runs_without_error(self) -> None:
        self.save([{"path": "docs.pages/pages/a.txt", "data": b"x"}])
        run._prune_evidence(None)
        self.assertTrue((self.root / "docs" / "pending").is_dir())


class FullRoundFinalizeTests(_EvidenceRootCase):
    def setUp(self) -> None:
        super().setUp()
        self.conn = store.open_db(self._tmp / config.DB_FILENAME)
        self.addCleanup(self.conn.close)
        self.alert = self.enterContext(mock.patch.object(run.notify, "alert"))

    def outcome(self, *, status: str = compare.STATUS_UNCHANGED,
                task_id: str = "docs.pages", source: str = "docs") -> compare.Outcome:
        outcome = compare.Outcome(task_id=task_id, source=source, cycle_at=CYCLE)
        outcome.results.append(compare.ObjectResult(key=task_id, status=status))
        outcome.evidence_blobs = [{"path": task_id + "/data.json", "data": b"{}"}]
        outcome.finalize()
        return outcome

    def run_full(self, outcome) -> None:
        """全量轮：先落候选证据，再按来源判定（转正 / 删候选）。"""
        run._save_evidence(outcome, full=True, cycle_at=CYCLE)
        run._finalize_full_evidence(self.conn, [outcome], CYCLE, mailer=None)

    def test_incomplete_source_keeps_verified_observation_not_candidate(self) -> None:
        self.run_full(self.outcome(status=compare.STATUS_FETCH_FAILED))
        self.assertEqual(evidence.versions("docs"), [])
        self.assertFalse(evidence.candidate_dir("docs", CYCLE).exists())
        self.assertEqual(evidence.pending_rounds("docs"), [evidence._stamp(CYCLE)])

    def test_incomplete_source_with_events_keeps_same_round_for_judge(self) -> None:
        """事件原有轮次仍然能定位增量原件；不能为了不转正而丢失证据。"""
        outcome = self.outcome(status=compare.STATUS_FETCH_FAILED)
        outcome.results.append(compare.ObjectResult(
            key="docs.pages", status=compare.STATUS_CHANGED,
            signals=[{"kind": "file_change", "action": "change",
                      "asset": "docs.pages/pages/a.html"}]))
        self.run_full(outcome)
        self.assertEqual(evidence.versions("docs"), [], "不完整轮绝不能转正")
        self.assertEqual(judge_material.collect("docs", outcome.evidence_refs["round"]),
                         {"docs.pages/data.json": b"{}"})

    def test_complete_source_promotes_candidate(self) -> None:
        self.run_full(self.outcome())
        self.assertEqual(evidence.versions("docs"), [evidence._stamp(CYCLE)])
        self.assertEqual(evidence.latest_version("docs"), evidence._stamp(CYCLE))

    def test_source_with_missing_task_is_not_complete(self) -> None:
        # harness 有 5 个任务，只跑了一个不算完整。
        outcome = self.outcome(task_id="harness.page", source="harness")
        complete = run._evidence_complete_by_source([outcome])
        self.assertFalse(complete["harness"])

    def test_all_tasks_present_and_ok_is_complete(self) -> None:
        outcomes = [self.outcome(task_id=task["id"], source="docs")
                    for task in config.SOURCES["docs"]["tasks"]]
        self.assertTrue(run._evidence_complete_by_source(outcomes)["docs"])

    def test_full_dry_run_commits_verified_js_observation_but_not_partial_snapshot(self):
        task = {**config.task("docs.pages"), "extra_pages": ()}
        js = "https://api-docs.deepseek.com/entry.js"
        html = fixtures.PAGE_A.replace("</body>", f'<script src="{js}"></script></body>')
        args = run._parse_args(["--full", "--dry-run", "--no-judge", "--data-dir", str(self._tmp)])
        self.enterContext(mock.patch.object(run, "_due_tasks", return_value=[("docs", task)]))

        def cycle(minute, body, *, partial=False):
            def reply(url, **_):
                if url == task["sitemap"]:
                    return fixtures.xml_response(fixtures.SITEMAP)
                if url == js:
                    return fixtures.FakeConn(body=body)
                if partial and url.endswith("/b/"):
                    raise fetch.FetchError(url, "timeout")
                return fixtures.html_response(html if url.endswith("/a/") else fixtures.PAGE_B)

            stamp = f"2026-12-03T23:{minute:02}:00+08:00"
            with mock.patch.object(compare, "now_iso", return_value=stamp), \
                    mock.patch.object(fetch, "fetch_with_retry", side_effect=reply), \
                    mock.patch.object(fetch, "fetch", side_effect=reply), redirect_stdout(io.StringIO()):
                run.run_once(args)

        cycle(0, b"old")  # 首轮就要抓到同名脚本原件
        cycle(5, b"old")
        before = evidence.latest_version("docs")
        cycle(10, b"new", partial=True)
        self.assertEqual(evidence.latest_version("docs"), before)
        baseline = compare.Baseline(task["id"], self._tmp).load()
        self.assertEqual(baseline.meta["asset_content"][js]["sha"],
                         compare.normalize.dual_sha(b"new")[0])
        event, = store.list_unjudged(self.conn)
        refs = json.loads(event["evidence_json"])
        rel = compare.evidence_rel_for_url(task["id"], js)
        self.assertIn((rel, rel, b"old", b"new"), judge_material.material_for_refs(refs))
        cycle(10, b"retry")  # 同秒重抓不得覆盖已有事件引用的增量原件
        self.assertIn((rel, rel, b"old", b"new"), judge_material.material_for_refs(refs))
        self.alert.assert_not_called()

    def test_reconcile_reports_missed_change(self) -> None:
        outcome = self.outcome()
        outcome.results[0].status = compare.STATUS_CHANGED
        outcome.results[0].signals = [{"kind": "page_text", "page": "p"}]
        misses = run._reconcile_full_round(self.conn, [outcome], CYCLE, mailer=None)
        self.assertEqual(len(misses), 1)
        self.assertEqual(misses[0]["source"], "docs")
        self.alert.assert_called_once()

    def test_reconcile_silent_when_light_round_reported_change(self) -> None:
        store.record_cycle(
            self.conn, cycle_at="2026-12-03T10:00:00+08:00", source="docs",
            checked=1, changed=1, unchanged=0, failed=0, parse_failed=0,
            complete=True, detail={})
        outcome = self.outcome()
        outcome.results[0].status = compare.STATUS_CHANGED
        misses = run._reconcile_full_round(self.conn, [outcome], CYCLE, mailer=None)
        self.assertEqual(misses, [])
        self.alert.assert_not_called()


if __name__ == "__main__":
    unittest.main()
