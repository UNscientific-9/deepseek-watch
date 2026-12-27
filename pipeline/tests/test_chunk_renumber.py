"""换编号 chunk 的配对口径与变化事实（2026-12-09 建，2026-12-10 改口径）。

保护三件事：

  1. 配对只剩一条路——去掉内容哈希后词干相同、且新旧两侧都唯一。平台 / 控制台
     每次构建都会把改动过的 chunk 重新编号（7767 → 3995），文件名和去哈希词干
     都变了，**配不上对就报「新增 + 移除」**，绝不猜（配错会把真删除压成噪音）；
  2. 配不上对时宁可漏报：同词干多候选、名字完全不同的主脚本，都按增删报，
     不报改名；
  3. 比对结果只落成事实（file_change）：改名是 action=rename（带 renamed /
     renamed_count / rebuild），改名且内容也变了是 action=change（带前后哈希，
     path 保留「旧名 → 新名」）。2026-12-10 起不再有「语义线索」这一层，
     _renumbered_chunk_pair / _attach_semantic 都已下线。
"""

from __future__ import annotations

import unittest
from unittest import mock

from pipeline import compare, config, fetch as fetchmod, normalize
from pipeline.tests.test_compare import FakeConn

OLD_URL = "https://fe-static.deepseek.com/platform/static/7767.ab3cd6dc8d.js"
NEW_URL = "https://fe-static.deepseek.com/platform/static/3995.a7cdce206c.js"

PAGE_BODY = b"<html><body><p>page</p></body></html>"
PAGE_SHA, PAGE_NORM = normalize.dual_sha(PAGE_BODY)
SAME_BODY = b'var a=1;t("x");'
SAME_SHA = normalize.dual_sha(SAME_BODY)[0]
DIFF_BODY = b'var a=1;t("y");'

OLD_CHUNK = "https://x/static/chunk.aaaaaaaa.js"
NEW_CHUNK = "https://x/static/chunk.bbbbbbbb.js"
OTHER_CHUNK = "https://x/static/chunk.cccccccc.js"


def chunk(url: str, size: int, sha: str) -> dict:
    """基线里的一个 chunk 条目（role=chunk 才走镜像清单那一路）。"""
    return {"url": url, "kind": "js", "role": "chunk", "sha": sha, "size": size}


def ref(url: str, size: int = 1000) -> dict:
    """本轮要核对的一个资源引用。"""
    return {"url": url, "kind": "js", "role": "chunk", "size": size}


def prev_chunk() -> dict:
    """基线里只有一条同词干 chunk：改名配对的唯一候选。"""
    return {OLD_CHUNK: chunk(OLD_CHUNK, 1000, SAME_SHA)}


def pool_facts(previous: dict, refs: list, bodies: list) -> list[dict]:
    """跑一遍比对池 + 事实层，返回本轮产出的变化事实。

    直接喂 _compare_asset_pool：换编号 chunk 的配对就发生在这一层，不再有单独的
    _renumbered_chunk_pair 可测。entry 给一份「页面外壳没变」的基线，这样事实里
    只剩资源类变化，断言不会被页面自身的哈希牵动。
    """
    task = config.task("chat.page")
    task["mirror"] = False
    entry = {"html_sha": PAGE_SHA, "html_sha_norm": PAGE_NORM}
    outcome = compare.Outcome(task_id="chunk.renumber", source="chat", cycle_at="now")
    order = list(bodies)

    def fake_fetch(url, **kwargs):
        if not order:
            raise AssertionError("没有更多假响应了：" + url)
        item = order.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    # 前端文件是并发预取的（fetch.fetch_many）：假响应按顺序返回，必须固定单线程，
    # 否则「哪个响应给哪个文件」会随线程调度变。
    with mock.patch.object(fetchmod, "FETCH_WORKERS", 1), \
            mock.patch.object(fetchmod, "fetch", side_effect=fake_fetch), \
            mock.patch.object(fetchmod, "fetch_with_retry", side_effect=fake_fetch):
        (current, changed, added, rebuilt, raw_only, _pending, failed,
         _failed_urls) = compare._compare_asset_pool(
            task, entry, outcome, served_304=False, full=False,
            mirror=compare._MirrorPrefetch(), assets=list(refs), static_assets=[],
            previous_assets=dict(previous), known_optional_missing=set(),
            optional_missing_now=set())
    facts, _status, _sha, _norm = compare._asset_content_signals(
        "https://chat.deepseek.com/", entry, FakeConn(body=PAGE_BODY),
        served_304=False, previous_assets=previous, current_assets=current,
        changed_assets=changed, added_assets=added, rebuilt_pairs=rebuilt,
        raw_only_assets=raw_only, failed=failed, assets_truncated=False,
        skeleton_sha="")
    return facts


