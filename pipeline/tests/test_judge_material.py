"""判读材料层测试：证据版本目录 → agent 工作区的文件对。"""

from __future__ import annotations

import hashlib
import unittest

from pipeline import compare, evidence, evidence_gaps, judge_agent, judge_material
from pipeline.tests.support import cleanup, temp_dir

BASE = "2026-12-09T23-00-00"


class RelFromUrlTests(unittest.TestCase):
    """URL → 证据相对路径：必须和 compare 真正的落盘口径一字不差。

    2026-12-10 的事故：这里自己拼了一条不带 sha1(url)[:10] 前缀的路径，跟
    compare._asset_evidence_rel 写出来的永远对不上，dropped 的删除 / 改名配对
    成了死代码（测试用同一套错约定，所以一直是绿的）。
    """

    JS = "https://fe-static.deepseek.com/platform/static/3305.7a39fa1f28.js"

    def test_asset_paths_match_capture_layout(self) -> None:
        for url, kind, pattern in (
            (self.JS, "script", r"^platform\.page/assets/js/[0-9a-f]{10}-3305\."),
            ("https://fe-static.deepseek.com/platform/static/x.1.css", "style",
             r"^platform\.page/assets/css/[0-9a-f]{10}-x\.1\.css$"),
            ("https://fe-static.deepseek.com/platform/static/a.woff2", "font", "/assets/font/"),
            ("https://fe-static.deepseek.com/platform/static/a.png", "image", "/assets/image/"),
        ):
            with self.subTest(kind=kind):
                rel = judge_material.rel_from_url(url, "platform.page")
                self.assertEqual(rel, compare._asset_evidence_rel("platform.page", url, kind))
                self.assertRegex(rel, pattern)

    def test_non_assets_have_no_named_path(self) -> None:
        # 页面外壳靠同路径配对；单看 URL 分不清 pages/<哈希>.html 与 page.html。
        for url, task in (("https://platform.deepseek.com/", "platform.page"),
                          ("", "p"), ("https://x/y", ""), ("https://x/y.bin", "p")):
            with self.subTest(url=url, task=task):
                self.assertEqual(judge_material.rel_from_url(url, task), "")


class DroppedFromChangesTests(unittest.TestCase):
    OLD = "https://fe-static.deepseek.com/platform/static/old.js"
    REL = compare._asset_evidence_rel("platform.page", OLD, "script")

    def test_only_unreferenced_assets_count(self) -> None:
        changes = [
            {"page": self.OLD, "bullets": ["前端资源不再被页面引用"]},
            {"page": "https://fe-static.deepseek.com/platform/static/new.js",
             "bullets": ["新增前端资源"]},
        ]
        self.assertEqual(judge_material.dropped_from_changes(changes, "platform.page"),
                         [self.REL])

    def test_dropped_path_really_matches_evidence_key(self) -> None:
        """端到端：把 compare 落盘的那份文件放进旧版，dropped 必须能点到它。"""
        change = {"page": self.OLD, "bullets": ["前端资源不再被页面引用"]}
        dropped = judge_material.dropped_from_changes([change], "platform.page")
        pairs = judge_material.pair({self.REL: b"old"}, {}, dropped)
        self.assertEqual(pairs, [(self.REL, None, b"old", None)])

    def test_asset_urls_from_new_change_shape(self) -> None:
        """旧变化的 change.page 是页面地址，资源 URL 在 asset_urls。"""
        page = "https://platform.deepseek.com/"
        change = {"page": page, "asset_urls": [self.OLD],
                  "bullets": ["前端资源不再被页面引用"]}
        self.assertEqual(judge_material.dropped_from_changes([change], "platform.page"),
                         [self.REL])

    def test_dropped_uses_machine_signal_without_chinese_bullets(self) -> None:
        """材料层优先读机器信号，不再依赖展示层的中文文案。"""
        signals = [{"kind": "file_change", "action": "remove", "asset": self.OLD}]
        self.assertEqual(
            judge_material.dropped_from_changes([], "platform.page", signals), [self.REL])

    def test_ignores_non_dict_and_duplicates(self) -> None:
        change = {"page": self.OLD, "bullets": ["前端资源不再被页面引用"]}
        self.assertEqual(
            judge_material.dropped_from_changes([change, change, None, "x"], "platform.page"),
            [self.REL])


class RenamedFromChangesTests(unittest.TestCase):
    BASE = "https://fe-static.deepseek.com/platform/static/"
    TASK = "platform.page"

    def _rel(self, name: str) -> str:
        return compare.evidence_rel_for_url(self.TASK, self.BASE + name)

    def test_each_entry_uses_its_own_new_name(self) -> None:
        """一条事实带多组改名：每组配自己的新文件，不能全折成同一个 asset。"""
        signal = {"kind": "file_change", "action": "rename",
                  "asset": self.BASE + "index-bbbb.css",
                  "renamed": ["main-aaaa.js → main-bbbb.js",
                              "index-aaaa.css → index-bbbb.css"]}
        self.assertEqual(
            judge_material.renamed_from_changes([], self.TASK, [signal]),
            {self._rel("main-aaaa.js"): self._rel("main-bbbb.js"),
             self._rel("index-aaaa.css"): self._rel("index-bbbb.css")})

    def test_entries_without_arrow_are_skipped(self) -> None:
        """只写新名的条目没有旧地址可还原，宁可不配。"""
        signal = {"kind": "file_change", "action": "rename",
                  "asset": self.BASE + "only-new.js",
                  "renamed": ["only-new.js"]}
        self.assertEqual(
            judge_material.renamed_from_changes([], self.TASK, [signal]), {})


