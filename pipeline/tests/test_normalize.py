"""normalize.py 的测试：只剔三类易变值，其余一个字节都不许动。

这里的用例是「归一化铁律」的护栏（task-24）：
    - 三类值（访客 IP / CSRF / 请求时间戳）各一个正例；
    - **正文真实变化不许被洗掉**（最关键的反例）；
    - 同一份文本里多处出现都要处理；
    - 正文里的日期 / 普通数字 / 裸 IP 文本一律不动（宁可漏归一化）。

同类微用例已合并成表驱动：一行就是原用例的一组输入 / 期望，subTest 名可定位到行。
"""

from __future__ import annotations

import unittest

from pipeline import normalize


def assert_cases(case: unittest.TestCase, transform, cases) -> None:
    """一行一组输入 / 期望，subTest 名就是那一行的名字。"""
    for name, payload, expected in cases:
        with case.subTest(name=name):
            case.assertEqual(transform(payload), expected)


class HtmlNormalizeTests(unittest.TestCase):
    def test_normalize_html_client_ip(self) -> None:
        """client_ip 的键值对 / 代理头 / 边界形态：输入原文 → 期望输出。"""
        assert_cases(self, normalize.normalize_html, (
            ("json_key_value", '{"client_ip":"1.2.3.4","msg":"hi"}',
             '{"client_ip":"<CLIENT_IP>","msg":"hi"}'),
            # 竞品那一条的差异就是 IPv4 → IPv6，两种都要剔。
            ("ipv4", "client_ip=1.2.3.4&x=1", "client_ip=<CLIENT_IP>&x=1"),
            ("ipv6", "client_ip=2001:db8::1&x=1", "client_ip=<CLIENT_IP>&x=1"),
            ("proxy_headers_list", "x-forwarded-for: 1.2.3.4, 5.6.7.8",
             "x-forwarded-for: <CLIENT_IP>"),
            # 正文里光秃秃的 IP 没有键名，分不清是噪声还是内容 —— 不剔。
            ("bare_ip_in_body", "<p>您的 IP 是 1.2.3.4，如需帮助请联系我们。</p>",
             "<p>您的 IP 是 1.2.3.4，如需帮助请联系我们。</p>"),
            # IP 后面直接跟中文（没有空格）也要认，否则正文里的键值对会漏归一化。
            ("followed_by_chinese", "<p>正文 client_ip=1.2.3.4足够长</p>",
             "<p>正文 client_ip=<CLIENT_IP>足够长</p>"),
            ("inside_longer_token", "version=1.2.3.4.5", "version=1.2.3.4.5"),
            ("non_ip_value_after_key", "client_ip=not-an-ip value",
             "client_ip=not-an-ip value"),
        ))

    def test_normalize_html_csrf_token(self) -> None:
        assert_cases(self, normalize.normalize_html, (
            ("json_key_value", '{"csrfToken":"aBcD1234efgh"}',
             '{"csrfToken":"<CSRF_TOKEN>"}'),
            ("meta_tag", '<meta name="csrf-token" content="abc123xyz">',
             '<meta name="csrf-token" content="<CSRF_TOKEN>">'),
            ("meta_tag_reversed", '<meta content="abc123xyz" name="csrf-token">',
             '<meta content="<CSRF_TOKEN>" name="csrf-token">'),
            ("other_meta_tags", '<meta name="description" content="DeepSeek 官方文档">',
             '<meta name="description" content="DeepSeek 官方文档">'),
        ))

    def test_normalize_html_request_timestamp(self) -> None:
        assert_cases(self, normalize.normalize_html, (
            ("epoch_millis", '{"timestamp":1699999999999,"x":1}',
             '{"timestamp":<REQUEST_TS>,"x":1}'),
            ("iso_time", "request_time=2026-12-03T17:21:07+08:00",
             "request_time=<REQUEST_TS>"),
            # 文档站的「最后更新于」是内容，剔掉就是漏报。
            ("dates_in_body",
             "<p>最后更新于 2026-12-03，价格 2 元 / 百万 tokens，时间 12:30:45</p>",
             "<p>最后更新于 2026-12-03，价格 2 元 / 百万 tokens，时间 12:30:45</p>"),
            # ts / _t / t 这类短键在脚本里常是普通变量，剔掉等于洗掉真实代码改动。
            ("short_key_t", "var t=1699999999999;", "var t=1699999999999;"),
            ("short_key_ts", '{"ts":1699999999999}', '{"ts":1699999999999}'),
            ("long_number_normal_key", '{"build_id":"1699999999999"}',
             '{"build_id":"1699999999999"}'),
        ))