def by_action(facts: list, action: str) -> list[dict]:
    return [fact for fact in facts
            if fact.get("kind") == "file_change" and fact.get("action") == action]


class RenumberedChunkPairTests(unittest.TestCase):
    """换编号 / 改名 chunk：配对成改名事实，配不上就报增删，绝不猜。"""

    def test_same_stem_chunk_rename_is_one_verified_rename_fact(self):
        """同词干两边都唯一、内容逐字节一致 -> 一条纯重建改名事实。"""
        facts = pool_facts(prev_chunk(), [ref(NEW_CHUNK)], [FakeConn(body=SAME_BODY)])
        renames = by_action(facts, "rename")
        self.assertEqual(len(renames), 1, facts)
        self.assertEqual(renames[0]["asset"], NEW_CHUNK)
        self.assertEqual(renames[0]["renamed"],
                         ["chunk.aaaaaaaa.js → chunk.bbbbbbbb.js"])
        self.assertEqual(renames[0]["renamed_count"], 1)
        self.assertTrue(renames[0]["rebuild"], "内容逐字节一致才算纯重建")
        self.assertEqual((by_action(facts, "add"), by_action(facts, "remove")),
                         ([], []), "配对过的地址不能再报成新增 / 移除")

    def test_unpairable_chunks_are_reported_as_add_and_remove(self):
        """配不上对就不配对：报「一增一删」，绝不猜两个文件是同一个包。"""
        for name, previous, refs, adds, removes, note in (
                # 换编号（词干也变了）配不上对：宁可报「一增一删」，也不猜是同一个包。
                ("test_renumbered_chunk_is_reported_as_add_and_remove_not_rename",
                 {OLD_URL: chunk(OLD_URL, 1_197_753, SAME_SHA)}, [ref(NEW_URL, 1_198_214)],
                 [NEW_URL], [OLD_URL], "名字完全不同就不是改名"),
                # 新侧同词干两条：两边不都唯一，不能把两条新文件配给同一条旧文件。
                ("test_two_added_chunks_with_same_stem_are_not_guessed",
                 prev_chunk(), [ref(NEW_CHUNK), ref(OTHER_CHUNK)],
                 [NEW_CHUNK, OTHER_CHUNK], [OLD_CHUNK], "同词干多候选不配对"),
                # 页面直接引用的主脚本换了名字：词干不同，只能按一增一删报。
                ("test_page_referenced_scripts_with_different_names_are_not_paired",
                 {"https://x/app.ab.js": {"url": "https://x/app.ab.js", "kind": "js",
                                          "sha": SAME_SHA, "size": 1000}},
                 [{"url": "https://x/other.cd.js", "kind": "js"}],
                 ["https://x/other.cd.js"], ["https://x/app.ab.js"], "名字不同不许当改名")):
            with self.subTest(name=name):
                facts = pool_facts(previous, refs,
                                   [FakeConn(body=SAME_BODY) for _ in refs])
                self.assertEqual(by_action(facts, "rename"), [], note)
                self.assertEqual([fact["asset"] for fact in by_action(facts, "add")],
                                 adds, facts)
                self.assertEqual([fact["asset"] for fact in by_action(facts, "remove")],
                                 removes, facts)

    def test_same_stem_with_changed_content_is_a_content_change_fact(self):
        """名字对上了但内容变了：事实是内容变化（带旧名），绝不因为配对降级成改名。"""
        facts = pool_facts(prev_chunk(), [ref(NEW_CHUNK)], [FakeConn(body=DIFF_BODY)])
        self.assertEqual(by_action(facts, "rename"), [], "内容不一致时不许当纯改名")
        changes = by_action(facts, "change")
        self.assertEqual(len(changes), 1, facts)
        self.assertEqual(changes[0]["path"],
                         "chunk.aaaaaaaa.js → chunk.bbbbbbbb.js",
                         "改名只作附加字段：证据行要能写出旧名")
        self.assertEqual(changes[0]["before_sha"], SAME_SHA)
        self.assertNotEqual(changes[0]["before_sha"], changes[0]["after_sha"])
        self.assertEqual(changes[0]["before_size"], 1000)
        self.assertEqual(changes[0]["after_size"], len(DIFF_BODY))


if __name__ == "__main__":
    unittest.main()