class PairTests(unittest.TestCase):
    def test_light_round_only_pairs_captured_files(self) -> None:
        # 轻量没重抓的 b.js 不是删除。
        for old, expected in (
            ({}, (None, "a.js", None, b"new")),
            ({"a.js": b"old"}, ("a.js", "a.js", b"old", b"new")),
            ({"a.js": b"old", "b.js": b"old"}, ("a.js", "a.js", b"old", b"new")),
        ):
            with self.subTest(paths=list(old)):
                self.assertEqual(judge_material.pair(old, {"a.js": b"new"}), [expected])

    def test_dropped_asset_pairs_as_rename(self) -> None:
        old = {"p/assets/js/5571.ab.js": b"x" * 100}
        new = {"p/assets/js/3305.cd.js": b"x" * 100}
        pairs = judge_material.pair(old, new, ["p/assets/js/5571.ab.js"])
        self.assertEqual(pairs,
                         [("p/assets/js/5571.ab.js", "p/assets/js/3305.cd.js",
                           b"x" * 100, b"x" * 100)])

    def test_dropped_asset_without_counterpart_is_deletion(self) -> None:
        pairs = judge_material.pair({"p/a.js": b"x"}, {}, ["p/a.js"])
        self.assertEqual(pairs, [("p/a.js", None, b"x", None)])

    def test_same_size_alone_never_proves_a_rename(self) -> None:
        for old, new, body in (("p/old.png", "p/new.png", b"x" * 100),
                               ("p/assets/js/old.1.js", "p/assets/js/new.2.js", b"y" * 100)):
            with self.subTest(path=new):
                pairs = judge_material.pair({old: b"x" * 100}, {new: body})
                self.assertEqual(pairs, [(None, new, None, body)])

    def test_identical_code_file_is_rename(self) -> None:
        """同目录同后缀、字节完全一致：这是真正的「同内容换文件名」。"""
        pairs = judge_material.pair({"p/assets/js/old.1.js": b"same"},
                                    {"p/assets/js/new.2.js": b"same"})
        self.assertEqual(pairs, [("p/assets/js/old.1.js", "p/assets/js/new.2.js",
                                  b"same", b"same")])

    def test_heuristic_rename_ties_follow_names_and_do_not_reuse_a_peer(self) -> None:
        # 插入顺序相反，等长候选仍按文件名；其他目录/大小写不同的后缀不可顶替。
        old = {"p/z.js": b"x", "p/a.js": b"x", "q/unused.js": b"x", "p/unused.JS": b"x"}
        new = {f"p/{n}.js": b"x" for n in (3, 2, 1)}
        pairs = judge_material.pair(old, new)
        self.assertEqual([(left, right) for left, right, *_ in pairs],
                         [("p/a.js", "p/1.js"), ("p/z.js", "p/2.js"), (None, "p/3.js")])
        pairs = judge_material.pair(old, new, dropped=["p/z.js", "p/a.js"])
        self.assertEqual([(left, right) for left, right, *_ in pairs],
                         [("p/z.js", "p/1.js"), ("p/a.js", "p/2.js"), (None, "p/3.js")])


class EvidenceCase(unittest.TestCase):
    """每个用例一个临时证据根目录；造版本、取材料都走这里。"""

    prefix = "judge-material-"

    def setUp(self) -> None:
        self.tmp = temp_dir(self.prefix)
        self.addCleanup(cleanup, self.tmp)
        evidence.configure(self.tmp)

    def _version(self, name: str, files: dict[str, bytes], *, pending: bool = False,
                 source: str = "platform") -> None:
        """在证据目录里造一版文件；pending=True 时写成未转正的轮次目录。"""
        base = self.tmp / "evidence" / source
        if pending:
            base = base / "pending"
        files_root = base / name / "files"
        for rel, payload in files.items():
            target = files_root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)

    def _material(self, round_name: str, changes=(), signals=(), *, base=BASE,
                  source: str = "platform", **extra) -> list:
        """按 refs 取材料；base=None 时连 base_version 键都不给（缺旧基线）。"""
        refs = {"source": source, "round": round_name, **extra}
        if base is not None:
            refs["base_version"] = base
        return judge_material.material_for_refs(refs, list(changes), list(signals))


