from __future__ import annotations

import ctypes
import hashlib
import io
import shutil
import sys
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from typing import Iterator

from pipeline import compare, config, evidence, run

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CYCLE_A = "2026-12-16T10:00:00+08:00"
CYCLE_B = "2026-12-16T10:05:00+08:00"
STAMP_A = "2026-12-16T10-00-00"
STAMP_B = "2026-12-16T10-05-00"

if sys.platform == "win32":
    from ctypes import wintypes

    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _CREATE_FILE = _KERNEL32.CreateFileW
    _CREATE_FILE.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _CREATE_FILE.restype = wintypes.HANDLE
    _CLOSE_HANDLE = _KERNEL32.CloseHandle
    _CLOSE_HANDLE.argtypes = [wintypes.HANDLE]
    _CLOSE_HANDLE.restype = wintypes.BOOL
    _INVALID_HANDLE = ctypes.c_void_p(-1).value
    _GENERIC_READ = 0x80000000
    _FILE_SHARE_READ = 0x00000001
    _OPEN_EXISTING = 3
    _FILE_ATTRIBUTE_NORMAL = 0x80


@contextmanager
def _win_lock(path: Path, *, share_mode: int) -> Iterator[None]:
    if sys.platform != "win32":
        raise unittest.SkipTest("仅 Windows 提供真实文件占用句柄")
    handle = _CREATE_FILE(
        str(path),
        _GENERIC_READ,
        share_mode,
        None,
        _OPEN_EXISTING,
        _FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if handle == _INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        _CLOSE_HANDLE(handle)


class EvidenceCommitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.data_dir = (
            PROJECT_ROOT / ".tmp" / "evidence-commit-tests" / self._testMethodName
        )
        shutil.rmtree(self.data_dir, ignore_errors=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        evidence.configure(self.data_dir)
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        evidence.configure(config.DEFAULT_DATA_DIR)
        shutil.rmtree(self.data_dir, ignore_errors=True)

    def _save_pending(
        self,
        *,
        source: str,
        task_id: str,
        cycle_at: str,
        rel: str,
        payload: bytes,
    ) -> compare.Outcome:
        outcome = compare.Outcome(
            task_id=task_id, source=source, cycle_at=cycle_at
        )
        outcome.evidence_blobs = [{"path": rel, "data": payload}]
        self.assertTrue(
            run._save_evidence(outcome, full=False, cycle_at=cycle_at)
        )
        return outcome

    def _evidence_source(self, source: str) -> Path:
        return self.data_dir / "evidence" / source

    def test_same_second_same_path_different_content_uses_distinct_rounds(self) -> None:
        rel = "platform.page/page.html"
        first = self._save_pending(
            source="platform",
            task_id="platform.page",
            cycle_at=CYCLE_A,
            rel=rel,
            payload=b"v1",
        )
        second = self._save_pending(
            source="platform",
            task_id="platform.page",
            cycle_at=CYCLE_A,
            rel=rel,
            payload=b"v2",
        )

        self.assertEqual(first.evidence_refs["round"], STAMP_A)
        self.assertEqual(second.evidence_refs["round"], STAMP_A + "-2")
        pending = self._evidence_source("platform") / "pending"
        first_path = pending / STAMP_A / "files" / rel
        second_path = pending / (STAMP_A + "-2") / "files" / rel
        self.assertEqual(first_path.read_bytes(), b"v1")
        self.assertEqual(second_path.read_bytes(), b"v2")
        for outcome, expected_path in (
            (first, first_path),
            (second, second_path),
        ):
            resolved = evidence.resolve_ref(outcome.evidence_refs)
            self.assertEqual(len(resolved), 1)
            self.assertEqual(Path(resolved[0]["found"]).resolve(), expected_path.resolve())
            self.assertEqual(Path(resolved[0]["found"]).read_bytes(), expected_path.read_bytes())

    def test_same_second_non_conflicting_task_still_merges_into_shared_round(self) -> None:
        self._save_pending(
            source="platform",
            task_id="platform.page",
            cycle_at=CYCLE_A,
            rel="platform.page/page.html",
            payload=b"v1",
        )
        other = self._save_pending(
            source="platform",
            task_id="platform.other",
            cycle_at=CYCLE_A,
            rel="platform.other/data.json",
            payload=b"{}",
        )
        repeat = self._save_pending(
            source="platform",
            task_id="platform.page",
            cycle_at=CYCLE_A,
            rel="platform.page/page.html",
            payload=b"v1",
        )

        self.assertEqual(other.evidence_refs["round"], STAMP_A)
        self.assertEqual(repeat.evidence_refs["round"], STAMP_A)
        pending = self._evidence_source("platform") / "pending"
        self.assertEqual([path.name for path in pending.iterdir()], [STAMP_A])
        self.assertEqual(
            (pending / STAMP_A / "files/platform.page/page.html").read_bytes(), b"v1"
        )
        self.assertEqual(
            (pending / STAMP_A / "files/platform.other/data.json").read_bytes(), b"{}"
        )

    def test_strict_stage_pending_conflict_keeps_existing_evidence(self) -> None:
        rel = "platform.page/page.html"
        evidence.stage_pending("platform", CYCLE_A, [(rel, b"v1")])
        root = self._evidence_source("platform")
        existing = root / "pending" / STAMP_A / "files" / rel

        with self.assertRaises(OSError):
            evidence.stage_pending(
                "platform",
                CYCLE_A,
                [("platform.page/extra.txt", b"extra"), (rel, b"v2")],
            )

        self.assertEqual(existing.read_bytes(), b"v1")
        self.assertFalse(
            (root / "pending" / STAMP_A / "files/platform.page/extra.txt").exists()
        )
        self.assertEqual(list(root.glob(".stage-*")), [])

    def test_same_size_corrupted_blob_is_repaired_before_reuse(self) -> None:
        payload = b"good-content"
        corrupted = b"evil-content"
        self.assertEqual(len(payload), len(corrupted))
        digest = hashlib.sha256(payload).hexdigest()
        blob = self.data_dir / "evidence" / "blobs" / digest[:2] / digest
        blob.parent.mkdir(parents=True, exist_ok=True)
        blob.write_bytes(corrupted)

        staged = evidence.stage_pending_unique(
            "platform",
            CYCLE_A,
            [("platform.page/page.html", payload)],
        )

        self.assertEqual(staged["round"], STAMP_A)
        self.assertEqual(blob.read_bytes(), payload)
        written = (
            self._evidence_source("platform")
            / "pending"
            / STAMP_A
            / "files/platform.page/page.html"
        )
        self.assertEqual(written.read_bytes(), payload)
        self.assertEqual(hashlib.sha256(written.read_bytes()).hexdigest(), digest)

    @unittest.skipUnless(sys.platform == "win32", "仅 Windows 提供真实文件占用句柄")
    def test_unreadable_candidate_file_fails_closed_and_keeps_candidate(self) -> None:
        a_rel = "docs.pages/pages/a.txt"
        b_rel = "docs.pages/pages/b.txt"
        evidence.stage_candidate("docs", CYCLE_A, [(a_rel, b"a")])
        baseline = evidence.finalize_source("docs", CYCLE_A, complete=True)
        self.assertEqual(baseline["status"], "promoted", baseline)
        base_version = str(baseline["version"])
        docs = self._evidence_source("docs")
        latest_before = (docs / "latest.json").read_bytes()

        evidence.stage_candidate(
            "docs", CYCLE_B, [(a_rel, b"a"), (b_rel, b"b-new")]
        )
        candidate = evidence.candidate_dir("docs", CYCLE_B)
        locked_file = candidate / "files" / b_rel
        with _win_lock(locked_file, share_mode=0):
            results = evidence.finalize_sources(CYCLE_B, {"docs": True}, conn=None)

        self.assertEqual(results["docs"]["status"], "error", results)
        self.assertEqual((candidate / "files" / a_rel).read_bytes(), b"a")
        self.assertEqual(locked_file.read_bytes(), b"b-new")
        self.assertEqual(evidence.latest_version("docs"), base_version)
        self.assertEqual(evidence.versions("docs"), [base_version])
        self.assertEqual((docs / "latest.json").read_bytes(), latest_before)
        self.assertFalse((docs / STAMP_B).exists())

    @unittest.skipUnless(sys.platform == "win32", "仅 Windows 提供真实文件占用句柄")
    def test_promotion_rename_failure_keeps_candidate_and_reports_error(self) -> None:
        rel = "docs.pages/pages/a.txt"
        evidence.stage_candidate("docs", CYCLE_A, [(rel, b"v1")])
        baseline = evidence.finalize_source("docs", CYCLE_A, complete=True)
        self.assertEqual(baseline["status"], "promoted", baseline)
        base_version = str(baseline["version"])
        docs = self._evidence_source("docs")
        latest_before = (docs / "latest.json").read_bytes()

        evidence.stage_candidate("docs", CYCLE_B, [(rel, b"v2")])
        candidate = evidence.candidate_dir("docs", CYCLE_B)
        locked_file = candidate / "files" / rel
        outcome = compare.Outcome(
            task_id="docs.pages", source="docs", cycle_at=CYCLE_B
        )
        outcome.results.append(
            compare.ObjectResult(key="docs", status=compare.STATUS_UNCHANGED)
        )
        outcome.total = outcome.covered = 1
        outcome.finalize()

        output = io.StringIO()
        with _win_lock(locked_file, share_mode=_FILE_SHARE_READ):
            with redirect_stdout(output):
                run._finalize_full_evidence(None, [outcome], CYCLE_B, mailer=None)

        rendered = output.getvalue()
        self.assertIn("转正失败", rendered)
        self.assertIn("候选保留", rendered)
        self.assertIn("老快照不动", rendered)
        self.assertNotIn("转正新版本", rendered)
        self.assertTrue(candidate.is_dir())
        self.assertTrue((candidate / "manifest.json").is_file())
        self.assertEqual(locked_file.read_bytes(), b"v2")
        self.assertFalse((docs / STAMP_B).exists())
        self.assertEqual(evidence.versions("docs"), [base_version])
        self.assertEqual(evidence.latest_version("docs"), base_version)
        self.assertEqual((docs / "latest.json").read_bytes(), latest_before)


if __name__ == "__main__":
    unittest.main()
