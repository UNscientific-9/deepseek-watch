"""判读材料完整性：完整版本全量可取、未配对原文不冒充删除、补抓必须有可信旧哈希。"""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from pipeline import compare, evidence, judge_material


ROOT = Path(__file__).resolve().parents[2]
TMP_ROOT = ROOT / ".tmp"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _chat_manifest(page: str, entries: list[dict]) -> bytes:
    payload = {"page": page, "files": entries}
    return json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")


def _asset_entry(url: str, kind: str, role: str, body: bytes) -> dict:
    return {"url": url, "kind": kind, "sha": _sha(body), "size": len(body), "role": role}


class EvidenceCase(unittest.TestCase):
    def setUp(self) -> None:
        TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="material-integrity-", dir=TMP_ROOT))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.old_root = evidence.ROOT
        self.addCleanup(setattr, evidence, "ROOT", self.old_root)
        evidence.configure(self.root)

    def _version(self, source: str, name: str, files: dict[str, bytes], *,
                 pending: bool = False) -> None:
        base = self.root / "evidence" / source
        if pending:
            base = base / "pending"
        version_dir = base / name
        files_root = version_dir / "files"
        for rel, data in files.items():
            target = files_root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        if pending:
            return
        meta = {rel: {"sha256": _sha(data), "size": len(data)}
                for rel, data in sorted(files.items())}
        manifest = {
            "source": source,
            "version": name,
            "complete": True,
            "file_count": len(meta),
            "files": meta,
        }
        (version_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, sort_keys=True), encoding="utf-8")