class MaterialForRefsTests(EvidenceCase):
    def _write_manifest(self, name: str, body: bytes) -> None:
        """写一版证据根目录的 manifest.json（采集清单）。"""
        target = self.tmp / "evidence" / "platform" / name / "manifest.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)

    def test_reads_both_versions_and_pairs(self) -> None:
        self._version(BASE, {"platform.page/page.html": b"<html>old</html>"})
        self._version("2026-12-10T12-04-00",
                      {"platform.page/page.html": b"<html>new</html>"}, pending=True)
        self.assertEqual(self._material("2026-12-10T12-04-00"),
                         [("platform.page/page.html", "platform.page/page.html",
                           b"<html>old</html>", b"<html>new</html>")])

    def test_committed_round_is_also_readable(self) -> None:
        self._version(BASE, {"p/a.js": b"1"})
        self._version("2026-12-10T12-04-00", {"p/a.js": b"2"})
        self.assertEqual(self._material("2026-12-10T12-04-00"),
                         [("p/a.js", "p/a.js", b"1", b"2")])

    def test_missing_base_version_returns_empty(self) -> None:
        self._version("2026-12-10T12-04-00", {"p/a.js": b"2"}, pending=True)
        self.assertEqual(self._material("2026-12-10T12-04-00", base=None), [])

    def test_missing_round_dir_returns_empty(self) -> None:
        self.assertEqual(self._material("nope"), [])

    def test_binary_files_are_included(self) -> None:
        """二进制也必须进材料：否则图片 / 字体变化在材料层就被静默丢掉（回放 K7）。"""
        self._version(BASE, {"p/a.png": b"\x89PNG"})
        self._version("2026-12-10T12-04-00", {"p/a.png": b"\x89PNG2"}, pending=True)
        self.assertEqual(self._material("2026-12-10T12-04-00"),
                         [("p/a.png", "p/a.png", b"\x89PNG", b"\x89PNG2")])

    def test_old_view_includes_previous_pending_round(self) -> None:
        """旧版必须是「上一轮结束时的状态」：base + 中间轻量轮叠加，不能只看 latest。"""
        self._version(BASE, {"p/a.js": b"base"})
        self._version("2026-12-10T12-04-00", {"p/a.js": b"mid"}, pending=True)
        self._version("2026-12-10T14-09-00", {"p/a.js": b"new"}, pending=True)
        self.assertEqual(self._material("2026-12-10T14-09-00"),
                         [("p/a.js", "p/a.js", b"mid", b"new")])

    def test_old_view_pairs_renamed_chunk_from_previous_round(self) -> None:
        """改名 chunk 要配到上一轮的同名族文件，而不是更早版本里的旧 chunk。"""
        self._version(BASE, {"p/assets/js/5571.aa.js": b"x" * 100})
        self._version("2026-12-10T12-04-00", {"p/assets/js/3305.mid.js": b"x" * 105},
                      pending=True)
        self._version("2026-12-10T14-09-00", {"p/assets/js/3305.new.js": b"x" * 106},
                      pending=True)
        self.assertEqual(self._material("2026-12-10T14-09-00"),
                         [("p/assets/js/3305.mid.js", "p/assets/js/3305.new.js",
                           b"x" * 105, b"x" * 106)])

    def test_explicit_rename_fact_pairs_base_file(self) -> None:
        """变化事实写明「旧 → 新」时，即使旧文件来自更早的完整版本也要配对。"""
        old_url = "https://fe-static.deepseek.com/p/static/old.1.js"
        new_url = "https://fe-static.deepseek.com/p/static/new.2.js"
        old_rel = compare._asset_evidence_rel("platform.page", old_url, "script")
        new_rel = compare._asset_evidence_rel("platform.page", new_url, "script")
        self._version(BASE, {old_rel: b"x" * 100})
        self._version("2026-12-10T12-04-00", {new_rel: b"y" * 120}, pending=True)
        signals = [{"kind": "file_change", "action": "rename", "asset": new_url,
                    "renamed": ["old.1.js → new.2.js"]}]
        self.assertEqual(self._material("2026-12-10T12-04-00", [], signals),
                         [(old_rel, new_rel, b"x" * 100, b"y" * 120)])

    def test_collector_manifest_is_paired_for_promoted_round(self) -> None:
        """根级 manifest.json（采集清单）要作为一对材料送进判读。

        它是「这轮采到多少文件」的健康信号；缺了它索引永久写「采集清单：0 个文件」，
        而线上 2026-12-10 的真实工作区里确实没有这份文件。
        """
        self._version(BASE, {"p/a.js": b"old"})
        self._version("2026-12-10T23-00-00", {"p/a.js": b"new"})
        self._write_manifest(BASE, b'{"file_count": 1}')
        self._write_manifest("2026-12-10T23-00-00", b'{"file_count": 2}')
        self.assertIn(("manifest.json", "manifest.json", b'{"file_count": 1}',
                       b'{"file_count": 2}'), self._material("2026-12-10T23-00-00"))

    def test_collector_manifest_skipped_for_pending_round(self) -> None:
        """轻量轮的 pending 目录没有根级 manifest：不能硬配成单边，否则索引会把
        每一轮都写成「采集清单只有一侧（文件新增 / 消失）」。"""
        self._version(BASE, {"p/a.js": b"old"})
        self._version("2026-12-10T12-04-00", {"p/a.js": b"new"}, pending=True)
        self._write_manifest(BASE, b'{"file_count": 1}')
        pairs = self._material("2026-12-10T12-04-00")
        self.assertEqual([pair for pair in pairs if pair[0] == "manifest.json"], [])

    def test_full_round_preserves_unmatched_originals_across_storage_stages(self) -> None:
        self._version(BASE, {"p/removed.html": b"old", "p/page.html": b"before"})
        self._write_manifest(BASE, b"{}")
        at = "2026-12-10T23:00:00"
        staged = evidence.stage_candidate("platform", at, [("p/page.html", b"after")])
        refs = {"source": "platform", "round": staged["round"], "base_version": BASE,
                "task": "p", "files": staged["files"]}

        def check_originals():
            bundle = judge_material.bundle_for_refs(refs, [], [])
            self.assertTrue(bundle.full_versions)
            self.assertEqual(bundle.unpaired_old["p/removed.html"], b"old")
            self.assertIn(("p/page.html", "p/page.html", b"before", b"after"), bundle.pairs)

        with self.subTest(stage="candidate"):
            check_originals()
        refs["stage"] = "candidate"
        kept = evidence.finalize_source("platform", at, complete=False, keep_incomplete=True)
        self.assertEqual(kept["status"], "incomplete_kept")
        with self.subTest(stage="incomplete_kept"):
            check_originals()
        expected = {f["path"]: {"size": f["size"], "sha256": f["sha256"]}
                    for f in staged["files"]}
        result = evidence.finalize_source("platform", at, complete=False, expected_files=expected)
        self.assertEqual(result["status"], "observed")
        with self.subTest(stage="observed"):
            check_originals()
        refs["stage"] = "pending"
        self.assertFalse(judge_material.bundle_for_refs(refs, [], []).full_versions)

    def test_full_round_followed_by_pending_preserves_old_html(self) -> None:
        first, last = "2026-12-10T12-04-00", "2026-12-10T12-09-00"
        self._version(BASE, {"p/removed.html": b"old"})
        self._write_manifest(BASE, b"{}")
        self._version(first, {"p/page.html": b"first"})
        self._write_manifest(first, b"{}")
        self._version(last, {"p/page.html": b"last"}, pending=True)
        refs = {"source": "platform", "round": last, "rounds": [first, last],
                "stage": "pending", "base_version": BASE}
        bundle = judge_material.bundle_for_refs(refs, [], [])
        self.assertTrue(bundle.full_versions)
        self.assertEqual(bundle.unpaired_old, {"p/removed.html": b"old"})

    def test_candidate_round_is_readable(self) -> None:
        """全量轮候选目录 candidate-<round>/files 也要能被判读取到。"""
        self._version(BASE, {"p/a.js": b"old"})
        base = self.tmp / "evidence" / "platform" / "candidate-2026-12-10T23-00-00" / "files"
        (base / "p").mkdir(parents=True)
        (base / "p" / "a.js").write_bytes(b"new")
        self.assertEqual(self._material("2026-12-10T23-00-00"),
                         [("p/a.js", "p/a.js", b"old", b"new")])

    def test_task_filter_excludes_other_tasks_in_same_round(self) -> None:
        """同轮 harness.page / harness.release 共用 files/ 时不能互相串材料。"""
        self._version(BASE, {"harness.page/page.html": b"old-page",
                             "harness.release/release.json": b"old-release"},
                      source="harness")
        self._version("2026-12-10T12-04-00",
                      {"harness.page/page.html": b"new-page",
                       "harness.release/release.json": b"new-release"},
                      pending=True, source="harness")
        self.assertEqual(self._material("2026-12-10T12-04-00", source="harness",
                                        task="harness.page"),
                         [("harness.page/page.html", "harness.page/page.html",
                           b"old-page", b"new-page")])

    def test_gone_page_uses_old_page_evidence(self) -> None:
        """页面消失没有新文件，也要把旧页面 HTML 交给模型，而不是返回空材料。"""
        page = "https://platform.deepseek.com/gone"
        rel = "platform.page/" + compare._page_evidence_base(page) + ".html"
        self._version(BASE, {rel: b"old-page"})
        self.assertEqual(
            self._material("2026-12-10T12-04-00",
                           [{"page": page, "bullets": ["页面不再出现"]}],
                           task="platform.page"),
            [(rel, None, b"old-page", None)])

    def test_gone_page_signal_works_without_chinese_bullets(self) -> None:
        """gone_page 的机器信号同样能取到旧页面材料。"""
        page = "https://platform.deepseek.com/gone"
        rel = "platform.page/" + compare._page_evidence_base(page) + ".html"
        self._version(BASE, {rel: b"old-page"})
        self.assertEqual(
            self._material("2026-12-10T12-04-00", [],
                           [{"kind": "gone_page", "page": page}], task="platform.page"),
            [(rel, None, b"old-page", None)])


