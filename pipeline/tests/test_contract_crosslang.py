"""发布端字段 / 上限与站点 ingest.js 的跨语言契约比对（P-01）。

`pipeline/publish.py` 与 `watchcloud/src/ingest.js` 是两套语言里的同一份契约：

  - 发布端多造一个服务端不读的键 = 白写，也说明契约已经漂移；
  - 发布端上限比服务端大 = 服务端静默截断，或者整条事件被拒收（P1-8）。

以前靠人肉对照（test_publish.py 里手抄的 INGEST_EVENT_FIELDS），改一边忘了另一边
要等影子跑出来才发现。这里直接读两边源码比对：

  - JS 侧解析 `const MAX_X = N;` 常量；
  - JS 侧解析 `normalizeEventDetailed()` 返回对象里 `event` 的键；
  - Python 侧用 ast 解析 `build_payload()` 末尾 return 的字典键。

服务端内部一律 camelCase（levelLabel / evidenceJson …），发布端一律 snake_case
（level_label / evidence …），所以两边必须走显式映射表 `SNAKE_TO_CAMEL`，不能按
名字猜；服务端自己算出来的字段列在 `SERVER_ONLY_FIELDS` 里。

解析命中 0 条一律失败：不允许「正则没匹配上 → 空集合 → 集合比对全通过」这种
静默通过，那等于把契约测试变成装饰。
"""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

from pipeline import daily_report, levels, publish

REPO_ROOT = Path(__file__).resolve().parents[2]
INGEST_JS = REPO_ROOT / "watchcloud" / "src" / "ingest.js"
PUBLISH_PY = REPO_ROOT / "pipeline" / "publish.py"
CONSTANTS_JS = REPO_ROOT / "watchcloud" / "src" / "constants.js"

# 发布端 snake_case -> 服务端 camelCase。改字段必须两边一起改，这里是唯一对照表。
SNAKE_TO_CAMEL = {
    "id": "id", "slug": "slug", "source": "source", "kind": "kind",
    "level": "level", "level_label": "levelLabel", "title": "title",
    "summary": "summary", "impact": "impact", "action": "action",
    "signal_count": "signalCount", "changed_ts": "changedTs",
    "detected_ts": "detectedTs", "page_url": "pageUrl",
    "archive_url": "archiveUrl", "evidence": "evidenceJson",
    "payload": "payloadJson", "changes_detail": "changesDetail",
    "search_text": "searchText",
}

# 服务端自生字段：发布端不传，由 ingest.js 自己算（quality 取 payload.quality 的白名单值）。
SERVER_ONLY_FIELDS = {"quality"}

# 上限不是「相等」而是「发布端更严」的那几个：一个批次里多条事件共用服务端的
# 单事件预算，发布端必须留余量，否则服务端整条拒收。
STRICTER_LIMITS = {"MAX_CHANGE_GROUPS"}

# 两边名字不同、语义相同的上限：发布端上限不得大于服务端上限。
ALIASED_LIMITS = {"MAX_MODELS_SNAPSHOT": "MAX_MODELS_IN_SNAPSHOT"}

_CONST_RE = re.compile(r"^const\s+([A-Z][A-Z0-9_]*)\s*=\s*(\d[\d_]*)\s*;", re.MULTILINE)
_FUNCTION_RE = re.compile(r"export function normalizeEventDetailed\s*\(")
_EVENT_BLOCK_RE = re.compile(r"\n {4}event: \{\n([\s\S]*?)\n {4}\},")
_EVENT_KEY_RE = re.compile(r"^ {6}([A-Za-z_][A-Za-z0-9_]*)\s*[:,]", re.MULTILINE)


def parse_ingest_constants(source: str) -> dict[str, int]:
    """解析 ingest.js 顶层的 `const MAX_X = N;`；数字允许下划线分隔。"""
    return {
        name: int(value.replace("_", ""))
        for name, value in _CONST_RE.findall(source)
    }


def parse_ingest_event_fields(source: str) -> list[str]:
    """解析 normalizeEventDetailed() 返回的 event 对象的键（camelCase）。"""
    start = _FUNCTION_RE.search(source)
    if start is None:
        raise AssertionError("ingest.js 里找不到 normalizeEventDetailed()，契约比对无法进行")
    rest = source[start.end():]
    # 只取这一个函数的函数体，避免把 normalizeEvent / normalizeStatus 的键算进来。
    end = rest.find("\nexport function ")
    region = rest if end < 0 else rest[:end]
    block = _EVENT_BLOCK_RE.search(region)
    if block is None:
        raise AssertionError("normalizeEventDetailed() 里找不到 event 对象字面量")
    return _EVENT_KEY_RE.findall(block.group(1))


