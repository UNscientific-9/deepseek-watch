"""pipeline.publish 自测：ingest 字段契约、D5 发布门禁、重试与 token 安全。

这些用例保护的是「上站」这一段最容易出事的四件事：
  - 未判读事件绝不发布（D5）；
  - payload 的顶层字段与 watchcloud/src/ingest.js 实际读取的字段一致；
  - 4xx 不重试、5xx / 网络错误最多重试 2 次，只有服务端确认接收才写 published（D30）；
  - 日志里不能出现 INGEST_TOKEN。

所有请求都走注入的假 post，绝不联网。
"""

from __future__ import annotations

import json
import os
import shutil
import unittest
import uuid
from pathlib import Path
from unittest import mock

from pipeline import compare, publish, store

TMP_ROOT = Path(__file__).resolve().parents[2] / ".tmp" / "pipeline-tests"

# 逐条抄自 watchcloud/src/ingest.js 的 normalizeEventDetailed()：
# 它实际读取的顶层字段只有这些。测试断言集合完全相等，防止悄悄多造字段或漏字段。
INGEST_EVENT_FIELDS = {
    "id",
    "slug",
    "source",
    "kind",
    "level",
    "level_label",
    "title",
    "summary",
    "impact",
    "action",
    "signal_count",
    "changed_ts",
    "detected_ts",
    "page_url",
    "archive_url",
    "evidence",
    "changes_detail",
    "payload",
    "search_text",
}

# watchcloud/src/render-event.js 的 KIND_LABELS：站点只认这些 kind，其它一律显示「其它变化」。
SITE_KIND_LABELS = {
    "page_change", "page_text", "html", "text", "new_page", "docwatch", "update",
    "commit", "assets", "catalog", "platform_banner", "model_version",
    "fingerprint", "dsh_release", "dsh_commit", "app_release", "archive_entry",
}

PRICING = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"
CREATED_AT = "2024-01-02T03:04:05+08:00"
TEST_TOKEN = "test-token"


def make_event(**overrides) -> dict:
    event = {
        "id": "docs:job-42",
        "source": "docs",
        "kind": "page_text",
        "level": 2,
        # 故意放规则直出的旧文案：publish 不应该把它带上站（D1 / D5）。
        "title": "规则直出标题",
        "summary": "规则直出摘要",
        "created_at": CREATED_AT,
    }
    event.update(overrides)
    return event


def make_analysis(**overrides) -> dict:
    answer = {
        "level": 3,
        "regraded": True,
        "regrade_reason": "价格变化升到 3 级",
        "summary_points": [
            "输入价格从每百万 1 元上调到 2 元",
            "缓存命中价格保持不变",
        ],
        "analysis": {
            "sections": [
                {
                    "title": "价格",
                    "text": "输入价格从 1 元上调到 2 元。\n\n缓存命中价格未变。",
                },
                {"title": "影响", "text": "调用成本上升。"},
            ]
        },
        "impact": "调用成本上升",
        "advice": "按新价格重新评估预算",
        "evidence": [
            {
                "claim": "输入价格上调",
                "quote": "输入价格 2 元/百万 tokens",
                "locator": f"signal:0 page:{PRICING} 第 12 行",
            },
            {
                "claim": "缓存命中价格未变",
                "quote": "缓存命中 0.2 元",
                "locator": f"signal:0 page:{PRICING} 第 13 行",
            },
        ],
        "no_change_check": {
            "answer": "本轮有变化，价格页输入价格上调。",
            "basis": [f"signal:0 page:{PRICING} 第 12 行"],
        },
        "major_topic": {"hit": True, "kind": "价格", "why": "涉及计费价格"},
    }
    answer.update(overrides)
    return answer


class FakePost:
    """按顺序返回预设结果；元素是 (status, text) 或异常实例。"""

    def __init__(self, outcomes: list) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    def __call__(self, url: str, headers: dict, body: bytes) -> tuple[int, str]:
        self.calls.append({"url": url, "headers": dict(headers), "body": body})
        if not self.outcomes:
            raise AssertionError("假 post 没有更多预设结果")
        # 只剩最后一个结果时重复使用：方便表达「一直 5xx」「一直抛同一个异常」。
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def ok_response(count: int = 1) -> tuple[int, str]:
    return 200, json.dumps(
        {"ok": True, "event_count": count, "rejected_count": 0}, ensure_ascii=False)