class BackfillTrustTests(EvidenceCase):
    TASK = "docs.pages"
    PAGE = "https://www.deepseek.com/zh/"
    OLD_URL = "https://www.deepseek.com/_next/static/chunks/7110-c9734a6020bbb507.js"
    NEW_URL = "https://www.deepseek.com/_next/static/chunks/7110-5abe062a4da288cb.js"

    def _page(self, refs: list[str]) -> bytes:
        return json.dumps({"url": self.PAGE, "ref_urls": refs},
                          ensure_ascii=False).encode("utf-8")

    def _page_rel(self) -> str:
        return "docs.pages/" + compare._page_evidence_base(self.PAGE) + ".json"

    def test_same_url_is_never_backfilled_as_history(self) -> None:
        rel = compare.evidence_rel_for_url(self.TASK, self.NEW_URL)
        page_rel = self._page_rel()
        self._version("docs", "2026-12-15T00-00-00",
                      {page_rel: self._page([self.NEW_URL])})
        self._version("docs", "2026-12-15T00-05-00",
                      {page_rel: self._page([self.NEW_URL]), rel: b"current-body"},
                      pending=True)
        notes: list[str] = []
        bundles: list[judge_material.MaterialBundle] = []
        pairs = judge_material.material_for_refs(
            {"source": "docs", "round": "2026-12-15T00-05-00",
             "base_version": "2026-12-15T00-00-00", "task": self.TASK},
            notes_out=notes, bundle_out=bundles)
        bundle = bundles[0]
        self.assertNotIn(rel, bundle.old_files)
        self.assertIn((None, rel, None, b"current-body"), pairs)
        self.assertTrue(any("旧地址与新版相同" in note and "不把当前内容当历史" in note
                            for note in notes), notes)

    def test_same_url_refused_even_with_trusted_hash(self) -> None:
        rel = compare.evidence_rel_for_url(self.TASK, self.NEW_URL)
        page_rel = self._page_rel()
        old = {page_rel: self._page([self.NEW_URL])}
        new = {page_rel: self._page([self.NEW_URL]), rel: b"current-body"}
        notes: list[str] = []
        result, mapping = judge_material.backfill_old_assets(
            old, new, task=self.TASK, notes_out=notes,
            old_hashes={rel: _sha(b"old-body")})
        self.assertEqual(mapping, {})
        self.assertEqual(result, old)
        self.assertTrue(any("旧地址与新版相同" in note for note in notes), notes)

    def test_missing_trusted_hash_does_not_fetch(self) -> None:
        old_rel = compare.evidence_rel_for_url(self.TASK, self.OLD_URL)
        new_rel = compare.evidence_rel_for_url(self.TASK, self.NEW_URL)
        page_rel = self._page_rel()
        self._version("docs", "2026-12-15T00-00-00",
                      {page_rel: self._page([self.OLD_URL])})
        self._version("docs", "2026-12-15T00-05-00",
                      {page_rel: self._page([self.NEW_URL]), new_rel: b"new-body"},
                      pending=True)
        notes: list[str] = []
        bundles: list[judge_material.MaterialBundle] = []
        pairs = judge_material.material_for_refs(
            {"source": "docs", "round": "2026-12-15T00-05-00",
             "base_version": "2026-12-15T00-00-00", "task": self.TASK},
            notes_out=notes, bundle_out=bundles)
        self.assertNotIn(old_rel, bundles[0].old_files)
        self.assertIn((None, new_rel, None, b"new-body"), pairs)
        self.assertTrue(any("缺少可信旧哈希" in note and "不抓取" in note
                            for note in notes), notes)

    def test_trusted_hash_verification_and_signal_extraction(self) -> None:
        old_body = b"old-content"
        digest = _sha(old_body)
        self.assertTrue(judge_material.verify_old_asset_bytes(old_body, digest))
        self.assertFalse(judge_material.verify_old_asset_bytes(b"new-content", digest))
        self.assertFalse(judge_material.verify_old_asset_bytes(old_body, "not-a-sha"))
        signal = {
            "kind": "file_change",
            "action": "change",
            "asset": self.NEW_URL,
            "path": "7110-c9734a6020bbb507.js → 7110-5abe062a4da288cb.js",
            "before_sha": digest,
        }
        got = judge_material._signal_old_hashes([signal], self.TASK)
        old_rel = compare.evidence_rel_for_url(self.TASK, self.OLD_URL)
        self.assertEqual(got, {old_rel: digest})

    def test_existing_old_asset_mapping_rejects_hash_mismatch(self) -> None:
        old_rel = compare.evidence_rel_for_url(self.TASK, self.OLD_URL)
        new_rel = compare.evidence_rel_for_url(self.TASK, self.NEW_URL)
        page_rel = self._page_rel()
        old = {page_rel: self._page([self.OLD_URL]), old_rel: b"tampered"}
        new = {page_rel: self._page([self.NEW_URL]), new_rel: b"new-body"}
        notes: list[str] = []
        result, mapping = judge_material.backfill_old_assets(
            old, new, task=self.TASK, notes_out=notes,
            old_hashes={old_rel: _sha(b"trusted-old")})
        self.assertEqual(mapping, {})
        self.assertEqual(result, old)
        self.assertTrue(any("旧侧资源不可信" in note for note in notes), notes)

    def test_snapshot_checks_both_sides_before_pairing(self) -> None:
        rel, other = self._page_rel(), self.TASK + "/other.js"
        for name in ("old", "new"):
            self._version("docs", name, {rel: name.encode(), other: b"ok"})
        (judge_material.files_root("docs", "old") / rel).write_bytes(b"bad")
        (judge_material.files_root("docs", "new") / other).write_bytes(b"bad")
        refs = {"source": "docs", "round": "new", "base_version": "old", "task": self.TASK}
        for bundle in (judge_material.material_for_versions("docs", "old", "new", task=self.TASK),
                       judge_material.bundle_for_refs(refs, [], [])):
            self.assertEqual(bundle.missing_old, (rel,))
            self.assertEqual(bundle.missing_files, (other,))
            self.assertEqual(bundle.old_files, {other: b"ok"})
            self.assertEqual(bundle.new_files, {rel: b"new"})

    def test_multiple_old_candidates_are_not_paired_by_order(self) -> None:
        old_a = "https://www.deepseek.com/_next/static/chunks/chunk-1111111111111111.js"
        old_b = "https://www.deepseek.com/_next/static/chunks/chunk-2222222222222222.js"
        new_url = "https://www.deepseek.com/_next/static/chunks/chunk-3333333333333333.js"
        page_rel = self._page_rel()
        old = {
            page_rel: self._page([old_a, old_b]),
            compare.evidence_rel_for_url(self.TASK, old_a): b"old-a",
            compare.evidence_rel_for_url(self.TASK, old_b): b"old-b",
        }
        new = {
            page_rel: self._page([new_url]),
            compare.evidence_rel_for_url(self.TASK, new_url): b"new-c",
        }
        self.assertEqual(judge_material.plan_old_asset_backfill(old, new, self.TASK), [])
        bundle = judge_material.build_material(old, new, tasks=[self.TASK])
        asset_pairs = [item for item in bundle.pairs
                       if "/assets/" in (item[0] or "") or "/assets/" in (item[1] or "")]
        self.assertEqual(asset_pairs, [])
        self.assertEqual(sorted(bundle.unpaired_old.values()), [b"old-a", b"old-b"])
        self.assertEqual(bundle.unpaired_new, {
            compare.evidence_rel_for_url(self.TASK, new_url): b"new-c"})
        self.assertTrue(any("未配对" in note and "不代表已删除" in note
                            for note in bundle.notes), bundle.notes)

    def test_chat_missing_old_does_not_fetch_by_default(self) -> None:
        task = "chat.page"
        old_url = "https://offline.invalid/assets/js/chunk-1111111111111111.js"
        new_url = "https://offline.invalid/assets/js/chunk-2222222222222222.js"
        old_rel = compare.evidence_rel_for_url(task, old_url)
        new_rel = compare.evidence_rel_for_url(task, new_url)
        old_body = b"old-chat-chunk"
        old_manifest = _chat_manifest("https://chat.deepseek.com/", [
            _asset_entry(old_url, "js", "chunk", old_body)])
        new_manifest = _chat_manifest("https://chat.deepseek.com/", [
            _asset_entry(new_url, "js", "chunk", b"new-chat-chunk")])
        old = {"chat.page/manifest.json": old_manifest}
        new = {"chat.page/manifest.json": new_manifest, new_rel: b"new-chat-chunk"}
        notes: list[str] = []
        result, mapping = judge_material.backfill_old_assets(
            old, new, task=task, notes_out=notes)
        self.assertEqual(mapping, {})
        self.assertEqual(result, old)
        self.assertNotIn(old_rel, result)
        self.assertTrue(any("Chat 镜像默认不联网补取" in note for note in notes), notes)

    def test_cross_origin_missing_old_is_not_fetched_or_paired(self) -> None:
        task = "offline.page"
        old_page = "https://old.example/page/"
        new_page = "https://new.example/page/"
        old_url = "https://old.example/assets/js/chunk-1111111111111111.js"
        new_url = "https://new.example/assets/js/chunk-2222222222222222.js"
        old_rel = compare.evidence_rel_for_url(task, old_url)
        new_rel = compare.evidence_rel_for_url(task, new_url)
        old_page_rel = task + "/pages/" + compare._page_evidence_base(old_page) + ".json"
        new_page_rel = task + "/pages/" + compare._page_evidence_base(new_page) + ".json"
        old = {
            old_page_rel: json.dumps(
                {"url": old_page, "ref_urls": [old_url]}).encode("utf-8"),
        }
        new = {
            new_page_rel: json.dumps(
                {"url": new_page, "ref_urls": [new_url]}).encode("utf-8"),
            new_rel: b"new-chunk",
        }
        notes: list[str] = []
        result, mapping = judge_material.backfill_old_assets(
            old, new, task=task, notes_out=notes,
            old_hashes={old_rel: _sha(b"old-chunk")}, allow_fetch=True)
        self.assertEqual(mapping, {})
        self.assertEqual(result, old)
        self.assertTrue(any("旧侧资源补取失败" in note and "不同源" in note
                            for note in notes), notes)