class StageNoneMaterialTests(EvidenceCase):
    """轻量轮不写新原件时，判读材料不能是空的（P0-1 卡死）。"""

    PAGE = "https://api-docs.deepseek.com/zh-cn/a/"

    def _write_manifest(self, name: str, body: bytes) -> None:
        target = self.tmp / "evidence" / "platform" / name / "manifest.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)

    def _refs(self, *, base: str = BASE) -> dict:
        return {"source": "docs", "round": "2026-12-25T12-00-00", "base_version": base,
                "stage": "none", "task": "docs.page", "files": []}

    def test_raw_only_page_gets_old_original_and_no_missing_gap(self) -> None:
        rel = "docs.page/" + compare._page_evidence_base(self.PAGE) + ".html"
        self._version(BASE, {rel: b"<html>old</html>"}, source="docs")
        signals = [{"kind": "raw_only_change", "field": "page", "page": self.PAGE,
                    "before_sha": "a" * 64, "after_sha": "b" * 64,
                    "detail": "页面 HTML 仅注释 / 属性顺序 / 空白变化"}]
        refs = self._refs()
        bundle = judge_material.bundle_for_refs(refs, [], signals)
        self.assertTrue(bundle)
        self.assertEqual(bundle.unpaired_old, {rel: b"<html>old</html>"})
        gap = evidence_gaps.describe(bundle, refs)
        self.assertEqual(gap["items"], [])
        self.assertFalse(evidence_gaps.waiting(gap))

    def test_raw_only_without_old_original_is_signal_only(self) -> None:
        signals = [{"kind": "raw_only_change", "field": "page", "page": self.PAGE,
                    "before_sha": "a" * 64, "after_sha": "b" * 64,
                    "detail": "页面 HTML 仅注释变化"}]
        refs = self._refs(base="")
        bundle = judge_material.bundle_for_refs(refs, [], signals)
        self.assertTrue(bundle)
        self.assertTrue(bundle.signal_only)
        gap = evidence_gaps.describe(bundle, refs)
        self.assertEqual(gap["items"], [])
        self.assertFalse(evidence_gaps.waiting(gap))
        empty_gap = evidence_gaps.describe(judge_material.MaterialBundle([], {}, {}, []), refs)
        self.assertTrue(evidence_gaps.recovered(empty_gap, gap))

    def test_empty_page_gets_old_original(self) -> None:
        rel = "docs.page/" + compare._page_evidence_base(self.PAGE) + ".html"
        self._version(BASE, {rel: b"<html>old</html>"}, source="docs")
        signals = [{"kind": "page_html", "page": self.PAGE, "parse_failed": True,
                    "detail": "抓到的页面是空响应"}]
        refs = self._refs()
        bundle = judge_material.bundle_for_refs(refs, [], signals)
        self.assertTrue(bundle)
        self.assertEqual(bundle.unpaired_old, {rel: b"<html>old</html>"})
        self.assertIn("parse_failed", " ".join(bundle.notes))

    def test_raw_only_asset_page_uses_page_html_old_original(self) -> None:
        page = "https://platform.deepseek.com/"
        self._version(BASE, {"platform.page/page.html": b"<html>old</html>"},
                      source="platform")
        signals = [{"kind": "raw_only_change", "page": page,
                    "before_sha": "a" * 64, "after_sha": "b" * 64,
                    "detail": "页面 HTML 仅注释变化"}]
        refs = {"source": "platform", "round": "2026-12-25T12-00-00",
                "base_version": BASE, "stage": "none", "task": "platform.page",
                "files": []}
        bundle = judge_material.bundle_for_refs(refs, [], signals)
        self.assertTrue(bundle)
        self.assertEqual(bundle.unpaired_old, {"platform.page/page.html": b"<html>old</html>"})

    def test_stage_none_missing_base_keeps_prior_files_as_reference(self) -> None:
        """R1-5：旧基线缺失时前序轮次原文只作参考，不能当成新增对。"""
        page = self.PAGE
        rel = "docs.page/" + compare._page_evidence_base(page) + ".html"
        self._version("2026-12-25T11-55-00", {rel: b"<html>prior</html>"},
                      pending=True, source="docs")
        signals = [{"kind": "page_html", "page": page, "parse_failed": True,
                    "detail": "抓到的页面是空响应"}]
        refs = {"source": "docs", "round": "2026-12-25T12-00-00",
                "rounds": ["2026-12-25T11-55-00", "2026-12-25T12-00-00"],
                "base_version": "", "stage": "none", "task": "docs.page", "files": []}
        bundle = judge_material.bundle_for_refs(refs, [], signals)
        self.assertFalse(any(old is None and new is not None for old, new, _, _ in bundle.pairs),
                         bundle.pairs)
        self.assertIn(rel, bundle.unpaired_old)
        self.assertTrue(any("基线版本缺失" in note for note in bundle.notes), bundle.notes)

    def test_mixed_round_keeps_old_original_for_signal_only_page(self) -> None:
        """M-4：同轮部分页面有新原件时，只有空页线索的页面仍要带上一版原文。"""
        page_a = "https://api-docs.deepseek.com/zh-cn/a/"
        page_b = "https://api-docs.deepseek.com/zh-cn/b/"
        rel_a = "docs.page/" + compare._page_evidence_base(page_a) + ".html"
        rel_b = "docs.page/" + compare._page_evidence_base(page_b) + ".html"
        self._version(BASE, {rel_a: b"<html>old-a</html>", rel_b: b"<html>old-b</html>"},
                      source="docs")
        r1 = "2026-12-25T12-00-00"
        self._version(r1, {rel_a: b"<html>new-a</html>"}, pending=True, source="docs")
        signals = [
            {"kind": "file_change", "action": "change", "asset": page_a, "path": "page.html",
             "page": page_a, "before_sha": hashlib.sha256(b"<html>old-a</html>").hexdigest(),
             "after_sha": hashlib.sha256(b"<html>new-a</html>").hexdigest()},
            {"kind": "page_html", "page": page_b, "parse_failed": True,
             "html_sha": hashlib.sha256(b"").hexdigest(), "detail": "抓到的页面是空响应"},
        ]
        refs = {"source": "docs", "round": r1, "base_version": BASE,
                "stage": "pending", "task": "docs.page", "files": []}
        bundle = judge_material.bundle_for_refs(refs, [], signals)
        self.assertEqual(bundle.unpaired_old.get(rel_b), b"<html>old-b</html>")
        self.assertIn(rel_b, bundle.old_files)
        self.assertTrue(any("只有变化线索" in note for note in bundle.notes), bundle.notes)

    def test_full_candidate_gone_page_not_written_twice(self) -> None:
        """R1-1：完整/候选轮 gone_page 的旧页面不能在配对区和未配对区各写一次。"""
        page = "https://platform.deepseek.com/gone"
        rel = "platform.page/" + compare._page_evidence_base(page) + ".html"
        self._version(BASE, {rel: b"<html>old-page</html>",
                             "platform.page/assets/js/x.js": b"old-js"})
        self._write_manifest(BASE, b'{"files": {}}')
        round_name = "2026-12-25T12-00-00"
        self._version(round_name, {"platform.page/assets/js/x.js": b"new-js"})
        self._write_manifest(round_name, b'{"files": {}}')
        signals = [{"kind": "gone_page", "page": page}]
        changes = [{"page": page, "bullets": ["页面不再出现"]}]
        refs = {"source": "platform", "round": round_name, "base_version": BASE,
                "stage": "version", "task": "platform.page", "files": []}
        bundle = judge_material.bundle_for_refs(refs, changes, signals)
        self.assertIn((rel, None, b"<html>old-page</html>", None), bundle.pairs)
        self.assertNotIn(rel, bundle.unpaired_old)
        dest = self.tmp / "ws-gone"
        judge_agent.build_workspace(dest, task_id="platform.page", source="platform",
                                    level=0, reasons=[], pairs=bundle)
        self.assertTrue((dest / "old" / rel).is_file())


