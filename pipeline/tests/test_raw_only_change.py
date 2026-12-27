"""task-24：原始哈希 / 归一化哈希双存 + raw_only_change 的回归用例。

要证明四件事：
1. 只变了易变值（访客 IP / CSRF / 请求时间戳）的一轮：不报内容变化，但一定产出
   raw_only_change（事实：原始哈希变了、归一化后一致）；判几级归判读；
2. 文件内容的真实变化绝不能被归一化洗掉（宁可多报，不许漏）：真变化一律产出
   file_change 事实（action=change、前后哈希不同），不许降成 raw_only；
3. 老基线（没有归一化哈希）迁移时不产生假事件，也不许把变化洗成 raw_only；
4. 双哈希判定只有 normalize.hash_state 一个入口（P-CMP-08）：三态真值表、与改前
   三种写法的逐值等价表，以及真路径用例（页面正文 / 页面外壳 / 前端包资产 /
   重建核对）。
"""

from __future__ import annotations

import itertools
import json
import unittest
from pathlib import Path
from unittest import mock

from pipeline import compare, config, normalize
from pipeline import fetch as fetchmod

from pipeline.tests.test_compare import CompareTestBase, FakeConn, html_response


SITEMAP = ('<urlset><url><loc>https://api-docs.deepseek.com/a/</loc></url></urlset>')
PAGE_URL = "https://api-docs.deepseek.com/zh-cn/a/"
BODY_IPV4 = b'var cfg={client_ip:"1.2.3.4"};'
BODY_IPV6 = b'var cfg={client_ip:"2001:db8::1"};'
BODY_REAL = b'var cfg={client_ip:"1.2.3.4"};var x=2;'

# 访客 IP 藏在页面内联 JSON 里：正文节点看不到它，只有 HTML 会变。
PAGE = ('<html><body><script>window.__cfg={"client_ip":"1.2.3.4"};</script>'
        "<p>正文内容足够长足够长足够长足够长足够长，价格 2 元 / 百万 tokens。</p>"
        "</body></html>")
PAGE_V6 = PAGE.replace("1.2.3.4", "2001:db8::1")
PAGE_REAL = PAGE.replace("价格 2 元", "价格 3 元")


def kinds(outcome) -> list[str]:
    return [str(signal.get("kind") or "") for signal in outcome.signals]


def only(outcome, kind: str) -> dict:
    found = [signal for signal in outcome.signals if signal.get("kind") == kind]
    if len(found) != 1:
        raise AssertionError("期望恰好一条 " + kind + "，实际：" + str(kinds(outcome)))
    return found[0]


