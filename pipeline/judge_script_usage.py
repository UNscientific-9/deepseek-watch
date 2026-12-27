"""判读日志中临时脚本使用的固定计数。"""

import json
import re
import shlex
from collections.abc import Iterable, Mapping
from pathlib import Path

ANSWER, DIFF, JSON, SEARCH, OTHER = "answer", "diff", "json", "search", "other"
PURPOSES = (ANSWER, DIFF, JSON, SEARCH, OTHER)
SEARCH_LINE, SEARCH_FRAGMENT, SEARCH_REGEX, SEARCH_LOCATE, SEARCH_OTHER = (
    "line", "fragment", "regex", "locate", "other")
SEARCH_LABELS = {SEARCH_LINE: "按行", SEARCH_FRAGMENT: "字符截取", SEARCH_REGEX: "正则",
                 SEARCH_LOCATE: "字面定位", SEARCH_OTHER: "其他"}
SEARCH_KINDS = tuple(SEARCH_LABELS)
SEARCH_KINDS_KEY = "search_kinds"
_BASH, _WRITE, _TOTAL, _BY_PURPOSE = (
    "bash_scripts",
    "write_scripts",
    "script_total",
    "script_purposes",
)
_SUFFIXES = frozenset((".py", ".pyw", ".js", ".mjs", ".cjs", ".ts", ".awk"))
_SHEBANG = re.compile(r"^#!\s*[^\n]*(?:python|node|awk)(?![A-Za-z])", re.I)
_PYTHON = re.compile(r"^(?:python(?:\d+(?:\.\d+)?)?|pypy\d*)$", re.I)
_NODE = re.compile(r"^node(?:js)?\d*$", re.I)
_AWK = frozenset(("awk", "gawk", "mawk", "nawk"))
_ENV = re.compile(r"^[A-Za-z_]\w*=")
_HEREDOC = re.compile(
    r"(?ms)^([^\n]*<<-?[ \t]*(?P<q>['\"]?)(?P<d>[A-Za-z_]\w*)(?P=q)[^\n]*)\n(?P<b>.*?)(?:^[ \t]*(?P=d)[ \t]*\r?$|\Z)"
)
_ANSWER_RE = re.compile(
    r"(?i)(?<![a-z])(?:analysis|answer(?:s)?|pending[-_ ]?evidence|draft|review(?:er)?|summary_points|conclusion|evidence)(?![a-z])|答案|判读|证据|复核|初稿|终稿|待补证|结论"
)
_DIFF_RE = re.compile(
    r"(?i)\.diff(?:$|[^a-z0-9_])|(?<![a-z])(?:diff|difflib|sequencematcher|unified_diff|ndiff|linecmp|linediff|tokdiff|hunk|hunks|patch)(?![a-z])|@@|差异|对比|比对|补丁"
)
_JSON_RE = re.compile(r"(?i)(?<![a-z])json(?![a-z])")
_SEARCH_RE = re.compile(
    r"(?i)(?<![a-z])(?:grep|rg|sed|head|tail|cut|sort|uniq|wc|find|search|scan|locate|extract|slice|substr|substring|splitlines|readlines|linecache|match|index|rfind|findall|finditer)(?![a-z])|\.(?:find|rfind|index|search|match|findall|finditer|slice|substr|substring|splitlines|readlines)\s*\(|\[\s*[^\]\n]*:[^\]\n]*\]|搜索|定位|截取|提取|查找|筛选|切片|上下文|行号"
)
_REGEX_RE = re.compile(
    r"(?i)(?:"
    r"(?<![a-z0-9_])(?:re|regex|regexp)\s*\.\s*(?:compile|search|match|fullmatch|findall|finditer|sub|subn|split)\b"
    r"|(?<![a-z0-9_])(?:preg_match|findall|finditer|fullmatch)\s*\("
    r"|(?<![a-z0-9_])new\s+regexp\b"
    r"|\.\s*(?:match|search|exec|test)\s*\("
    r"|(?<![a-z0-9_.-])egrep\b(?=\s|['\"]\s*,)"
    r"|(?<![a-z0-9_.-])grep\b(?=\s|['\"]\s*,)[^;&|\n]*(?:\s['\"]?-(?-i:[A-Za-z]*[EP][A-Za-z]*)\b|--(?:extended|perl)-regexp\b)"
    r"|(?<![a-z0-9_.-])sed\b(?=\s|['\"]\s*,)[^;&|\n]*(?:\s['\"]?-(?-i:[A-Za-z]*[Er][A-Za-z]*)\b|--regexp-extended\b)"
    r"|(?<![a-z0-9_.-])rg\b(?=\s|['\"]\s*,)(?![^;&|\n]*(?:\s['\"]?-(?-i:[A-Za-z]*F[A-Za-z]*)\b|--fixed-strings\b))"
    r")"
)
_AWK_REGEX_RE = re.compile(r"(?:~|\b(?:gsub|sub|match|split)\s*\()")
_LINE_RE = re.compile(
    r"(?i)(?:"
    r"(?<![a-z0-9_])(?:splitlines|readlines|linecache|lineno|line_no|line_number)\b"
    r"|\.\s*(?:splitlines|readlines)\s*\("
    r"|(?<![a-z0-9_])(?:lines?|rows?)\s*\[[^\]\n]*:[^\]\n]*\]"
    r"|(?<![a-z0-9_])for\b[^\n]*\b(?:line|row)\b[^\n]*\bin\b"
    r"|(?<![a-z0-9_.-])sed\b(?=\s|['\"]\s*,)"
    r"|(?<![a-z0-9_.-])nl\b(?=\s|['\"]\s*,)"
    r"|(?<![a-z0-9_.-])(?:head|tail)\b(?=\s|['\"]\s*,)(?![^;&|\n]*(?:\s['\"]?-(?-i:[A-Za-z]*c[A-Za-z]*)(?=[0-9]|\s|['\"]|$)|--bytes\b))"
    r"|\.split\s*\(\s*['\"]\\n['\"]"
    r")"
)
_AWK_LINE_RE = re.compile(r"(?<![A-Za-z0-9_])(?:NR|FNR|getline)\b")
_FRAGMENT_RE = re.compile(
    r"(?i)(?:"
    r"\.\s*(?:slice|substr|substring)\s*\("
    r"|(?<![a-z0-9_])(?:slice|substr|substring)\s*\("
    r"|\[\s*[^\]\n]*:[^\]\n]*\]"
    r"|(?<![a-z0-9_.-])cut\b(?=\s|['\"]\s*,)[^;&|\n]*(?:\s['\"]?-(?-i:[A-Za-z]*c[A-Za-z]*)(?=[0-9]|\s|['\"]|$)|--characters(?:=|\b))"
    r"|(?<![a-z0-9_.-])(?:head|tail)\b(?=\s|['\"]\s*,)[^;&|\n]*(?:\s['\"]?-(?-i:[A-Za-z]*c[A-Za-z]*)(?=[0-9]|\s|['\"]|$)|--bytes\b)"
    r")"
)
_LOCATE_RE = re.compile(
    r"(?i)(?:"
    r"\.\s*(?:find|rfind|index)\s*\("
    r"|(?<![a-z0-9_])(?:find|rfind|index|locate|search|scan|extract)\s*\("
    r"|(?<![a-z0-9_.-])(?:find|locate|grep|rg)\b(?=\s|['\"]\s*,)"
    r"|(?<![a-z0-9_])(?:rglob|glob|walk)\s*\("
    r")"
)
_AWK_LOCATE_RE = re.compile(
    r"(?i)(?:\.\s*)?(?:find|rfind|index|locate|search|scan|extract)\s*\("
)