class MultiRoundMaterialTests(EvidenceCase):
    """多轮合并事件的 new 视图必须是最终状态，不能残留前轮已删除的内容（P1-4）。"""

    def _write_manifest(self, name: str, body: bytes) -> None:
        target = self.tmp / "evidence" / "platform" / name / "manifest.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)

    def test_later_dropped_file_is_not_left_in_new_view(self) -> None:
        b_url = "https://fe-static.deepseek.com/p/static/b.js"
        b_rel = compare.evidence_rel_for_url("p", b_url)
        self._version(BASE, {"p/a.js": b"old-a", b_rel: b"old-b"})
        self._version("2026-12-25T12-00-00", {"p/a.js": b"mid-a", b_rel: b"mid-b"},
                      pending=True)
        self._version("2026-12-25T12-05-00", {"p/a.js": b"new-a"}, pending=True)
        signals = [{"kind": "file_change", "action": "remove", "asset": b_url,
                    "page": "https://platform.deepseek.com/"}]
        changes = [{"page": "https://platform.deepseek.com/", "asset_urls": [b_url],
                    "bullets": ["前端资源不再被页面引用"]}]
        refs = {"source": "platform", "round": "2026-12-25T12-05-00",
                "rounds": ["2026-12-25T12-00-00", "2026-12-25T12-05-00"],
                "base_version": BASE, "stage": "pending", "task": "p", "files": []}
        bundle = judge_material.bundle_for_refs(refs, changes, signals)
        self.assertIn(("p/a.js", "p/a.js", b"old-a", b"new-a"), bundle.pairs)
        self.assertIn((b_rel, None, b"old-b", None), bundle.pairs)
        self.assertNotIn(b_rel, bundle.new_files)

    def test_readded_file_after_drop_pairs_as_change(self) -> None:
        """R1-2/M-3：前轮删除、后轮加回的文件要按变化配对，不能写成删除。"""
        b_url = "https://fe-static.deepseek.com/p/static/b.js"
        b_rel = compare.evidence_rel_for_url("p", b_url)
        r1, r2 = "2026-12-25T12-00-00", "2026-12-25T12-05-00"
        self._version(BASE, {"p/a.js": b"old-a", b_rel: b"old-b"})
        self._version(r1, {"p/a.js": b"mid-a"}, pending=True)
        self._version(r2, {"p/a.js": b"new-a", b_rel: b"readded-b"}, pending=True)
        signals = [
            {"kind": "file_change", "action": "remove", "asset": b_url,
             "page": "https://platform.deepseek.com/", "path": "b.js",
             "detail": "前端资源不再被页面引用"},
            {"kind": "file_change", "action": "add", "asset": b_url,
             "page": "https://platform.deepseek.com/", "path": "b.js",
             "detail": "新增前端资源"},
        ]
        changes = [
            {"page": "https://platform.deepseek.com/", "asset_urls": [b_url],
             "bullets": ["前端资源不再被页面引用"]},
            {"page": "https://platform.deepseek.com/", "asset_urls": [b_url],
             "bullets": ["新增前端资源"]},
        ]
        refs = {"source": "platform", "round": r2, "rounds": [r1, r2],
                "base_version": BASE, "stage": "pending", "task": "p", "files": []}
        bundle = judge_material.bundle_for_refs(refs, changes, signals)
        self.assertIn((b_rel, b_rel, b"old-b", b"readded-b"), bundle.pairs)
        self.assertNotIn((b_rel, None, b"old-b", None), bundle.pairs)
        self.assertIn(b_rel, bundle.new_files)

    def test_candidate_round_keeps_prior_pending_only_files(self) -> None:
        """R7-4：候选快照不完整时不能把前序 pending 独有原件整份丢掉。"""
        r1, r2 = "2026-12-25T12-00-00", "2026-12-25T12-05-00"
        self._version(BASE, {"p/a.js": b"old-a", "p/b.js": b"old-b"})
        self._write_manifest(BASE, b'{"files": {}}')
        self._version(r1, {"p/a.js": b"mid-a", "p/c.js": b"mid-c"}, pending=True)
        cand = self.tmp / "evidence" / "platform" / ("candidate-" + r2) / "files"
        for rel, payload in {"p/a.js": b"full-a"}.items():
            target = cand / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
        (cand.parent / "manifest.json").write_text('{"files": {}}', encoding="utf-8")
        refs = {"source": "platform", "round": r2, "rounds": [r1, r2],
                "base_version": BASE, "stage": "candidate", "task": "p", "files": []}
        bundle = judge_material.bundle_for_refs(refs, [], [])
        self.assertIn("p/c.js", bundle.new_files)
        self.assertTrue("p/c.js" in bundle.unpaired_new
                        or any(new == "p/c.js" for _, new, _, _ in bundle.pairs))
        self.assertNotIn("p/c.js", bundle.unpaired_old)

    def test_readded_missing_original_keeps_old_reference(self) -> None:
        """P1-3：信号删了又加回但新原件缺失时，旧原文不能从材料里消失。"""
        b_url = "https://fe-static.deepseek.com/p/static/b.js"
        b_rel = compare.evidence_rel_for_url("p", b_url)
        r1, r2 = "2026-12-25T12-00-00", "2026-12-25T12-05-00"
        self._version(BASE, {"p/a.js": b"old-a", b_rel: b"old-b"})
        self._version(r1, {"p/a.js": b"mid-a"}, pending=True)
        self._version(r2, {"p/a.js": b"new-a"}, pending=True)
        signals = [
            {"kind": "file_change", "action": "remove", "asset": b_url,
             "page": "https://platform.deepseek.com/", "path": "b.js"},
            {"kind": "file_change", "action": "add", "asset": b_url,
             "page": "https://platform.deepseek.com/", "path": "b.js"},
        ]
        changes = [
            {"page": "https://platform.deepseek.com/", "asset_urls": [b_url],
             "bullets": ["前端资源不再被页面引用"]},
            {"page": "https://platform.deepseek.com/", "asset_urls": [b_url],
             "bullets": ["新增前端资源"]},
        ]
        refs = {"source": "platform", "round": r2, "rounds": [r1, r2],
                "base_version": BASE, "stage": "pending", "task": "p", "files": []}
        bundle = judge_material.bundle_for_refs(refs, changes, signals)
        self.assertNotIn((b_rel, None, b"old-b", None), bundle.pairs)
        self.assertEqual(bundle.unpaired_old.get(b_rel), b"old-b")
        self.assertTrue(any("没有加回原件" in note for note in bundle.notes), bundle.notes)

    def test_complete_round_resets_accumulated_new_view(self) -> None:
        self._version(BASE, {"p/a.js": b"old-a", "p/b.js": b"old-b"})
        self._version("2026-12-25T12-00-00", {"p/a.js": b"mid-a", "p/c.js": b"mid-c"},
                      pending=True)
        complete = "2026-12-25T23-00-00"
        self._version(complete, {"p/a.js": b"full-a"})
        self._write_manifest(complete, b'{"files": {}}')
        sha = hashlib.sha256(b"full-a").hexdigest()
        refs = {"source": "platform", "round": complete,
                "rounds": ["2026-12-25T12-00-00", complete],
                "base_version": BASE, "stage": "version", "task": "p",
                "files": [{"path": "p/a.js", "sha256": sha, "size": 6}]}
        bundle = judge_material.bundle_for_refs(refs, [], [])
        self.assertIn(("p/a.js", "p/a.js", b"old-a", b"full-a"), bundle.pairs)
        self.assertNotIn("p/c.js", bundle.new_files)
        self.assertFalse(any(item[1] == "p/c.js" for item in bundle.pairs))

    def test_gone_page_with_other_new_files_keeps_old_original(self) -> None:
        page = "https://platform.deepseek.com/gone"
        rel = "platform.page/" + compare._page_evidence_base(page) + ".html"
        self._version(BASE, {rel: b"old-page",
                             "platform.page/assets/js/x.js": b"old-js"})
        self._version("2026-12-25T12-00-00",
                      {"platform.page/assets/js/x.js": b"new-js"}, pending=True)
        signals = [{"kind": "gone_page", "page": page}]
        changes = [{"page": page, "bullets": ["页面不再出现"]}]
        refs = {"source": "platform", "round": "2026-12-25T12-00-00",
                "base_version": BASE, "stage": "pending", "task": "platform.page",
                "files": []}
        bundle = judge_material.bundle_for_refs(refs, changes, signals)
        self.assertIn((rel, None, b"old-page", None), bundle.pairs)

    def test_gone_page_missing_old_original_is_recorded(self) -> None:
        page = "https://platform.deepseek.com/gone"
        rel = "platform.page/" + compare._page_evidence_base(page) + ".html"
        self._version(BASE, {"platform.page/assets/js/x.js": b"old-js"})
        self._version("2026-12-25T12-00-00",
                      {"platform.page/assets/js/x.js": b"new-js"}, pending=True)
        signals = [{"kind": "gone_page", "page": page}]
        changes = [{"page": page, "bullets": ["页面不再出现"]}]
        refs = {"source": "platform", "round": "2026-12-25T12-00-00",
                "base_version": BASE, "stage": "pending", "task": "platform.page",
                "files": []}
        bundle = judge_material.bundle_for_refs(refs, changes, signals)
        self.assertIn(rel, bundle.missing_files)


