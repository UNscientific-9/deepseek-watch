"""证据存储自测：内容寻址、保留策略、路径越界（D39）。

测试全部在 tempfile.TemporaryDirectory 里跑，不碰任何真实数据目录。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from pipeline import config, evidence


class EvidenceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "evidence"
        self._old_root = evidence.ROOT
        evidence.ROOT = self.root

    def tearDown(self) -> None:
        evidence.ROOT = self._old_root
        self._tmp.cleanup()

    def save(self, data: bytes, *, source: str = "docs", task_id: str = "docs.pages",
             label: str = "snap", ts: str = "2026-12-01T00:00:00+08:00") -> dict:
        return evidence.save(data, source=source, task_id=task_id,
                             label=label, ts=ts)

    def bins(self) -> list[Path]:
        return sorted(self.root.rglob("*.bin"))

    def symlink(self, target: Path, link: Path, *, directory: bool = False) -> None:
        try:
            link.symlink_to(target, target_is_directory=directory)
        except (OSError, NotImplementedError):
            self.skipTest("当前平台不允许创建符号链接")

    # ------------------------------------------------------------ 保存与读取

    def test_save_creates_root_and_returns_contract_fields(self) -> None:
        self.assertFalse(self.root.exists())
        record = self.save(b"hello")
        self.assertTrue(self.root.is_dir())
        self.assertEqual(set(record), {"path", "sha256", "size", "label"})
        self.assertEqual(record["sha256"], hashlib.sha256(b"hello").hexdigest())
        self.assertEqual(record["size"], 5)
        self.assertEqual(record["label"], "snap")
        self.assertEqual(Path(record["path"]).parent.as_posix(), "docs/docs.pages")
        self.assertEqual(evidence.load(record["path"]), b"hello")

    def test_metadata_sidecar_lives_next_to_the_blob(self) -> None:
        record = self.save(b"hello", ts="2026-12-01T10:00:00+08:00")
        blob = self.root / record["path"]
        # 文件名 = <ts>-<sha8>-<label>.bin（STEP-02 布局），ts 片段必须真的在。
        self.assertTrue(blob.name.startswith("20261201T1000000800-"))
        self.assertTrue(blob.name.endswith("-snap.bin"))
        self.assertIn(record["sha256"][:8], blob.name)

        meta = json.loads(blob.with_suffix(".json").read_text(encoding="utf-8"))
        self.assertEqual(meta, {
            "sha256": hashlib.sha256(b"hello").hexdigest(),
            "size": 5,
            "label": "snap",
            "source": "docs",
            "task_id": "docs.pages",
            "created_at": "2026-12-01T10:00:00+08:00",
        })

    def test_save_defaults_to_now_when_ts_is_missing(self) -> None:
        before = datetime.now().timestamp()
        record = evidence.save(b"now", source="docs", task_id="docs.pages", label="snap")
        after = datetime.now().timestamp()
        meta = json.loads(
            (self.root / record["path"]).with_suffix(".json").read_text(encoding="utf-8"))
        # 必须真的取「现在」：写死成旧时间戳虽然格式合法，但会被 prune 当成最旧版本先删掉。
        created = datetime.fromisoformat(meta["created_at"]).timestamp()
        self.assertGreaterEqual(created, before - 2)
        self.assertLessEqual(created, after + 2)
        self.assertEqual(evidence.load(record["path"]), b"now")

    def test_same_content_in_one_directory_is_written_once(self) -> None:
        first = self.save(b"same", label="first", ts="2026-12-01T00:00:00+08:00")
        second = self.save(b"same", label="second", ts="2026-12-02T00:00:00+08:00")

        self.assertEqual(second, first)  # 返回已有记录（label 也保持第一次的）
        self.assertEqual(len(self.bins()), 1)
        self.assertEqual(len(list(self.root.rglob("*.json"))), 1)
        self.assertEqual(evidence.load(first["path"]), b"same")

    def test_same_content_in_different_tasks_is_stored_per_task(self) -> None:
        first = self.save(b"same", task_id="docs.pages")
        second = self.save(b"same", task_id="docs.home")

        self.assertNotEqual(first["path"], second["path"])
        self.assertEqual(first["path"].split("/")[1], "docs.pages")
        self.assertEqual(second["path"].split("/")[1], "docs.home")
        self.assertEqual(len(self.bins()), 2)

    def test_same_content_without_metadata_is_still_deduplicated(self) -> None:
        first = self.save(b"same", label="snap", ts="2026-12-01T00:00:00+08:00")
        meta_path = (self.root / first["path"]).with_suffix(".json")
        meta_path.unlink()

        second = self.save(b"same", label="other", ts="2026-12-02T00:00:00+08:00")

        # 元数据缺失（如原子写之间崩溃）时仍要按内容去重，label 从文件名恢复，
        # 并把缺失的 sidecar 补齐，不能留下没有 created_at 的孤儿 bin。
        self.assertEqual(second, first)
        self.assertEqual(len(self.bins()), 1)
        repaired = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(repaired, {
            "sha256": first["sha256"],
            "size": first["size"],
            "label": "snap",
            "source": "docs",
            "task_id": "docs.pages",
            "created_at": "2026-12-02T00:00:00+08:00",
        })

    def test_reused_content_refreshes_retention_time(self) -> None:
        first = self.save(b"A", ts="2026-12-01T00:00:00+08:00")
        second = self.save(b"B", ts="2026-12-01T00:01:00+08:00")
        third = self.save(b"C", ts="2026-12-01T00:02:00+08:00")
        fourth = self.save(b"D", ts="2026-12-01T00:03:00+08:00")

        reused = self.save(b"A", ts="2026-12-01T00:04:00+08:00")

        # 内容地址相同，不重复写内容，但 created_at 要刷成本次保存时间；
        # 否则 prune 会把刚返回给调用方的 A 当成最旧版本删掉，B 反而留下。
        self.assertEqual(reused["path"], first["path"])
        result = evidence.prune(keep_versions=3)
        self.assertEqual(result, {"removed": 1, "kept": 3, "bytes": 3})
        self.assertTrue((self.root / first["path"]).exists())
        self.assertFalse((self.root / second["path"]).exists())
        self.assertTrue((self.root / third["path"]).exists())
        self.assertTrue((self.root / fourth["path"]).exists())

    def test_reused_content_refreshes_mtime_for_metadata_loss(self) -> None:
        # 用未来时间，避免「实际写入时刻」恰好比测试里的逻辑时间更晚，掩盖未刷新 mtime 的变异。
        first = self.save(b"A", ts="2030-01-01T00:00:00+08:00")
        second = self.save(b"B", ts="2030-01-02T00:00:00+08:00")
        reused = self.save(b"A", ts="2030-01-03T00:00:00+08:00")
        self.assertEqual(reused["path"], first["path"])
        (self.root / first["path"]).with_suffix(".json").unlink()

        result = evidence.prune(keep_versions=1)

        # 复用后的 created_at 刷新也要同步到 mtime：sidecar 再丢失时仍不能把 A 当最旧。
        self.assertEqual(result, {"removed": 1, "kept": 1, "bytes": len(b"A")})
        self.assertTrue((self.root / first["path"]).exists())
        self.assertFalse((self.root / second["path"]).exists())

    def test_corrupted_blob_is_not_reused_for_dedup(self) -> None:
        first = self.save(b"hello world")
        (self.root / first["path"]).write_bytes(b"")  # 模拟只写了一半 / 磁盘损坏

        second = self.save(b"hello world")

        # sidecar 说 sha256 匹配不算数，必须实算 bin；坏文件绝不能当成目标内容返回。
        self.assertNotEqual(second["path"], first["path"])
        self.assertEqual(second["size"], 11)
        self.assertEqual(evidence.load(second["path"]), b"hello world")
        self.assertEqual(len(self.bins()), 2)

    def test_same_size_corruption_is_not_reused_for_dedup(self) -> None:
        first = self.save(b"hello world")
        (self.root / first["path"]).write_bytes(b"HELLO WORLD")  # 同长度、不同内容

        second = self.save(b"hello world")

        # 只比 size 不够；必须比内容哈希，否则同长度损坏会被当成同一份证据。
        self.assertNotEqual(second["path"], first["path"])
        self.assertEqual(evidence.load(second["path"]), b"hello world")

    def test_failed_write_leaves_no_temp_file(self) -> None:
        with mock.patch("pipeline.evidence.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.save(b"x")

        # 失败一次不能留下 prune 永远统计不到的 .tmp，否则反复失败会无限占盘。
        self.assertEqual(list(self.root.rglob("*.tmp")), [])
        self.assertEqual(self.bins(), [])

    def test_label_is_sanitized_and_cannot_escape_root(self) -> None:
        record = self.save(b"x", label="../../evil label")

        name = Path(record["path"]).name
        self.assertEqual(record["label"], "evil_label")
        self.assertNotIn("..", name)
        self.assertNotIn("/", name)
        self.assertNotIn("\\", name)
        self.assertEqual(Path(record["path"]).parent.as_posix(), "docs/docs.pages")
        self.assertEqual(evidence.load(record["path"]), b"x")

    def test_source_and_task_id_reject_path_escapes(self) -> None:
        bad_calls = (
            {"source": "../docs", "task_id": "docs.pages"},
            {"source": "docs/pages", "task_id": "docs.pages"},
            {"source": "docs", "task_id": ".."},
            {"source": "docs", "task_id": "../escape"},
            {"source": "docs", "task_id": "docs/pages"},
        )
        for kwargs in bad_calls:
            with self.subTest(**kwargs), self.assertRaises(ValueError):
                evidence.save(b"x", label="snap", ts="2026-12-01T00:00:00", **kwargs)

    def test_save_refuses_symlinked_task_directory(self) -> None:
        outside = Path(self._tmp.name) / "outside"
        outside.mkdir()
        link = self.root / "docs" / "docs.pages"
        link.parent.mkdir(parents=True)
        self.symlink(outside, link, directory=True)

        with self.assertRaises(ValueError):
            self.save(b"x")

        # 证据根内的符号链接不能被沿用，否则会写到根外且 load / prune 都看不到。
        self.assertEqual(list(outside.iterdir()), [])

    def test_save_refuses_symlinked_source_directory(self) -> None:
        outside = Path(self._tmp.name) / "outside-source"
        outside.mkdir()
        link = self.root / "docs"
        link.parent.mkdir(parents=True, exist_ok=True)
        self.symlink(outside, link, directory=True)

        with self.assertRaises(ValueError):
            self.save(b"x")

        # 连空目录都不能在根外建出来。
        self.assertEqual(list(outside.rglob("*")), [])

    # ------------------------------------------------------------ 读取越界

    def test_load_rejects_traversal_and_absolute_paths(self) -> None:
        outside = Path(self._tmp.name) / "outside.bin"
        outside.write_bytes(b"secret")
        record = self.save(b"inside")

        for bad in ("../outside.bin", "docs/../../outside.bin", "..", "."):
            with self.subTest(path=bad), self.assertRaises(ValueError):
                evidence.load(bad)
        with self.assertRaises(ValueError):
            evidence.load(str(outside))
        with self.assertRaises(ValueError):
            evidence.load(str(self.root / record["path"]))  # 根内的绝对路径也不行
        self.assertEqual(evidence.load(record["path"]), b"inside")

    def test_load_rejects_symlink_escape(self) -> None:
        outside = Path(self._tmp.name) / "outside.bin"
        outside.write_bytes(b"secret")
        link = self.root / "docs" / "docs.pages" / "leak.bin"
        link.parent.mkdir(parents=True, exist_ok=True)
        self.symlink(outside, link)

        with self.assertRaises(ValueError):
            evidence.load("docs/docs.pages/leak.bin")

    # ------------------------------------------------------------ 淘汰策略

    def test_prune_creates_missing_root(self) -> None:
        self.assertFalse(self.root.exists())

        result = evidence.prune()

        self.assertEqual(result, {"removed": 0, "kept": 0, "bytes": 0})
        self.assertTrue(self.root.is_dir())

    def test_prune_ignores_bins_outside_the_source_task_layout(self) -> None:
        legit = self.save(b"legit", ts="2026-12-01T00:00:00+08:00")
        future = 1893456000  # 2030-01-01，确保按时间排序时它会排在 legit 后面

        nested = self.root / "docs" / "docs.pages" / "archive" / "old.bin"
        nested.parent.mkdir(parents=True)
        nested.write_bytes(b"not-ours")
        os.utime(nested, (future, future))

        bad_names = self.root / "bad source" / "bad task" / "stray.bin"
        bad_names.parent.mkdir(parents=True)
        bad_names.write_bytes(b"not-ours")
        os.utime(bad_names, (future, future))

        result = evidence.prune(max_bytes=len(b"legit"))

        # 深度 != 3 / 名字不合法的 .bin 不是 save 写的布局：不参与淘汰、不占字节，
        # 更不能因为计入上限而把真正最新的 legit 挤掉。
        self.assertEqual(result, {"removed": 0, "kept": 1, "bytes": len(b"legit")})
        self.assertTrue((self.root / legit["path"]).exists())
        self.assertTrue(nested.exists())
        self.assertTrue(bad_names.exists())

    def test_prune_keeps_latest_30_versions_by_default(self) -> None:
        paths = []
        for index in range(31):
            record = self.save(
                f"v{index}".encode(),
                ts=f"2026-12-01T00:{index:02d}:00+08:00",
            )
            paths.append(record["path"])

        result = evidence.prune()

        self.assertEqual(result, {
            "removed": 1,
            "kept": 30,
            "bytes": sum(len(f"v{i}".encode()) for i in range(1, 31)),
        })
        oldest = self.root / paths[0]
        self.assertFalse(oldest.exists())
        self.assertFalse(oldest.with_suffix(".json").exists())
        for path in paths[1:]:
            self.assertTrue((self.root / path).exists())

    def test_prune_deletes_oldest_until_under_byte_limit(self) -> None:
        records = [
            self.save(bytes([65 + index]) * 100,
                      ts=f"2026-12-01T00:0{index}:00+08:00")
            for index in range(4)
        ]

        result = evidence.prune(max_bytes=250)

        self.assertEqual(result, {"removed": 2, "kept": 2, "bytes": 200})
        for record in records[:2]:
            blob = self.root / record["path"]
            self.assertFalse(blob.exists())
            self.assertFalse(blob.with_suffix(".json").exists())
        for record in records[2:]:
            self.assertTrue((self.root / record["path"]).exists())

    def test_prune_byte_limit_is_global_and_deletes_oldest_across_tasks(self) -> None:
        oldest = self.save(b"A" * 100, source="docs", task_id="docs.pages",
                           ts="2026-12-01T00:00:00+08:00")
        middle = self.save(b"B" * 100, source="chat", task_id="chat.page",
                           ts="2026-12-01T00:01:00+08:00")
        newest = self.save(b"C" * 100, source="platform", task_id="platform.page",
                           ts="2026-12-01T00:02:00+08:00")

        result = evidence.prune(max_bytes=150)

        # 上限是「全部证据总量」：每组各 100 字节，必须跨组从最旧删到不超。
        self.assertEqual(result, {"removed": 2, "kept": 1, "bytes": 100})
        self.assertFalse((self.root / oldest["path"]).exists())
        self.assertFalse((self.root / middle["path"]).exists())
        self.assertTrue((self.root / newest["path"]).exists())

    def test_prune_keeps_evidence_when_total_equals_max_bytes(self) -> None:
        first = self.save(b"A" * 100, ts="2026-12-01T00:00:00+08:00")
        second = self.save(b"B" * 100, ts="2026-12-01T00:01:00+08:00")

        result = evidence.prune(max_bytes=200)

        # 「超过 max_bytes」才淘汰；正好等于上限必须原样保留。
        self.assertEqual(result, {"removed": 0, "kept": 2, "bytes": 200})
        self.assertTrue((self.root / first["path"]).exists())
        self.assertTrue((self.root / second["path"]).exists())

    def test_prune_uses_configured_byte_limit_when_not_injected(self) -> None:
        records = [
            self.save(bytes([65 + index]) * 100,
                      ts=f"2026-12-01T00:0{index}:00+08:00")
            for index in range(4)
        ]
        with mock.patch.object(config, "EVIDENCE_MAX_BYTES", 250):
            result = evidence.prune()

        self.assertEqual(result, {"removed": 2, "kept": 2, "bytes": 200})
        self.assertFalse((self.root / records[0]["path"]).exists())
        self.assertFalse((self.root / records[1]["path"]).exists())
        self.assertTrue((self.root / records[2]["path"]).exists())
        self.assertTrue((self.root / records[3]["path"]).exists())

    def test_prune_uses_configured_keep_versions_when_not_injected(self) -> None:
        records = [
            self.save(f"v{index}".encode(), ts=f"2026-12-01T00:0{index}:00+08:00")
            for index in range(3)
        ]
        with mock.patch.object(config, "EVIDENCE_KEEP_VERSIONS", 2):
            result = evidence.prune()

        self.assertEqual(result, {"removed": 1, "kept": 2,
                                  "bytes": len(b"v1") + len(b"v2")})
        self.assertFalse((self.root / records[0]["path"]).exists())
        self.assertTrue((self.root / records[1]["path"]).exists())
        self.assertTrue((self.root / records[2]["path"]).exists())

    def test_keep_versions_is_per_source_and_task(self) -> None:
        # 两个任务同属 docs：只按 source 分组会多删 docs.home，必须按 (source, task) 分组。
        docs_pages_old = self.save(b"docs-pages-old", task_id="docs.pages",
                                   ts="2026-12-01T00:00:00+08:00")
        docs_pages_new = self.save(b"docs-pages-new", task_id="docs.pages",
                                   ts="2026-12-01T00:01:00+08:00")
        docs_home_old = self.save(b"docs-home-old", task_id="docs.home",
                                  ts="2026-12-01T00:02:00+08:00")
        docs_home_new = self.save(b"docs-home-new", task_id="docs.home",
                                  ts="2026-12-01T00:03:00+08:00")
        chat_old = self.save(b"chat-old", source="chat", task_id="chat.page",
                             ts="2026-12-01T00:00:00+08:00")
        chat_new = self.save(b"chat-new", source="chat", task_id="chat.page",
                             ts="2026-12-01T00:01:00+08:00")

        result = evidence.prune(keep_versions=1)

        self.assertEqual(result, {
            "removed": 3,
            "kept": 3,
            "bytes": (len(b"docs-pages-new") + len(b"docs-home-new")
                      + len(b"chat-new")),
        })
        for old in (docs_pages_old, docs_home_old, chat_old):
            self.assertFalse((self.root / old["path"]).exists())
        for new in (docs_pages_new, docs_home_new, chat_new):
            self.assertTrue((self.root / new["path"]).exists())

    def test_prune_treats_naive_timestamps_as_local_time(self) -> None:
        now_local = datetime.now().astimezone()
        if now_local.utcoffset() == timedelta(0):
            self.skipTest("本机时区就是 UTC，naive 与 UTC 等价，测不出差异")

        naive = self.save(b"naive", ts=(now_local - timedelta(hours=1)).replace(
            tzinfo=None).isoformat())
        aware = self.save(b"aware", ts=now_local.isoformat())

        # naive 10:00 在 +08 机器上是本地时间；若按 UTC 解释会显得比 aware 还新。
        evidence.prune(keep_versions=1)

        self.assertFalse((self.root / naive["path"]).exists())
        self.assertTrue((self.root / aware["path"]).exists())

    def test_prune_uses_logical_time_when_metadata_is_missing(self) -> None:
        old = self.save(b"old", ts="2020-01-01T00:00:00+08:00")
        new = self.save(b"new", ts="2026-12-01T00:00:00+08:00")
        (self.root / old["path"]).with_suffix(".json").unlink()

        result = evidence.prune(keep_versions=1)

        # 缺 sidecar 时回退 mtime；mtime 必须是逻辑创建时间，不能是「刚复制到本机」的 now。
        self.assertEqual(result, {"removed": 1, "kept": 1, "bytes": len(b"new")})
        self.assertFalse((self.root / old["path"]).exists())
        self.assertTrue((self.root / new["path"]).exists())

    def test_prune_keeps_newest_orphan_by_its_mtime(self) -> None:
        old = self.save(b"old", ts="2020-01-01T00:00:00+08:00")
        new = self.save(b"new", ts="2026-12-01T00:00:00+08:00")
        (self.root / new["path"]).with_suffix(".json").unlink()

        result = evidence.prune(keep_versions=1)

        # 缺 sidecar 的版本不一定最旧；mtime 兜底不能退化成 0，否则会删掉它、留下旧版本。
        self.assertEqual(result, {"removed": 1, "kept": 1, "bytes": len(b"new")})
        self.assertFalse((self.root / old["path"]).exists())
        self.assertTrue((self.root / new["path"]).exists())

    def test_prune_orders_by_created_at_not_write_order(self) -> None:
        newest = self.save(b"new", ts="2026-12-03T00:00:00+08:00")
        oldest = self.save(b"old", ts="2026-12-01T00:00:00+08:00")
        middle = self.save(b"mid", ts="2026-12-02T00:00:00+08:00")
        # 把 mtime 改成与 created_at 相反的顺序：只看 mtime 会删 newest、留 oldest。
        os.utime(self.root / newest["path"], (1_000_000_000, 1_000_000_000))
        os.utime(self.root / middle["path"], (1_100_000_000, 1_100_000_000))
        os.utime(self.root / oldest["path"], (1_200_000_000, 1_200_000_000))

        result = evidence.prune(keep_versions=2)

        self.assertEqual(result["removed"], 1)
        self.assertFalse((self.root / oldest["path"]).exists())
        self.assertTrue((self.root / middle["path"]).exists())
        self.assertTrue((self.root / newest["path"]).exists())

    def test_prune_never_deletes_root_or_files_outside_it(self) -> None:
        outside = Path(self._tmp.name) / "keep-me.txt"
        outside.write_text("outside", encoding="utf-8")
        self.save(b"one", ts="2026-12-01T00:00:00+08:00")
        self.save(b"two", ts="2026-12-01T00:01:00+08:00")

        result = evidence.prune(keep_versions=0, max_bytes=0)

        self.assertEqual(result, {"removed": 2, "kept": 0, "bytes": 0})
        self.assertTrue(self.root.is_dir())
        self.assertEqual(self.bins(), [])
        self.assertEqual(list(self.root.rglob("*.json")), [])
        self.assertTrue(outside.exists())

    def test_prune_does_not_follow_symlinks(self) -> None:
        outside_dir = Path(self._tmp.name) / "outside-dir"
        outside_dir.mkdir()
        outside_bin = outside_dir / "x.bin"
        outside_bin.write_bytes(b"outside")
        task_dir = self.root / "docs" / "docs.pages"
        task_dir.mkdir(parents=True)
        link_file = task_dir / "leak.bin"
        self.symlink(outside_bin, link_file)
        self.symlink(outside_dir, self.root / "docs" / "aliased", directory=True)

        result = evidence.prune(keep_versions=0, max_bytes=0)

        # 符号链接文件不当作版本；符号链接目录不进入。根外的真实文件不能被删。
        self.assertEqual(result, {"removed": 0, "kept": 0, "bytes": 0})
        self.assertTrue(link_file.is_symlink())
        self.assertEqual(outside_bin.read_bytes(), b"outside")

    def test_prune_is_idempotent(self) -> None:
        for index in range(3):
            self.save(f"v{index}".encode(), ts=f"2026-12-01T00:0{index}:00+08:00")

        first = evidence.prune(keep_versions=2)
        second = evidence.prune(keep_versions=2)

        self.assertEqual(first, {"removed": 1, "kept": 2,
                                 "bytes": len(b"v1") + len(b"v2")})
        self.assertEqual(second, {"removed": 0, "kept": 2,
                                  "bytes": len(b"v1") + len(b"v2")})


if __name__ == "__main__":
    unittest.main()
