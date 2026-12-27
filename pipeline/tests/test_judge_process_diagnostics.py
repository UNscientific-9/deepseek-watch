"""判读进程失败与超时停止的诊断测试：保留脱敏分类原因，不回显原始输出。"""

from __future__ import annotations

import unittest

from pipeline import judge_agent


class ProcessFailureClassificationTests(unittest.TestCase):
    def test_failure_categories_do_not_echo_raw_output(self) -> None:
        cases = (
            ("Failed to connect to bus: No such file or directory", "systemd 连接失败"),
            ("Failed to execute /opt/judge_agent-agent/bin/judge_agent: No such file or directory",
             "判读进程无法启动"),
            ("Failed to start transient service unit: Unit already exists",
             "判读单元启动失败"),
            ("HTTP 401 unauthorized: secret-page-body", "判读模型鉴权失败"),
            ("HTTP 429 rate limit: secret-page-body", "判读模型限流或额度不足"),
            ("Failed with result 'oom-kill': secret-page-body", "判读进程内存不足"),
            ("unknown failure: secret-page-body", "判读进程异常退出"),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                reason = judge_agent._process_failure_reason(
                    "raw stdout secret-page-body", raw, phase="run")
                self.assertEqual(reason, expected)
                self.assertNotIn("secret-page-body", reason)

    def test_stop_rejection_does_not_echo_process_output(self) -> None:
        self.assertEqual(judge_agent._process_failure_reason(
            "", "Access denied: private detail", phase="stop"), "systemd 权限不足")
        self.assertEqual(judge_agent._process_failure_reason(
            "", "unknown failure: private detail", phase="stop"), "systemctl stop 失败")
