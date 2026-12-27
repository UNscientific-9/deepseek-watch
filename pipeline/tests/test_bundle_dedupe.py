"""事件包按内容去重与原有硬链接契约的真实文件回归测试。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import unittest
from pathlib import Path

from pipeline import evidence
from pipeline.tests.support import cleanup, temp_dir


class BundleDedupeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = temp_dir("bundle-dedupe-")
        self.addCleanup(cleanup, self.tmp)
        self.root = self.tmp / "evidence"
        self.addCleanup(setattr, evidence, "ROOT", evidence.ROOT)
        evidence.ROOT = self.root

    def _write(self, path: Path, payload: bytes) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return path

    def test_bad_blob_is_not_used_for_a_valid_pair(self) -> None:
        body = b"correct"
        blob = self._write(evidence._blob_path(hashlib.sha256(body).hexdigest()), b"damaged")
        workdir = self.tmp / "work"
        for side in ("old", "new"):
            self._write(workdir / side / "a.js", body)
        evidence.save_bundle("verified", workdir)
        bundle = evidence.bundle_path("verified")
        self.assertEqual((bundle / "old/a.js").read_bytes(), body)
        self.assertTrue((bundle / "new/a.js").samefile(bundle / "old/a.js"))
        self.assertEqual(blob.read_bytes(), b"damaged")

    def test_duplicate_old_new_derived_files_share_first_dest_inode(self) -> None:
        shared = b"same bytes under different names\n"
        workdir = self.tmp / "work"
        shared_rels = (
            "old/app.js",
            "new/copied.js",
            "derived/old/snapshot.dat",
        )
        distinct = {
            "old/same-name.js": b"old side\n",
            "new/same-name.js": b"new side\n",
            "derived/new/extra.json": b'{"extra": true}\n',
            "full.diff": b"--- old\n+++ new\n",
            "analysis.json": b'{"level": 2}\n',
        }
        for rel in shared_rels:
            self._write(workdir / rel, shared)
        for rel, payload in distinct.items():
            self._write(workdir / rel, payload)

        info = evidence.save_bundle("evt-dedupe", workdir)
        bundle = evidence.bundle_path("evt-dedupe")
        archived_shared = [bundle / rel for rel in shared_rels]
        for archived in archived_shared:
            self.assertEqual(archived.read_bytes(), shared)
            self.assertTrue(os.path.samefile(archived_shared[0], archived))
        self.assertTrue(os.path.samefile(
            archived_shared[0], workdir / "derived" / "old" / "snapshot.dat"))

        for rel, payload in distinct.items():
            archived = bundle / rel
            self.assertEqual(archived.read_bytes(), payload)
            self.assertTrue(os.path.samefile(archived, workdir / rel))
            self.assertFalse(os.path.samefile(archived, archived_shared[0]))

        self.assertEqual(info["files"], 8)
        self.assertEqual(info["copied"], 0)
        self.assertEqual(info["hardlinked"], 8)
        self.assertEqual(info["copied"] + info["hardlinked"], info["files"])
        stored = evidence.bundle_info("evt-dedupe")
        self.assertEqual(stored["files"], 9)
        self.assertEqual(stored["copied"], 0)
        self.assertEqual(stored["hardlinked"], 8)

        meta = json.loads((bundle / "bundle.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["copied"], 0)
        self.assertEqual(meta["hardlinked"], 8)

        shutil.rmtree(workdir)
        for archived in archived_shared:
            self.assertEqual(archived.read_bytes(), shared)
        self.assertEqual((bundle / "full.diff").read_bytes(), distinct["full.diff"])

    def test_blob_takes_priority_over_first_dest(self) -> None:
        shared = b"verified immutable blob bytes\n"
        staged = evidence.stage_pending(
            "docs",
            "2026-12-16T10:00:00+08:00",
            [("docs.pages/pages/shared.txt", shared)],
        )
        digest = hashlib.sha256(shared).hexdigest()
        blob = self.root / "blobs" / digest[:2] / digest
        self.assertTrue(blob.is_file(), staged)

        workdir = self.tmp / "work-blob"
        shared_rels = (
            "old/shared.txt",
            "new/shared.txt",
            "derived/new/shared.txt",
        )
        for rel in shared_rels:
            self._write(workdir / rel, shared)
        unique = self._write(workdir / "derived" / "old" / "facts.json", b'{"n": 1}\n')

        info = evidence.save_bundle("evt-blob", workdir)
        bundle = evidence.bundle_path("evt-blob")
        archived_shared = [bundle / rel for rel in shared_rels]
        for archived, rel in zip(archived_shared, shared_rels):
            self.assertTrue(os.path.samefile(archived, blob))
            self.assertTrue(os.path.samefile(archived_shared[0], archived))
            self.assertFalse(os.path.samefile(archived, workdir / rel))
            self.assertEqual(archived.read_bytes(), shared)
        self.assertEqual(info["hardlinked"], 4)
        self.assertEqual(info["copied"], 0)
        archived_unique = bundle / "derived" / "old" / "facts.json"
        self.assertTrue(os.path.samefile(archived_unique, unique))

        shutil.rmtree(workdir)
        shutil.rmtree(self.root / "docs")
        evidence.prune_blobs()
        self.assertFalse(blob.exists())
        for archived in archived_shared:
            self.assertEqual(archived.read_bytes(), shared)


if __name__ == "__main__":
    unittest.main()
