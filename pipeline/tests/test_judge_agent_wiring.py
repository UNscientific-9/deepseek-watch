"""agent 版判读接线的单元测试：引擎分流、任务卡与线索接线。"""

from __future__ import annotations

import unittest
from contextlib import contextmanager
from unittest import mock

from pipeline import judge, judge_agent

# 材料对与事件包：接线用例只关心「传进去的东西有没有到模型手里」。
PAIRS = [("a", "a", b"1", b"2")]
AGENT_ANSWER = {"evidence": [{"quote": "q", "locator": "new/a.js:1"}]}


def package() -> dict:
    """一份需模型的事件包；每次新造，避免 agent_workdir 之类的副作用串用例。"""
    return {"task_id": "platform.page", "source": "platform",
            "rule": {"level": 1, "reasons": ["页面正文变化"]}}


@contextmanager
def fake_agent(captured: dict):
    """把 build_workspace / run_pi / validate 换成假实现，并把调用参数收进 captured。"""

    def record(workdir, **kwargs):
        captured.update(kwargs)
        return AGENT_ANSWER

    with mock.patch.object(judge_agent, "build_workspace", side_effect=record), \
            mock.patch.object(judge_agent, "run_pi", side_effect=record), \
            mock.patch.object(judge.validate, "validate", return_value=[]):
        yield


class EngineRoutingTests(unittest.TestCase):
    """需模型事件只有一条路：材料齐就交给 agent，材料不齐就明确失败。

    2026-12-10 用户拍板删掉 API 兜底：材料配不出来时不再用压缩材料凑一条，
    而是返回 None 让事件留在队列里，等人工看。
    """

    ANSWER = {"level": 2, "title": "t"}

    def test_uses_agent_when_material_ready(self) -> None:
        with mock.patch.object(judge, "_agent_env_ok", return_value=True), \
                mock.patch.object(judge, "_judge_with_agent",
                                  return_value=self.ANSWER) as agent_call:
            got = judge._model_answer({}, PAIRS, conn=None, event_id="e", hints=None)
        self.assertEqual(got, self.ANSWER)
        agent_call.assert_called_once()

    def test_fails_without_material(self) -> None:
        """材料配不出来：明确失败，不降级成压缩材料。"""
        with mock.patch.object(judge, "_agent_env_ok", return_value=True), \
                mock.patch.object(judge, "_judge_with_agent") as agent_call:
            got = judge._model_answer({}, [], conn=None, event_id="e", hints=None)
        self.assertIsNone(got)
        agent_call.assert_not_called()

    def test_fails_without_systemd(self) -> None:
        """没有 systemd-run 的机器（本机演练 / 容器）同样明确失败，不偷偷换引擎。"""
        with mock.patch.object(judge, "_agent_env_ok", return_value=False), \
                mock.patch.object(judge, "_judge_with_agent") as agent_call:
            got = judge._model_answer({}, PAIRS, conn=None, event_id="e", hints=None)
        self.assertIsNone(got)
        agent_call.assert_not_called()

    def test_unit_name_is_unique_per_call(self) -> None:
        first = judge._agent_unit_name("pipeline:platform:x:1:20261210")
        second = judge._agent_unit_name("pipeline:platform:x:1:20261210")
        self.assertNotEqual(first, second)
        self.assertTrue(first.startswith("judge-"))


class HintWiringTests(unittest.TestCase):
    """任务卡线索要用比对层的事实清单，不能用旧判读的级别理由。"""

    def test_hints_reach_the_workspace(self) -> None:
        captured: dict = {}
        with fake_agent(captured):
            judge._judge_with_agent(package(), PAIRS, conn=None, event_id="e",
                                    hints=["前端版本 a → b"])
        self.assertEqual(captured["reasons"], ["前端版本 a → b"])
        # 代码不再给级别：工作区 metadata 里的 level 只是「尚未判读」的占位。
        self.assertEqual(captured["level"], 0)

    def test_no_rule_reason_fallback_without_hints(self) -> None:
        """没有事实线索就不给线索：证据包里的旧规则理由不能再被当成线索塞进去。"""
        captured: dict = {}
        with fake_agent(captured):
            judge._judge_with_agent(package(), PAIRS, conn=None, event_id="e")
        self.assertEqual(captured["reasons"], [])

    def test_task_card_reaches_run_pi_prompt(self) -> None:
        """任务卡不落盘：渲染结果必须作为 run_pi 的 prompt 传进去。"""
        captured: dict = {}
        with fake_agent(captured):
            judge._judge_with_agent(package(), PAIRS, conn=None, event_id="e",
                                    hints=["前端版本 a → b"])
        prompt = captured["prompt"]
        self.assertIn("- 任务：platform.page", prompt)
        self.assertIn("- 来源：platform", prompt)
        self.assertIn("- 变化线索：前端版本 a → b", prompt)
        # 任务卡里不能再出现代码给的级别，否则就是替模型做决定。
        self.assertNotIn("规则初判", prompt)


if __name__ == "__main__":
    unittest.main()