class PageDualHashTests(CompareTestBase):
    """文档站页面（compare=page）：基线两个哈希都存，判定以归一化哈希为准。"""

    def _strip_norm_hashes(self) -> None:
        """抹掉基线里的归一化哈希，模拟升级前的老基线。"""
        path = self.data_dir / "baseline" / "docs.pages.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        for entry in data["objects"].values():
            entry.pop("html_sha_norm", None)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def _round(self, page: str) -> list:
        return [html_response(SITEMAP, headers={"Content-Type": "application/xml"}),
                html_response(page)]

    def _entry(self) -> dict:
        path = self.data_dir / "baseline" / "docs.pages.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        return data["objects"][PAGE_URL]

    def test_only_volatile_change_reports_raw_only_at_level_zero(self) -> None:
        task = self.docs_task()
        self.run_task(task, self._round(PAGE))
        before = self._entry()
        outcome = self.run_task(task, self._round(PAGE_V6))
        self.assertTrue(outcome.complete, outcome.notes)
        # 不能报成内容变化（新链路的内容变化只有一种 kind：file_change）
        self.assertNotIn("file_change", kinds(outcome))
        self.assertNotIn("page_html", kinds(outcome))
        signal = only(outcome, "raw_only_change")
        self.assertEqual(signal["page"], PAGE_URL)
        self.assertNotEqual(signal["before_sha"], signal["after_sha"])
        # 基线里两个哈希都在，且归一化哈希前后一致、原始哈希变了
        after = self._entry()
        self.assertEqual(before["html_sha_norm"], after["html_sha_norm"])
        self.assertNotEqual(before["html_sha"], after["html_sha"])
        self.assertTrue(after["html_sha_norm"])
        # 只变了易变值：不写新证据版本（否则每轮往 pending 塞一份同样的正文）
        self.assertEqual(outcome.evidence_blobs, [])

    def test_real_text_change_is_never_washed(self) -> None:
        """同时改了正文和 IP：必须报 file_change，绝不能因为 IP 被归一化就说没变。"""
        task = self.docs_task()
        self.run_task(task, self._round(PAGE))
        outcome = self.run_task(task, self._round(PAGE_REAL.replace("1.2.3.4", "::1")))
        self.assertNotIn("raw_only_change", kinds(outcome))
        signal = only(outcome, "file_change")
        # 事实：页面这一行的原始哈希真的变了（算不算变化、几级，归模型判断）。
        self.assertEqual(signal["action"], "change")
        self.assertEqual(signal["asset"], PAGE_URL)
        self.assertNotEqual(signal["before_sha"], signal["after_sha"])
        self.assertTrue(str(signal["path"]).endswith("page.html"))
        self.assertTrue(outcome.complete, outcome.notes)

    def test_unchanged_page_stays_quiet(self) -> None:
        """内容没变就不许报信号；老基线没有归一化哈希时也一样（当首次处理）。"""
        task = self.docs_task()
        self.run_task(task, self._round(PAGE))
        self.assertEqual(self.run_task(task, self._round(PAGE)).signals, [])
        # 老基线缺归一化哈希：迁移轮要把归一化哈希补进基线，下一轮才能按归一化判定。
        self._strip_norm_hashes()
        outcome = self.run_task(task, self._round(PAGE))
        self.assertEqual(outcome.signals, [], "缺归一化哈希不能当成「变了」")
        self.assertTrue(self._entry().get("html_sha_norm"))

    def test_old_baseline_without_norm_hash_never_washes_a_change(self) -> None:
        """迁移轮缺归一化哈希：宁可报变化，也不许声称「只是易变值」（D46）。

        信号抽取层下线后基线不再落盘上一版正文，只剩原始 / 归一化两个 HTML 哈希，
        所以「现算上一版正文的归一化哈希」这条退路没有了：缺归一化哈希就证明不了
        「只变了 IP」，本轮必须如实报一条变化事实（宁可多报，不许漏）。补齐归一化
        哈希之后的下一轮，同样的 IP 抖动才降成 0 级 raw_only_change。
        """
        task = self.docs_task()
        # 正文里带一个 client_ip= 键值（裸 IP 按铁律不剔，见 normalize 的用例）。
        with_ip = PAGE.replace("正文内容足够长", "正文内容足够长 client_ip=1.2.3.4")
        with_ip_v6 = with_ip.replace("1.2.3.4", "2001:db8::1")
        with_ip_v4 = with_ip.replace("1.2.3.4", "5.6.7.8")
        self.run_task(task, self._round(PAGE))
        self.run_task(task, self._round(with_ip))  # 真变化：基线记住带 IP 的正文
        self._strip_norm_hashes()
        migrated = self.run_task(task, self._round(with_ip_v6))
        self.assertNotIn("raw_only_change", kinds(migrated),
                         "缺归一化哈希时没有资格说「只是易变值变化」")
        self.assertEqual(only(migrated, "file_change")["action"], "change")
        # 归一化哈希已补进基线：再换一个 IP 只是易变值变化，0 级留痕。
        outcome = self.run_task(task, self._round(with_ip_v4))
        self.assertEqual(kinds(outcome), ["raw_only_change"])


