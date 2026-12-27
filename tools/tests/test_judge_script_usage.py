"""判读临时脚本固定计数的真实文件测试。"""

import json
import shutil
import unittest
import uuid
from pathlib import Path

from pipeline.judge_script_usage import (
    SEARCH_KINDS,
    classify_script,
    empty_search_usage,
    record_usage,
    script_summary,
    search_usage,
    summarize_search,
)

ROOT = Path(__file__).resolve().parents[2]
TMP_ROOT = ROOT / ".tmp"


def make_temp_dir() -> Path:
    TMP_ROOT.mkdir(parents=True, exist_ok=True)
    while True:
        path = TMP_ROOT / f"judge-script-usage-{uuid.uuid4().hex[:12]}"
        try:
            path.mkdir()
            return path
        except FileExistsError:
            continue


def bash_event(command: str) -> dict:
    return {
        "type": "tool_execution_start",
        "toolName": "bash",
        "args": {"command": command},
    }


def write_event(path: str, content: str) -> dict:
    return {
        "type": "tool_execution_start",
        "toolName": "write",
        "args": {"path": path, "content": content},
    }


class ScriptUsageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = make_temp_dir()
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_classify_common_scripts_and_priority(self) -> None:
        cases = [
            ("python3 -c 'print(1+1)'", "other"),
            ("python3 -c 'import json; print(json.load(open(\"metadata.json\")))'", "json"),
            ("python3 -c 'import difflib, json; print(json.load(open(\"full.diff\")))'", "diff"),
            (
                'python3 -c \'import json; d=json.load(open("analysis.json")); json.dump(d, open("analysis.json", "w"))\'',
                "answer",
            ),
            ("node -e 'console.log(JSON.parse(\"{}\"))'", "json"),
            ("awk '{print $1}' new/a.js", "search"),
            ("python3 /tmp/parse_diff.py", "diff"),
            ("python3 /tmp/check_answer.py", "answer"),
            ('python3 -c \'print(open("old/a").read(), open("new/a").read())\'', "other"),
        ]
        for command, expected in cases:
            with self.subTest(command=command):
                self.assertEqual(classify_script(command), expected)

    def test_heredoc_q_exclusion_and_combined_commands(self) -> None:
        self.assertEqual(
            classify_script(
                "python3 - <<'PY'\nimport json\nprint(json.load(open('metadata.json')))\nPY"
            ),
            "json",
        )
        self.assertEqual(
            classify_script("python3 - <<'PY'\nimport difflib\nprint('full.diff')\nPY"),
            "diff",
        )
        for command in (
            "python3 tools/q.py find 'json.loads('",
            "python3 -u tools/q.py get H1 | head -n 20",
            "python3 tools/q.py find 'python3 -c \"print(1)\"'",
        ):
            self.assertIsNone(classify_script(command))
        self.assertEqual(classify_script("python3 tools/q.py get H1 | awk '{print $1}'"), "search")
        self.assertEqual(
            classify_script(
                "python3 tools/q.py find 'full.diff' && node -e 'console.log(JSON.parse(\"{}\"))'"
            ),
            "json",
        )
        self.assertEqual(
            classify_script("python3 tools/q.py find 'analysis.json' && python3 -c 'print(1+1)'"),
            "other",
        )

    def test_record_usage_and_stream_summary(self) -> None:
        log = self.root / "judge_agent.log"
        events = [
            "not json",
            json.dumps(["ignored"]),
            json.dumps({"type": "tool_execution_start", "toolName": "bash", "args": None}),
            json.dumps(
                {
                    "type": "tool_execution_start",
                    "toolName": "bash",
                    "args": {"command": "python3 tools/q.py find 'json.loads('"},
                }
            ),
            json.dumps(
                {
                    "type": "tool_execution_start",
                    "toolName": "bash",
                    "args": {"command": "python3 -c 'print(1)' && awk '{print $1}' full.diff"},
                }
            ),
            json.dumps(
                {
                    "type": "tool_execution_start",
                    "toolName": "bash",
                    "args": {
                        "command": "python3 -c 'import json; print(json.load(open(\"analysis.json\")))'"
                    },
                }
            ),
            json.dumps(
                {
                    "type": "tool_execution_start",
                    "toolName": "bash",
                    "args": {
                        "command": "python3 tools/q.py get H1 | python3 -c 'import json; print(json.load(open(\"metadata.json\")))'"
                    },
                }
            ),
            json.dumps(
                {
                    "type": "tool_execution_start",
                    "toolName": "bash",
                    "args": {"command": "python3 -c 'print(1+1)'"},
                }
            ),
            json.dumps(
                {
                    "type": "tool_execution_end",
                    "toolName": "bash",
                    "args": {"command": "python3 -c 'print(1)'"},
                }
            ),
            json.dumps(
                {
                    "type": "tool_execution_start",
                    "toolName": "read",
                    "args": {"path": "SECRET_PATH"},
                }
            ),
            json.dumps(
                {
                    "type": "tool_execution_start",
                    "toolName": "write",
                    "args": {
                        "path": "SECRET_tmp/check.py",
                        "content": "import difflib\nSECRET_CODE",
                    },
                }
            ),
            json.dumps(
                {
                    "type": "tool_execution_start",
                    "toolName": "write",
                    "args": {
                        "path": "SECRET_tmp/scan.js",
                        "content": "data.slice(0, 10)\nSECRET_CODE",
                    },
                }
            ),
            json.dumps(
                {
                    "type": "tool_execution_start",
                    "toolName": "write",
                    "args": {"path": "analysis.json", "content": "SECRET_JSON"},
                }
            ),
            json.dumps(
                {
                    "type": "tool_execution_start",
                    "toolName": "write",
                    "args": {"path": "notes.txt", "content": "SECRET_TEXT"},
                }
            ),
        ]
        log.write_text("\n".join(events) + '\n{"type":', encoding="utf-8")
        summary = script_summary(log)
        self.assertEqual(
            summary,
            {
                "bash_scripts": 4,
                "write_scripts": 2,
                "script_total": 6,
                "script_purposes": {"answer": 1, "diff": 2, "json": 1, "search": 1, "other": 1},
                "search_kinds": {"line": 0, "fragment": 1, "regex": 0, "locate": 0, "other": 0},
            },
        )
        serialized = json.dumps(summary, ensure_ascii=False)
        for secret in (
            "SECRET_PATH",
            "SECRET_CODE",
            "SECRET_JSON",
            "SECRET_TEXT",
            "analysis.json",
            "metadata.json",
        ):
            self.assertNotIn(secret, serialized)
        stats = {"bash_commands": 2}
        record_usage(
            stats,
            {
                "type": "tool_execution_start",
                "toolName": "bash",
                "args": {"command": "python3 -c 'print(1)'"},
            },
        )
        record_usage(
            stats,
            {
                "type": "tool_execution_end",
                "toolName": "bash",
                "args": {"command": "python3 -c 'print(1)'"},
            },
        )
        self.assertEqual(stats["bash_commands"], 2)
        self.assertEqual(stats["bash_scripts"], 1)
        self.assertEqual(stats["script_total"], 1)
        self.assertEqual(stats["script_purposes"]["other"], 1)
        self.assertEqual(
            script_summary(self.root / "missing.log"),
            {
                "bash_scripts": 0,
                "write_scripts": 0,
                "script_total": 0,
                "script_purposes": {"answer": 0, "diff": 0, "json": 0, "search": 0, "other": 0},
                "search_kinds": {"line": 0, "fragment": 0, "regex": 0, "locate": 0, "other": 0},
            },
        )

    def test_search_kinds_and_priority(self) -> None:
        cases = [
            ("python3 -c 'import re; print(re.findall(\"x+\", \"xxx\"))'", "regex"),
            (
                "python3 -c 'import subprocess; subprocess.run([\"grep\", \"-En\", \"a|b\", \"file\"])'",
                "regex",
            ),
            (
                "python3 -c 'import subprocess; subprocess.run([\"rg\", \"-n\", \"a.*b\", \"file\"])'",
                "regex",
            ),
            ("awk '$0 ~ /a/' file", "regex"),
            (
                "python3 -c 'import re; text=open(\"a\").read(); m=re.search(\"x\", text); "
                "print(text[m.start()-20:m.end()+20])'",
                "regex",
            ),
            (
                "python3 -c 'lines=open(\"a\").read().splitlines(); print(lines[10:20])'",
                "line",
            ),
            (
                "python3 -c 'import re; lines=open(\"a\").read().splitlines(); "
                "print([line for line in lines if re.search(\"x\", line)])'",
                "regex",
            ),
            (
                "python3 -c 'import subprocess; subprocess.run([\"sed\", \"-n\", \"10,20p\", \"file\"])'",
                "line",
            ),
            (
                "python3 -c 'import subprocess; subprocess.run([\"head\", \"-n\", \"20\", \"file\"])'",
                "line",
            ),
            ("awk '{print NR, $0}' file", "line"),
            (
                "python3 -c 'text=open(\"a\").read(); pos=text.find(\"x\"); "
                "print(text[pos-20:pos+40])'",
                "fragment",
            ),
            ("node -e 'const s=\"abcdef\"; console.log(s.slice(1, 4))'", "fragment"),
            ("awk '{print substr($0, 1, 20)}' file", "fragment"),
            (
                "python3 -c 'import subprocess; subprocess.run([\"cut\", \"-c\", \"1-20\", \"file\"])'",
                "fragment",
            ),
            (
                "python3 -c 'import subprocess; subprocess.run([\"tail\", \"-c\", \"100\", \"file\"])'",
                "fragment",
            ),
            (
                "python3 -c 'import subprocess; subprocess.run([\"grep\", \"-n\", \"needle\", \"file\"])'",
                "locate",
            ),
            (
                "python3 -c 'import subprocess; "
                "subprocess.run([\"grep\", \"-n\", \"needle\", \"file\"]); "
                "subprocess.run([\"sort\", \"file\"])'",
                "locate",
            ),
            (
                "python3 -c 'import subprocess; subprocess.run([\"rg\", \"-F\", \"-n\", \"needle\", \"file\"])'",
                "locate",
            ),
            ("python3 -c 'text=open(\"a\").read(); print(text.find(\"needle\"))'", "locate"),
            (
                "python3 -c 'import subprocess; subprocess.run([\"find\", \".\", \"-name\", \"*.js\"])'",
                "locate",
            ),
            ("awk '{print $1}' file", "other"),
            (
                "python3 -c 'import subprocess; subprocess.run([\"sort\", \"file\"])'",
                "other",
            ),
            (
                "python3 -c 'text=open(\"head.js\").read(); print(text.find(\"x\"))'",
                "locate",
            ),
            (
                "python3 -c 'text=open(\"rg\").read(); print(text.find(\"x\"))'",
                "locate",
            ),
            ("awk '{print index($0, \"x\")}' file", "locate"),
            ("awk '{print $1}' regex.js", "other"),
        ]
        for command, expected in cases:
            with self.subTest(command=command):
                stats: dict = {}
                record_usage(stats, bash_event(command))
                self.assertEqual(stats["script_purposes"]["search"], 1)
                self.assertEqual(stats["script_total"], 1)
                counts = search_usage(stats)
                self.assertEqual(set(counts), set(SEARCH_KINDS))
                self.assertEqual(counts[expected], 1)
                self.assertEqual(sum(counts.values()), 1)
        self.assertIsNone(classify_script("grep -n needle file"))

    def test_real_log_events_count_each_search_once(self) -> None:
        log = self.root / "search-judge_agent.log"
        events = [
            bash_event("python3 -c 'import re; print(re.findall(\"SECRET_RE\", open(\"SECRET_FILE\").read()))'"),
            bash_event(
                "python3 -c 'lines=open(\"SECRET_FILE\").read().splitlines(); print(lines[10:20])'"
            ),
            bash_event(
                "python3 -c 'text=open(\"SECRET_FILE\").read(); "
                "pos=text.find(\"SECRET_NEEDLE\"); print(text[pos-20:pos+20])'"
            ),
            bash_event(
                "python3 -c 'import subprocess; "
                "subprocess.run([\"grep\", \"-n\", \"SECRET_NEEDLE\", \"SECRET_FILE\"])'"
            ),
            bash_event("awk '{print $1}' SECRET_FILE"),
            write_event(
                "SECRET_tmp/window.py",
                "text=open('SECRET_FILE').read()\n"
                "pos=text.find('SECRET_NEEDLE')\n"
                "print(text[pos-20:pos+20])\nSECRET_CODE",
            ),
            write_event(
                "SECRET_tmp/check.py",
                "import difflib\nSECRET_DIFF",
            ),
            bash_event("python3 tools/q.py find 'SECRET_NEEDLE'"),
            bash_event("python3 -c 'print(1+1)'"),
        ]
        log.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in events), encoding="utf-8")
        summary = script_summary(log)
        self.assertEqual(summary["bash_scripts"], 6)
        self.assertEqual(summary["write_scripts"], 2)
        self.assertEqual(summary["script_total"], 8)
        self.assertEqual(
            summary["script_purposes"],
            {"answer": 0, "diff": 1, "json": 0, "search": 6, "other": 1},
        )
        self.assertEqual(
            summary["search_kinds"],
            {"line": 1, "fragment": 2, "regex": 1, "locate": 1, "other": 1},
        )
        self.assertEqual(sum(summary["search_kinds"].values()), summary["script_purposes"]["search"])
        serialized = json.dumps(summary, ensure_ascii=False)
        for secret in (
            "SECRET_RE",
            "SECRET_FILE",
            "SECRET_NEEDLE",
            "SECRET_CODE",
            "SECRET_DIFF",
            "SECRET_tmp",
        ):
            self.assertNotIn(secret, serialized)

    def test_old_records_and_summary_compatibility(self) -> None:
        old_stats = {"bash_commands": 2, "script_purposes": {"search": 3}}
        self.assertEqual(search_usage(old_stats), empty_search_usage())
        self.assertEqual(
            summarize_search(
                [
                    old_stats,
                    {"search_kinds": {"line": 2, "fragment": 1, "regex": 1, "locate": 0, "other": 0}},
                    {"search_kinds": {"line": 1, "fragment": "SECRET", "regex": -2, "SECRET": 99}},
                ]
            ),
            {"line": 3, "fragment": 1, "regex": 1, "locate": 0, "other": 0},
        )
        self.assertEqual(summarize_search(old_stats), empty_search_usage())
        stats = {"bash_commands": 2, "script_purposes": {"search": 1}}
        record_usage(
            stats,
            bash_event(
                "python3 -c 'text=open(\"SECRET_FILE\").read(); "
                "print(text.find(\"SECRET_NEEDLE\"))'"
            ),
        )
        self.assertEqual(stats["bash_commands"], 2)
        self.assertEqual(stats["script_purposes"]["search"], 2)
        self.assertEqual(stats["search_kinds"], {**empty_search_usage(), "locate": 1})
        self.assertEqual(search_usage({"line": 4, "other": 9}), empty_search_usage())

    def test_classifier_never_executes_command(self) -> None:
        marker = self.root / "created.txt"
        command = f'python3 -c \'open({json.dumps(str(marker))}, "w").write("x")\''
        classify_script(command)
        self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