class ManifestRenameTests(unittest.TestCase):
    def test_light_round_never_uses_similar_size_to_override_manifest(self) -> None:
        old_url = "https://chat.deepseek.com/js/alpha.1111111111111111.js"
        new_url = "https://chat.deepseek.com/js/beta.2222222222222222.js"
        def sample(url, data):
            key = compare.evidence_rel_for_url("chat.page", url)
            manifest = _chat_manifest("https://chat.deepseek.com/", [
                _asset_entry(url, "script", "chunk", data)])
            return {key: data, "chat.page/manifest.json": manifest}

        old, new = sample(old_url, b"old"), sample(new_url, b"new")
        bundle = judge_material.build_material(old, new, recent_old=set(old))
        self.assertEqual(list(bundle.unpaired_old.values()), [b"old"])
        self.assertEqual(list(bundle.unpaired_new.values()), [b"new"])

    TASK = "chat.page"
    BASE = "https://chat.deepseek.com/assets/js/"

    def _rel(self, name: str) -> str:
        return compare.evidence_rel_for_url(self.TASK, self.BASE + name)

    def test_full_versions_pair_unique_renumbered_chunk(self) -> None:
        old_url = self.BASE + "3995.a7cdce206c.js"
        new_url = self.BASE + "5571.22c13732b4.js"
        old_body = b"old-chunk"
        new_body = b"new-chunk"
        old_rel = self._rel("3995.a7cdce206c.js")
        new_rel = self._rel("5571.22c13732b4.js")
        old = {
            "chat.page/page.html": b"old page",
            "chat.page/manifest.json": _chat_manifest("https://chat.deepseek.com/", [
                _asset_entry(old_url, "js", "chunk", old_body)]),
            old_rel: old_body,
        }
        new = {
            "chat.page/page.html": b"new page",
            "chat.page/manifest.json": _chat_manifest("https://chat.deepseek.com/", [
                _asset_entry(new_url, "js", "chunk", new_body)]),
            new_rel: new_body,
        }
        bundle = judge_material.build_material(
            old, new, tasks=[self.TASK], full_versions=True)
        self.assertIn((old_rel, new_rel, old_body, new_body), bundle.pairs)
        self.assertEqual(bundle.unpaired_old, {})
        self.assertEqual(bundle.unpaired_new, {})

    def test_role_stem_sha_strict_without_order(self) -> None:
        old_main = self.BASE + "main-oldentry.js"
        new_main = self.BASE + "main-newentry.js"
        old_a = self.BASE + "chunk-a.1111111111111111.js"
        new_a = self.BASE + "chunk-a.2222222222222222.js"
        old_b = self.BASE + "chunk-b.3333333333333333.js"
        new_b = self.BASE + "chunk-b.4444444444444444.js"
        old_dup = [self.BASE + "dup.5555555555555555.js",
                   self.BASE + "dup.6666666666666666.js"]
        new_dup = [self.BASE + "dup.7777777777777777.js",
                   self.BASE + "dup.8888888888888888.js"]
        old_role = self.BASE + "role.9999999999999999.js"
        new_role = self.BASE + "role.aaaaaaaaaaaaaaaa.js"
        old_same = self.BASE + "same-old.js"
        new_same = self.BASE + "same-new.js"
        same_path = self.BASE + "unchanged.js"
        same_bytes = b"identical-bytes"

        old_entries: list[dict] = []
        new_entries: list[dict] = []
        old: dict[str, bytes] = {}
        new: dict[str, bytes] = {}

        def put(side_entries: list[dict], side: dict[str, bytes],
                url: str, kind: str, role: str, body: bytes) -> None:
            side_entries.append(_asset_entry(url, kind, role, body))
            side[compare.evidence_rel_for_url(self.TASK, url)] = body

        put(old_entries, old, old_main, "js", "entry", b"old-main")
        put(new_entries, new, new_main, "js", "entry", b"new-main")
        put(old_entries, old, old_a, "js", "chunk", b"old-a")
        put(new_entries, new, new_a, "js", "chunk", b"new-a")
        put(old_entries, old, old_b, "js", "chunk", b"old-b")
        put(new_entries, new, new_b, "js", "chunk", b"new-b")
        for url in old_dup:
            put(old_entries, old, url, "js", "chunk", b"dup-" + url.encode())
        for url in new_dup:
            put(new_entries, new, url, "js", "chunk", b"dup-" + url.encode())
        put(old_entries, old, old_role, "js", "asset", b"old-role")
        put(new_entries, new, new_role, "js", "chunk", b"new-role")
        put(old_entries, old, old_same, "js", "asset", same_bytes)
        put(new_entries, new, new_same, "js", "asset", same_bytes)
        put(old_entries, old, same_path, "js", "asset", same_bytes)
        put(new_entries, new, same_path, "js", "asset", same_bytes)
        old["chat.page/manifest.json"] = _chat_manifest("https://chat.deepseek.com/", old_entries)
        new["chat.page/manifest.json"] = _chat_manifest("https://chat.deepseek.com/", new_entries)

        bundle = judge_material.build_material(
            old, new, tasks=[self.TASK], full_versions=True)
        paired = {(item[0], item[1]) for item in bundle.pairs}
        self.assertIn((self._rel("main-oldentry.js"), self._rel("main-newentry.js")), paired)
        self.assertIn((self._rel("chunk-a.1111111111111111.js"),
                       self._rel("chunk-a.2222222222222222.js")), paired)
        self.assertIn((self._rel("chunk-b.3333333333333333.js"),
                       self._rel("chunk-b.4444444444444444.js")), paired)
        self.assertIn((self._rel("same-old.js"), self._rel("same-new.js")), paired)
        self.assertIn((self._rel("unchanged.js"), self._rel("unchanged.js")), paired)
        for url in old_dup + new_dup + [old_role, new_role]:
            rel = compare.evidence_rel_for_url(self.TASK, url)
            self.assertFalse(any(rel in (item[0], item[1]) for item in bundle.pairs), rel)
            if url in old_dup + [old_role]:
                self.assertIn(rel, bundle.unpaired_old)
            else:
                self.assertIn(rel, bundle.unpaired_new)
        self.assertEqual(len(bundle.old_files), len(old))
        self.assertEqual(len(bundle.new_files), len(new))

    def test_manifest_rename_requires_same_origin_directory_and_valid_sha(self) -> None:
        old_entries: list[dict] = []
        new_entries: list[dict] = []
        old: dict[str, bytes] = {}
        new: dict[str, bytes] = {}

        def put(side_entries: list[dict], side: dict[str, bytes],
                url: str, kind: str, role: str, body: bytes) -> None:
            side_entries.append(_asset_entry(url, kind, role, body))
            side[compare.evidence_rel_for_url(self.TASK, url)] = body

        origin_old = "https://chat.deepseek.com/assets/js/origin.1111111111111111.js"
        origin_new = "http://chat.deepseek.com/assets/js/origin.2222222222222222.js"
        put(old_entries, old, origin_old, "js", "entry", b"old-origin")
        put(new_entries, new, origin_new, "js", "entry", b"new-origin")

        dir_old = "https://chat.deepseek.com/assets/js/dirchunk.3333333333333333.js"
        dir_new = "https://chat.deepseek.com/assets/chunks/dirchunk.4444444444444444.js"
        put(old_entries, old, dir_old, "js", "chunk", b"old-dir")
        put(new_entries, new, dir_new, "js", "chunk", b"new-dir")

        sha_old = "https://chat.deepseek.com/assets/js/sha.5555555555555555.js"
        sha_new = "https://chat.deepseek.com/assets/js/sha.6666666666666666.js"
        put(old_entries, old, sha_old, "js", "chunk", b"old-sha")
        put(new_entries, new, sha_new, "js", "chunk", b"new-sha")
        new_entries[-1]["sha"] = _sha(b"tampered-new-body")

        old["chat.page/manifest.json"] = _chat_manifest("https://chat.deepseek.com/", old_entries)
        new["chat.page/manifest.json"] = _chat_manifest("https://chat.deepseek.com/", new_entries)

        bundle = judge_material.build_material(
            old, new, tasks=[self.TASK], full_versions=True)
        asset_pairs = [
            item for item in bundle.pairs
            if "/assets/" in (item[0] or "") or "/assets/" in (item[1] or "")
        ]
        self.assertEqual(asset_pairs, [])
        for url in (origin_old, dir_old, sha_old):
            self.assertIn(compare.evidence_rel_for_url(self.TASK, url), bundle.unpaired_old)
        for url in (origin_new, dir_new, sha_new):
            self.assertIn(compare.evidence_rel_for_url(self.TASK, url), bundle.unpaired_new)
        self.assertEqual(len(bundle.old_files), len(old))
        self.assertEqual(len(bundle.new_files), len(new))
        self.assertFalse(judge_material.MaterialBundle([], {}, {}, []))