class FrontendDualHashTests(CompareTestBase):
    """chat 页面（compare=asset）：外壳与每个前端资源都存双哈希。"""

    ASSET = "https://chat.deepseek.com/static/js/main.11111111.js"
    PAGE = ('<html><body><div id="root"></div>'
            '<script>window.__cfg={"client_ip":"1.2.3.4"};</script>'
            '<script src="https://chat.deepseek.com/static/js/main.__NAME__.js">'
            "</script></body></html>")

    def _page(self, name: str) -> str:
        return self.PAGE.replace("__NAME__", name)

    def _round(self, page: str, body: bytes) -> list:
        return [html_response(page), FakeConn(body=body)]

    def _entry(self) -> dict:
        path = self.data_dir / "baseline" / "chat.page.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        return data["objects"]["https://chat.deepseek.com/"]

    def test_page_shell_volatile_change_is_raw_only(self) -> None:
        task = config.task("chat.page")
        first = self._page("11111111")
        self.run_task(task, self._round(first, b"var a=1;"))
        outcome = self.run_task(
            task, self._round(first.replace("1.2.3.4", "2001:db8::1"), b"var a=1;"))
        self.assertNotIn("file_change", kinds(outcome))
        self.assertNotIn("page_html", kinds(outcome))
        signal = only(outcome, "raw_only_change")
        self.assertEqual(signal["page"], "https://chat.deepseek.com/")
        entry = self._entry()
        self.assertTrue(entry.get("html_sha_norm"))

    def test_asset_volatile_change_is_raw_only_and_keeps_baseline_moving(self) -> None:
        task = config.task("chat.page")
        page = self._page("11111111")
        self.run_task(task, self._round(page, b'var cfg={client_ip:"1.2.3.4"};'))
        before = self._entry()["assets"][self.ASSET]
        outcome = self.run_task(
            task, self._round(page, b'var cfg={client_ip:"2001:db8::1"};'))
        self.assertNotIn("file_change", kinds(outcome), "只变了易变值不算内容变化")
        signal = only(outcome, "raw_only_change")
        self.assertEqual(signal["asset"], self.ASSET)
        after = self._entry()["assets"][self.ASSET]
        self.assertNotEqual(before["sha"], after["sha"])
        self.assertEqual(before["sha_norm"], after["sha_norm"])
        # 资源级也要进差异总账（页面对象那一行看不到单个文件）
        self.assertIn(self.ASSET, [item.key for item in outcome.ledger_objects])

    def test_asset_real_change_still_reported(self) -> None:
        """文件名没变、内容真变了：报 file_change（action=change、前后哈希不同）。"""
        task = config.task("chat.page")
        page = self._page("11111111")
        self.run_task(task, self._round(page, b"var a=1;"))
        outcome = self.run_task(task, self._round(page, b"var a=2;"))
        self.assertNotIn("raw_only_change", kinds(outcome))
        signal = only(outcome, "file_change")
        self.assertEqual(signal["action"], "change")
        self.assertEqual(signal["asset"], self.ASSET)
        self.assertNotEqual(signal["before_sha"], signal["after_sha"])


# ---------------------------------------------------------------- 三态入口
# P-CMP-08：改前「原始哈希变了、归一化后一致 = raw_only」的判定散在 8 个调用点，
# 三种写法：
#   ① normalize.raw_only_change(...) —— 页面正文 / 页面外壳 / 页面资源 / 重建核对
#      的字节分支 / 前端包资产内容，共 5 处；
#   ② 手写 old_norm and old_norm == new_norm —— 重建核对的文案分支、页面外壳的
#      elif，共 2 处；
#   ③ 手写 old_norm and new_norm and old_norm == new_norm —— 前端包语义线索分支，
#      1 处。
# 现在只剩 normalize.hash_state 一个入口。下面第一组用例只证明入口本身（三态真值
# 表 + 与改前三种写法的逐值等价），后面几组用生产函数跑真路径。
# 注：②③ 对应的调用点（重建核对的文案分支、前端包语义线索）已随信号抽取层下线，
# 这两个对照式只作为「入口取值仍与改前一致」的等价证明保留，不再指向生产分支。