class PendingRoundsTests(EvidenceCase):
    prefix = "judge-pending-"

    def test_window_excludes_base_and_current(self) -> None:
        for name in (BASE, "2026-12-10T12-04-00",
                     "2026-12-10T14-09-00", "2026-12-10T14-14-00"):
            self._version(name, {"p/a.js": b"x"}, pending=True)
        got = evidence.pending_rounds("platform", after=BASE, before="2026-12-10T14-09-00")
        self.assertEqual(got, ["2026-12-10T12-04-00"])

    def test_rounds_list_includes_all_merged_rounds(self) -> None:
        self._version(BASE, {"p/a.js": b"0", "p/b.js": b"0"})
        self._version("2026-12-10T14-09-00", {"p/a.js": b"1"}, pending=True)
        self._version("2026-12-10T14-14-00", {"p/b.js": b"2"}, pending=True)
        pairs = self._material("2026-12-10T14-14-00",
                               rounds=["2026-12-10T14-09-00", "2026-12-10T14-14-00"])
        self.assertEqual(sorted(pairs), [
            ("p/a.js", "p/a.js", b"0", b"1"),
            ("p/b.js", "p/b.js", b"0", b"2"),
        ])

class OldAssetBackfillTests(EvidenceCase):
    """2026-12-15：旧侧缺的 JS/CSS 按旧页面 JSON 里的旧地址补取并配成对照。"""

    TASK = "docs.pages"
    OLD_PAGE = "https://www.deepseek.com/zh/"
    NEW_PAGE = "https://www.deepseek.com/zh/"
    OLD_7110 = "https://www.deepseek.com/_next/static/chunks/7110-c9734a6020bbb507.js"
    NEW_7110 = "https://www.deepseek.com/_next/static/chunks/7110-5abe062a4da288cb.js"
    OLD_3306 = "https://www.deepseek.com/_next/static/chunks/3306-341c7454e2b2fb32.js"
    NEW_3306 = "https://www.deepseek.com/_next/static/chunks/3306-a84a9ff7a0852642.js"
    PAGE_REL = "docs.pages/pages/a9bc2937.json"

    def _rel(self, url: str) -> str:
        return compare.evidence_rel_for_url(self.TASK, url)

    def _page(self, url: str, refs: list[str]) -> bytes:
        import json
        return json.dumps({"url": url, "ref_urls": refs}, ensure_ascii=False).encode("utf-8")

    def _old_new(self):
        old = {self.PAGE_REL: self._page(self.OLD_PAGE, [self.OLD_7110, self.OLD_3306])}
        new = {
            self.PAGE_REL: self._page(self.NEW_PAGE, [self.NEW_7110, self.NEW_3306]),
            self._rel(self.NEW_7110): b"new-7110",
            self._rel(self.NEW_3306): b"new-3306",
        }
        return old, new

    def test_plan_matches_old_chunks_by_logical_path(self) -> None:
        old, new = self._old_new()
        plan = judge_material.plan_old_asset_backfill(old, new, self.TASK)
        got = {item["new_rel"]: (item["old_rel"], item["old_url"], item["needs_fetch"])
               for item in plan}
        self.assertEqual(got, {
            self._rel(self.NEW_7110): (self._rel(self.OLD_7110), self.OLD_7110, True),
            self._rel(self.NEW_3306): (self._rel(self.OLD_3306), self.OLD_3306, True),
        })

    def test_plan_ignores_unrelated_and_non_code_refs(self) -> None:
        old = {self.PAGE_REL: self._page(self.OLD_PAGE, [
            "https://www.deepseek.com/_next/static/chunks/legacy-1111111111111111.js",
            "https://www.deepseek.com/_next/static/css/site-2222222222222222.css",
            "https://www.deepseek.com/logo.png",
        ])}
        new = {
            self.PAGE_REL: self._page(self.NEW_PAGE, [
                self.NEW_7110,
                "https://www.deepseek.com/_next/static/chunks/other-3333333333333333.js",
                "https://www.deepseek.com/logo-44444444.png",
            ]),
            self._rel(self.NEW_7110): b"new-7110",
            self._rel("https://www.deepseek.com/_next/static/chunks/other-3333333333333333.js"): b"other",
            self._rel("https://www.deepseek.com/logo-44444444.png"): b"png",
        }
        plan = judge_material.plan_old_asset_backfill(old, new, self.TASK)
        # 7110、other 在旧页面里都没有同逻辑路径；旧页面独有的 legacy / css / 图片不补。
        self.assertEqual(plan, [])

    def test_existing_old_asset_is_paired_without_fetch(self) -> None:
        old_rel = self._rel(self.OLD_7110)
        new_rel = self._rel(self.NEW_7110)
        old_page = self._page(self.OLD_PAGE, [self.OLD_7110])
        new_page = self._page(self.NEW_PAGE, [self.NEW_7110])
        self._version(BASE, {self.PAGE_REL: old_page, old_rel: b"old-7110"},
                      source="docs")
        self._version("2026-12-14T20-44-00", {self.PAGE_REL: new_page, new_rel: b"new-7110"},
                      pending=True, source="docs")
        pairs = self._material("2026-12-14T20-44-00", source="docs", task=self.TASK)
        self.assertIn((old_rel, new_rel, b"old-7110", b"new-7110"), pairs)

    def test_disallowed_old_host_is_not_fetched_and_reason_is_noted(self) -> None:
        old_7110 = "https://evil.example/_next/static/chunks/7110-c9734a6020bbb507.js"
        old = {self.PAGE_REL: self._page(self.OLD_PAGE, [old_7110])}
        new = {
            self.PAGE_REL: self._page(self.NEW_PAGE, [self.NEW_7110]),
            self._rel(self.NEW_7110): b"new-7110",
        }
        notes: list[str] = []
        result, mapping = judge_material.backfill_old_assets(
            old, new, task=self.TASK, notes_out=notes)
        self.assertEqual(mapping, {})
        self.assertEqual(result, old)
        self.assertTrue(any("旧侧资源补取失败" in note for note in notes), notes)

    def test_material_for_refs_surfaces_backfill_failure_notes(self) -> None:
        old_7110 = "https://evil.example/_next/static/chunks/7110-c9734a6020bbb507.js"
        old_page = self._page(self.OLD_PAGE, [old_7110])
        new_page = self._page(self.NEW_PAGE, [self.NEW_7110])
        new_rel = self._rel(self.NEW_7110)
        self._version(BASE, {self.PAGE_REL: old_page}, source="docs")
        self._version("2026-12-14T20-44-00", {self.PAGE_REL: new_page, new_rel: b"new-7110"},
                      pending=True, source="docs")
        notes: list[str] = []
        pairs = judge_material.material_for_refs(
            {"source": "docs", "round": "2026-12-14T20-44-00", "base_version": BASE,
             "task": self.TASK}, notes_out=notes)
        self.assertIn((None, new_rel, None, b"new-7110"), pairs)
        self.assertTrue(any("旧侧资源补取失败" in note for note in notes), notes)


if __name__ == "__main__":
    unittest.main()