def parse_build_payload_fields(source: str) -> list[str]:
    """用 ast 解析 build_payload() 末尾 return 的字典键（snake_case）。"""
    tree = ast.parse(source)
    function = next(
        (node for node in ast.walk(tree)
         if isinstance(node, ast.FunctionDef) and node.name == "build_payload"), None)
    if function is None:
        raise AssertionError("publish.py 里找不到 build_payload()，契约比对无法进行")
    final: ast.Return | None = None
    for statement in function.body:
        if isinstance(statement, ast.Return) and isinstance(statement.value, ast.Dict):
            final = statement
    if final is None:
        raise AssertionError("build_payload() 没有以字典字面量返回，契约比对无法进行")
    keys: list[str] = []
    for key in final.value.keys:  # type: ignore[union-attr]
        if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
            raise AssertionError("build_payload() 的返回字典里有非字面量键，契约比对无法进行")
        keys.append(key.value)
    return keys


def _ingest_constants() -> dict[str, int]:
    return parse_ingest_constants(INGEST_JS.read_text(encoding="utf-8"))


def _ingest_event_fields() -> list[str]:
    return parse_ingest_event_fields(INGEST_JS.read_text(encoding="utf-8"))


def _build_payload_fields() -> list[str]:
    return parse_build_payload_fields(PUBLISH_PY.read_text(encoding="utf-8"))


class SourceParsingTests(unittest.TestCase):
    """解析器自己必须真的解析出东西：命中 0 条就是测试失效，不许静默通过。"""

    def test_parsers_really_parse_something(self) -> None:
        cases = (
            ("constants", "上限常量", _ingest_constants, 8,
             ("MAX_EVIDENCE", "MAX_EVIDENCE_CHARS", "MAX_CHANGE_GROUPS",
              "MAX_PAYLOAD_CHARS")),
            ("event_fields", "事件字段", _ingest_event_fields, 15,
             ("changesDetail", "payloadJson", "evidenceJson")),
            ("build_payload_fields", "发布字段", _build_payload_fields, 15,
             ("changes_detail", "payload", "search_text")),
        )
        for name, what, parse, minimum, expected in cases:
            with self.subTest(case=name):
                parsed = parse()
                self.assertGreaterEqual(len(parsed), minimum,
                                        f"只解析到 {len(parsed)} 个{what}，解析可能失效")
                for item in expected:
                    self.assertIn(item, parsed, f"没解析到 {item}")


class EventFieldContractTests(unittest.TestCase):
    """顶层字段：发布端不许多造、映射必须显式、服务端多出的键必须被承认。"""

    def test_mapping_covers_every_publish_field(self) -> None:
        fields = set(_build_payload_fields())
        self.assertEqual(
            fields - set(SNAKE_TO_CAMEL), set(),
            "build_payload() 新增了顶层字段，必须在 SNAKE_TO_CAMEL 里显式给出 "
            "snake_case -> camelCase 映射（服务端认不认也得一起确认）")
        self.assertEqual(
            set(SNAKE_TO_CAMEL) - fields, set(),
            "SNAKE_TO_CAMEL 里有 build_payload() 已不再输出的字段，映射表过期了")

    def test_publish_and_server_field_sets_line_up(self) -> None:
        server = set(_ingest_event_fields())
        sent = {SNAKE_TO_CAMEL[name] for name in _build_payload_fields()}
        self.assertEqual(
            sent - server, set(),
            "发布端多出服务端不读的顶层键；ingest.js 不会报错，只是这些内容永远上不了站")
        self.assertEqual(
            server - sent, SERVER_ONLY_FIELDS,
            "服务端 event 对象多出/少了发布端没有的字段：确认它是不是自生字段，"
            "是就加进 SERVER_ONLY_FIELDS，不是就在发布端补映射")


