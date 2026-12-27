"""fingerprint_probe 的无交互测试：不联网、不读取真实密钥。"""

from __future__ import annotations

import os
import unittest
from unittest import mock

from tools import fingerprint_probe as probe


class ReadApiKeyTests(unittest.TestCase):
    def test_uses_env_without_prompting(self) -> None:
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "  env-key  "}, clear=False):
            with mock.patch.object(probe.getpass, "getpass") as ask:
                self.assertEqual(probe.read_api_key(), "env-key")
        ask.assert_not_called()

    def test_prompts_without_echo_when_env_missing(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEEPSEEK_API_KEY", None)
            with mock.patch.object(probe.getpass, "getpass", return_value="  typed-key  ") as ask:
                self.assertEqual(probe.read_api_key(), "typed-key")
        ask.assert_called_once()
        self.assertIn("不回显", ask.call_args[0][0])

    def test_empty_input_returns_empty_string(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEEPSEEK_API_KEY", None)
            with mock.patch.object(probe.getpass, "getpass", return_value="   "):
                self.assertEqual(probe.read_api_key(), "")


if __name__ == "__main__":
    unittest.main()
