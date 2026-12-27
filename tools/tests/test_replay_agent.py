"""tools/replay_agent.py 的取件与配对。

2026-12-10 补这一组是因为该文件从未被执行过；回放取件走生产材料层
（_material_pair），这里直接用临时证据目录跑「旧版叠加 pending、新版只取当前轮」。
"""

from __future__ import annotations

import inspect
import json
import subprocess
import sys
import time
import unittest
from unittest import mock

import tools.replay_agent as replay_agent
from pipeline import evidence, judge, judge_agent, judge_material, replay_retention, run
from tools import replay_batch
from tools.tests.support import cleanup, temp_dir


class MaterialPairTests(unittest.TestCase):
    """回放必须走生产材料层，不能拿两个版本目录整版对比。

    旧版是「完整版本 + 中间 pending 轮次叠加」，新版是当前轮；旧版有、新版没有
    的文件是「本轮没抓」，不是删除。以前直接整版对比会造出成百上千条假删除。
    """

    def setUp(self) -> None:
        self.root = temp_dir("replay-material-")
        self.addCleanup(cleanup, self.root)
        self.old_root = evidence.ROOT
        self.addCleanup(setattr, evidence, "ROOT", self.old_root)
        self.data = self.root / "data"
        self.start = "2026-01-01T00-00-00"
        self.mid = "2026-01-02T00-00-00"
        self.end = "2026-01-03T00-00-00"
        self.later = "2026-01-04T00-00-00"

    def _write(self, version: str, files: dict[str, bytes], pending: bool = False) -> None:
        base = self.data / "evidence" / "platform"
        if pending:
            base = base / "pending"
        root = base / version / "files"
        root.mkdir(parents=True, exist_ok=True)
        for name, body in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)

    def test_single_and_batch_build_only_are_managed_and_originals_survive(self) -> None:
        rel = "platform.page/page.html"
        self._write(self.start, {rel: b"old"})
        self._write(self.end, {rel: b"new"})
        for version in (self.start, self.end):
            manifest = self.data / "evidence" / "platform" / version / "manifest.json"
            manifest.write_text(json.dumps({"version": version}), encoding="utf-8")
        out = self.root / "managed"
        for module, args in (
            ("tools.replay_agent", ["--build", "--target", "platform",
                                    "--from", self.start, "--to", self.end]),
            ("tools.replay_batch", ["--targets", "platform"]),
        ):
            subprocess.run([sys.executable, "-B", "-m", module, "--out", str(out),
                            "--data-dir", str(self.data), *args], check=True, capture_output=True)
        workspaces = [p.parent for p in out.glob("*/metadata.json")]
        self.assertEqual(len(workspaces), 2)
        for filename in ("manifest.diff", "full.diff"):
            first, second = [(work / filename).read_bytes() for work in workspaces]
            self.assertTrue(first)
            self.assertEqual(first, second)
        later = time.time() + 86401
        result = replay_retention.prune(out, now=later, dry_run=False)
        self.assertEqual(result["removed"], 2)
        self.assertEqual(len(list((out / replay_retention.INDEX).glob("*.json"))), 2)
        self.assertTrue((out / "summary.json").is_file())
        for name, value in ((self.start, b"old"), (self.end, b"new")):
            self.assertEqual((self.data / "evidence/platform" / name / "files" / rel).read_bytes(), value)

    def test_single_cli_reads_pending_and_candidate_without_false_missing(self) -> None:
        rel = "platform.page/page.html"
        seen_only_before = "platform.page/untouched.js"
        self._write(self.start, {rel: b"before", seen_only_before: b"untouched"})
        older = self.data / "evidence" / "platform" / self.start
        (older / "manifest.json").write_text('{"complete":true}', encoding="utf-8")
        for stamp, dirname, pending, text in (
            (self.end, self.end, True, "new from pending"),
            (self.later, "candidate-" + self.later, False, "new from candidate"),
        ):
            with self.subTest(directory=dirname):
                self._write(dirname, {rel: text.encode()}, pending=pending)
                out = self.root / ("pending" if pending else "candidate")
                subprocess.run(
                    [sys.executable, "-B", "-m", "tools.replay_agent", "--build",
                     "--target", "platform", "--from", self.start, "--to", stamp,
                     "--data-dir", str(self.data), "--out", str(out)],
                    check=True, capture_output=True)
                work = next(out.glob("*/metadata.json")).parent
                facts, _ = replay_agent.load_replay_context(work)
                self.assertEqual(facts["pairs"], 1)
                self.assertEqual(facts["new_side_missing"], 0)
                self.assertEqual(facts["old_side_missing"], 0)
                self.assertFalse((work / "manifest.diff").is_file())
                self.assertNotIn("采集清单只有一侧", (work / "index.md").read_text(encoding="utf-8"))
                diff = (work / "full.diff").read_text(encoding="utf-8")
                self.assertIn("+" + text, diff)
                self.assertNotIn(seen_only_before, diff)

    def test_timing_starts_before_pairing_and_build(self) -> None:
        group = {"target": "platform", "old": self.start, "new": self.end}
        now = [10.0]

        def build(*args, **kwargs):
            now[0] += 3.5
            return {"files": []}

        with mock.patch.object(replay_batch, "time") as clock, mock.patch.object(
                replay_agent, "build_replay", side_effect=build):
            clock.monotonic.side_effect = lambda: now[0]
            row = replay_batch.build_group(group, self.root, self.data)
        self.assertEqual(row["build_seconds"], 3.5)

    def test_replay_output_never_writes_to_originals(self) -> None:
        self._write(self.start, {"a.js": b"original"})
        originals = self.data / "evidence"
        with mock.patch.object(replay_retention, "maintain") as prune:
            for path in (originals, originals / "nested", self.data):
                with self.assertRaises(ValueError):
                    replay_agent.prepare_output(path, self.data)
            prune.assert_not_called()
        self.assertFalse((originals / "nested").exists())

    def test_old_view_stacks_pending_rounds_and_ignores_old_only_files(self) -> None:
        self._write(self.start, {"a.js": b"base-a", "stale.js": b"old"})
        self._write(self.mid, {"a.js": b"mid-a", "b.js": b"mid-b"}, pending=True)
        self._write(self.end, {"a.js": b"new-a"}, pending=True)
        pairs = replay_agent._material_pair(self.data, "platform", self.start, self.end)
        by_name = {(old, new): (old_bytes, new_bytes) for old, new, old_bytes, new_bytes in pairs}
        self.assertEqual(by_name[("a.js", "a.js")], (b"mid-a", b"new-a"))
        # 旧版还有 stale.js / b.js，但新版本轮没抓它们：不是删除，不能进材料。
        self.assertNotIn(("stale.js", None), by_name)
        self.assertNotIn(("b.js", None), by_name)

    def test_pending_rounds_after_end_do_not_leak(self) -> None:
        self._write(self.start, {"a.js": b"base-a"})
        self._write(self.end, {"a.js": b"new-a"}, pending=True)
        self._write(self.later, {"a.js": b"later-a"}, pending=True)
        pairs = replay_agent._material_pair(self.data, "platform", self.start, self.end)
        self.assertEqual(pairs, [("a.js", "a.js", b"base-a", b"new-a")])

    def test_unmatched_originals_survive_live_and_batch_without_false_deletions(self) -> None:
        for version, filename, body in ((self.start, "prior.txt", b"original text"),
                                        (self.end, "next.txt", b"different text")):
            self._write(version, {"platform.page/" + filename: body})
            folder = self.data / "evidence" / "platform" / version
            (folder / "manifest.json").write_text('{"complete":true}', encoding="utf-8")
        group = {"target": "platform", "old": self.start, "new": self.end}
        batch = self.root / "batch"
        replay_batch.build_group(group, batch, self.data)
        refs = {"task": "platform.page", "source": "platform", "stage": "candidate",
                "round": self.end, "base_version": self.start}
        pairs, hints = run._agent_material_for_event({"evidence_json": json.dumps(refs)})
        live = self.root / "live"
        judge_agent.build_workspace(live, task_id=refs["task"], source=refs["source"],
                                    level=0, pairs=pairs, reasons=hints)
        card = judge_agent.render_task_card(
            refs["task"], refs["source"], hints, workdir=live,
            facts=judge._round_facts({"complete": True}, pairs))
        self.assertIn("unpaired.txt", card)
        self.assertNotIn("没有可核对的官网原文", card)
        for work in (live, batch):
            self.assertNotIn("逐字未变", (work / "index.md").read_text(encoding="utf-8"))
            self.assertNotIn("original text", (work / "full.diff").read_text(encoding="utf-8"))
            self.assertIn("未配对", (work / "full.diff").read_text(encoding="utf-8"))
            names = (work / "unpaired.txt").read_text(encoding="utf-8").splitlines()
            self.assertEqual(names, ["old/platform.page/prior.txt", "new/platform.page/next.txt"])
            result = subprocess.run(
                [sys.executable, "-B", "tools/q.py", "range", names[0] + ":1-1"],
                cwd=work, capture_output=True, check=True)
            self.assertIn(b"original text", result.stdout)
            for command in ("stat", "digest"):
                output = subprocess.check_output(
                    [sys.executable, "-B", "-X", "utf8", "tools/q.py", command],
                    cwd=work, encoding="utf-8")
                self.assertIn("2 份原文未配对", output)
                self.assertNotIn("整文件删除 1 个", output)
                self.assertNotIn("整文件新增 1 个", output)

    def test_replay_task_card_preserves_known_facts_without_claiming_capture_status(self) -> None:
        for version, filename, body in ((self.start, "prior.txt", b"original text"),
                                        (self.end, "next.txt", b"different text")):
            self._write(version, {"platform.page/" + filename: body})
            folder = self.data / "evidence" / "platform" / version
            (folder / "manifest.json").write_text('{"complete":true}', encoding="utf-8")
        group = {"tag": "01-test", "target": "platform", "old": self.start, "new": self.end}
        batch = self.root / "batch-facts"
        replay_batch.build_group(group, batch, self.data)

        facts, reasons = replay_agent.load_replay_context(batch)
        self.assertIsNotNone(facts)
        self.assertEqual(facts["collection_complete"], "unknown")
        self.assertNotIn("complete", facts)
        self.assertEqual(facts["pairs"], 0)
        self.assertEqual(facts["old_side_missing"], 0)
        self.assertEqual(facts["new_side_missing"], 0)
        self.assertEqual(facts["unpaired"], 2)
        self.assertTrue(reasons[1:])

        prompt = judge_agent.render_task_card(
            "platform.page", "platform",
            reasons,
            workdir=batch, facts=facts)
        self.assertIn("原始采集完整性：未知", prompt)
        self.assertNotIn("本轮比对：完整", prompt)
        self.assertNotIn("本轮比对：**不完整**", prompt)
        self.assertIn("另有 2 份原文未配对", prompt)
        self.assertIn("变化线索：回放 " + self.start + " → " + self.end, prompt)
        for note in reasons[1:]:
            self.assertEqual(prompt.count(note), 1)

    def test_replay_task_card_reports_both_missing_sides_and_bundle_notes(self) -> None:
        notes = [f"缺侧备注{index}" for index in range(7)]
        bundle = judge_material.MaterialBundle(
            pairs=[
                ("old.txt", None, b"old", None),
                (None, "new.txt", None, b"new"),
            ],
            unpaired_old={},
            unpaired_new={},
            notes=notes,
            full_versions=False,
        )
        facts = replay_agent.material_facts(bundle)
        self.assertEqual(facts["collection_complete"], "unknown")
        self.assertNotIn("complete", facts)
        self.assertEqual(facts["pairs"], 2)
        self.assertEqual(facts["old_side_missing"], 1)
        self.assertEqual(facts["new_side_missing"], 1)
        self.assertEqual(facts["notes"], [])
        work = self.root / "facts-card"
        work.mkdir()
        prompt = judge_agent.render_task_card(
            "chat.page", "chat", ["回放线索", *bundle.notes], workdir=work, facts=facts)
        self.assertIn(
            "材料配对：2 对；只有新版没有旧版 1 对；只有旧版没有新版 1 对", prompt)
        for note in notes:
            self.assertEqual(prompt.count(note), 1)
        self.assertIn("原始采集完整性：未知", prompt)

    def test_stat_uses_the_same_rename_pairs_as_the_workspace(self) -> None:
        work = self.root / "renamed"
        judge_agent.build_workspace(
            work, task_id="chat.page", source="chat", level=0, reasons=[],
            pairs=[("chat.page/old.txt", "chat.page/new.txt", b"before", b"after")])
        output = subprocess.check_output(
            [sys.executable, "-B", "-X", "utf8", "tools/q.py", "stat"],
            cwd=work, encoding="utf-8")
        self.assertIn("改名配对 1 个", output)
        self.assertNotIn("整文件新增 1 个", output)
        self.assertNotIn("整文件删除 1 个", output)


class ReplayModelIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("replay-model-")
        self.addCleanup(cleanup, self.root)
        self.group = {
            "target": "platform",
            "old": "2026-01-01T00-00-00",
            "new": "2026-01-02T00-00-00",
        }

    def test_all_entrypoints_share_replay_default_model(self) -> None:
        from tools.judge_eval import runner
        from tools.judge_eval.__main__ import _parser

        self.assertEqual(replay_agent.REPLAY_MODEL, "gateway-model")
        self.assertEqual(replay_batch.REPLAY_MODEL, replay_agent.REPLAY_MODEL)
        self.assertEqual(runner.DEFAULT_MODEL, replay_agent.REPLAY_MODEL)
        self.assertEqual(
            _parser().parse_args(["run", "--all"]).model, replay_agent.REPLAY_MODEL)
        self.assertEqual(
            inspect.signature(replay_agent.run_replay).parameters["model"].default,
            replay_agent.REPLAY_MODEL)
        self.assertEqual(
            inspect.signature(replay_batch.run_group).parameters["model"].default,
            replay_agent.REPLAY_MODEL)

    def test_real_run_pi_rejects_before_launch(self) -> None:
        for label, extra in (("omitted", {}), ("none", {"model": None})):
            with self.subTest(model=label):
                existing = self.root / ("existing-answer-" + label)
                existing.mkdir()
                (existing / judge_agent.ANSWER_NAME).write_text("{}", encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "工作区已有前次判读结果"):
                    replay_agent.run_replay(
                        self.group, existing, unit="replay-" + label,
                        timeout=0.0, **extra)

        missing = self.root / "missing-extension"
        missing.mkdir()
        with self.assertRaisesRegex(RuntimeError, "判读超时扩展缺失"):
            replay_agent.run_replay(
                self.group, missing, unit="replay-missing-extension", timeout=0.0,
                bash_timeout_extension=self.root / "missing.mjs")

    def test_single_command_identifies_the_model_and_build_only_option(self) -> None:
        help_text = subprocess.check_output(
            [sys.executable, "-B", "-X", "utf8", replay_agent.__file__, "--help"],
            encoding="utf-8")
        self.assertIn(replay_agent.REPLAY_MODEL, help_text)
        self.assertIn("--build", help_text)


if __name__ == "__main__":
    unittest.main()