# 逐值对照用的取值网格：空串 / None（老基线缺字段）/ 不同哈希 / 非 sha 旧值。
_RAW_VALUES = ("", None, "old-sha", "new-sha", "not-a-sha")
_NORM_VALUES = ("", None, "norm-a", "norm-b")


def _legacy_raw_only(old_raw, new_raw, old_norm, new_norm) -> bool:
    """改前 normalize.raw_only_change 的函数体，逐字抄录，**只当 oracle 用**。"""
    return (bool(old_norm) and str(old_raw or "") != str(new_raw or "")
            and old_norm == new_norm)


def _legacy_norm_match(old_norm, new_norm, *, strict: bool = False) -> bool:
    """改前两处手写判定（调用方已保证原始哈希不同）。

    strict=True 是前端包语义线索分支：多一个 new_norm 真值判断。
    """
    return bool(old_norm) and (bool(new_norm) or not strict) and old_norm == new_norm


class HashStateTruthTableTests(unittest.TestCase):
    """normalize.hash_state 的三态真值表（P-CMP-08）。

    这层只覆盖入口本身；生产调用点由下面的真路径用例覆盖。
    """

    def test_three_states(self) -> None:
        # 原始哈希相同：归一化哈希即使不同也轮不到它说话（与改前一致）。
        cases = {
            "原始哈希相同": (("sha-a", "sha-a", "norm-a", "norm-b"), normalize.HASH_SAME),
            "两版都缺原始哈希": ((None, None, "norm-a", "norm-b"), normalize.HASH_SAME),
            "都是空值": (("", "", "", ""), normalize.HASH_SAME),
            "只变了易变值": (("sha-old", "sha-new", "norm", "norm"), normalize.HASH_RAW_ONLY),
            "归一化后不同": (("sha-old", "sha-new", "norm-a", "norm-b"),
                       normalize.HASH_CHANGED),
        }
        for name, (args, expected) in cases.items():
            with self.subTest(case=name):
                self.assertEqual(normalize.hash_state(*args), expected)

    def test_old_baseline_without_norm_is_changed_not_raw_only(self) -> None:
        """D46 旧语义：老基线缺归一化哈希时没有资格说「只是易变值变化」。"""
        # 新侧归一化哈希缺失同理（生产里不该出现，但口径必须明确）。
        for old_norm, new_norm in [("", "norm"), (None, "norm"), ("norm", ""), ("", "")]:
            with self.subTest(old_norm=old_norm, new_norm=new_norm):
                self.assertEqual(
                    normalize.hash_state("sha-old", "sha-new", old_norm, new_norm),
                    normalize.HASH_CHANGED)

    def test_non_sha_old_value_is_not_validated(self) -> None:
        """入口不做 sha 形态校验（与改前一致）：要校验的地方由调用方守卫。"""
        # 空旧值 + 归一化一致：改前也算 raw_only（页面资源那条路径由 _sha_like 挡住）。
        for old_raw in ("上一版没记过 sha", ""):
            with self.subTest(old_raw=old_raw):
                self.assertEqual(normalize.hash_state(old_raw, "sha-new", "norm", "norm"),
                                 normalize.HASH_RAW_ONLY)

    def test_matches_legacy_raw_only_change_on_every_combination(self) -> None:
        """① 改前 5 处共用的 normalize.raw_only_change：逐值等价。"""
        for args in itertools.product(_RAW_VALUES, _RAW_VALUES, _NORM_VALUES, _NORM_VALUES):
            with self.subTest(old_raw=args[0], new_raw=args[1],
                              old_norm=args[2], new_norm=args[3]):
                self.assertEqual(normalize.hash_state(*args) == normalize.HASH_RAW_ONLY,
                                 _legacy_raw_only(*args))

    def test_matches_legacy_handwritten_forms_under_caller_guards(self) -> None:
        """② ③ 两处手写副本：在调用方「原始哈希不同」的守卫之后逐值等价。

        两个手写式都省掉了「原始哈希相同」这一项 —— 那是调用方守卫负责的：
        重建核对在 sha 相等时先返回、前端包语义线索在 sha 相等时先 continue。
        所以对照只在「原始哈希不同」的输入上做；原始哈希相同时入口给 same，
        而那两处调用点根本走不到判定。
        """
        grid = itertools.product(("new-sha", "another-sha", ""), _NORM_VALUES, _NORM_VALUES)
        for new_sha, old_norm, new_norm in grid:
            with self.subTest(new_sha=new_sha, old_norm=old_norm, new_norm=new_norm):
                raw_only = (normalize.hash_state("old-sha", new_sha, old_norm, new_norm)
                            == normalize.HASH_RAW_ONLY)
                self.assertEqual(raw_only, _legacy_norm_match(old_norm, new_norm))
                self.assertEqual(raw_only,
                                 _legacy_norm_match(old_norm, new_norm, strict=True))