class FullChatMaterialTests(EvidenceCase):
    TASK = "chat.page"
    PAGE = "https://chat.deepseek.com/"
    OLD_VERSION = "2026-12-15T00-00-00"
    NEW_VERSION = "2026-12-15T01-00-00"

    def _build_full_chat(self) -> dict:
        old_files: dict[str, bytes] = {}
        new_files: dict[str, bytes] = {}
        old_entries: list[dict] = []
        new_entries: list[dict] = []
        page_rel = "chat.page/page.html"
        manifest_rel = "chat.page/manifest.json"
        old_files[page_rel] = b"<html>old shell</html>"
        new_files[page_rel] = b"<html>new shell</html>"

        for index in range(522):
            url = f"https://chat.deepseek.com/assets/js/same-{index:04d}.js"
            rel = compare.evidence_rel_for_url(self.TASK, url)
            body = f"// same chunk {index}\n".encode()
            old_files[rel] = body
            new_files[rel] = body
            old_entries.append(_asset_entry(url, "script", "chunk", body))
            new_entries.append(_asset_entry(url, "script", "chunk", body))

        for index in range(76):
            url = f"https://chat.deepseek.com/assets/image/same-{index:03d}.png"
            rel = compare.evidence_rel_for_url(self.TASK, url)
            body = f"image-{index}".encode()
            old_files[rel] = body
            new_files[rel] = body
            old_entries.append(_asset_entry(url, "image", "asset", body))
            new_entries.append(_asset_entry(url, "image", "asset", body))

        old_main = "https://chat.deepseek.com/assets/js/main-oldentry.js"
        new_main = "https://chat.deepseek.com/assets/js/main-newentry.js"
        old_main_body = b"// old main\n"
        new_main_body = b"// new main\n"
        old_files[compare.evidence_rel_for_url(self.TASK, old_main)] = old_main_body
        new_files[compare.evidence_rel_for_url(self.TASK, new_main)] = new_main_body
        old_entries.append(_asset_entry(old_main, "script", "entry", old_main_body))
        new_entries.append(_asset_entry(new_main, "script", "entry", new_main_body))

        for index in range(85):
            old_url = f"https://chat.deepseek.com/assets/js/legacy-{index:03d}.old.js"
            new_url = f"https://chat.deepseek.com/assets/js/fresh-{index:03d}.new.js"
            old_body = f"// old chunk {index:03d}\n".encode()
            new_body = f"// new chunk {index:03d}\n".encode()
            old_files[compare.evidence_rel_for_url(self.TASK, old_url)] = old_body
            new_files[compare.evidence_rel_for_url(self.TASK, new_url)] = new_body
            old_entries.append(_asset_entry(old_url, "script", "chunk", old_body))
            new_entries.append(_asset_entry(new_url, "script", "chunk", new_body))

        old_files[manifest_rel] = _chat_manifest(self.PAGE, old_entries)
        new_files[manifest_rel] = _chat_manifest(self.PAGE, new_entries)
        return {
            "old_files": old_files,
            "new_files": new_files,
            "old_main_rel": compare.evidence_rel_for_url(self.TASK, old_main),
            "new_main_rel": compare.evidence_rel_for_url(self.TASK, new_main),
            "old_main_body": old_main_body,
            "new_main_body": new_main_body,
            "old_chunk_rels": [
                compare.evidence_rel_for_url(
                    self.TASK, f"https://chat.deepseek.com/assets/js/legacy-{i:03d}.old.js")
                for i in range(85)],
            "new_chunk_rels": [
                compare.evidence_rel_for_url(
                    self.TASK, f"https://chat.deepseek.com/assets/js/fresh-{i:03d}.new.js")
                for i in range(85)],
        }

    def test_full_chat_686_restores_all_originals_without_order_pairing(self) -> None:
        data = self._build_full_chat()
        self.assertEqual(len(data["old_files"]), 686)
        self.assertEqual(len(data["new_files"]), 686)
        self._version("chat", self.OLD_VERSION, data["old_files"])
        self._version("chat", self.NEW_VERSION, data["new_files"])
        notes: list[str] = []
        bundle = judge_material.material_for_versions(
            "chat", self.OLD_VERSION, self.NEW_VERSION,
            task=self.TASK, notes_out=notes)
        self.assertTrue(bundle.full_versions)
        self.assertEqual(len(bundle.old_files), 686)
        self.assertEqual(len(bundle.new_files), 686)
        self.assertEqual(len(bundle.pairs), 601)
        self.assertEqual(len(bundle.unpaired_old), 85)
        self.assertEqual(len(bundle.unpaired_new), 85)
        self.assertIn((data["old_main_rel"], data["new_main_rel"],
                       data["old_main_body"], data["new_main_body"]), bundle.pairs)
        self.assertTrue(all(item[0] is not None and item[1] is not None
                            for item in bundle.pairs))
        for rel in data["old_chunk_rels"]:
            self.assertIn(rel, bundle.unpaired_old)
            self.assertNotIn(rel, {item[0] for item in bundle.pairs})
        for rel in data["new_chunk_rels"]:
            self.assertIn(rel, bundle.unpaired_new)
            self.assertNotIn(rel, {item[1] for item in bundle.pairs})
        self.assertTrue(any("未配对" in note and "不代表已删除" in note
                            for note in notes), notes)
        self.assertTrue(any("不代表已新增" in note for note in notes), notes)

    def _build_full_chat_unique_stems(self) -> dict:
        old_files: dict[str, bytes] = {}
        new_files: dict[str, bytes] = {}
        old_entries: list[dict] = []
        new_entries: list[dict] = []
        page_rel = "chat.page/page.html"
        manifest_rel = "chat.page/manifest.json"
        old_files[page_rel] = b"<html>old shell</html>"
        new_files[page_rel] = b"<html>new shell</html>"

        for index in range(522):
            url = f"https://chat.deepseek.com/assets/js/same-{index:04d}.js"
            rel = compare.evidence_rel_for_url(self.TASK, url)
            body = f"// same chunk {index}\n".encode()
            old_files[rel] = body
            new_files[rel] = body
            old_entries.append(_asset_entry(url, "js", "chunk", body))
            new_entries.append(_asset_entry(url, "js", "chunk", body))

        for index in range(76):
            url = f"https://chat.deepseek.com/assets/image/same-{index:03d}.png"
            rel = compare.evidence_rel_for_url(self.TASK, url)
            body = f"image-{index}".encode()
            old_files[rel] = body
            new_files[rel] = body
            old_entries.append(_asset_entry(url, "image", "asset", body))
            new_entries.append(_asset_entry(url, "image", "asset", body))

        old_main = "https://chat.deepseek.com/assets/js/main.1111111111111111.js"
        new_main = "https://chat.deepseek.com/assets/js/main.2222222222222222.js"
        old_main_body = b"// old main\n"
        new_main_body = b"// new main\n"
        old_main_rel = compare.evidence_rel_for_url(self.TASK, old_main)
        new_main_rel = compare.evidence_rel_for_url(self.TASK, new_main)
        old_files[old_main_rel] = old_main_body
        new_files[new_main_rel] = new_main_body
        old_entries.append(_asset_entry(old_main, "js", "entry", old_main_body))
        new_entries.append(_asset_entry(new_main, "js", "entry", new_main_body))

        expected_pairs = [(old_main_rel, new_main_rel)]
        for index in range(85):
            old_url = (
                f"https://chat.deepseek.com/assets/js/chunk-{index:03d}."
                f"{index:010x}.js")
            new_url = (
                f"https://chat.deepseek.com/assets/js/chunk-{index:03d}."
                f"{index + 0x1000:010x}.js")
            old_body = f"// old chunk {index:03d}\n".encode()
            new_body = f"// new chunk {index:03d}\n".encode()
            old_rel = compare.evidence_rel_for_url(self.TASK, old_url)
            new_rel = compare.evidence_rel_for_url(self.TASK, new_url)
            old_files[old_rel] = old_body
            new_files[new_rel] = new_body
            old_entries.append(_asset_entry(old_url, "js", "chunk", old_body))
            new_entries.append(_asset_entry(new_url, "js", "chunk", new_body))
            expected_pairs.append((old_rel, new_rel))

        old_files[manifest_rel] = _chat_manifest(self.PAGE, old_entries)
        new_files[manifest_rel] = _chat_manifest(self.PAGE, new_entries)
        return {
            "old_files": old_files,
            "new_files": new_files,
            "expected_pairs": expected_pairs,
        }

    def test_full_chat_686_pairs_unique_hash_stems(self) -> None:
        data = self._build_full_chat_unique_stems()
        self.assertEqual(len(data["old_files"]), 686)
        self.assertEqual(len(data["new_files"]), 686)
        self._version("chat", self.OLD_VERSION, data["old_files"])
        self._version("chat", self.NEW_VERSION, data["new_files"])
        bundle = judge_material.material_for_versions(
            "chat", self.OLD_VERSION, self.NEW_VERSION, task=self.TASK)
        self.assertTrue(bundle.full_versions)
        self.assertTrue(bundle)
        self.assertEqual(list(bundle), bundle.pairs)
        self.assertEqual(len(bundle.pairs), 686)
        self.assertEqual(bundle.unpaired_old, {})
        self.assertEqual(bundle.unpaired_new, {})
        self.assertEqual(len(bundle.old_files), 686)
        self.assertEqual(len(bundle.new_files), 686)
        paired = {(item[0], item[1]) for item in bundle.pairs}
        for old_rel, new_rel in data["expected_pairs"]:
            self.assertIn((old_rel, new_rel), paired)

    def test_manifest_rename_does_not_guess_when_new_stem_is_ambiguous(self) -> None:
        old_url = "https://chat.deepseek.com/assets/js/dup.1111111111111111.js"
        new_a = "https://chat.deepseek.com/assets/js/dup.2222222222222222.js"
        new_b = "https://chat.deepseek.com/assets/js/dup.3333333333333333.js"
        old_body = b"old-dup"
        old_rel = compare.evidence_rel_for_url(self.TASK, old_url)
        new_a_rel = compare.evidence_rel_for_url(self.TASK, new_a)
        new_b_rel = compare.evidence_rel_for_url(self.TASK, new_b)
        old_files = {
            "chat.page/page.html": b"old page",
            "chat.page/manifest.json": _chat_manifest(self.PAGE, [
                _asset_entry(old_url, "js", "chunk", old_body)]),
            old_rel: old_body,
        }
        new_files = {
            "chat.page/page.html": b"new page",
            "chat.page/manifest.json": _chat_manifest(self.PAGE, [
                _asset_entry(new_a, "js", "chunk", b"new-a"),
                _asset_entry(new_b, "js", "chunk", b"new-b")]),
            new_a_rel: b"new-a",
            new_b_rel: b"new-b",
        }
        self._version("chat", self.OLD_VERSION, old_files)
        self._version("chat", self.NEW_VERSION, new_files)
        bundle = judge_material.material_for_versions(
            "chat", self.OLD_VERSION, self.NEW_VERSION, task=self.TASK)
        asset_pairs = [
            item for item in bundle.pairs
            if "/assets/" in (item[0] or "") or "/assets/" in (item[1] or "")
        ]
        self.assertEqual(asset_pairs, [])
        self.assertIn(old_rel, bundle.unpaired_old)
        self.assertIn(new_a_rel, bundle.unpaired_new)
        self.assertIn(new_b_rel, bundle.unpaired_new)
        self.assertEqual(len(bundle.old_files), len(old_files))
        self.assertEqual(len(bundle.new_files), len(new_files))

    def test_pending_does_not_mix_unchanged_old_files(self) -> None:
        page_rel = "chat.page/page.html"
        manifest_rel = "chat.page/manifest.json"
        same_urls = [f"https://chat.deepseek.com/assets/js/same-{i}.js" for i in range(3)]
        old_url = "https://chat.deepseek.com/assets/js/old-1111111111111111.js"
        new_url = "https://chat.deepseek.com/assets/js/new-2222222222222222.js"
        old_entries = []
        old_files = {page_rel: b"old page", manifest_rel: b""}
        for url in same_urls:
            rel = compare.evidence_rel_for_url(self.TASK, url)
            body = url.encode()
            old_files[rel] = body
            old_entries.append(_asset_entry(url, "script", "chunk", body))
        old_rel = compare.evidence_rel_for_url(self.TASK, old_url)
        old_body = b"old chunk"
        old_files[old_rel] = old_body
        old_entries.append(_asset_entry(old_url, "script", "chunk", old_body))
        old_files[manifest_rel] = _chat_manifest(self.PAGE, old_entries)

        new_entries = [entry for entry in old_entries if entry["url"] != old_url]
        new_rel = compare.evidence_rel_for_url(self.TASK, new_url)
        new_body = b"new chunk"
        new_entries.append(_asset_entry(new_url, "script", "chunk", new_body))
        pending = "2026-12-15T02-00-00"
        self._version("chat", self.OLD_VERSION, old_files)
        self._version("chat", pending, {
            page_rel: b"new page",
            manifest_rel: _chat_manifest(self.PAGE, new_entries),
            new_rel: new_body,
        }, pending=True)
        bundle = judge_material.material_for_versions(
            "chat", self.OLD_VERSION, pending, task=self.TASK)
        self.assertFalse(bundle.full_versions)
        self.assertEqual(bundle.unpaired_old, {old_rel: old_body})
        self.assertEqual(bundle.unpaired_new, {new_rel: new_body})
        unchanged = {compare.evidence_rel_for_url(self.TASK, url) for url in same_urls}
        self.assertTrue(unchanged.isdisjoint(bundle.unpaired_old))
        self.assertTrue(unchanged.isdisjoint({item[0] for item in bundle.pairs}))
        self.assertFalse(any(item[0] is not None and item[1] is None
                             for item in bundle.pairs))
        self.assertLess(len(bundle.old_files), len(old_files))

    def test_material_for_refs_distinguishes_full_and_pending(self) -> None:
        old_url = "https://chat.deepseek.com/assets/js/old-1111111111111111.js"
        new_url = "https://chat.deepseek.com/assets/js/new-2222222222222222.js"
        old_rel = compare.evidence_rel_for_url(self.TASK, old_url)
        new_rel = compare.evidence_rel_for_url(self.TASK, new_url)
        old_files = {"chat.page/page.html": b"old",
                     "chat.page/manifest.json": _chat_manifest(
                         self.PAGE, [_asset_entry(old_url, "script", "chunk", b"old")]),
                     old_rel: b"old"}
        new_files = {"chat.page/page.html": b"new",
                     "chat.page/manifest.json": _chat_manifest(
                         self.PAGE, [_asset_entry(new_url, "script", "chunk", b"new")]),
                     new_rel: b"new"}
        self._version("chat", self.OLD_VERSION, old_files)
        self._version("chat", self.NEW_VERSION, new_files)
        full_bundles: list[judge_material.MaterialBundle] = []
        judge_material.material_for_refs(
            {"source": "chat", "round": self.NEW_VERSION,
             "base_version": self.OLD_VERSION, "task": self.TASK},
            bundle_out=full_bundles)
        self.assertTrue(full_bundles[0].full_versions)
        self.assertEqual(len(full_bundles[0].old_files), 3)
        self.assertEqual(len(full_bundles[0].new_files), 3)

        pending = "2026-12-15T02-00-00"
        self._version("chat", pending, {"chat.page/page.html": b"pending"},
                      pending=True)
        pending_bundles: list[judge_material.MaterialBundle] = []
        pairs = judge_material.material_for_refs(
            {"source": "chat", "round": pending,
             "base_version": self.OLD_VERSION, "task": self.TASK},
            bundle_out=pending_bundles)
        self.assertFalse(pending_bundles[0].full_versions)
        self.assertEqual(pairs, [("chat.page/page.html", "chat.page/page.html",
                                  b"old", b"pending")])
        self.assertEqual(pending_bundles[0].unpaired_old, {})

    def test_material_for_refs_overlays_pending_and_replay_uses_base(self) -> None:
        page = "chat.page/page.html"
        first_pending = "2026-12-15T00-10-00"
        second_pending = "2026-12-15T00-20-00"
        self._version("chat", self.OLD_VERSION, {page: b"base"})
        self._version("chat", first_pending, {page: b"p1"}, pending=True)
        self._version("chat", second_pending, {page: b"p2"}, pending=True)
        self._version("chat", self.NEW_VERSION, {page: b"end"})
        formal_bundles: list[judge_material.MaterialBundle] = []
        formal_pairs = judge_material.material_for_refs(
            {"source": "chat", "round": self.NEW_VERSION,
             "base_version": self.OLD_VERSION, "task": self.TASK},
            bundle_out=formal_bundles)
        self.assertTrue(formal_bundles[0].full_versions)
        self.assertIn((page, page, b"p2", b"end"), formal_pairs)
        self.assertEqual(formal_bundles[0].old_files, {page: b"p2"})

        replay = judge_material.material_for_versions(
            "chat", self.OLD_VERSION, self.NEW_VERSION, task=self.TASK)
        self.assertTrue(replay.full_versions)
        self.assertIn((page, page, b"base", b"end"), replay.pairs)
        self.assertEqual(replay.old_files, {page: b"base"})

        pending_bundles: list[judge_material.MaterialBundle] = []
        pending_pairs = judge_material.material_for_refs(
            {"source": "chat", "round": second_pending,
             "base_version": self.OLD_VERSION, "stage": "pending",
             "task": self.TASK}, bundle_out=pending_bundles)
        self.assertFalse(pending_bundles[0].full_versions)
        self.assertIn((page, page, b"p1", b"p2"), pending_pairs)

    def test_material_for_versions_chat_missing_old_does_not_fetch(self) -> None:
        old_url = "https://offline.invalid/assets/js/chunk-1111111111111111.js"
        new_url = "https://offline.invalid/assets/js/chunk-2222222222222222.js"
        old_rel = compare.evidence_rel_for_url(self.TASK, old_url)
        new_rel = compare.evidence_rel_for_url(self.TASK, new_url)
        old_files = {
            "chat.page/page.html": b"old-page",
            "chat.page/manifest.json": _chat_manifest(self.PAGE, [
                _asset_entry(old_url, "js", "chunk", b"old-missing")]),
        }
        new_files = {
            "chat.page/page.html": b"new-page",
            "chat.page/manifest.json": _chat_manifest(self.PAGE, [
                _asset_entry(new_url, "js", "chunk", b"new-present")]),
            new_rel: b"new-present",
        }
        self._version("chat", self.OLD_VERSION, old_files)
        self._version("chat", self.NEW_VERSION, new_files)
        notes: list[str] = []
        bundle = judge_material.material_for_versions(
            "chat", self.OLD_VERSION, self.NEW_VERSION,
            task=self.TASK, notes_out=notes)
        self.assertTrue(bundle.full_versions)
        self.assertNotIn(old_rel, bundle.old_files)
        self.assertIn(new_rel, bundle.unpaired_new)
        self.assertTrue(any("不联网补取" in note for note in notes), notes)


if __name__ == "__main__":
    unittest.main()
