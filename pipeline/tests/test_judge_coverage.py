"""判读模板、待补证信号与判读收口的真实离线测试（不 mock）。"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from pipeline import judge, judge_agent, store, validate
from pipeline.tests import support

PLACEHOLDER_ANSWER = {
    "level": 0,
    "title": "待补证",
    "summary_points": ["待补证"],
    "conclusion": "待补证。",
    "analysis": {"sections": [{"title": "待补证", "text": "待补证。"}]},
    "impacts": ["待确认"],
    "evidence": [],
}

PARTIAL_ANSWER = {
    "level": 0,
    "title": "页面文案有调整，另一项旧版缺失待核实",
    "summary_points": ["已确认页面文案变化，另一项旧版缺失待核实"],
    "conclusion": "已确认一处页面文案变化。缺旧项标为待核实，不能判断是否新增。",
    "analysis": {"sections": [
        {"title": "已证实", "text": "页面文案由 old 变为 new。"},
        {"title": "待核实", "text": "待核实：另一项缺旧，无法判断是否新增。"},
    ]},
    "impacts": ["无需操作"],
    "evidence": [{
        "claim": "页面文案变化",
        "quote": "<p>new</p>",
        "locator": "new/chat.page/page.html:1",
    }],
    "no_change_check": {
        "answer": "材料不全，不能判断无变化。",
        "basis": ["new/chat.page/page.html:1"],
    },
    "major_topic": {"hit": False, "kind": "none", "why": "已复核"},
}


class JudgeCoverageTemplateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = support.temp_dir("judge-coverage-")
        self.addCleanup(support.cleanup, self._tmp)

    def _build_workspace(self, pairs=None) -> Path:
        dest = self._tmp / "event"
        if pairs is None:
            pairs = [(
                "chat.page/page.html",
                "chat.page/page.html",
                b"<p>old</p>\n",
                b"<p>new</p>\n",
            )]
        judge_agent.build_workspace(
            dest,
            task_id="chat.page",
            source="chat",
            level=0,
            reasons=["轮询发现多处变化"],
            pairs=pairs,
        )
        return dest

    def _db(self):
        conn = store.open_db(self._tmp / "judge.sqlite3")
        self.addCleanup(conn.close)
        return conn

    def _seed_event(self, conn, event_id: str) -> None:
        store.upsert_event(conn, {
            "id": event_id,
            "source": "chat",
            "kind": "page",
            "level": 0,
            "title": "待判读",
            "summary": "",
        })

    def test_generated_navigation_contains_coverage_and_pending_signal_rules(self) -> None:
        dest = self._build_workspace()
        nav = (dest / judge_agent.NAV_NAME).read_text(encoding="utf-8")
        required = (
            "同一轮有多个独立大项",
            "按大项分别成节",
            "逐条列证",
            "重复可合并",
            "独立要点不能漏",
            "程序只给材料与事实，不给初判或业务结论",
            "查证时随手记下独立发现",
            "收尾逐条对照原文证据",
            "缺旧或旧侧不可信的项",
            "确认新增",
            "没变化",
            "部分确认先写已证实项",
            "待核实：",
            "pending-evidence.json",
            '"status":"pending_evidence"',
            '"reason":',
            "待补证标记优先于 `analysis.json`",
            "无需删除草稿",
            "不发布并按待补证重试",
        )
        for text in required:
            with self.subTest(text=text):
                self.assertIn(text, nav)
        self.assertNotIn("有草稿先删除", nav)

    def test_task_card_reports_incomplete_and_missing_sides_without_verdict(self) -> None:
        dest = self._build_workspace()
        card = judge_agent.render_task_card(
            "chat.page",
            "chat",
            ["轮询发现多处变化"],
            workdir=dest,
            facts={
                "complete": False,
                "incomplete": [{
                    "key": "chat.page/page.html",
                    "status": "fetch_failed",
                    "detail": "http: 503",
                }],
                "incomplete_total": 1,
                "notes": ["旧侧未取到"],
                "pairs": 1,
                "old_side_missing": 1,
                "new_side_missing": 1,
            },
        )
        self.assertIn("本轮比对：**不完整**", card)
        self.assertIn("旧版材料是空的", card)
        self.assertIn("不能据此判断新增或没变化", card)
        self.assertIn("新版材料是空的", card)
        self.assertIn("不能据此判断删除或没变化", card)
        self.assertIn("两侧材料都为空", card)
        self.assertIn("没有可引用的官网原文", card)
        self.assertIn("全部缺证按导航写 `pending-evidence.json` 并停下", card)

    def test_zero_pairs_is_explicitly_no_evidence(self) -> None:
        card = judge_agent.render_task_card(
            "chat.page",
            "chat",
            [],
            facts={
                "complete": False,
                "incomplete": [],
                "incomplete_total": 0,
                "notes": [],
                "pairs": 0,
                "old_side_missing": 0,
                "new_side_missing": 0,
            },
        )
        self.assertIn("材料配对：0 对", card)
        self.assertIn("没有可核对的官网原文", card)

    def test_missing_analysis_file_is_generic_error_not_pending(self) -> None:
        dest = self._build_workspace()
        answer_path = dest / judge_agent.ANSWER_NAME
        self.assertFalse(answer_path.exists())
        self.assertIsNone(judge_agent.read_pending(dest))
        with self.assertRaises(FileNotFoundError) as raised:
            judge_agent.read_answer(dest)
        self.assertIn(judge_agent.ANSWER_NAME, str(raised.exception))

    def test_pending_marker_blocks_placeholder_answer_with_explicit_reason(self) -> None:
        dest = self._build_workspace()
        (dest / judge_agent.ANSWER_NAME).write_text(
            json.dumps(PLACEHOLDER_ANSWER, ensure_ascii=False), encoding="utf-8")
        (dest / judge_agent.PENDING_NAME).write_text(json.dumps({
            "status": "pending_evidence",
            "reason": "旧版与新版官网原文均未取到",
        }, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(validate.validate(PLACEHOLDER_ANSWER), [])
        with self.assertRaises(judge_agent.PendingEvidenceError) as raised:
            judge_agent.read_answer(dest)
        self.assertEqual(raised.exception.reason, "旧版与新版官网原文均未取到")

    def test_malformed_pending_marker_still_blocks_with_explicit_reason(self) -> None:
        dest = self._build_workspace()
        (dest / judge_agent.PENDING_NAME).write_text("{}", encoding="utf-8")
        with self.assertRaises(judge_agent.PendingEvidenceError) as raised:
            judge_agent.read_answer(dest)
        self.assertIn("未写明具体原因", str(raised.exception))

    def test_all_missing_pending_signal_records_reason_and_blocks_publish(self) -> None:
        dest = self._build_workspace(pairs=[(
            "chat.page/page.html", "chat.page/page.html", None, None,
        )])
        self.assertFalse((dest / "old/chat.page/page.html").exists())
        self.assertFalse((dest / "new/chat.page/page.html").exists())
        (dest / judge_agent.ANSWER_NAME).write_text(
            json.dumps(PLACEHOLDER_ANSWER, ensure_ascii=False), encoding="utf-8")
        (dest / judge_agent.PENDING_NAME).write_text(json.dumps({
            "status": "pending_evidence",
            "reason": "旧版与新版官网原文均未取到",
        }, ensure_ascii=False), encoding="utf-8")
        conn = self._db()
        event_id = "evt:all-missing"
        self._seed_event(conn, event_id)
        with self.assertRaises(judge_agent.PendingEvidenceError) as raised:
            judge_agent.read_answer(dest)
        answer = judge._process_agent_result(
            None, conn=conn, event_id=event_id, pending_reason=str(raised.exception))
        self.assertIsNone(answer)
        event = store.get_event(conn, event_id)
        self.assertIsNone(event["judged_at"])
        self.assertEqual(event["published"], 0)
        self.assertIsNone(event["analysis_json"])
        error = store.state_get(conn, "judge_error:" + event_id)
        self.assertIn("待补证：旧版与新版官网原文均未取到", error)
        self.assertEqual([row["id"] for row in store.list_unjudged(conn)], [event_id])

    def test_partial_evidence_zero_level_still_drafts(self) -> None:
        dest = self._build_workspace(pairs=[
            ("chat.page/page.html", "chat.page/page.html",
             b"<p>old</p>\n", b"<p>new</p>\n"),
            ("console.page/app.js", "console.page/app.js",
             None, b"console.log('new');\n"),
        ])
        self.assertTrue((dest / "old/chat.page/page.html").is_file())
        self.assertFalse((dest / "old/console.page/app.js").exists())
        self.assertTrue((dest / "new/console.page/app.js").is_file())
        (dest / judge_agent.ANSWER_NAME).write_text(
            json.dumps(PARTIAL_ANSWER, ensure_ascii=False), encoding="utf-8")
        self.assertIsNone(judge_agent.read_pending(dest))
        answer = judge_agent.read_answer(dest)
        self.assertEqual(answer["level"], 0)
        self.assertTrue(answer["evidence"])
        self.assertEqual(validate.validate(answer), [])
        conn = self._db()
        event_id = "evt:partial"
        self._seed_event(conn, event_id)
        accepted = judge._process_agent_result(answer, conn=conn, event_id=event_id)
        self.assertEqual(accepted, answer)
        self.assertEqual(store.state_get(conn, "judge_error:" + event_id), "")


if __name__ == "__main__":
    unittest.main()