class PageAssetRealPathTests(CompareTestBase):
    """A：页面级前端文件 _check_page_asset（生产路径 _compare_page → _compare_page_assets）。

    走的是整条页面任务真路径：sitemap + 页面 + 一个第一方脚本，三轮回放
    （首轮建基线 / 次轮记下资源 / 第三轮判定），断言的是产出信号，不是手抄判定式。
    """

    ASSET = "https://api-docs.deepseek.com/static/js/a.js"
    PAGE = ('<html><body><script src="' + ASSET + '"></script>'
            "<p>正文内容足够长足够长足够长足够长足够长，价格 2 元 / 百万 tokens。</p>"
            "</body></html>")
    def _round(self, body: bytes) -> list:
        return [html_response(SITEMAP, headers={"Content-Type": "application/xml"}),
                html_response(self.PAGE),
                FakeConn(body=body,
                         headers={"Content-Type": "application/javascript"})]

    def _baseline_path(self) -> Path:
        return self.data_dir / "baseline" / "docs.pages.json"

    def _warm_up(self, task: dict) -> None:
        # 第一轮只建基线、第二轮才把这个脚本记进 meta.asset_content。
        self.run_task(task, self._round(BODY_IPV4))
        self.run_task(task, self._round(BODY_IPV4))

    def test_volatile_change_is_raw_only(self) -> None:
        task = self.docs_task()
        self._warm_up(task)
        outcome = self.run_task(task, self._round(BODY_IPV6))
        self.assertNotIn("file_change", kinds(outcome), "只变了易变值不算内容变化")
        signal = only(outcome, "raw_only_change")
        self.assertEqual(signal["asset"], self.ASSET)

    def test_real_change_is_still_reported(self) -> None:
        """内容真变了：报 file_change（action=change、前后哈希不同）。"""
        task = self.docs_task()
        self._warm_up(task)
        outcome = self.run_task(task, self._round(BODY_REAL))
        self.assertNotIn("raw_only_change", kinds(outcome))
        signal = only(outcome, "file_change")
        self.assertEqual(signal["action"], "change")
        self.assertEqual(signal["asset"], self.ASSET)
        self.assertEqual(signal["page"], PAGE_URL)
        self.assertNotEqual(signal["before_sha"], signal["after_sha"])
        self.assertTrue(outcome.complete, outcome.notes)

    def test_old_baseline_without_norm_is_not_raw_only(self) -> None:
        """D46：老基线没记归一化哈希时不许把易变值变化洗成 raw_only。"""
        task = self.docs_task()
        self._warm_up(task)
        data = json.loads(self._baseline_path().read_text(encoding="utf-8"))
        data["meta"]["asset_content"][self.ASSET].pop("sha_norm", None)
        self._baseline_path().write_text(json.dumps(data, ensure_ascii=False),
                                         encoding="utf-8")
        outcome = self.run_task(task, self._round(BODY_IPV6))
        self.assertNotIn("raw_only_change", kinds(outcome))
        signal = only(outcome, "file_change")
        self.assertEqual(signal["action"], "change")
        self.assertEqual(signal["asset"], self.ASSET)