class RealChangeTests(unittest.TestCase):
    """最关键的反例：真实变化绝不能被归一化洗掉。"""

    def test_real_text_change_survives(self) -> None:
        before = '{"client_ip":"1.2.3.4","price":"2 元 / 百万 tokens"}'
        after = '{"client_ip":"2001:db8::1","price":"3 元 / 百万 tokens"}'
        self.assertNotEqual(normalize.normalize_html(before),
                            normalize.normalize_html(after))
        self.assertIn("2 元", normalize.normalize_html(before))
        self.assertIn("3 元", normalize.normalize_html(after))

    def test_only_volatile_values_normalize_to_same_text(self) -> None:
        before = ('{"client_ip":"1.2.3.4","csrf_token":"aaaa1111",'
                  '"request_time":1699999999999,"text":"同一段正文"}')
        after = ('{"client_ip":"::1","csrf_token":"bbbb2222",'
                 '"request_time":1700000000000,"text":"同一段正文"}')
        self.assertEqual(normalize.normalize_html(before),
                         normalize.normalize_html(after))

    def test_text_identity_when_nothing_to_normalize(self) -> None:
        """无易变值（含空串）必须原样返回。"""
        assert_cases(self, normalize.normalize_html, (
            ("plain_text", "<p>普通正文，没有任何易变值。</p>",
             "<p>普通正文，没有任何易变值。</p>"),
            ("empty_text", "", ""),
        ))


class MultipleOccurrencesTests(unittest.TestCase):
    def test_same_text_multiple_occurrences_all_replaced(self) -> None:
        assert_cases(self, normalize.normalize_html, (
            ("client_ip",
             "a client_ip=1.2.3.4 b client_ip=5.6.7.8 c client_ip=::1 d",
             "a client_ip=<CLIENT_IP> b client_ip=<CLIENT_IP> c "
             "client_ip=<CLIENT_IP> d"),
            ("csrf_and_timestamp",
             "csrf_token=a8f4c1d29e7b"
             "&timestamp=1699999999999&timestamp=1700000000000",
             "csrf_token=<CSRF_TOKEN>"
             "&timestamp=<REQUEST_TS>&timestamp=<REQUEST_TS>"),
        ))

    def test_key_quote_prefixes_and_adjacent_markers_are_preserved(self) -> None:
        # 新的匹配从键名开始；引号（包括不成对的 HTML/JS 截段）仍原样保留。
        q, s = chr(34), chr(39)
        for prefix in ("", q, s, q+s, s+q+q, "界"+q, "/"+s):
            for key, value, marker in (("client_ip", "192.0.2.17", "<CLIENT_IP>"),
                                       ("csrfToken", "TEST_VALUE_1234", "<CSRF_TOKEN>"),
                                       ("requestTime", "1700001234567", "<REQUEST_TS>")):
                tail = q + ":" + q
                src = prefix + key + tail + value + q + ";"
                with self.subTest(src=src):
                    self.assertEqual(normalize.normalize_html(src),
                                     prefix + key + tail + marker + q + ";")
        src = q + "myuser_ip" + q + ":" + q + "192.0.2.17" + q
        self.assertEqual(normalize.normalize_html(src), src)

    def test_idempotent(self) -> None:
        """已经是归一化结果的文本再跑一次不能变（占位符本身不能被当成易变值）。"""
        once = normalize.normalize_html(
            '{"client_ip":"1.2.3.4","csrfToken":"aBcD1234efgh","timestamp":1699999999999}')
        self.assertEqual(normalize.normalize_html(once), once)


class ByteLevelTests(unittest.TestCase):
    def test_normalize_bytes(self) -> None:
        assert_cases(self, normalize.normalize_bytes, (
            ("non_utf8", bytes([0xFF, 0x00, 0x01, 0xFE]),
             bytes([0xFF, 0x00, 0x01, 0xFE])),
            ("utf8_round_trip",
             '{"client_ip":"1.2.3.4","正文":"不变"}'.encode("utf-8"),
             '{"client_ip":"<CLIENT_IP>","正文":"不变"}'.encode("utf-8")),
        ))

    def test_dual_sha(self) -> None:
        cases = (
            # 易变值变了：原始哈希不同，归一化哈希必须相同。
            ("volatile_change", b'{"client_ip":"1.2.3.4"}',
             b'{"client_ip":"::1"}', True),
            # 真实变化：原始 / 归一化哈希都必须不同，不许被归一化洗掉。
            ("real_change", b"hello", b"hello world", False),
        )
        for name, before, after, norm_same in cases:
            with self.subTest(name=name):
                raw_before, norm_before = normalize.dual_sha(before)
                raw_after, norm_after = normalize.dual_sha(after)
                self.assertNotEqual(raw_before, raw_after, "原始哈希必须不同")
                if norm_same:
                    self.assertEqual(norm_before, norm_after, "归一化哈希必须相同")
                else:
                    self.assertNotEqual(norm_before, norm_after, "真实变化不许被归一化洗掉")


if __name__ == "__main__":
    unittest.main()
