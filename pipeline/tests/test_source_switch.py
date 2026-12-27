"""六个检查功能各自可开关（2026-12-04 用户要求）。

口径：
- `PIPELINE_DISABLED_SOURCES` 写成逗号/空格分隔的来源 id，大小写不敏感；
- 写错来源名直接报错，宁可起不来也不静默关错一个来源；
- 关掉的来源不再被调度（不抓、不比对、不判读、不出事件），基线原样保留；
- 命令行 `--source` 是运维的显式操作，优先于开关；
- 六个全关时本轮没有可跑的任务，且不会被当成「没到齐」。
"""

from __future__ import annotations

import unittest
from datetime import datetime
from unittest import mock

from pipeline import config, run, store
from pipeline.tests.support import cleanup, temp_dir


class ParseSwitchTests(unittest.TestCase):
    """环境变量解析：分隔符、大小写、去重、未知来源报错。"""

    def test_parse_disabled_sources(self) -> None:
        cases = (
            # 空串 / 纯空白 = 一个都没关，等于全开。
            ("", ()),
            ("   ", ()),
            # 逗号、空格两种分隔都认，前后空格忽略。
            ("app,fingerprint", ("app", "fingerprint")),
            (" app ,  fingerprint ", ("app", "fingerprint")),
            ("app fingerprint", ("app", "fingerprint")),
            # 大小写不敏感且去重。
            ("App,APP, fingerprint", ("app", "fingerprint")),
            # 六个来源可以一次全关。
            (",".join(config.SOURCE_ORDER), tuple(config.SOURCE_ORDER)),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(config.parse_disabled_sources(raw), expected)

    def test_unknown_source_is_rejected(self) -> None:
        with self.assertRaises(ValueError) as caught:
            config.parse_disabled_sources("app,apps")
        self.assertIn("apps", str(caught.exception))

    def test_default_is_all_enabled(self) -> None:
        with mock.patch.object(config, "DISABLED_SOURCES", ()):
            self.assertTrue(all(config.source_enabled(sid) for sid in config.SOURCE_ORDER))
            self.assertEqual(config.enabled_sources(), tuple(config.SOURCE_ORDER))

    def test_disabled_source_is_excluded_in_order(self) -> None:
        with mock.patch.object(config, "DISABLED_SOURCES", ("app", "chat")):
            for source_id in ("app", "chat"):
                self.assertFalse(config.source_enabled(source_id), source_id)
            self.assertTrue(config.source_enabled("docs"))
            self.assertEqual(config.enabled_sources(),
                             ("docs", "platform", "harness", "fingerprint"))


class DueTaskSwitchTests(unittest.TestCase):
    """_due_tasks：关掉的来源不调度；--source 点名时优先。"""

    def setUp(self) -> None:
        self.tmp = temp_dir("source-switch-")
        self.addCleanup(cleanup, self.tmp)
        self.conn = store.open_db(self.tmp / config.DB_FILENAME)
        self.addCleanup(self.conn.close)

    def due_ids(self, *, only_sources: list[str] | None = None,
                disabled: tuple[str, ...] = ()) -> list[str]:
        tasks = (("docs", {"id": "docs.pages", "interval_seconds": 300}),
                 ("app", {"id": "app.versions", "interval_seconds": 1800}))
        with mock.patch.object(run.config, "ALL_TASKS", tasks), \
                mock.patch.object(config, "DISABLED_SOURCES", disabled):
            due = run._due_tasks(self.conn, only_sources=only_sources, force=False,
                                 now=datetime.fromisoformat("2026-12-04T12:00:00+08:00"))
        return [task["id"] for _source, task in due]

    def test_due_tasks(self) -> None:
        cases = (
            # 关掉的来源不调度。
            ("disabled_source_is_not_scheduled", None, ("app",), ["docs.pages"]),
            # 六个全关 = 本轮没有可跑的任务。
            ("all_disabled_schedules_nothing", None, ("docs", "app"), []),
            # --source app 是运维显式操作：即使配置里关着，也要跑。
            ("explicit_source_overrides_switch", ["app"], ("app",), ["app.versions"]),
            # --source 仍然只跑点名的那个来源。
            ("explicit_source_still_limited_to_named_source", ["docs"], ("app",),
             ["docs.pages"]),
        )
        for name, only_sources, disabled, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(self.due_ids(only_sources=only_sources, disabled=disabled),
                                 expected)