class BuildPayloadTests(unittest.TestCase):
    def build(self, event=None, analysis=None) -> dict:
        with mock.patch.object(publish.time, "time", return_value=1_800_000_000):
            return publish.build_payload(
                make_event() if event is None else event,
                make_analysis() if analysis is None else analysis,
            )

    def test_top_level_fields_exactly_match_ingest_contract(self):
        payload = self.build()
        self.assertEqual(set(payload), INGEST_EVENT_FIELDS)

    def test_kind_is_mapped_from_compare_name_to_site_label(self):
        """流水线内部用 compare 名，站点只认历史标签：出口必须映射（否则显示「其它变化」）。"""
        self.assertEqual(self.build(event=make_event(kind="app"))["kind"], "app_release")
        self.assertEqual(
            self.build(event=make_event(kind="model_versions"))["kind"], "model_version")
        self.assertEqual(self.build(event=make_event(kind="desktop"))["kind"], "dsh_release")
        # 站点已经认识的值原样透传（历史事件与已映射值都要能过）。
        self.assertEqual(self.build(event=make_event(kind="page_text"))["kind"], "page_text")

    def test_every_compare_name_maps_to_a_site_label(self):
        """config 里出现的每个 compare 值都必须映射到站点认识的 kind，否则站上就是「其它变化」。"""
        from pipeline import config

        values = sorted({str(task["compare"]) for source_id in config.SOURCE_ORDER
                         for task in config.tasks_for(source_id)})
        self.assertTrue(values)
        for value in values:
            with self.subTest(compare=value):
                self.assertIn(publish.site_kind(value), SITE_KIND_LABELS)

    def test_event_identity_and_timestamps(self):
        payload = self.build()
        self.assertEqual(payload["id"], "docs:job-42")
        self.assertEqual(payload["source"], "docs")
        self.assertEqual(payload["kind"], "page_text")
        self.assertEqual(payload["slug"], "docs-job-42")
        # 2024-01-02T03:04:05+08:00 的 epoch 秒（独立于实现的硬编码期望值）。
        self.assertEqual(payload["changed_ts"], 1704135845)
        self.assertEqual(payload["detected_ts"], 1_800_000_000)
        self.assertEqual(payload["archive_url"], "")

    def test_final_level_comes_from_ai_review(self):
        """事件行是规则初判 2 级，AI 终审改成 3 级；上站必须是 3 级（D2 / D4）。"""
        payload = self.build()
        self.assertEqual(payload["level"], 3)
        self.assertEqual(payload["level_label"], "重要")
        self.assertTrue(all(group["level"] == 3 for group in payload["changes_detail"]))

    def test_outward_copy_comes_from_ai_not_from_rule_text(self):
        """D1 / D5：事件行的初始 title / summary 不能原样上站。"""
        payload = self.build()
        self.assertEqual(payload["title"], "输入价格从每百万 1 元上调到 2 元")
        self.assertEqual(
            payload["summary"],
            "输入价格从每百万 1 元上调到 2 元；缓存命中价格保持不变",
        )
        self.assertNotEqual(payload["title"], "规则直出标题")
        self.assertEqual(payload["impact"], "调用成本上升")
        self.assertEqual(payload["action"], "按新价格重新评估预算")

    def test_payload_marks_quality_ok_so_site_trusts_the_level(self):
        """第 13 条：显式 quality=ok，站点不再按旧标题子串规则改写展示级别。"""
        self.assertEqual(self.build()["payload"]["quality"], "ok")

    def test_analysis_is_mapped_to_the_shape_site_renders(self):
        payload = self.build()
        block = payload["payload"]
        self.assertEqual(block["analysis"]["tldr_points"], [
            "输入价格从每百万 1 元上调到 2 元",
            "缓存命中价格保持不变",
        ])
        self.assertEqual(block["analysis"]["action"], "按新价格重新评估预算")
        self.assertEqual(block["analysis"]["sections"][0], {
            "title": "价格",
            "paragraphs": ["输入价格从 1 元上调到 2 元。", "缓存命中价格未变。"],
        })
        self.assertEqual(
            block["what_changed"],
            "输入价格从每百万 1 元上调到 2 元；缓存命中价格保持不变",
        )

    def test_evidence_and_changes_keep_claim_quote_and_locator(self):
        payload = self.build()
        self.assertEqual(len(payload["evidence"]), 2)
        self.assertIn("输入价格上调", payload["evidence"][0])
        self.assertIn("输入价格 2 元/百万 tokens", payload["evidence"][0])
        self.assertIn("第 12 行", payload["evidence"][0])

        self.assertEqual(len(payload["changes_detail"]), 1)
        change = payload["changes_detail"][0]
        self.assertEqual(change["page"], PRICING)
        self.assertEqual(change["level"], 3)
        self.assertFalse(change["noise"])
        self.assertIn("输入价格上调：输入价格 2 元/百万 tokens", change["bullets"])
        self.assertIn("第 12 行", change["note"])
        self.assertEqual(change["diff"], "")

        directory = payload["payload"]["changes"]
        self.assertEqual(directory[0]["page"], PRICING)
        self.assertFalse(directory[0]["has_diff"])
        self.assertEqual(directory[0]["diff_bytes"], 0)
        self.assertEqual(payload["signal_count"], 1)
        self.assertEqual(payload["page_url"], PRICING)

    def test_change_groups_respect_server_statement_limit(self):
        """ingest.js 单事件组最多 50 条 statement（主行 + DELETE + 每组 1 条）。"""
        evidence = [
            {
                "claim": f"第 {index} 个页面有变化",
                "quote": f"第 {index} 个页面原文",
                "locator": f"signal:{index} page:https://example.test/p/{index} 第 1 行",
            }
            for index in range(49)
        ]
        with self.assertLogs("pipeline.publish", level="WARNING"):
            payload = self.build(analysis=make_analysis(evidence=evidence))
        self.assertEqual(len(payload["evidence"]), publish.MAX_EVIDENCE)
        self.assertEqual(len(payload["changes_detail"]), publish.MAX_CHANGE_GROUPS)
        self.assertLessEqual(publish.MAX_CHANGE_GROUPS, 48)
        # 上限必须用独立数值钉住：断言左右两边都取自同一个常量等于自证，
        # 把这个常量调大（超过服务端会整条拒收的 20）也照样绿。
        self.assertLessEqual(publish.MAX_EVIDENCE, 20)

    def test_oversized_payload_drops_repairable_duplicates_first(self):
        """payload 超限先丢可再生的 changes / what_changed，不能直接让事件发不出去。"""
        with mock.patch.object(publish, "MAX_PAYLOAD_CHARS", 300):
            with self.assertLogs("pipeline.publish", level="WARNING") as logs:
                payload = self.build()
        self.assertNotIn("changes", payload["payload"])
        self.assertIn("analysis", payload["payload"])
        self.assertIn("payload", "\n".join(logs.output))

    def test_oversized_analysis_still_fails_loudly(self):
        with mock.patch.object(publish, "MAX_PAYLOAD_CHARS", 100):
            with self.assertLogs("pipeline.publish", level="WARNING"):
                with self.assertRaises(publish.PublishPayloadError):
                    self.build()

    def test_search_text_covers_summary_analysis_and_evidence(self):
        search = self.build()["search_text"]
        self.assertIn("输入价格从每百万 1 元上调到 2 元", search)
        self.assertIn("缓存命中价格未变", search)
        self.assertIn("输入价格 2 元/百万 tokens", search)

    def test_zero_level_is_archived_as_noise(self):
        payload = self.build(analysis=make_analysis(level=0))
        self.assertEqual(payload["level"], 0)
        self.assertEqual(payload["level_label"], "噪音")
        self.assertTrue(payload["changes_detail"][0]["noise"])

    def test_regrade_details_are_not_sent_to_site(self):
        """D3：页面上不写「原判 X / 改成 Y」，改判信息只走邮件。"""
        dumped = json.dumps(self.build(), ensure_ascii=False)
        self.assertNotIn("regrade", dumped)
        self.assertNotIn("regraded", dumped)

    def test_payload_without_ai_summary_points_is_rejected(self):
        for points in ([], ["   "], "not-a-list"):
            with self.subTest(points=points):
                with self.assertRaises(publish.PublishPayloadError):
                    self.build(analysis=make_analysis(summary_points=points))

    def test_unknown_source_is_rejected(self):
        with self.assertRaises(publish.PublishPayloadError):
            self.build(event=make_event(source="unknown"))

    def test_bad_created_at_is_rejected(self):
        with self.assertRaises(publish.PublishPayloadError):
            self.build(event=make_event(created_at=""))
        with self.assertRaises(publish.PublishPayloadError):
            self.build(event=make_event(created_at="not-a-time"))

    def test_out_of_range_level_is_rejected(self):
        with self.assertRaises(publish.PublishPayloadError):
            self.build(event=make_event(level=9), analysis=make_analysis(level=None))


