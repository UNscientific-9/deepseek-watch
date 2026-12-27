"""同一次页面发布被拆成多轮时，事件合并的回归测试（2026-12-10 建，同日改口径）。

口径：版本号不再来自 build_meta 信号（抽取层下线后没有这个信号了），改用**本轮变化
页面的内容哈希**。两条合并路径合起来才算完整：

1. 这一轮页面内容也变了 → 版本号 = 页面内容哈希，与上一轮相等才合并；
2. 这一轮只变了前端文件（页面 HTML 没变）→ 版本号为空，交给「30 分钟内同 base
   版本继承」那一路合并。
"""

from __future__ import annotations

import json
import unittest
from unittest import mock

from pipeline import compare, config, evidence, run, store
from pipeline.tests.support import cleanup, temp_dir

PAGE = "https://platform.deepseek.com/"
CYCLE = "2026-12-10T14:14:00+08:00"


def _changed(key: str, after: str, before: str = ""):
    """一条「页面内容变了」的比对结果：before → after 的归一化哈希。"""
    return compare.ObjectResult(key=key, status=compare.STATUS_CHANGED,
                                norm_sha=after, before_norm_sha=before)


class PageVersionTests(unittest.TestCase):
    """_page_version 本身：只认「这一轮真的变了」的页面内容哈希。"""

    @staticmethod
    def _make(results) -> compare.Outcome:
        outcome = compare.Outcome(task_id="platform.page", source="platform",
                                  cycle_at=CYCLE)
        outcome.results.extend(results)
        return outcome

    def test_single_changed_page_uses_its_content_hash(self) -> None:
        outcome = self._make([_changed(PAGE, "bbbb", "aaaa")])
        self.assertEqual(run._page_version(outcome), "bbbb")

    def test_unchanged_page_has_no_version(self) -> None:
        """页面没变（304 轮）不能给版本号：否则每次轮询都是「同一个版本」。"""
        outcome = self._make([_changed(PAGE, "aaaa", "aaaa")])
        self.assertEqual(run._page_version(outcome), "")

    def test_multi_page_change_is_stable_and_order_independent(self) -> None:
        first = self._make([_changed("https://x/a", "a2", "a1"),
                            _changed("https://x/b", "b2", "b1")])
        second = self._make([_changed("https://x/b", "b2", "b1"),
                             _changed("https://x/a", "a2", "a1")])
        self.assertEqual(run._page_version(first), run._page_version(second))
        self.assertEqual(len(run._page_version(first)), 16)
        other = self._make([_changed("https://x/a", "a3", "a1"),
                            _changed("https://x/b", "b2", "b1")])
        self.assertNotEqual(run._page_version(first), run._page_version(other))

    def test_new_page_without_previous_content_has_no_version(self) -> None:
        outcome = self._make([compare.ObjectResult(
            key="https://x/new", status=compare.STATUS_NEW, norm_sha="new")])
        self.assertEqual(run._page_version(outcome), "")


class PageVersionMergeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = temp_dir("run-page-merge-")
        self.addCleanup(cleanup, self.tmp)
        self.conn = store.open_db(self.tmp / config.DB_FILENAME)
        self.addCleanup(self.conn.close)
        evidence.configure(str(self.tmp))
        self.addCleanup(evidence.configure, config.DEFAULT_DATA_DIR)
        self.task = {"id": "platform.page", "compare": "page", "label": "平台页面"}

    def _make_outcome(self, page_before: str, page_after: str, detail: str,
                      blob: bytes, cycle: str = ""):
        """造一轮结果：页面内容 before→after，外加一条前端文件变化事实。

        page_before == page_after 表示「页面 HTML 没变、只变了前端文件」那一轮。
        """
        outcome = compare.Outcome(task_id="platform.page", source="platform",
                                  cycle_at=cycle or CYCLE)
        outcome.results.append(compare.ObjectResult(
            key=PAGE, status=compare.STATUS_CHANGED,
            signals=[{"kind": "file_change", "page": PAGE, "detail": detail}],
            raw_sha=page_after, norm_sha=page_after,
            before_raw_sha=page_before, before_norm_sha=page_before))
        outcome.total = outcome.covered = 1
        outcome.evidence_blobs = [{"path": "platform.page/page.html", "data": blob}]
        outcome.finalize()
        return outcome

    def _store(self, outcome):
        """把一轮结果落成事件；轮次时间一律取 outcome 自己的 cycle_at。"""
        package = {"task_id": "platform.page", "source": "platform",
                   "complete": True, "signals": outcome.signals,
                   "rule": {"level": 2}, "notes": [], "incomplete": []}
        with mock.patch.object(run.judge, "build_package", return_value=package):
            self.assertTrue(run._save_evidence(outcome, full=False,
                                              cycle_at=outcome.cycle_at))
            return run._store_events(self.conn, outcome, {"level": 2}, self.task,
                                     outcome.cycle_at)

    def test_same_page_version_second_round_merges_into_one_event(self) -> None:
        """同一版页面被拆成两轮：第二轮页面没变、只多了文件变化 → 并进同一条。"""
        first = self._store(self._make_outcome("aaaa1111", "bbbb2222", "前端资源改名 3 个",
                                               b"v1", "2026-12-10T14:09:00+08:00"))
        second = self._store(self._make_outcome("bbbb2222", "bbbb2222", "新增前端资源", b"v2"))
        self.assertEqual(first, second)
        rows = [dict(row) for row in self.conn.execute("SELECT * FROM events").fetchall()]
        self.assertEqual(len(rows), 1)
        event = rows[0]
        self.assertIsNone(event["judged_at"])
        self.assertEqual(event["published"], 0)
        changes = json.loads(event["changes_json"])
        self.assertGreaterEqual(len(changes), 2)
        ref = json.loads(event["evidence_json"])
        # 版本号就是第一轮那一页的内容哈希：事实，不是从信号里猜的。
        self.assertEqual(ref["version"], "bbbb2222")
        self.assertEqual(len(ref["rounds"]), 2)
        state = store.state_get(self.conn, run.JUDGE_INPUT_PREFIX + event["id"], "")
        merged = json.loads(state)
        self.assertEqual(len(merged["signals"]), 2)

    def test_different_page_content_creates_second_event(self) -> None:
        """页面内容真的又变了一次：版本号不同，不能被并进上一条事件。"""
        self._store(self._make_outcome("aaaa1111", "bbbb2222", "页面 HTML 变化", b"v1"))
        self._store(self._make_outcome("bbbb2222", "cccc3333", "页面 HTML 又变了", b"v2"))
        rows = self.conn.execute("SELECT * FROM events").fetchall()
        self.assertEqual(len(rows), 2)

    def test_merge_resets_judged_and_published(self) -> None:
        ids = self._store(self._make_outcome("aaaa1111", "bbbb2222", "页面 HTML 变化", b"v1"))
        self.conn.execute(
            "UPDATE events SET judged_at = ?, published = 1, pushed = 1 WHERE id = ?",
            ("2026-12-10T14:17:00+08:00", ids[0]))
        self.conn.commit()
        self._store(self._make_outcome("bbbb2222", "bbbb2222", "新增前端资源", b"v2"))
        event = store.get_event(self.conn, ids[0])
        self.assertIsNone(event["judged_at"])
        self.assertEqual(event["published"], 0)
        # pushed 不动：同一条事件不能重复通知。
        self.assertEqual(event["pushed"], 1)


if __name__ == "__main__":
    unittest.main()