def empty_usage() -> dict:
    return {
        _BASH: 0,
        _WRITE: 0,
        _TOTAL: 0,
        _BY_PURPOSE: {p: 0 for p in PURPOSES},
        SEARCH_KINDS_KEY: empty_search_usage(),
    }


def empty_search_usage() -> dict[str, int]:
    return {kind: 0 for kind in SEARCH_KINDS}


def _search_count(value: object) -> int:
    return value if type(value) is int and value > 0 else 0


def search_usage(stats: Mapping[str, object] | None) -> dict[str, int]:
    """读取单条记录的 search 细分；旧记录或非法值按 0 处理。"""
    if not isinstance(stats, Mapping):
        return empty_search_usage()
    source = stats.get(SEARCH_KINDS_KEY)
    if not isinstance(source, Mapping):
        return empty_search_usage()
    return {kind: _search_count(source.get(kind)) for kind in SEARCH_KINDS}


def summarize_search(
    records: Iterable[Mapping[str, object]] | Mapping[str, object],
) -> dict[str, int]:
    """汇总多条新旧判读记录的 search 细分；缺字段的老记录不臆造分类。"""
    totals = empty_search_usage()
    items = (records,) if isinstance(records, Mapping) else records
    for record in items:
        counts = search_usage(record)
        for kind in SEARCH_KINDS:
            totals[kind] += counts[kind]
    return totals