class FieldLimitContractTests(unittest.TestCase):
    """上限：同名必须相等，`MAX_CHANGE_GROUPS` 允许发布端更严。"""

    def test_same_name_limits_are_equal(self) -> None:
        constants = _ingest_constants()
        shared = sorted(name for name in constants if name.startswith("MAX_")
                        and hasattr(publish, name) and name not in STRICTER_LIMITS)
        self.assertGreaterEqual(len(shared), 5,
                                f"只找到 {len(shared)} 个两边同名的上限，比对面太窄：{shared}")
        for name in shared:
            self.assertEqual(
                getattr(publish, name), constants[name],
                f"{name}：发布端 {getattr(publish, name)} 与服务端 {constants[name]} 不一致；"
                "发布端大于服务端会被静默截断 / 整条拒收")

    def test_change_groups_leave_room_for_server(self) -> None:
        constants = _ingest_constants()
        self.assertIn("MAX_CHANGE_GROUPS", constants)
        self.assertLessEqual(
            publish.MAX_CHANGE_GROUPS, constants["MAX_CHANGE_GROUPS"],
            f"发布端 MAX_CHANGE_GROUPS={publish.MAX_CHANGE_GROUPS} 超过服务端 "
            f"{constants['MAX_CHANGE_GROUPS']}")
        self.assertLess(
            publish.MAX_CHANGE_GROUPS, constants["MAX_CHANGE_GROUPS"],
            "发布端必须比服务端更严：单事件的变化组要装进服务端一批 50 条 statement")

    def test_aliased_limits_never_exceed_server(self) -> None:
        constants = _ingest_constants()
        for local, remote in ALIASED_LIMITS.items():
            with self.subTest(local=local):
                self.assertIn(remote, constants, f"ingest.js 里没解析到 {remote}")
                self.assertLessEqual(
                    getattr(publish, local), constants[remote],
                    f"发布端 {local}={getattr(publish, local)} 超过服务端 "
                    f"{remote}={constants[remote]}")


_LEVELS_BLOCK_RE = re.compile(r"export const LEVELS = \{(.*?)\n\};", re.DOTALL)
_LEVEL_ITEM_RE = re.compile(r'(\d):\s*\{\s*label:\s*"([^"]+)"')
_STATUS_BLOCK_RE = re.compile(r"export const STATUS_LABELS = \{(.*?)\n\};", re.DOTALL)
_STATUS_ITEM_RE = re.compile(r'(\w+):\s*"([^"]+)"')


def parse_level_labels(source: str) -> dict[int, str]:
    """解析 constants.js 的 LEVELS 标签（数字键）。解析不到就报错，不许静默通过。"""
    block = _LEVELS_BLOCK_RE.search(source)
    if block is None:
        raise AssertionError("constants.js 里找不到 LEVELS，展示文案契约无法比对")
    labels = {int(key): value for key, value in _LEVEL_ITEM_RE.findall(block.group(1))}
    if len(labels) != 4:
        raise AssertionError("LEVELS 应解析出 4 个级别，实际 " + str(len(labels)))
    return labels


def parse_status_labels(source: str) -> dict[str, str]:
    """解析 constants.js 的 STATUS_LABELS。"""
    block = _STATUS_BLOCK_RE.search(source)
    if block is None:
        raise AssertionError("constants.js 里找不到 STATUS_LABELS，展示文案契约无法比对")
    labels = dict(_STATUS_ITEM_RE.findall(block.group(1)))
    if len(labels) < 4:
        raise AssertionError("STATUS_LABELS 应解析出至少 4 个状态，实际 " + str(len(labels)))
    return labels


class DisplayLabelContractTests(unittest.TestCase):
    """日报邮件里的级别 / 状态文案必须与站点完全一致。

    2026-12-08 实况：站点 STATUS_LABELS 用「延迟 / 待采集」，日报邮件却写
    「警告 / 未知」，同一来源同一天两套说法。这个测试把两端钉在一起：
    以后改任何一边，另一边没跟上就会红。
    """

    def test_labels_match_site(self) -> None:
        source = CONSTANTS_JS.read_text(encoding="utf-8")
        cases = (("status_labels", daily_report._STATUS_LABELS, parse_status_labels),
                 ("level_labels", levels.LEVEL_LABEL, parse_level_labels))
        for name, local, parse in cases:
            with self.subTest(case=name):
                self.assertEqual(local, parse(source),
                                 "文案与站点 constants.js 不一致：改一边必须同步另一边")


if __name__ == "__main__":
    unittest.main()
