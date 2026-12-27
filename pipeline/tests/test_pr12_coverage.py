"""全量巡检的离线回放、SQLite 写入与原件留存回归。"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import threading
import time
import unittest
from contextlib import redirect_stdout

from pipeline import compare, config, evidence, fetch, normalize, run, store
from pipeline.tests.support import cleanup, temp_dir
from tools.equiv import outlet, tape

CYCLE_1 = "2026-12-17T10:00:00+08:00"
CYCLE_2 = "2026-12-17T10:05:00+08:00"
CYCLE_3 = "2026-12-17T10:10:00+08:00"
CYCLE_4 = "2026-12-17T10:15:00+08:00"

DOCS_PAGES = tuple(
    f"https://api-docs.deepseek.com/zh-cn/p{i}/" for i in range(6)
)


def _entry(url: str, body: str | bytes, *, accept: str, content_type: str) -> tape.Entry:
    raw = body.encode("utf-8") if isinstance(body, str) else bytes(body)
    return tape.Entry(
        seq=0,
        method="GET",
        url=url,
        accept=accept,
        referer="",
        conditional={},
        other_names=[],
        channel="http",
        task="",
        status=200,
        final_url=url,
        redirects=0,
        headers={"content-type": content_type, "content-length": str(len(raw))},
        body_b64=base64.b64encode(raw).decode("ascii"),
    )


def _docs_entries() -> list[tape.Entry]:
    task = config.task("docs.pages")
    extra_pages = compare.normalize_page_urls(task.get("extra_pages") or ())
    sitemap = "<urlset>" + "".join(
        f"<url><loc>{url}</loc></url>" for url in DOCS_PAGES
    ) + "</urlset>"
    entries = [
        _entry(task["sitemap"], sitemap, accept=fetch.ACCEPT_HTML,
               content_type="application/xml")
    ]
    for index, url in enumerate(list(DOCS_PAGES) + list(extra_pages)):
        html = (
            f"<html><head><title>DeepSeek 文档 {index}</title></head>"
            f"<body><p>DeepSeek 页面正文 {index}，足够长足够长足够长。</p></body></html>"
        )
        entries.append(
            _entry(url, html, accept=fetch.ACCEPT_HTML,
                   content_type="text/html; charset=utf-8")
        )
    return entries


def _release_entry(tags: list[str]) -> tape.Entry:
    task = config.task("harness.release")
    payload = [
        {
            "tag_name": tag,
            "published_at": "2026-12-16T00:00:00Z",
            "name": tag,
            "body": f"notes for {tag}",
        }
        for tag in tags
    ]
    return _entry(
        task["url"],
        json.dumps(payload, ensure_ascii=False),
        accept=fetch.ACCEPT_JSON,
        content_type="application/json",
    )


def _break_harness_baselines(data_dir, *, keep: set[str]) -> None:
    for task in config.tasks_for("harness"):
        if task["id"] in keep:
            continue
        path = compare.Baseline(task["id"], data_dir).path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{broken", encoding="utf-8")


def _run_args(data_dir, *extra: str):
    return run._parse_args([
        "--full",
        "--dry-run",
        "--no-judge",
        "--no-publish",
        "--no-notify",
        "--data-dir",
        str(data_dir),
        *extra,
    ])


def _cycle_rows_after(conn, after_id: int) -> list[tuple[int, bool, dict]]:
    rows = conn.execute(
        "SELECT id, complete, detail_json FROM cycle_reports "
        "WHERE id > ? ORDER BY id",
        (after_id,),
    ).fetchall()
    return [
        (int(row["id"]), bool(row["complete"]), json.loads(row["detail_json"]))
        for row in rows
    ]


class _LatencyReplayer(outlet.Replayer):
    """Replayer 绕过 fetch._request；这里补上真实预算检查与串行等待。"""

    def __init__(self, entries: list[tape.Entry], *, delay: float = 0.0) -> None:
        super().__init__(entries)
        self.delay = float(delay)
        self._lock = threading.Lock()

    def http(
        self,
        url: str,
        *,
        method: str,
        allowed_hosts: tuple[str, ...],
        accept: str,
        referer: str,
        timeout: float,
        extra_headers: dict[str, str] | None = None,
        must_contain: tuple[str, ...] = (),
        allow_empty: bool = False,
    ) -> fetch.Response:
        with self._lock:
            fetch._bounded_timeout(url, timeout)
            if self.delay:
                time.sleep(self.delay)
            return super().http(
                url,
                method=method,
                allowed_hosts=allowed_hosts,
                accept=accept,
                referer=referer,
                timeout=timeout,
                extra_headers=extra_headers,
                must_contain=must_contain,
                allow_empty=allow_empty,
            )


class PR12CoverageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.data_dir = temp_dir("pr12-coverage-")
        self.addCleanup(cleanup, self.data_dir)
        self.addCleanup(fetch.clear_round_deadline)
        self.addCleanup(evidence.configure, config.DEFAULT_DATA_DIR)
        evidence.configure(self.data_dir)

    def _db_path(self):
        return config.data_paths(self.data_dir).db

    def test_full_budget_rotates_leader_to_tail_then_completes_next_round(self) -> None:
        _break_harness_baselines(self.data_dir, keep={"harness.release"})
        entries = _docs_entries() + [_release_entry(["v1.0.0"])]
        conn = store.open_db(self._db_path())
        try:
            store.state_set(
                conn,
                "full:deferred",
                json.dumps(["docs.pages", "harness.release"]),
            )
            before = int(
                conn.execute(
                    "SELECT COALESCE(MAX(id), 0) FROM cycle_reports"
                ).fetchone()[0]
            )

            with redirect_stdout(io.StringIO()), _LatencyReplayer(
                entries, delay=0.18
            ) as replay:
                first_code = run.run_once(
                    _run_args(
                        self.data_dir,
                        "--budget",
                        "3",
                        "--source",
                        "docs",
                        "--source",
                        "harness",
                    )
                )

            self.assertEqual(first_code, run.EXIT_ROUND_FAILED)
            self.assertEqual(replay.misses, [])
            first_rows = _cycle_rows_after(conn, before)
            first_order = [detail["task"] for _id, _complete, detail in first_rows]
            self.assertEqual(first_order[:2], ["docs.pages", "harness.release"])
            docs_first = next(
                row for row in first_rows if row[2]["task"] == "docs.pages"
            )
            self.assertFalse(docs_first[1])
            self.assertGreater(docs_first[2]["budget"], 0)
            self.assertTrue(
                any(
                    item["status"] == compare.STATUS_TRUNCATED
                    and fetch.is_budget_detail(item["detail"])
                    for item in docs_first[2]["objects"]
                )
            )
            self.assertEqual(
                json.loads(store.state_get(conn, "full:deferred")),
                ["docs.pages"],
            )
            self.assertEqual(store.state_get(conn, "full:tail"), "docs.pages")
            after_first = int(
                conn.execute(
                    "SELECT COALESCE(MAX(id), 0) FROM cycle_reports"
                ).fetchone()[0]
            )

            with redirect_stdout(io.StringIO()), _LatencyReplayer(
                entries, delay=0.18
            ) as replay:
                second_code = run.run_once(
                    _run_args(
                        self.data_dir,
                        "--budget",
                        "3",
                        "--source",
                        "docs",
                        "--source",
                        "harness",
                    )
                )

            self.assertEqual(second_code, run.EXIT_OK)
            self.assertEqual(replay.misses, [])
            second_rows = _cycle_rows_after(conn, after_first)
            second_order = [detail["task"] for _id, _complete, detail in second_rows]
            self.assertEqual(second_order[0], "harness.release")
            self.assertEqual(second_order[-1], "docs.pages")
            docs_second = next(
                row for row in second_rows if row[2]["task"] == "docs.pages"
            )
            self.assertTrue(docs_second[1])
            self.assertEqual(docs_second[2]["budget"], 0)
            self.assertEqual(
                json.loads(store.state_get(conn, "full:deferred")),
                [],
            )
            self.assertEqual(store.state_get(conn, "full:tail"), "")
        finally:
            conn.close()

    def test_full_budget_prioritizes_unstarted_task_after_round_deadline(self) -> None:
        conn = store.open_db(self._db_path())
        try:
            store.state_set(
                conn,
                "full:deferred",
                json.dumps(["docs.pages", "harness.release"]),
            )
            before = int(
                conn.execute(
                    "SELECT COALESCE(MAX(id), 0) FROM cycle_reports"
                ).fetchone()[0]
            )

            with redirect_stdout(io.StringIO()), _LatencyReplayer(
                _docs_entries(), delay=1.1
            ) as replay:
                code = run.run_once(
                    _run_args(
                        self.data_dir,
                        "--budget",
                        "1",
                        "--source",
                        "docs",
                        "--source",
                        "harness",
                    )
                )

            self.assertEqual(code, run.EXIT_ROUND_FAILED)
            self.assertEqual(replay.misses, [])
            rows = _cycle_rows_after(conn, before)
            by_task = {detail["task"]: (complete, detail) for _id, complete, detail in rows}
            unstarted = [task for task in by_task if task != "docs.pages"]
            self.assertEqual(set(unstarted), {t["id"] for t in config.tasks_for("harness")})
            self.assertEqual(unstarted[0], "harness.release")
            docs_complete, docs_detail = by_task["docs.pages"]
            self.assertFalse(docs_complete)
            self.assertGreater(docs_detail["budget"], 0)
            self.assertFalse(docs_detail.get("budget_unstarted", False))
            for task in unstarted:
                complete, detail = by_task[task]
                self.assertFalse(complete)
                self.assertTrue(detail["budget_unstarted"])
                self.assertEqual(store.state_get(conn, "last_run:" + task, ""), "")
            self.assertEqual(json.loads(store.state_get(conn, "full:deferred")),
                             [*unstarted, "docs.pages"])
        finally:
            conn.close()

    def test_full_evidence_write_failure_returns_nonzero_and_marks_error(self) -> None:
        _break_harness_baselines(self.data_dir, keep={"harness.release"})
        blocked = self.data_dir / "evidence" / "harness"
        blocked.parent.mkdir(parents=True, exist_ok=True)
        blocked.write_text("not-a-directory", encoding="utf-8")

        with redirect_stdout(io.StringIO()), _LatencyReplayer(
            [_release_entry(["v1.0.0"])]
        ) as replay:
            code = run.run_once(
                _run_args(self.data_dir, "--source", "harness")
            )

        self.assertEqual(code, run.EXIT_ROUND_FAILED)
        self.assertEqual(replay.misses, [])
        conn = store.open_db(self._db_path())
        try:
            status = store.get_task_status(conn, "harness.release")
            self.assertIsNotNone(status)
            self.assertEqual(status["status"], "error")
            self.assertTrue(
                status["error"].startswith("证据写盘失败"),
                status["error"],
            )
            row = conn.execute(
                "SELECT complete FROM cycle_reports "
                "WHERE source = 'harness' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertFalse(bool(row["complete"]))
            self.assertEqual(
                store.state_get(conn, "last_run:harness.release", ""),
                "",
            )
        finally:
            conn.close()

    def test_full_event_store_failure_returns_nonzero_and_keeps_baseline(self) -> None:
        _break_harness_baselines(self.data_dir, keep={"harness.release"})
        with redirect_stdout(io.StringIO()), _LatencyReplayer(
            [_release_entry(["v1.0.0"])]
        ):
            first_code = run.run_once(
                _run_args(self.data_dir, "--source", "harness")
            )
        self.assertEqual(first_code, run.EXIT_OK)

        baseline_path = compare.Baseline("harness.release", self.data_dir).path
        baseline_before = baseline_path.read_bytes()
        conn = store.open_db(self._db_path())
        try:
            last_run_before = store.state_get(conn, "last_run:harness.release", "")
            conn.execute(
                "CREATE TRIGGER block_event_insert BEFORE INSERT ON events "
                "BEGIN SELECT RAISE(ABORT, 'events blocked'); END"
            )
            conn.commit()
        finally:
            conn.close()

        with redirect_stdout(io.StringIO()), _LatencyReplayer(
            [_release_entry(["v1.0.0", "v2.0.0"])]
        ) as replay:
            second_code = run.run_once(
                _run_args(self.data_dir, "--source", "harness")
            )

        self.assertEqual(second_code, run.EXIT_ROUND_FAILED)
        self.assertEqual(replay.misses, [])
        conn = store.open_db(self._db_path())
        try:
            self.assertEqual(
                int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]),
                0,
            )
            self.assertEqual(baseline_path.read_bytes(), baseline_before)
            self.assertEqual(
                store.state_get(conn, "last_run:harness.release", ""),
                last_run_before,
            )
            status = store.get_task_status(conn, "harness.release")
            self.assertIsNotNone(status)
            self.assertEqual(status["status"], "error")
            self.assertTrue(
                status["error"].startswith("事件入库失败"),
                status["error"],
            )
        finally:
            conn.close()

    def test_full_report_write_failure_returns_nonzero_and_marks_state_error(self) -> None:
        _break_harness_baselines(self.data_dir, keep={"harness.release"})
        conn = store.open_db(self._db_path())
        try:
            conn.execute(
                "CREATE TRIGGER block_cycle_insert BEFORE INSERT ON cycle_reports "
                "BEGIN SELECT RAISE(ABORT, 'cycle_reports blocked'); END"
            )
            conn.commit()
        finally:
            conn.close()

        with redirect_stdout(io.StringIO()), _LatencyReplayer(
            [_release_entry(["v1.0.0"])]
        ) as replay:
            code = run.run_once(
                _run_args(self.data_dir, "--source", "harness")
            )

        self.assertEqual(code, run.EXIT_ROUND_FAILED)
        self.assertEqual(replay.misses, [])
        conn = store.open_db(self._db_path())
        try:
            self.assertEqual(
                int(
                    conn.execute(
                        "SELECT COUNT(*) FROM cycle_reports"
                    ).fetchone()[0]
                ),
                0,
            )
            status = store.get_task_status(conn, "harness.release")
            self.assertIsNotNone(status)
            self.assertEqual(status["status"], "error")
            self.assertTrue(
                status["error"].startswith("报告落库失败"),
                status["error"],
            )
            self.assertEqual(
                store.state_get(conn, "last_run:harness.release", ""),
                "",
            )
        finally:
            conn.close()

    def test_full_save_integrity_rejects_mismatched_asset_and_cleans_candidate(self) -> None:
        payload = b"<html>actual</html>"
        mismatched = compare.Outcome(
            task_id="docs.pages", source="docs", cycle_at=CYCLE_1
        )
        mismatched.evidence_blobs = [
            {"path": "docs.pages/pages/a.html", "data": payload}
        ]
        mismatched.full_assets = {
            "https://api-docs.deepseek.com/zh-cn/p0/": {
                "reason": "saved",
                "path": "docs.pages/pages/other.html",
                "sha256": hashlib.sha256(b"expected").hexdigest(),
                "size": len(b"expected"),
                "detail": "",
            }
        }
        candidate = evidence.candidate_dir("docs", CYCLE_1)

        self.assertFalse(run._save_evidence(mismatched, full=True, cycle_at=CYCLE_1))
        self.assertTrue(mismatched.observations["evidence_local_retry"])
        self.assertFalse(getattr(mismatched, "evidence_refs", None))
        self.assertTrue(candidate.is_dir())

        conn = store.open_db(self._db_path())
        try:
            with redirect_stdout(io.StringIO()):
                run._finalize_full_evidence(
                    conn,
                    [mismatched],
                    CYCLE_1,
                    mailer=None,
                    failed_sources={"docs"},
                )
        finally:
            conn.close()
        self.assertFalse(candidate.exists())
        self.assertEqual(evidence.latest_version("docs"), "")

        matching = compare.Outcome(
            task_id="docs.pages", source="docs", cycle_at=CYCLE_2
        )
        matching.evidence_blobs = [
            {"path": "docs.pages/pages/a.html", "data": payload}
        ]
        digest = hashlib.sha256(payload).hexdigest()
        matching.full_assets = {
            "https://api-docs.deepseek.com/zh-cn/p0/": {
                "reason": "saved",
                "path": "docs.pages/pages/a.html",
                "sha256": digest,
                "size": len(payload),
                "detail": "",
            }
        }
        self.assertTrue(run._save_evidence(matching, full=True, cycle_at=CYCLE_2))
        self.assertEqual(matching.evidence_refs["stage"], "candidate")
        self.assertEqual(matching.evidence_refs["files"][0]["sha256"], digest)

    def test_unsaved_page_keeps_previous_evidence_pointer(self) -> None:
        task = config.task("docs.pages")
        page_url = DOCS_PAGES[0]
        raw = (
            "<html><head><title>DeepSeek 文档</title></head>"
            "<body><p>DeepSeek 稳定页面</p></body></html>"
        ).encode("utf-8")
        html_sha, html_norm_sha = normalize.dual_sha(raw)
        old_anchor = {"html_sha": "older-sha", "size": 17, "html_lines": 3}
        baseline = compare.Baseline("docs.pages", self.data_dir)
        baseline.put(page_url, {
            "html_sha": html_sha,
            "html_sha_norm": html_norm_sha,
            "size": len(raw),
            "html_lines": 1,
            "ref_urls": [],
            "evidence": dict(old_anchor),
        })
        outcome = compare.Outcome("docs.pages", "docs", CYCLE_1)
        response = fetch.Response(
            url=page_url,
            final_url=page_url,
            status=200,
            body=raw,
            headers={"content-type": "text/html; charset=utf-8"},
        )

        complete = compare._compare_one_page(
            task,
            baseline,
            outcome,
            page_url,
            full=False,
            first_pass_complete=True,
            verify_state={},
            prefetched={page_url: response},
        )

        self.assertTrue(complete)
        current = baseline.get(page_url)
        self.assertEqual(current["html_sha"], html_sha)
        self.assertEqual(current["evidence"], old_anchor)
        self.assertEqual(outcome.evidence_blobs, [])

    def test_resnapshot_rejects_oversized_asset_without_writing_evidence(self) -> None:
        task = config.task("chat.page")
        url = "https://chat.deepseek.com/assets/app.js"
        body = b"a" * (compare._MAX_VERIFY_BYTES + 1)
        entry = _entry(
            url,
            body,
            accept=fetch.ACCEPT_ANY,
            content_type="application/javascript",
        )
        outcome = compare.Outcome(task_id=task["id"], source="chat", cycle_at=CYCLE_1)

        with _LatencyReplayer([entry]) as replay:
            result = compare._check_page_asset(
                task,
                url,
                "js",
                {},
                full=False,
                outcome=outcome,
                resnapshot=True,
            )

        self.assertEqual(result, {"record": None, "fact": None})
        self.assertEqual(replay.misses, [])
        self.assertEqual(outcome.evidence_blobs, [])
        self.assertEqual(outcome.full_assets, {})
        self.assertEqual(len(outcome.results), 1)
        self.assertEqual(outcome.results[0].key, url + "#verify")
        self.assertEqual(outcome.results[0].status, compare.STATUS_TRUNCATED)
        self.assertIn("超过体积上限", outcome.results[0].detail)

    def test_pending_cleanup_keeps_same_content_at_different_path(self) -> None:
        same_content = b"same-content"
        evidence.stage_pending_unique(
            "docs",
            CYCLE_1,
            [("docs.pages/pages/a.html", same_content)],
        )
        evidence.stage_candidate(
            "docs",
            CYCLE_2,
            [("docs.pages/pages/b.html", b"old-content")],
        )
        conn = store.open_db(self._db_path())
        try:
            first = evidence.finalize_sources(CYCLE_2, {"docs": True}, conn=conn)
        finally:
            conn.close()
        self.assertEqual(first["docs"]["status"], "promoted")
        self.assertEqual(first["docs"]["pending_cleared"], 0)

        pending_root = evidence.source_dir("docs") / "pending"
        first_pending = pending_root / evidence._stamp(CYCLE_1)
        self.assertEqual(
            (first_pending / "files/docs.pages/pages/a.html").read_bytes(),
            same_content,
        )

        evidence.stage_pending_unique(
            "docs",
            CYCLE_3,
            [("docs.pages/pages/b.html", same_content)],
        )
        evidence.stage_candidate(
            "docs",
            CYCLE_4,
            [("docs.pages/pages/b.html", same_content)],
        )
        conn = store.open_db(self._db_path())
        try:
            second = evidence.finalize_sources(CYCLE_4, {"docs": True}, conn=conn)
        finally:
            conn.close()
        self.assertEqual(second["docs"]["status"], "promoted")
        self.assertEqual(second["docs"]["pending_cleared"], 1)
        self.assertTrue(first_pending.is_dir())
        self.assertEqual(
            (first_pending / "files/docs.pages/pages/a.html").read_bytes(),
            same_content,
        )
        self.assertFalse((pending_root / evidence._stamp(CYCLE_3)).exists())

    def test_asset_coverage_marks_pending_reasons_and_removes_marker_when_clear(self) -> None:
        def row(reason: str, detail: str = "") -> dict:
            return {
                "reason": reason,
                "path": "",
                "sha256": "",
                "size": 0,
                "detail": detail,
            }

        outcome = compare.Outcome(
            task_id="docs.pages", source="docs", cycle_at=CYCLE_1
        )
        outcome.full_assets = {
            "u-saved": row("saved"),
            "u-missing": row("not_found"),
            "u-network": row("network_unknown", "timeout"),
            "u-scope": row("scope_limit", "limit"),
            "u-not": row("not_attempted", "budget"),
        }
        baseline = compare.Baseline("docs.pages", self.data_dir)

        compare._finish_asset_coverage(outcome, baseline)

        self.assertEqual(
            baseline.meta["full_assets_pending"],
            ["u-network", "u-scope", "u-not"],
        )
        self.assertEqual(
            outcome.observations["asset_coverage"],
            {
                "expected": 5,
                "saved": 1,
                "not_found": 1,
                "pending": [
                    {"url": "u-network", "reason": "network_unknown", "detail": "timeout"},
                    {"url": "u-scope", "reason": "scope_limit", "detail": "limit"},
                    {"url": "u-not", "reason": "not_attempted", "detail": "budget"},
                ],
            },
        )
        self.assertEqual(
            [(result.key, result.status) for result in outcome.results],
            [("full#assets", compare.STATUS_TRUNCATED)],
        )

        clear = compare.Outcome(
            task_id="docs.pages", source="docs", cycle_at=CYCLE_2
        )
        clear.full_assets = {
            "u-saved": row("saved"),
            "u-missing": row("not_found"),
        }
        compare._finish_asset_coverage(clear, baseline)
        self.assertNotIn("full_assets_pending", baseline.meta)
        self.assertEqual(clear.results, [])


if __name__ == "__main__":
    unittest.main()