def search_breakdown(records: Iterable[Mapping[str, object]]) -> str:
    counts = summarize_search(records)
    total = sum(counts.values())
    if not total:
        return ""
    detail = "、".join(f"{label} {counts[key]}" for key, label in SEARCH_LABELS.items())
    return f"有细分记录的定位脚本 {total} 次（{detail}）"


def _ensure(stats: dict) -> None:
    for key in (_BASH, _WRITE, _TOTAL):
        if type(stats.get(key)) is not int:
            stats[key] = 0
    purposes = stats.get(_BY_PURPOSE)
    if not isinstance(purposes, dict):
        purposes = {}
        stats[_BY_PURPOSE] = purposes
    for purpose in PURPOSES:
        if type(purposes.get(purpose)) is not int:
            purposes[purpose] = 0
    stats[SEARCH_KINDS_KEY] = search_usage(stats)


def _base(token: str) -> str:
    return token.replace("\\", "/").rsplit("/", 1)[-1].lower()


def _suffix(token: str) -> str:
    name = _base(token)
    return "." + name.rsplit(".", 1)[-1] if "." in name else ""


def _strip_heredocs(command: str) -> tuple[str, list[str]]:
    bodies: list[str] = []
    return _HEREDOC.sub(lambda m: bodies.append(m.group("b")) or m.group(1) + "\n", command), bodies


def _segments(command: str) -> list[list[str]]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()\n")
    lexer.whitespace, lexer.whitespace_split, lexer.commenters = " \t\r", True, "#"
    out, current = [], []
    for token in lexer:
        if token and all(char in ";&|()\n" for char in token):
            if current:
                out.append(current)
                current = []
        else:
            current.append(token)
    return out + ([current] if current else [])


def _python_script(args: list[str]) -> bool:
    for arg in args:
        if arg == "-" or arg.startswith("<<"):
            return True
        if arg.startswith("-") and arg != "-":
            if not arg.startswith("--") and "c" in arg[1:]:
                return True
            if not arg.startswith("--") and "m" in arg[1:]:
                return False
            continue
        return _suffix(arg) in (".py", ".pyw") and _base(arg) != "q.py"
    return False


def _node_script(args: list[str]) -> bool:
    for arg in args:
        if arg in ("-v", "--version", "-h", "--help"):
            return False
        if arg in ("-e", "--eval", "-p", "--print", "-") or arg.startswith(
            ("--eval=", "--print=", "<<")
        ):
            return True
        if arg.startswith(("-e", "-p")) and len(arg) > 2:
            return True
        if not arg.startswith("-") and _suffix(arg) in (".js", ".mjs", ".cjs", ".ts"):
            return True
    return False


def _awk_script(args: list[str]) -> bool:
    if any(arg in ("--version", "--help", "-V", "-h") for arg in args):
        return False
    return any(arg == "-f" or arg.startswith("-f") or not arg.startswith("-") for arg in args)


