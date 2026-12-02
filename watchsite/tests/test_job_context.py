"""复核 job 的上下文证据测试：mirror_summary / diff_report / context_report。

验收场景（对应 .tmp/team-audit/context.md 的 A1/A5/A6/A8）：
- 两个完整快照 + 旧/新 main.js：job 同时复制 3 个新旧文件，BRIEF quality 真实，
  mirror_summary 为 0/0/1/682，diff_report 为 19 added / 24 removed，context complete。
- 旧版 main.js 缺失：context_report=blocked（MAIN_JS_MISSING）。
- 主文件被截断：context_report=blocked（MAIN_JS_TRUNCATED）。
- _scrub_text 不误伤普通类名，但真实 sk- token 仍脱敏。
"""

from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path
from unittest import mock

from watchsite import recheck, recheck_job
from watchsite.tests.support import cleanup, temp_dir

OLD_SNAPSHOT = "20261124T010000Z-old12345"
NEW_SNAPSHOT = "20261124T020000Z-abc12345"
OLD_MAIN_URL = "https://chat.deepseek.com/static/main.old.js"
NEW_MAIN_URL = "https://chat.deepseek.com/static/main.new.js"
CSS_URL = "https://chat.deepseek.com/static/main.css"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _main_js(prefix: str, count: int) -> bytes:
    """生成只在语句片段上差 count 条的主包；确保 _file_diff 计数可精确断言。"""
    parts = ['var base="common"']
    parts += [f"var {prefix}{i}=1" for i in range(count)]
    parts.append('var tail="ds-markdown-task-checkbox"')
    return (";".join(parts) + ";").encode("utf-8")


OLD_MAIN = _main_js("old", 24)
NEW_MAIN = _main_js("new", 19)
CSS = b"body{margin:0}"


class JobContextTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("recheck-job-context-")
        self.addCleanup(cleanup, self.root)
        self.events = self.root / "events"
        self.vault = self.root / "vault"
        self.events.mkdir()
        self.vault.mkdir()
        self._old_main_blob = ""

    # -- 版本仓库夹具 -----------------------------------------------------
    def _write_blob(self, data: bytes, suffix: str = ".js") -> str:
        digest = _sha(data)
        rel = f"blobs/{digest[:2]}/{digest}{suffix}"
        path = self.vault / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return rel

    def _entry(self, url: str, data: bytes, key: str, name: str, kind: str) -> dict:
        suffix = ".css" if kind == "css" else ".js"
        return {
            "url": url,
            "blob": self._write_blob(data, suffix),
            "hash": _sha(data),
            "kind": kind,
            "status": "downloaded",
            "key": key,
            "name": name,
        }

    def _write_snapshot(
        self,
        name: str,
        commit: str,
        main_url: str,
        main_body: bytes,
        *,
        page_text: str,
    ) -> None:
        files = [
            self._entry(main_url, main_body, "main_js", "main.js", "js"),
            self._entry(CSS_URL, CSS, "main_css", "main.css", "css"),
        ]
        for index in range(681):
            data = f"chunk-{index}".encode("utf-8")
            files.append(
                self._entry(
                    f"https://chat.deepseek.com/static/chunk-{index:04d}.js",
                    data,
                    f"chunk:{index:04d}",
                    f"chunk-{index:04d}.js",
                    "js",
                )
            )
        manifest = {
            "snapshot_id": name,
            "complete": True,
            "build_meta": {"commitId": commit},
            "main_js_url": main_url,
            "main_css_url": CSS_URL,
            "page": {
                "url": "https://chat.deepseek.com/",
                "title": "Chat",
                "text_sha256": page_text,
                "html_sha256": f"html-{commit}",
            },
            "files": files,
        }
        directory = self.vault / "snapshots" / "chat" / name
        directory.mkdir(parents=True)
        (directory / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
        )

    def _write_snapshots(self) -> None:
        self._write_snapshot(
            OLD_SNAPSHOT, "old12345", OLD_MAIN_URL, OLD_MAIN, page_text="old-page"
        )
        self._write_snapshot(
            NEW_SNAPSHOT, "abc12345", NEW_MAIN_URL, NEW_MAIN, page_text="new-page"
        )
        manifest = json.loads(
            (self.vault / "snapshots" / "chat" / OLD_SNAPSHOT / "manifest.json").read_text("utf-8")
        )
        self._old_main_blob = manifest["files"][0]["blob"]

    def _event(self) -> dict:
        return {
            "schema_version": 2,
            "id": "evt-context-1",
            "slug": "chat-evt-context-1",
            "source": "chat",
            "kind": "page_change",
            "level": 2,
            "level_label": "值得看",
            "title": "Chat 登录设备标签调整",
            "summary": "登录设备列表新增设备标签。",
            "impact": "普通用户会在登录设备列表看到新的标签。",
            "action": "无需操作",
            "signal_count": 1,
            "changed_at": "2026-11-25T07:05:45Z",
            "page_url": "https://chat.deepseek.com/",
            "archive_url": "https://chat.deepseek.com/",
            "evidence": ["https://chat.deepseek.com/"],
            "payload": {
                "quality": "partial",
                "frontend": {
                    # 事件里的旧 totals 故意写成 612：mirror_summary 必须按真实快照 683 重算。
                    "totals": {"manifest": 612, "added": 0, "removed": 0, "changed": 1},
                    "old_commit": "old12345",
                    "new_commit": "abc12345",
                    "main_js": {"old_url": OLD_MAIN_URL, "new_url": NEW_MAIN_URL},
                    "main_css": {"old_url": CSS_URL, "new_url": CSS_URL},
                    "changed_files": [
                        {"old_url": OLD_MAIN_URL, "new_url": NEW_MAIN_URL, "file": "main.js"}
                    ],
                    "changed_code_snippets": ["登录设备标签改为固定显示"],
                },
            },
        }

    def _build(self, event: dict | None = None):
        return recheck_job.build_job(
            self.root / "job", event or self._event(), events_dir=self.events, vault_dir=self.vault
        )

    def _read_json(self, relative: str) -> dict:
        return json.loads((self.root / "job" / relative).read_text(encoding="utf-8"))

    # -- 验收用例 ---------------------------------------------------------
    def test_complete_context_rebuilds_mirror_and_diff(self) -> None:
        self._write_snapshots()
        info = self._build()
        job = self.root / "job"

        self.assertEqual(info["files"], 3)
        self.assertEqual(len(list((job / "evidence" / "files").iterdir())), 3)

        mirror = self._read_json("evidence/mirror_summary.json")
        self.assertEqual(mirror["files_total"], 683)
        self.assertEqual(mirror["previous_files_total"], 683)
        self.assertEqual(mirror["added"], 0)
        self.assertEqual(mirror["removed"], 0)
        self.assertEqual(mirror["content_changed"], 1)
        self.assertEqual(mirror["unchanged"], 682)
        self.assertEqual(mirror["missing"], 0)
        self.assertTrue(mirror["complete"])
        self.assertTrue(mirror["previous_complete"])
        self.assertTrue(mirror["previous_exact"])
        self.assertEqual(mirror["old_snapshot"], OLD_SNAPSHOT)
        self.assertEqual(mirror["new_snapshot"], NEW_SNAPSHOT)
        self.assertTrue(mirror["page_text_changed"])

        diff = self._read_json("evidence/diff_report.json")
        self.assertTrue(diff["available"])
        self.assertEqual(diff["changed_files_total"], 1)
        self.assertEqual(diff["coverage"], 1.0)
        main = next(item for item in diff["files"] if item["file"] == "main.js")
        self.assertEqual(main["old_url"], OLD_MAIN_URL)
        self.assertEqual(main["new_url"], NEW_MAIN_URL)
        self.assertEqual(main["added_count"], 19)
        self.assertEqual(main["removed_count"], 24)
        self.assertIn("--- old/main.js", main["diff"])
        self.assertIn("+++ new/main.js", main["diff"])
        self.assertFalse(main["missing"])

        context = self._read_json("context_report.json")
        self.assertEqual(context["status"], "complete")
        self.assertEqual(context["gaps"], [])
        self.assertEqual(context["event_id"], "evt-context-1")
        self.assertEqual(context["event_hash"], recheck.content_hash(self._event()))
        self.assertTrue(context["context_digest"])
        self.assertEqual(context["required_checks"], ["mirror_diff", "old_new_files", "event_hash"])
        self.assertEqual(len(context["files"]), 3)
        self.assertTrue(all(row["expected"] for row in context["files"]))
        self.assertTrue(all(row["present"] for row in context["files"]))
        self.assertFalse(any(row["truncated"] for row in context["files"]))
        main_rows = [row for row in context["files"] if row["role"] == "main_js"]
        self.assertEqual(len(main_rows), 2)

        # 复制的旧版 main.js 字节和版本仓库一致：_scrub_text 不能改写普通代码。
        old_row = next(row for row in main_rows if row["side"] == "旧版")
        old_bytes = (job / old_row["file"]).read_bytes()
        self.assertEqual(hashlib.sha256(old_bytes).hexdigest(), _sha(OLD_MAIN))
        self.assertIn(b"ds-markdown-task-checkbox", old_bytes)
        self.assertIn(b"var old0=1", old_bytes)

        brief = (job / "BRIEF.md").read_text(encoding="utf-8")
        self.assertIn("当前质量：partial", brief)
        self.assertIn("上下文状态：complete", brief)
        self.assertIn(f"新版快照：{NEW_SNAPSHOT}", brief)
        self.assertIn(f"旧版快照：{OLD_SNAPSHOT}", brief)
        self.assertIn("683 文件", brief)

        event = self._read_json("event.json")
        self.assertEqual(event["payload"]["quality"], "partial")

        changes = (job / "evidence" / "changes.diff").read_text(encoding="utf-8")
        self.assertIn("## 代码对比：main.js", changes)
        self.assertIn("新增 19 处 / 删除 24 处", changes)
        self.assertIn("var new0=1", changes)

    def test_stable_url_reads_old_and_new_from_manifest_blobs(self) -> None:
        """稳定 URL 下旧/新 main.js 必须按 manifest 的 blob 分侧读取。

        bundle-vault 按 URL 索引只保留最新正文；如果 job 仍用 BundleVault.read(url)，
        旧侧会读到新版正文，diff 直接变空（0/0），本用例会抓到这个回归。
        """
        stable_url = "https://chat.deepseek.com/static/main.js"
        self._write_snapshot(OLD_SNAPSHOT, "old12345", stable_url, OLD_MAIN, page_text="old-page")
        self._write_snapshot(NEW_SNAPSHOT, "abc12345", stable_url, NEW_MAIN, page_text="new-page")
        event = self._event()
        event["payload"]["frontend"]["main_js"] = {"old_url": stable_url, "new_url": stable_url}
        event["payload"]["frontend"]["changed_files"] = [
            {"old_url": stable_url, "new_url": stable_url, "file": "main.js"}
        ]
        info = self._build(event)
        job = self.root / "job"

        self.assertEqual(info["context_status"], "complete")
        self.assertEqual(info["diff_coverage"], 1.0)
        diff = self._read_json("evidence/diff_report.json")
        main = next(item for item in diff["files"] if item["file"] == "main.js")
        self.assertEqual(main["old_url"], stable_url)
        self.assertEqual(main["new_url"], stable_url)
        self.assertEqual(main["old_size"], len(OLD_MAIN))
        self.assertEqual(main["new_size"], len(NEW_MAIN))
        self.assertEqual(main["added_count"], 19)
        self.assertEqual(main["removed_count"], 24)
        self.assertFalse(main["missing"])

        context = self._read_json("context_report.json")
        main_rows = [row for row in context["files"] if row["role"] == "main_js"]
        self.assertEqual(len(main_rows), 2)
        old_row = next(row for row in main_rows if row["side"] == "旧版")
        new_row = next(row for row in main_rows if row["side"] == "新版")
        self.assertTrue(old_row["present"])
        self.assertTrue(new_row["present"])
        self.assertNotEqual(old_row["file"], new_row["file"])
        self.assertEqual(hashlib.sha256((job / old_row["file"]).read_bytes()).hexdigest(), _sha(OLD_MAIN))
        self.assertEqual(hashlib.sha256((job / new_row["file"]).read_bytes()).hexdigest(), _sha(NEW_MAIN))

    def test_missing_old_main_blocks_context(self) -> None:
        self._write_snapshots()
        (self.vault / self._old_main_blob).unlink()
        info = self._build()
        self.assertEqual(info["context_status"], "blocked")
        context = self._read_json("context_report.json")
        self.assertEqual(context["status"], "blocked")
        codes = [gap["code"] for gap in context["gaps"]]
        self.assertIn("MAIN_JS_MISSING", codes)
        old_row = next(
            row for row in context["files"] if row["role"] == "main_js" and row["side"] == "旧版"
        )
        self.assertFalse(old_row["present"])
        self.assertFalse(old_row["expected"] is False)
        brief = (self.root / "job" / "BRIEF.md").read_text(encoding="utf-8")
        self.assertIn("上下文状态：blocked", brief)
        self.assertIn("MAIN_JS_MISSING", brief)

    def test_truncated_main_blocks_context(self) -> None:
        self._write_snapshots()
        with mock.patch.object(recheck_job, "MAX_BLOB_FILE_BYTES", 100):
            info = self._build()
        self.assertEqual(info["context_status"], "blocked")
        context = self._read_json("context_report.json")
        self.assertEqual(context["status"], "blocked")
        codes = [gap["code"] for gap in context["gaps"]]
        self.assertIn("MAIN_JS_TRUNCATED", codes)
        rows = [row for row in context["files"] if row["role"] == "main_js"]
        self.assertTrue(all(row["present"] for row in rows))
        self.assertTrue(all(row["truncated"] for row in rows))

    def test_changes_diff_merges_file_diffs_and_legacy_counts(self) -> None:
        event = {
            "payload": {
                "frontend": {
                    "file_diffs": [
                        {
                            "file": "main.js",
                            "kind": "js",
                            "added_count": 2,
                            "removed_count": 1,
                            "diff": "--- old/main.js\n+++ new/main.js\n+ newLine",
                        }
                    ]
                },
                "changes": [
                    {
                        "kind": "assets",
                        "added_count": 1,
                        "removed_count": 3,
                        "changed_count": 2,
                        "bullets": ["资源清单变化"],
                    }
                ],
            }
        }
        text = recheck_job.changes_diff(event)
        self.assertIn("## 代码对比：main.js", text)
        self.assertIn("新增 2 处 / 删除 1 处", text)
        self.assertIn("新增 1 个，移除 3 个，内容变化 2 个", text)
        self.assertIn("资源清单变化", text)

    def test_snapshot_candidate_prefers_evidence_checked_at(self) -> None:
        """同日同 commit 多份快照时，按证据包的 checked_at 选最接近的一份。"""
        candidates = [
            (1, {"snapshot_id": "20261124T030000Z-late"}, {"id": "late"}, True),
            (0, {"snapshot_id": "20261124T010000Z-early"}, {"id": "early"}, True),
        ]
        target = recheck_job._evidence_time("2026-11-24T01:00:05Z")
        manifest, index, exact = recheck_job._pick_snapshot_candidate(candidates, target)
        self.assertEqual(manifest["id"], "early")
        self.assertEqual(index, 0)
        self.assertTrue(exact)

    def test_scrub_text_keeps_code_and_still_redacts_tokens(self) -> None:
        for value in (
            "ds-markdown-task-checkbox",
            "dsl-copyable-text-line-mask-gradient",
            "risk-analysis",
        ):
            self.assertEqual(recheck_job._scrub_text(value), value)
        self.assertEqual(recheck_job._scrub_text("sk-abcdef123456"), "***")
        self.assertEqual(recheck_job._scrub_text("sk-verysecret123"), "***")
        self.assertEqual(
            recheck_job._scrub_text('class="ds-markdown-task-checkbox"'),
            'class="ds-markdown-task-checkbox"',
        )


if __name__ == "__main__":
    unittest.main()