class RebuildVerifyRealPathTests(CompareTestBase):
    """B：重建核对 _verify_one_file 的字节分支（生产函数真路径）。

    覆盖的是 compare._verify_one_file 本身 —— 判定就在这个函数里，喂同一份输入
    断言它给出的 (内容一致, 是否真的核对过) 二元组，不是手抄判定式。第二个值用来
    区分「核对过但内容不同」和「没有上一版可比 / 没抓到」：后者不许声称内容一致。
    轮级覆盖另有 test_compare.py 的 DocsRebuildVerifyTests（纯重建三轮，穿过
    _verify_rebuild → _verify_one_file）与 test_review_20261202_final.py 直接调
    _verify_rebuild 的用例；本类把判定隔离到函数级，红了能直接指向这里，不必从
    整轮信号里反推。
    **本类没覆盖**：函数里两条更早的守卫 —— 「上一版没有字节指纹」
    （if not old_sha）与「抓取失败 / 超过体积上限」。它们与 raw_only 判定无关。
    """

    URL = "https://api-docs.deepseek.com/static/js/a.js"
    def _verify(self, kind: str, previous: dict, body: bytes) -> tuple:
        outcome = compare.Outcome(task_id="docs.pages", source="docs", cycle_at="T")
        stored = {self.URL: dict(previous)}
        with mock.patch.object(fetchmod, "fetch_with_retry",
                               side_effect=lambda *args, **kwargs: FakeConn(body=body)):
            return compare._verify_one_file(self.URL, self.URL, stored,
                                            self.docs_task(), outcome, kind)

    def test_byte_branch_three_states(self) -> None:
        """只变易变值 → 内容算一致；真变化 / 老基线缺归一化哈希都不许声称一致（D46）。"""
        sha, norm = normalize.dual_sha(BODY_IPV4)
        cases = {
            "只变了易变值": ({"kind": "sha", "sha": sha, "sha_norm": norm}, BODY_IPV6,
                       (True, True)),
            "内容真变了": ({"kind": "sha", "sha": sha, "sha_norm": norm}, BODY_REAL,
                      (False, True)),
            "老基线缺归一化哈希": ({"kind": "sha", "sha": sha}, BODY_IPV6, (False, True)),
        }
        for name, (previous, body, expected) in cases.items():
            with self.subTest(case=name):
                self.assertEqual(self._verify("image", previous, body), expected)


class PageShellOldBaselineRealPathTests(CompareTestBase):
    """F：页面外壳（前端包任务）在老基线缺 html_sha_norm 时的 D46 旧语义。

    真路径：整条 _compare_asset 回放两轮，第一轮建完基线后抹掉 html_sha_norm，
    第二轮只改内联脚本里的访客 IP —— 归一化后确实一致，但老基线没有归一化哈希，
    就不许降成 0 级 raw_only，必须照旧报一条变化事实（file_change）。
    """

    PAGE = ('<html><body><div id="root"></div>'
            '<script>window.__cfg={"client_ip":"1.2.3.4"};</script>'
            '<script src="https://chat.deepseek.com/static/js/main.11111111.js">'
            "</script></body></html>")

    def _round(self, page: str) -> list:
        return [html_response(page), FakeConn(body=b"var a=1;")]

    def test_old_baseline_without_norm_reports_page_change(self) -> None:
        task = config.task("chat.page")
        self.run_task(task, self._round(self.PAGE))
        path = self.data_dir / "baseline" / "chat.page.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["objects"]["https://chat.deepseek.com/"].pop("html_sha_norm", None)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        outcome = self.run_task(
            task, self._round(self.PAGE.replace("1.2.3.4", "2001:db8::1")))
        self.assertNotIn("raw_only_change", kinds(outcome))
        signal = only(outcome, "file_change")
        self.assertEqual(signal["action"], "change")
        self.assertEqual(signal["asset"], "https://chat.deepseek.com/")
        self.assertNotEqual(signal["before_sha"], signal["after_sha"])