def _search_kind(text: str, *, awk: bool) -> str:
    if _REGEX_RE.search(text) or (awk and _AWK_REGEX_RE.search(text)):
        return SEARCH_REGEX
    if _LINE_RE.search(text) or (awk and _AWK_LINE_RE.search(text)):
        return SEARCH_LINE
    if _FRAGMENT_RE.search(text):
        return SEARCH_FRAGMENT
    locate_re = _AWK_LOCATE_RE if awk else _LOCATE_RE
    if locate_re.search(text):
        return SEARCH_LOCATE
    return SEARCH_OTHER


def _classify_detail(text: str, *, awk: bool) -> tuple[str, str | None]:
    if _ANSWER_RE.search(text):
        return ANSWER, None
    if _DIFF_RE.search(text):
        return DIFF, None
    if _JSON_RE.search(text):
        return JSON, None
    if awk or _SEARCH_RE.search(text):
        return SEARCH, _search_kind(text, awk=awk)
    return OTHER, None


def _classify_command(command: str) -> tuple[str | None, str | None]:
    if not isinstance(command, str) or not command.strip():
        return None, None
    text, bodies = _strip_heredocs(command)
    try:
        segments = _segments(text)
    except ValueError:
        return None, None
    evidence, awk = [], False
    for segment in segments:
        index = 0
        while index < len(segment) and _ENV.match(segment[index]):
            index += 1
        if index >= len(segment):
            continue
        name, args = _base(segment[index]), segment[index + 1 :]
        if _PYTHON.match(name) and _python_script(args):
            evidence.extend(segment)
        elif _NODE.match(name) and _node_script(args):
            evidence.extend(segment)
        elif name in _AWK and _awk_script(args):
            evidence.extend(segment)
            awk = True
    if not evidence:
        return None, None
    evidence.extend(bodies)
    return _classify_detail("\n".join(evidence), awk=awk)


def classify_script(command: str) -> str | None:
    """识别一条 bash 命令中的现场脚本并返回固定用途。"""
    return _classify_command(command)[0]


def _write_usage(args: dict) -> tuple[str | None, str | None]:
    path = next((args[k] for k in ("path", "file_path") if isinstance(args.get(k), str)), "")
    content = next((args[k] for k in ("content", "text") if isinstance(args.get(k), str)), "")
    if not path or (
        _suffix(path) not in _SUFFIXES and not _SHEBANG.match(content.lstrip("\ufeff"))
    ):
        return None, None
    return _classify_detail(path + "\n" + content, awk=_suffix(path) == ".awk")


def record_usage(stats: dict, item: dict) -> None:
    """把一条日志事件并入固定统计，只写固定计数键。"""
    if not isinstance(stats, dict):
        return
    if not isinstance(item, dict) or item.get("type") != "tool_execution_start":
        return
    tool, args = item.get("toolName"), item.get("args")
    if not isinstance(args, dict):
        return
    purpose, search_kind, counter = None, None, ""
    if tool == "bash" and isinstance(args.get("command"), str):
        purpose, search_kind = _classify_command(args["command"])
        counter = _BASH
    elif tool == "write":
        purpose, search_kind = _write_usage(args)
        counter = _WRITE
    if purpose is None:
        return
    _ensure(stats)
    stats[counter] += 1
    stats[_TOTAL] += 1
    stats[_BY_PURPOSE][purpose] += 1
    if purpose == SEARCH:
        kind = search_kind if search_kind in SEARCH_KINDS else SEARCH_OTHER
        stats[SEARCH_KINDS_KEY][kind] += 1


def script_summary(path: Path) -> dict:
    """逐行流式汇总 judge_agent.log，不保留命令、内容或路径。"""
    stats = empty_usage()
    try:
        with Path(path).open("r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                except (RecursionError, TypeError, ValueError):
                    continue
                record_usage(stats, item)
    except OSError:
        pass
    return stats