class PublishEventTests(unittest.TestCase):
    EVENT_ID = "docs:job-42"

    def setUp(self):
        self.dir = TMP_ROOT / uuid.uuid4().hex
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db = store.open_db(self.dir / "test.db")
        self.enterContext(mock.patch.object(publish, "RETRY_DELAYS", (0, 0)))
        self.enterContext(mock.patch.dict(os.environ, {
            "INGEST_TOKEN": TEST_TOKEN,
            "INGEST_URL": "",
            "INGEST_ALLOWED_HOST": "",
        }, clear=False))

    def tearDown(self):
        try:
            self.db.close()
        finally:
            shutil.rmtree(self.dir, ignore_errors=True)

    def add_event(self, analysis: dict | None = None, **overrides) -> dict:
        event = make_event(**overrides)
        store.upsert_event(self.db, event)
        if analysis is not None:
            answer = analysis
            store.set_analysis(
                self.db, self.EVENT_ID, answer, int(answer["level"]),
                regraded=bool(answer.get("regraded")),
            )
        return event

    def run_publish(self, post, *, dry_run: bool = False) -> bool:
        return publish.publish_event(
            self.db, self.EVENT_ID, post=post, dry_run=dry_run)

    def test_unjudged_event_is_never_published(self):
        self.add_event(analysis=None)
        post = FakePost([])
        with self.assertLogs("pipeline.publish", level="ERROR") as logs:
            ok = self.run_publish(post)
        self.assertFalse(ok)
        self.assertEqual(post.calls, [])
        self.assertEqual(store.get_event(self.db, self.EVENT_ID)["published"], 0)
        self.assertIn("judged_at", "\n".join(logs.output))

    def test_analysis_json_without_judged_at_is_still_blocked(self):
        """门禁看的是 judged_at，不是 analysis_json 是否存在（D5）。"""
        self.add_event(analysis=None)
        self.db.execute(
            "UPDATE events SET analysis_json = ? WHERE id = ?",
            (json.dumps(make_analysis(), ensure_ascii=False), self.EVENT_ID),
        )
        self.db.commit()
        post = FakePost([ok_response()])
        with self.assertLogs("pipeline.publish", level="ERROR") as logs:
            ok = self.run_publish(post)
        self.assertFalse(ok)
        self.assertEqual(post.calls, [])
        self.assertIn("judged_at", "\n".join(logs.output))

    def test_missing_event_returns_false_without_request(self):
        post = FakePost([ok_response()])
        with self.assertLogs("pipeline.publish", level="ERROR") as logs:
            ok = publish.publish_event(self.db, "nope", post=post)
        self.assertFalse(ok)
        self.assertEqual(post.calls, [])
        self.assertIn("不存在", "\n".join(logs.output))

    def test_success_marks_published_and_sends_one_event(self):
        self.add_event(make_analysis())
        post = FakePost([ok_response()])
        with self.assertLogs("pipeline.publish", level="INFO") as logs:
            ok = self.run_publish(post)

        self.assertTrue(ok)
        self.assertEqual(len(post.calls), 1)
        self.assertEqual(store.get_event(self.db, self.EVENT_ID)["published"], 1)
        call = post.calls[0]
        self.assertEqual(call["url"], publish.DEFAULT_INGEST_URL)
        self.assertEqual(call["headers"]["Authorization"], "Bearer " + TEST_TOKEN)
        body = json.loads(call["body"])
        self.assertEqual([event["id"] for event in body["events"]], [self.EVENT_ID])
        self.assertTrue(any("发布成功" in line for line in logs.output))

    def test_server_accepted_alias_counts_as_success(self):
        """STEP-05 用 accepted 表述；实际 ingest.js 返回 event_count，两种都认。"""
        self.add_event(make_analysis())
        post = FakePost([(200, json.dumps({"ok": True, "accepted": 1}))])
        self.assertTrue(self.run_publish(post))
        self.assertEqual(store.get_event(self.db, self.EVENT_ID)["published"], 1)

    def test_4xx_is_not_retried_and_not_marked(self):
        self.add_event(make_analysis())
        post = FakePost([(400, '{"ok": false, "error": "invalid slug"}')])
        with self.assertLogs("pipeline.publish", level="ERROR") as logs:
            ok = self.run_publish(post)

        self.assertFalse(ok)
        self.assertEqual(len(post.calls), 1)
        self.assertEqual(store.get_event(self.db, self.EVENT_ID)["published"], 0)
        output = "\n".join(logs.output)
        self.assertIn(self.EVENT_ID, output)
        self.assertIn("HTTP 400", output)
        self.assertIn("尝试 1 次", output)

    def test_5xx_is_retried_then_succeeds(self):
        self.add_event(make_analysis())
        post = FakePost([(503, "temporarily unavailable"), ok_response()])
        with self.assertLogs("pipeline.publish", level="INFO") as logs:
            ok = self.run_publish(post)

        self.assertTrue(ok)
        self.assertEqual(len(post.calls), 2)
        self.assertEqual(store.get_event(self.db, self.EVENT_ID)["published"], 1)
        self.assertTrue(any("尝试 2 次" in line for line in logs.output))

    def test_network_error_is_retried_then_succeeds(self):
        self.add_event(make_analysis())
        post = FakePost([TimeoutError("timed out"), ok_response()])
        self.assertTrue(self.run_publish(post))
        self.assertEqual(len(post.calls), 2)
        self.assertEqual(store.get_event(self.db, self.EVENT_ID)["published"], 1)

    def test_retry_exhaustion_returns_false(self):
        self.add_event(make_analysis())
        post = FakePost([(500, "boom")])
        with self.assertLogs("pipeline.publish", level="ERROR") as logs:
            ok = self.run_publish(post)

        self.assertFalse(ok)
        self.assertEqual(len(post.calls), publish.MAX_ATTEMPTS)
        self.assertEqual(store.get_event(self.db, self.EVENT_ID)["published"], 0)
        output = "\n".join(logs.output)
        self.assertIn("尝试 3 次", output)
        self.assertIn(self.EVENT_ID, output)

    def test_zero_accepted_is_a_failure_and_is_not_retried(self):
        self.add_event(make_analysis())
        post = FakePost([(200, json.dumps({
            "ok": True,
            "event_count": 0,
            "rejected_count": 1,
            "rejected": [{"reason": "invalid changed_ts"}],
        }))])
        with self.assertLogs("pipeline.publish", level="ERROR") as logs:
            ok = self.run_publish(post)

        self.assertFalse(ok)
        self.assertEqual(len(post.calls), 1)
        self.assertEqual(store.get_event(self.db, self.EVENT_ID)["published"], 0)
        self.assertIn("invalid changed_ts", "\n".join(logs.output))

    def test_invalid_2xx_response_is_a_failure(self):
        self.add_event(make_analysis())
        post = FakePost([(200, "not json")])
        with self.assertLogs("pipeline.publish", level="ERROR") as logs:
            ok = self.run_publish(post)
        self.assertFalse(ok)
        self.assertEqual(len(post.calls), 1)
        self.assertEqual(store.get_event(self.db, self.EVENT_ID)["published"], 0)
        self.assertIn("不是合法 JSON", "\n".join(logs.output))

    def test_2xx_with_ok_false_is_a_failure(self):
        """服务端明说 ok:false 是拒收，不能当已接收：否则事件再也不会重发（D30 漏报）。"""
        self.add_event(make_analysis())
        post = FakePost([(200, '{"ok": false, "accepted": 0}')])
        with self.assertLogs("pipeline.publish", level="ERROR"):
            ok = self.run_publish(post)
        self.assertFalse(ok)
        self.assertEqual(len(post.calls), 1)
        self.assertEqual(store.get_event(self.db, self.EVENT_ID)["published"], 0)

    def test_missing_token_sends_no_request(self):
        self.add_event(make_analysis())
        post = FakePost([ok_response()])
        with mock.patch.dict(os.environ, {"INGEST_TOKEN": ""}):
            with self.assertLogs("pipeline.publish", level="ERROR") as logs:
                ok = self.run_publish(post)

        self.assertFalse(ok)
        self.assertEqual(post.calls, [])
        self.assertEqual(store.get_event(self.db, self.EVENT_ID)["published"], 0)
        self.assertIn("INGEST_TOKEN", "\n".join(logs.output))

    def test_dry_run_sends_nothing_and_does_not_need_token(self):
        self.add_event(make_analysis())
        post = FakePost([ok_response()])
        with mock.patch.dict(os.environ, {"INGEST_TOKEN": ""}):
            with self.assertLogs("pipeline.publish", level="INFO") as logs:
                ok = self.run_publish(post, dry_run=True)

        self.assertTrue(ok)
        self.assertEqual(post.calls, [])
        self.assertEqual(store.get_event(self.db, self.EVENT_ID)["published"], 0)
        output = "\n".join(logs.output)
        self.assertIn("dry-run", output)
        self.assertIn("输入价格从每百万 1 元上调到 2 元", output)

    def test_invalid_payload_is_rejected_before_any_request(self):
        self.add_event(make_analysis(summary_points=[]))
        post = FakePost([ok_response()])
        with self.assertLogs("pipeline.publish", level="ERROR") as logs:
            ok = self.run_publish(post)
        self.assertFalse(ok)
        self.assertEqual(post.calls, [])
        self.assertIn("summary_points", "\n".join(logs.output))

    def test_non_https_ingest_url_sends_no_request(self):
        self.add_event(make_analysis())
        post = FakePost([ok_response()])
        with mock.patch.dict(os.environ, {"INGEST_URL": "http://example.test/internal/ingest"}):
            with self.assertLogs("pipeline.publish", level="ERROR") as logs:
                ok = self.run_publish(post)
        self.assertFalse(ok)
        self.assertEqual(post.calls, [])
        self.assertIn("https", "\n".join(logs.output))

    def test_token_never_appears_in_failure_logs(self):
        self.add_event(make_analysis())
        token = "super-secret-token-xyz"
        with mock.patch.dict(os.environ, {"INGEST_TOKEN": token}):
            post = FakePost([RuntimeError(f"boom {token}")])
            with self.assertLogs("pipeline.publish", level="ERROR") as logs:
                ok = self.run_publish(post)

        self.assertFalse(ok)
        output = "\n".join(logs.output)
        self.assertNotIn(token, output)
        self.assertIn("[REDACTED]", output)


