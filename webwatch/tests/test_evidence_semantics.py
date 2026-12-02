"""frontend 语义差异与主包 i18n 引用的回归测试。

真实 11-25 主包样本放在 .tmp/team-audit/fixtures（不属于仓库源码，
缺失时相关用例 skip；本机复跑命令见任务报告）。
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest import mock

from webwatch import frontend_evidence as fe
from webwatch import frontend_runtime as fr

FIXTURE_DIR = Path(__file__).resolve().parents[2] / ".tmp" / "team-audit" / "fixtures"
OLD_MAIN = FIXTURE_DIR / "main.07dbace284.js"
NEW_MAIN = FIXTURE_DIR / "main.c918de4e90.js"
OLD_URL = "https://fe-static.deepseek.com/chat/static/main.07dbace284.js"
NEW_URL = "https://fe-static.deepseek.com/chat/static/main.c918de4e90.js"


def _item(key: str, url: str, digest: str, role: str, kind: str, name: str) -> dict:
    return {"key": key, "url": url, "hash": digest, "role": role, "kind": kind, "name": name}


def _snapshot(old_side: bool) -> dict:
    url = OLD_URL if old_side else NEW_URL
    digest = "07dbace284" if old_side else "c918de4e90"
    return {
        "engine": "rspack",
        "manifest": [_item("js:chat/static/main.js", url, digest, "entry", "js", "main.js")],
        "build_meta": {},
    }


def _build_real_evidence() -> dict:
    old_bytes = OLD_MAIN.read_bytes()
    new_bytes = NEW_MAIN.read_bytes()

    def fake_fetch(url, cache_dir=None, use_cache=True):
        if url == OLD_URL:
            return old_bytes
        if url == NEW_URL:
            return new_bytes
        raise RuntimeError(f"missing {url}")

    with mock.patch.object(fe, "_fetch_bytes", side_effect=fake_fetch):
        evidence = fe.build_evidence(
            _snapshot(True),
            _snapshot(False),
            cache_dir=None,
            source="chat",
            label="Chat 网页",
            old_commit="old",
            new_commit="new",
        )
    assert evidence is not None
    return evidence


class StringExtractorTests(unittest.TestCase):
    def test_single_quote_template_and_unicode_escapes(self) -> None:
        text = (
            "let a='单引号提示';"
            "let b=\x60模板提示\x60;"
            'let c="\\u65b0\\u63d0\\u793a";'
        )
        literals = fr.string_literals(text)
        self.assertIn("单引号提示", literals)
        self.assertIn("模板提示", literals)
        self.assertIn("新提示", literals)
        self.assertIn("单引号提示", fr.cjk_strings(text))
        self.assertIn("模板提示", fr.cjk_strings(text))

    def test_class_tokens_and_dom_attrs(self) -> None:
        text = 'className:"ds-login-devices__tag ds-login-devices__tag--blue",placeholder:"请输入","aria-label":n.title,onClick:t=>t'
        tokens = fr.class_tokens(text)
        self.assertIn("ds-login-devices__tag", tokens)
        self.assertIn("ds-login-devices__tag--blue", tokens)
        attrs = fr.dom_attrs(text)
        self.assertEqual({"className", "placeholder", "aria-label", "onClick"}, attrs)

    def test_nested_css_media_rules_are_extracted(self) -> None:
        old = "@media (max-width:600px){.a{color:red}}.b{color:red}"
        new = "@media (max-width:600px){.a{color:blue}}.b{color:red}"
        old_rules = fr.css_rules(old)
        new_rules = fr.css_rules(new)
        self.assertIn(".a{color:red}", old_rules)
        self.assertIn(".a{color:blue}", new_rules)
        self.assertNotIn(".a{color:blue}", old_rules)

    def test_stable_url_uses_content_digest(self) -> None:
        url = "https://fe-static.deepseek.com/platform/static/main.js"
        first = fe._entry(url, role="entry", content=b'appVersion:"1";let a="old";')
        second = fe._entry(url, role="entry", content=b'appVersion:"1";let a="new";')
        self.assertNotEqual(first["hash"], second["hash"])
        changed = fe._changed_entries(
            {"manifest": [first]}, {"manifest": [second]}
        )[2]
        self.assertEqual([item["key"] for item in changed], [first["key"]])

    def test_minifier_renames_do_not_enter_semantic_pieces(self) -> None:
        old = "let a=1;let b=a+1;text:c?l.loginDevicesLoginTime:c;"
        new = "let d=1;let e=d+1;text:f?o.loginDevicesLoginTime:f;"
        pieces = fr.code_diff_pieces(old, new)
        self.assertGreater(pieces["raw_added_count"], 0)
        self.assertEqual(pieces["semantic_added"], [])
        self.assertEqual(pieces["semantic_removed"], [])


class I18nAliasReferenceTests(unittest.TestCase):
    def test_hook_returned_pack_reference_falls_back_to_broad_count(self) -> None:
        definitions = (
            'let a={deleteAccountNoMoneyBackTitle:"充值余额无法恢复",'
            'deleteAccountNoMoneyBackDesc:"注销即视为放弃金额。"};'
        )
        old = definitions + "function f(){let n=v();return [[n.deleteAccountNoMoneyBackTitle,n.deleteAccountNoMoneyBackDesc]];}"
        new = definitions + "function f(){let n=v();return [];}"
        refs = fe._removed_i18n_refs(old, new)
        self.assertEqual(
            {item["key"] for item in refs},
            {"deleteAccountNoMoneyBackTitle", "deleteAccountNoMoneyBackDesc"},
        )


class RealMainSemanticTests(unittest.TestCase):
    @unittest.skipUnless(
        OLD_MAIN.is_file() and NEW_MAIN.is_file(),
        f"缺少真实 11-25 主包样本：{FIXTURE_DIR}",
    )
    def test_real_1125_main_semantics(self) -> None:
        evidence = _build_real_evidence()
        self.assertEqual(evidence["file_diffs"][0]["file"], "main.js")
        self.assertEqual(evidence["file_diffs"][0]["added_count"], 19)
        self.assertEqual(evidence["file_diffs"][0]["removed_count"], 24)

        refs = {item["key"] for item in evidence["removed_i18n_refs"]}
        self.assertIn("deleteAccountNoMoneyBackTitle", refs)
        self.assertIn("deleteAccountNoMoneyBackDesc", refs)

        self.assertIn("ds-login-devices__tag--blue", evidence["class_tokens"])
        semantic_text = json.dumps(evidence["semantic_changes"], ensure_ascii=False)
        self.assertIn("ds-login-devices__tag--blue", semantic_text)
        self.assertIn("deleteAccountNoMoneyBackTitle", semantic_text)
        self.assertIn("deleteAccountNoMoneyBackDesc", semantic_text)
        # 纯 minifier 变量改名不能出现在语义变化里。
        self.assertNotIn("loginDevicesLoginTime", semantic_text)
        self.assertNotIn("revokeQueue", semantic_text)

        snippets = " ".join(item["text"] for item in evidence["removed_code_snippets"])
        self.assertIn("deleteAccountNoMoneyBackTitle", snippets)
        self.assertIn("deleteAccountNoMoneyBackDesc", snippets)


class StableUrlSnapshotTests(unittest.TestCase):
    def test_same_url_content_change_enters_evidence(self) -> None:
        url = "https://fe-static.deepseek.com/platform/static/main.js"
        page = {"scripts": [url], "styles": [], "meta": {}}
        map_js = b'i.u=e=>"static/"+e+"."+({10:"aaaa1111"})[e]+".js";appVersion:"1";'
        bodies = iter(
            [
                map_js + b'let a=1;let b="old";',
                map_js + b'let a=1;let b="new";',
                map_js + b'let a=1;let b="old";',
                map_js + b'let a=1;let b="new";',
            ]
        )

        def fake_fetch(url_arg, cache_dir=None, use_cache=True):
            return next(bodies)

        with mock.patch.object(fe, "_fetch_bytes", side_effect=fake_fetch):
            first, none = fe.build_frontend_snapshot(
                {"source": "platform", "label": "Platform"}, page, None, None
            )
            second, evidence = fe.build_frontend_snapshot(
                {"source": "platform", "label": "Platform"},
                page,
                {"frontend": first, "commit_id": ""},
                None,
            )
        self.assertIsNone(none)
        self.assertIsNotNone(evidence)
        self.assertNotEqual(
            first["manifest"][0]["hash"], second["manifest"][0]["hash"]
        )
        self.assertEqual(evidence["totals"]["changed"], 1)


if __name__ == "__main__":
    unittest.main()
