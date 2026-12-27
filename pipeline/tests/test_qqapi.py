"""pipeline.qqapi 自测：配置、Bearer、群筛选、forward 卡片、失败分类与 token 脱敏。"""

from __future__ import annotations

import contextlib
import http.server
import json
import os
import shutil
import threading
import unittest
import uuid
from pathlib import Path
from unittest import mock

from pipeline import notify, qqapi, store

TOKEN = "test-token-should-not-leak"
TMP_ROOT = Path(__file__).resolve().parents[2] / ".tmp" / "pipeline-tests"


@contextlib.contextmanager
def temp_dir():
    path = TMP_ROOT / uuid.uuid4().hex
    path.mkdir(parents=True, exist_ok=True)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@contextlib.contextmanager
def temp_db():
    """独立临时库：QQ 路由用例互相之间不能看到对方的事件行。"""
    with temp_dir() as path:
        db = store.open_db(path / "test.db")
        try:
            yield db
        finally:
            db.close()


def seed_published_event(db, event_id: str, level: int, summary: str,
                         impact: str = "测试影响") -> None:
    """造一条「已判读 + 已上站」的事件：QQ 通知只处理这种。"""
    store.upsert_event(db, {
        "id": event_id, "source": "docs", "kind": "page_text",
        "level": level, "title": "规则直出标题", "summary": "规则直出摘要",
    })
    store.set_analysis(db, event_id, {
        "level": level,
        "summary_points": [summary],
        "analysis": {"sections": []},
        "impact": impact,
    }, level)
    store.mark_published(db, event_id)


class _QQAPIServer:
    """127.0.0.1 假 qqapi；记录请求 body / Authorization，按目标群模拟失败。"""

    def __init__(self, *, fail_to: set[str] | None = None) -> None:
        self.fail_to = fail_to or set()
        self.received: list[dict] = []
        self.auth: list[str] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                outer.received.append(body)
                outer.auth.append(str(self.headers.get("Authorization") or ""))
                to = str(body.get("to") or "")
                if to in outer.fail_to:
                    self.respond(500, {"ok": False, "code": "SEND_FAILED", "error": "boom"})
                    return
                self.respond(200, {"ok": True, "to": to, "messageId": "m-" + to,
                                   "cards": 1})

            def respond(self, status: int, payload: dict) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode("utf-8"))

            def log_message(self, *args) -> None:
                return

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01},
            daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/qqapi/send"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


class QQApiSettingsTests(unittest.TestCase):
    def test_disabled_is_skipped(self) -> None:
        self.assertEqual(qqapi.read_settings({}), (None, ""))

    def test_enabled_without_token_is_config_error(self) -> None:
        settings, error = qqapi.read_settings({
            "QQAPI_ENABLED": "1",
            "QQAPI_CONF": "/nonexistent/qqapi.conf",
            "QQ_NOTIFY_GROUPS": "111:1",
        })
        self.assertIsNone(settings)
        self.assertIn("token", error)

    def test_enabled_requires_token_and_reads_conf(self) -> None:
        with temp_dir() as path:
            conf = path / "qqapi.conf"
            conf.write_text(json.dumps({"token": TOKEN}), encoding="utf-8")
            settings, error = qqapi.read_settings({
                "QQAPI_ENABLED": "1",
                "QQAPI_CONF": str(conf),
                "QQ_NOTIFY_GROUPS": "721260245:0, 123456789:3",
            })
        self.assertEqual(error, "")
        self.assertIsNotNone(settings)
        assert settings is not None
        self.assertEqual(settings.url, qqapi.DEFAULT_URL)
        self.assertEqual(settings.token, TOKEN)
        self.assertEqual(settings.groups, ((721260245, 0), (123456789, 3)))

    def test_url_variants_and_loopback_guard(self) -> None:
        self.assertEqual(qqapi.normalize_url("http://127.0.0.1:5140/qqapi"),
                         "http://127.0.0.1:5140/qqapi/send")
        self.assertEqual(qqapi.normalize_url("http://127.0.0.1:5140/qqapi/send"),
                         "http://127.0.0.1:5140/qqapi/send")
        with self.assertRaises(qqapi.QQApiConfigError):
            qqapi.normalize_url("http://qq.example.test/qqapi")


class QQApiSendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = _QQAPIServer()
        self.addCleanup(self.server.close)
        self.settings = qqapi.Settings(
            url=self.server.url, token=TOKEN, groups=((111, 1), (222, 3)),
            nickname="DeepSeek 观测站")

    def test_send_text_filters_by_level_and_sets_bearer(self) -> None:
        result = qqapi.send_text(self.settings, "hello", level=2)
        self.assertEqual(len(result), 1)
        self.assertEqual(self.server.received, [{"to": "group:111", "text": "hello"}])
        self.assertEqual(self.server.auth, ["Bearer " + TOKEN])

    def test_send_forward_uses_forward_nodes(self) -> None:
        qqapi.send_forward(self.settings, ["卡头", "事件 1"], groups=(111,))
        body = self.server.received[0]
        self.assertEqual(body["to"], "group:111")
        self.assertEqual(body["forward"]["nodes"], ["卡头", "事件 1"])
        self.assertEqual(body["forward"]["sender"], "DeepSeek 观测站")
        self.assertNotIn("text", body)

    def test_partial_group_failure_reports_sent_groups(self) -> None:
        """部分群失败要报出已送达的群；全部失败则是可重试的 QQApiError。"""
        self.server.fail_to = {"group:222"}
        with self.subTest(case="test_partial_group_failure_reports_sent_groups"):
            with self.assertRaises(qqapi.QQApiPartialError) as ctx:
                qqapi.send_forward(self.settings, ["卡头"], groups=(111, 222))
            self.assertEqual(ctx.exception.sent_groups, (111,))
        self.server.fail_to = {"group:111", "group:222"}
        with self.subTest(case="test_all_failed_is_retryable_error"):
            with self.assertRaises(qqapi.QQApiError):
                qqapi.send_text(self.settings, "hello", groups=(111, 222))

    def test_token_not_in_error_text(self) -> None:
        self.server.fail_to = {"group:111"}
        with self.assertRaises(qqapi.QQApiError) as ctx:
            qqapi.send_text(self.settings, "hello", groups=(111,))
        self.assertNotIn(TOKEN, str(ctx.exception))


class QQApiNotifyRoutingTests(unittest.TestCase):
    def test_route_prefers_qqapi_when_enabled(self) -> None:
        with mock.patch.dict("os.environ", {
            "QQAPI_ENABLED": "1",
            "QQAPI_URL": "http://127.0.0.1:5140/qqapi",
            "QQAPI_TOKEN": TOKEN,
            "QQ_NOTIFY_GROUPS": "111:1",
        }, clear=False):
            self.assertEqual(notify._qq_route()[0], "qqapi")
            ready, detail = notify.describe_qq_channel()
        self.assertTrue(ready)
        self.assertIn("QQ API", detail)

    def test_notify_event_uses_qqapi_default_sender(self) -> None:
        with temp_db() as db:
            seed_published_event(
                db, "e1", 2, "输入价格从每百万 1 元上调到 2 元", impact="调用成本上升")
            server = _QQAPIServer()
            self.addCleanup(server.close)
            with mock.patch.dict(os.environ, {
                "QQAPI_ENABLED": "1",
                "QQAPI_URL": server.url,
                "QQAPI_TOKEN": TOKEN,
                "QQ_NOTIFY_GROUPS": "111:1",
            }, clear=False):
                ok = notify.notify_event(db, "e1", mailer=lambda *args: None)
        self.assertTrue(ok)
        self.assertEqual(server.received[0]["to"], "group:111")
        self.assertIn("输入价格从每百万 1 元上调到 2 元", server.received[0]["text"])

    def test_qqapi_cards_keep_same_layout_and_group_threshold(self) -> None:
        with temp_db() as db:
            for event_id, level in (("e1", 1), ("e2", 3)):
                seed_published_event(db, event_id, level, f"事件 {event_id} 的省流")
            settings = qqapi.Settings(
                url="http://127.0.0.1:5140/qqapi/send", token=TOKEN,
                groups=((111, 1), (222, 3)))
            calls: list[tuple[tuple[int, ...], list[str]]] = []

            def fake_send(settings, nodes, level=None, groups=None):
                calls.append((tuple(groups or ()), list(nodes)))
                return []

            with mock.patch.object(notify, "_qq_route",
                                   return_value=("qqapi", settings.url)), \
                    mock.patch.object(qqapi, "read_settings",
                                      return_value=(settings, "")), \
                    mock.patch.object(qqapi, "send_forward", side_effect=fake_send):
                cards = notify.notify_qq_cards(db, store.list_undelivered(db))

        self.assertEqual(cards, 2)
        self.assertEqual([len(nodes) for _, nodes in calls], [3, 2])
        self.assertIn("2 条新动向", calls[0][1][0])
        self.assertIn("1 条新动向", calls[1][1][0])
        # 卡头是折叠预览：级别与标题都要露出来，不点开也知道发生了什么。
        self.assertIn("3 级 重要｜事件 e2 的省流", calls[0][1][0])
        self.assertIn("1 级 轻微｜事件 e1 的省流", calls[0][1][0])


if __name__ == "__main__":
    unittest.main()