class HeartbeatTests(unittest.TestCase):
    """第 4 条：每轮心跳把来源状态与模型目录快照推给站点，events 为空。"""

    def setUp(self):
        self.dir = TMP_ROOT / uuid.uuid4().hex
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db = store.open_db(self.dir / "test.db")
        self.enterContext(mock.patch.object(publish, "RETRY_DELAYS", (0, 0)))
        self.enterContext(mock.patch.dict(os.environ, {
            "INGEST_TOKEN": TEST_TOKEN,
            "INGEST_URL": "",
            "INGEST_ALLOWED_HOST": "",
        }, clear=False))

    def tearDown(self):
        try:
            self.db.close()
        finally:
            shutil.rmtree(self.dir, ignore_errors=True)

    def _seed(self) -> None:
        store.set_source_status(self.db, "docs", "ok",
                                detail={"complete": True,
                                        "task_statuses": {"docs.pages": "ok"}})
        store.set_source_status(self.db, "chat", "error", error="HTTP 500")
        store.upsert_event(self.db, {
            "id": "docs:job-42", "source": "docs", "kind": "page_text",
            "level": 2, "title": "标题", "summary": "摘要",
        })
        catalog = compare.Baseline("fingerprint.catalog", self.dir)
        catalog.put("models", ["deepseek-chat", "deepseek-reasoner"])
        catalog.meta["first_seen"] = {"deepseek-chat": "2026-12-01T00:00:00+08:00"}
        catalog.save()
        fp = compare.Baseline("fingerprint.fp", self.dir)
        fp.put("probes", {"deepseek-chat": "fp_abc123"})
        fp.save()
        store.state_set(self.db, "last_run:fingerprint.catalog",
                        "2026-12-02T10:00:00+08:00")
        store.state_set(self.db, "last_run:fingerprint.fp",
                        "2026-12-02T09:30:00+08:00")

    def test_heartbeat_carries_statuses_and_models_snapshot(self) -> None:
        self._seed()
        post = FakePost([(200, '{"ok": true, "event_count": 0}')])
        with self.assertLogs("pipeline.publish", level="INFO"):
            ok = publish.publish_heartbeat(self.db, data_dir=self.dir, post=post)

        self.assertTrue(ok)
        self.assertEqual(len(post.calls), 1)
        body = json.loads(post.calls[0]["body"])
        self.assertEqual(body["events"], [])
        statuses = {item["source"]: item for item in body["statuses"]}
        self.assertEqual(set(statuses), {
            "docs", "chat", "platform", "harness", "app", "fingerprint"})
        self.assertEqual(statuses["docs"]["status"], "ok")
        self.assertEqual(statuses["chat"]["status"], "error")
        self.assertEqual(statuses["chat"]["detail"], "HTTP 500")
        self.assertIsNotNone(statuses["docs"]["last_event_ts"])

        snapshot = body["meta"]["models_snapshot"]
        self.assertEqual(snapshot["checked_at"], "2026-12-02T10:00:00+08:00")
        rows = {row["id"]: row for row in snapshot["models"]}
        self.assertEqual(rows["deepseek-chat"]["fingerprint"], "fp_abc123")
        self.assertEqual(rows["deepseek-chat"]["first_seen"],
                         "2026-12-01T00:00:00+08:00")
        self.assertTrue(rows["deepseek-chat"]["in_catalog"])
        self.assertTrue(rows["deepseek-reasoner"]["in_catalog"])

    def test_heartbeat_without_catalog_omits_snapshot(self) -> None:
        post = FakePost([(200, '{"ok": true, "event_count": 0}')])
        with self.assertLogs("pipeline.publish", level="INFO"):
            ok = publish.publish_heartbeat(self.db, data_dir=self.dir, post=post)

        self.assertTrue(ok)
        body = json.loads(post.calls[0]["body"])
        self.assertNotIn("models_snapshot", body["meta"])
        self.assertEqual(len(body["statuses"]), 6)

    def test_heartbeat_failure_is_retried_and_returns_false(self) -> None:
        post = FakePost([(500, "oops")])
        with self.assertLogs("pipeline.publish", level="ERROR") as logs:
            ok = publish.publish_heartbeat(self.db, data_dir=self.dir, post=post)

        self.assertFalse(ok)
        self.assertEqual(len(post.calls), 3)
        self.assertIn("心跳失败", "\n".join(logs.output))

    def test_heartbeat_without_token_does_not_send(self) -> None:
        post = FakePost([])
        with mock.patch.dict(os.environ, {"INGEST_TOKEN": ""}):
            with self.assertLogs("pipeline.publish", level="ERROR") as logs:
                ok = publish.publish_heartbeat(
                    self.db, data_dir=self.dir, post=post)

        self.assertFalse(ok)
        self.assertEqual(post.calls, [])
        self.assertIn("INGEST_TOKEN", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
