"""judge_agent bash 超时扩展自测：真实 node 加载扩展并模拟 judge_agent 的 tool_call 钩子。"""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest

from pipeline import judge_agent

_NODE = shutil.which("node")


@unittest.skipUnless(_NODE, "本机没有 node，跳过 judge_agent 超时扩展执行自测")
class PiBashTimeoutTests(unittest.TestCase):
    def test_extension_clamps_bash_timeout(self) -> None:
        extension = judge_agent.BASH_TIMEOUT_EXTENSION
        self.assertTrue(extension.is_file(), extension)
        script = f"""
import ext, {{ DEFAULT_BASH_TIMEOUT_SECONDS }} from {json.dumps(extension.resolve().as_uri())};
const handlers = {{}};
ext({{ on(name, fn) {{ handlers[name] = fn; }} }});
const fire = (input, toolName = "bash") => {{
  const event = {{ toolName, input }};
  handlers.tool_call(event);
  return input;
}};
console.log(JSON.stringify({{
  default: DEFAULT_BASH_TIMEOUT_SECONDS,
  missing: fire({{ command: "sleep 1000" }}),
  tooLong: fire({{ command: "sleep 1000", timeout: 999 }}),
  shorter: fire({{ command: "echo hi", timeout: 30 }}),
  invalid: fire({{ command: "echo hi", timeout: 0 }}),
  nonBash: fire({{ path: "a" }}, "read"),
}}));
"""
        proc = subprocess.run(
            [_NODE, "--input-type=module", "-e", script],
            capture_output=True, text=True, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["default"], 120)
        self.assertEqual(out["missing"]["timeout"], 120)
        self.assertEqual(out["tooLong"]["timeout"], 120)
        self.assertEqual(out["shorter"]["timeout"], 30)
        self.assertEqual(out["invalid"]["timeout"], 120)
        self.assertNotIn("timeout", out["nonBash"])


if __name__ == "__main__":
    unittest.main()
