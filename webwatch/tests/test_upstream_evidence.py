"""前置证据完整性测试：稳定 URL 抓取与 AI 证据投喂。

覆盖 task-15 的验收点：
- 稳定 URL（无内容哈希）的新侧读取不能被本地旧缓存顶替；同一 URL 内容 A→B
  时 build_evidence 必须拿到 A（旧侧）和 B（新侧）两侧。
- 证据包带快照身份（checked_at），供 recheck job 精确选快照。
- AI 提示词截断时 semantic_changes / file_diffs / 字符串/类名/DOM 差异等
  「真正说明变化」的字段必须留在控制区，不能被长列表挤掉。
"""

from __future__ import annotations

import hashlib
import json
import unittest
from types import SimpleNamespace
from unittest import mock

from webwatch import ai, bundle_mirror, bundle_vault, frontend_evidence as fe
from webwatch.tests.support import cleanup, temp_dir

STABLE_MAIN_URL = "https://fe-static.deepseek.com/platform/static/main.js"
OLD_TEXT = 'appVersion:"1.0.1";let a=1;let b="旧文案";let oldClass="ds-old-class";'
NEW_TEXT = 'appVersion:"1.0.2";let a=1;let c="新文案";let newClass="ds-new-class";'


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _snapshot(url: str, body: bytes, checked_at: str) -> dict:
    return {
        "engine": "rspack",
        "checked_at": checked_at,
        "manifest_complete": True,
        "health": "ok",
        "manifest": [
            {
                "key": "js:platform/static/main.js",
                "url": url,
                "hash": _sha(body),
                "kind": "js",
                "role": "entry",
                "name": "main.js",
            }
        ],
        "main_js_url": url,
        "main_css_url": "",
        "build_meta": {},
    }


class StableUrlCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("upstream-evidence-")
        self.addCleanup(cleanup, self.root)

    def _write_vault(self, old_body: bytes) -> bundle_vault.BundleVault:
        vault_root = self.root / "bundle-vault"
        blob, _ = bundle_mirror.write_blob(vault_root, old_body, ".js")
        snapshot_dir = vault_root / "snapshots" / "platform" / "20260101T000000Z-old00000"
        snapshot_dir.mkdir(parents=True)
        (snapshot_dir / "manifest.json").write_text(
            json.dumps(
                {
                    "snapshot_id": "20260101T000000Z-old00000",
                    "complete": True,
                    "build_meta": {"commitId": "old"},
                    "main_js_url": STABLE_MAIN_URL,
                    "files": [
                        {
                            "url": STABLE_MAIN_URL,
                            "blob": blob,
                            "hash": _sha(old_body),
                            "kind": "js",
                            "role": "entry",
                            "name": "main.js",
                            "status": "downloaded",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return bundle_vault.BundleVault(vault_root, "platform")

    def test_same_stable_url_new_side_ignores_stale_cache_and_gets_both_sides(self) -> None:
        old_bytes = OLD_TEXT.encode("utf-8")
        new_bytes = NEW_TEXT.encode("utf-8")
        vault = self._write_vault(old_bytes)
        cache_dir = self.root / "frontend-cache" / "platform"
        cache_dir.mkdir(parents=True)
        # 缓存里已经是本轮的新正文（_load_main_js 写缓存后的真实状态）。
        fe._cache_path(cache_dir, STABLE_MAIN_URL).write_bytes(new_bytes)

        old = _snapshot(STABLE_MAIN_URL, old_bytes, "2026-01-01T00:00:00Z")
        new = _snapshot(STABLE_MAIN_URL, new_bytes, "2026-01-01T01:00:00Z")
        response = SimpleNamespace(body=new_bytes)
        with mock.patch.object(fe, "fetch", return_value=response) as fetch_mock:
            evidence = fe.build_evidence(
                old,
                new,
                cache_dir=cache_dir,
                source="platform",
                label="Platform 控制台",
                vault=vault,
            )

        self.assertIsNotNone(evidence)
        assert evidence is not None
        self.assertEqual(evidence["main_js"]["old_size"], len(old_bytes))
        self.assertEqual(evidence["main_js"]["new_size"], len(new_bytes))
        self.assertEqual(fetch_mock.call_count, 1)  # 旧侧来自 vault，只有新侧走网络
        self.assertFalse(evidence["baseline_missing"])
        self.assertEqual(evidence["totals"]["changed"], 1)
        self.assertEqual(evidence["file_diffs"][0]["file"], "main.js")
        self.assertGreater(evidence["file_diffs"][0]["added_count"], 0)
        self.assertGreater(evidence["file_diffs"][0]["removed_count"], 0)
        self.assertIn("新文案", evidence["cjk_added"])
        self.assertIn("旧文案", evidence["cjk_removed"])
        # 快照身份来自传入 snapshot 的 checked_at，不能编造。
        self.assertEqual(evidence["old_snapshot_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(evidence["new_snapshot_at"], "2026-01-01T01:00:00Z")
        self.assertTrue(evidence["old_snapshot_complete"])
        self.assertTrue(evidence["new_snapshot_complete"])

    def test_old_side_may_use_cache_only_when_hash_matches_old_snapshot(self) -> None:
        """缓存里仍是旧正文 A 时旧侧可用缓存；新侧始终走网络拿 B。"""
        old_bytes = OLD_TEXT.encode("utf-8")
        new_bytes = NEW_TEXT.encode("utf-8")
        cache_dir = self.root / "frontend-cache" / "platform"
        cache_dir.mkdir(parents=True)
        fe._cache_path(cache_dir, STABLE_MAIN_URL).write_bytes(old_bytes)
        old = _snapshot(STABLE_MAIN_URL, old_bytes, "2026-01-01T00:00:00Z")
        new = _snapshot(STABLE_MAIN_URL, new_bytes, "2026-01-01T01:00:00Z")
        response = SimpleNamespace(body=new_bytes)
        with mock.patch.object(fe, "fetch", return_value=response) as fetch_mock:
            evidence = fe.build_evidence(
                old,
                new,
                cache_dir=cache_dir,
                source="platform",
                label="Platform 控制台",
                vault=None,
            )
        self.assertIsNotNone(evidence)
        assert evidence is not None
        self.assertEqual(evidence["main_js"]["old_size"], len(old_bytes))
        self.assertEqual(evidence["main_js"]["new_size"], len(new_bytes))
        self.assertEqual(fetch_mock.call_count, 1)

    def test_new_snapshot_stable_main_js_does_not_reuse_old_cache(self) -> None:
        old_bytes = OLD_TEXT.encode("utf-8")
        new_bytes = NEW_TEXT.encode("utf-8")
        cache_dir = self.root / "frontend-cache" / "platform"
        cache_dir.mkdir(parents=True)
        fe._cache_path(cache_dir, STABLE_MAIN_URL).write_bytes(old_bytes)
        page = {"scripts": [STABLE_MAIN_URL], "styles": [], "meta": {}}
        response = SimpleNamespace(body=new_bytes)
        with mock.patch.object(fe, "fetch", return_value=response):
            snapshot, _ = fe.build_frontend_snapshot(
                {"source": "platform", "label": "Platform"}, page, None, self.root
            )
        self.assertEqual(snapshot["manifest"][0]["hash"], _sha(new_bytes)[:16])
        self.assertTrue(snapshot.get("checked_at"))


class PromptSemanticControlTests(unittest.TestCase):
    def test_semantic_fields_survive_truncation(self) -> None:
        evidence = {
            "source": "chat",
            "label": "Chat 网页",
            "old_commit": "old",
            "new_commit": "new",
            "totals": {"manifest": 10, "added": 0, "removed": 0, "changed": 3},
            "semantic_changes": [
                {
                    "type": "class_name",
                    "change": "changed",
                    "tokens": ["ds-login-devices__tag"],
                    "file": "main.js",
                    "old": "className: a ? 'ds-old' : 'ds-new'",
                    "new": "className: 'ds-login-devices__tag'",
                }
            ],
            "file_diffs": [
                {
                    "file": "main.js",
                    "kind": "js",
                    "added_count": 19,
                    "removed_count": 24,
                    "diff": "--- old/main.js\n+++ new/main.js\n+ SEMANTIC_DIFF_MARKER",
                }
            ],
            "string_literals_added": ["新增字符串标记"],
            "string_literals_removed": ["删除字符串标记"],
            "class_tokens_added": ["ds-new-class"],
            "class_tokens_removed": ["ds-old-class"],
            "dom_attrs_added": ["aria-label"],
            "dom_attrs_removed": ["data-old"],
            "snippets": [{"kind": "js", "value": "x", "text": "SNIPPET_MARKER"}],
            # 非控制字段的巨型列表：超过 30k 触发控制区分流。
            "changed_files": [{"name": "x" * 50_000, "kind": "js"}],
        }
        prompt = ai._prompt_for(evidence)
        self.assertIn("控制字段", prompt)
        for marker in (
            "semantic_changes",
            "SEMANTIC_DIFF_MARKER",
            "file_diffs",
            "string_literals_added",
            "string_literals_removed",
            "class_tokens_added",
            "class_tokens_removed",
            "dom_attrs_added",
            "dom_attrs_removed",
            "snippets",
            "SNIPPET_MARKER",
            "ds-login-devices__tag",
        ):
            self.assertIn(marker, prompt)
        # 控制字段必须出现在「其余证据」之前，不能落到截断尾部。
        self.assertLess(prompt.index('"semantic_changes"'), prompt.index("其余证据"))


if __name__ == "__main__":
    unittest.main()
