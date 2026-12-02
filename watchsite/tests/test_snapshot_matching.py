"""快照匹配回归测试：平台快照没有 build_meta.commitId 时，旧 main.js 仍必须精确匹配。"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from watchsite import recheck_job
from watchsite.tests.support import cleanup, temp_dir


class SnapshotMatchingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("snapshot-matching-")
        self.addCleanup(cleanup, self.root)
        self.vault = self.root / "vault"
        self.vault.mkdir()

    def _write_snapshot(self, source: str, name: str, main_url: str, *, build_meta: dict | None = None) -> None:
        manifest = {
            "snapshot_id": name,
            "complete": True,
            "build_meta": build_meta or {},
            "main_js_url": main_url,
            "main_css_url": "",
            "page": {},
            "files": [],
        }
        directory = self.vault / "snapshots" / source / name
        directory.mkdir(parents=True)
        (directory / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
        )

    def test_platform_manifest_without_build_meta_uses_dir_commit_and_old_main(self) -> None:
        old_main = "https://fe-static.deepseek.com/platform/static/main.2e4c329ad8.js"
        new_main = "https://fe-static.deepseek.com/platform/static/main.43f99d31cf.js"
        self._write_snapshot("platform", "20261125T040554Z-652a4479", old_main)
        self._write_snapshot("platform", "20261125T070547Z-589c8931", new_main)
        # 同 commit / 同 main 的重复快照：没有 new_snapshot_at 时不能选到更晚的重复版本。
        self._write_snapshot("platform", "20261128T100107Z-589c8931", new_main)

        event = {
            "id": "evt-platform-1",
            "source": "platform",
            "kind": "page_change",
            "changed_at": "2026-11-25T07:05:47Z",
            "payload": {
                "quality": "ok",
                "frontend": {
                    "totals": {"manifest": 1},
                    "old_commit": "652a4479",
                    "new_commit": "589c8931",
                    "main_js": {"old_url": old_main, "new_url": new_main},
                },
            },
        }
        result = recheck_job._snapshot_index(self.vault, "platform", event)

        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result["snapshot"], "20261125T070547Z-589c8931")
        self.assertEqual(result["previous_snapshot"], "20261125T040554Z-652a4479")
        self.assertTrue(result["previous_exact"])
        self.assertEqual(result["previous_main_js_url"], old_main)
        self.assertEqual(result["main_js_url"], new_main)

    def test_chat_build_meta_still_wins(self) -> None:
        old_main = "https://chat.deepseek.com/static/main.old.js"
        new_main = "https://chat.deepseek.com/static/main.new.js"
        self._write_snapshot("chat", "20261124T010000Z-aaaaaaaa", old_main, build_meta={"commitId": "aaaaaaaa"})
        self._write_snapshot("chat", "20261124T020000Z-bbbbbbbb", new_main, build_meta={"commitId": "bbbbbbbb"})

        event = {
            "id": "evt-chat-1",
            "source": "chat",
            "kind": "page_change",
            "changed_at": "2026-11-24T02:00:00Z",
            "payload": {
                "quality": "ok",
                "frontend": {
                    "totals": {"manifest": 1},
                    "old_commit": "aaaaaaaa",
                    "new_commit": "bbbbbbbb",
                    "main_js": {"old_url": old_main, "new_url": new_main},
                },
            },
        }
        result = recheck_job._snapshot_index(self.vault, "chat", event)

        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result["previous_snapshot"], "20261124T010000Z-aaaaaaaa")
        self.assertTrue(result["previous_exact"])


if __name__ == "__main__":
    unittest.main()
