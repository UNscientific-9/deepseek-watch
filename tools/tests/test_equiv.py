"""tools/equiv 的集成测试：不联网、不 mock，跑的是真录像 + 真比对层。"""
from __future__ import annotations

import base64
import contextlib
import json
import shutil
import unittest
import uuid
from pathlib import Path
from typing import Iterator

from pipeline import config, fetch
from tools.equiv import diff, mutate, observe, outlet, tape, vintage

REPO = Path(__file__).resolve().parents[2]
TEMP_ROOT = REPO / ".tmp" / "equiv-tests"


_CREATED: list[Path] = []


@contextlib.contextmanager
def temp_dir() -> Iterator[Path]:
    """临时目录放在工作区内；沙箱下当场删不掉，统一留到 tearDownModule 收。"""
    TEMP_ROOT.mkdir(parents=True, exist_ok=True)
    # 用 mkdir 而不是 mkdtemp：mkdtemp 建的目录是 0700，沙箱下写不进去。
    path = TEMP_ROOT / ("t" + uuid.uuid4().hex[:12])
    path.mkdir(parents=True, exist_ok=True)
    _CREATED.append(path)
    yield path


def tearDownModule() -> None:
    for path in _CREATED:
        shutil.rmtree(path, ignore_errors=True)


def body_b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def entry(**kwargs: object) -> tape.Entry:
    base: dict[str, object] = {
        "seq": 0, "method": "GET", "url": "https://x.test/a", "accept": "text/html",
        "referer": "", "conditional": {}, "other_names": [], "channel": "http",
        "task": "t", "status": 200, "final_url": "https://x.test/a",
        "headers": {"content-type": "text/html; charset=utf-8"}, "body_b64": body_b64("<html></html>"),
    }
    base.update(kwargs)
    return tape.Entry(**base)  # type: ignore[arg-type]


def sitemap_entry(seq: int, urls: list[str]) -> tape.Entry:
    blocks = "".join("<url><loc>" + url + "</loc></url>" for url in urls)
    return entry(seq=seq, url="https://x.test/zh-cn/sitemap.xml",
                 headers={"content-type": "application/xml"},
                 body_b64=body_b64("<urlset>" + blocks + "</urlset>"))


class TapeTest(unittest.TestCase):
    def test_round_trip_keeps_every_field(self) -> None:
        cases = {
            "普通响应": entry(seq=7, headers={"etag": "abc", "content-length": "12"}),
            "失败记录": entry(seq=8, status=0, body_b64="",
                              error={"kind": "http", "type": "HTTPStatusError",
                                     "url": "https://x.test/a", "reason": "HTTP 404",
                                     "status": 404, "retry_after": 0.0}),
            "条件请求": entry(seq=9, conditional={"if-none-match": "abc"}, other_names=["accept-language"]),
        }
        for name, original in cases.items():
            with self.subTest(name):
                with temp_dir() as folder:
                    path = Path(folder) / "t.jsonl"
                    writer = tape.Writer(path, meta={"full": False})
                    writer.write(original)
                    writer.close()
                    meta, loaded = tape.read(path)
                    self.assertEqual(meta["full"], False)
                    self.assertEqual(len(loaded), 1)
                    self.assertEqual(loaded[0].to_json(), original.to_json())
                    self.assertEqual(loaded[0].key(), original.key())

    def test_key_reacts_to_conditional_header(self) -> None:
        plain = entry(seq=0).key()
        conditional = entry(seq=0, conditional={"if-none-match": "v1"}).key()
        self.assertNotEqual(plain, conditional)

    def test_secret_header_values_are_not_kept(self) -> None:
        cases = {
            "authorization": {"Authorization": "Bearer sk-secret", "Accept": "x"},
            "cookie": {"Cookie": "session=1"},
        }
        for name, headers in cases.items():
            with self.subTest(name):
                conditional, others = tape.split_headers(headers)
                self.assertEqual(conditional, {})
                self.assertIn(name.lower(), others)
                self.assertNotIn("sk-secret", json.dumps(others))


class ReplayTest(unittest.TestCase):
    def test_serves_in_recorded_order_then_sticks(self) -> None:
        entries = [entry(seq=0, body_b64=body_b64("one")),
                   entry(seq=1, body_b64=body_b64("two"))]
        with outlet.Replayer(entries) as player:
            first = player.http("https://x.test/a", method="GET", allowed_hosts=(), accept="text/html",
                                referer="", timeout=1.0, extra_headers=None)
            second = player.http("https://x.test/a", method="GET", allowed_hosts=(), accept="text/html",
                                 referer="", timeout=1.0, extra_headers=None)
            third = player.http("https://x.test/a", method="GET", allowed_hosts=(), accept="text/html",
                                referer="", timeout=1.0, extra_headers=None)
        self.assertEqual([first.text, second.text, third.text], ["one", "two", "two"])
        self.assertEqual(len(player.requests), 3)
        self.assertEqual(player.misses, [])

    def test_missing_request_is_a_miss_not_a_network_call(self) -> None:
        with outlet.Replayer([]) as player:
            with self.assertRaises(fetch.ContentError):
                player.http("https://x.test/unknown", method="GET", allowed_hosts=(),
                            accept="text/html", referer="", timeout=1.0, extra_headers=None)
        self.assertEqual(len(player.misses), 1)
        self.assertEqual(player.misses[0]["url"], "https://x.test/unknown")

    def test_recorded_error_keeps_its_class(self) -> None:
        cases = {"http": fetch.HTTPStatusError, "content": fetch.ContentError,
                 "parse": fetch.ParseError, "too_large": fetch.TooLarge}
        for kind, expected in cases.items():
            with self.subTest(kind):
                recorded = entry(seq=0, status=0, body_b64="",
                                 error={"kind": kind, "url": "https://x.test/a",
                                        "reason": "r", "status": 500, "retry_after": 0.0})
                with outlet.Replayer([recorded]) as player:
                    with self.assertRaises(expected):
                        player.http("https://x.test/a", method="GET", allowed_hosts=(),
                                    accept="text/html", referer="", timeout=1.0, extra_headers=None)

    def test_api_channel_round_trips(self) -> None:
        payload = {"latest": "1.2.3"}
        recorded = entry(seq=0, channel="api", url="api:///models", accept="", status=200,
                         headers={}, body_b64=body_b64(json.dumps(payload)))
        with outlet.Replayer([recorded]) as player:
            self.assertEqual(player.api_request("/models"), payload)

    def test_api_request_key_includes_payload_and_key_env(self) -> None:
        first = entry(seq=0, method="POST", channel="api", url="api:///chat", accept="",
                      status=200, headers={}, body_b64=body_b64('{"v": 1}'),
                      api_payload={"model": "a"}, api_key_env="KEY_A")
        second = entry(seq=1, method="POST", channel="api", url="api:///chat", accept="",
                       status=200, headers={}, body_b64=body_b64('{"v": 2}'),
                       api_payload={"model": "b"}, api_key_env="KEY_B")
        self.assertNotEqual(first.key(), second.key())
        with outlet.Replayer([first, second]) as player:
            self.assertEqual(
                player.api_request("/chat", method="POST", payload={"model": "a"},
                                   key_env="KEY_A"), {"v": 1})
            self.assertEqual(
                player.api_request("/chat", method="POST", payload={"model": "b"},
                                   key_env="KEY_B"), {"v": 2})

    def test_old_api_entry_without_payload_fields_falls_back_to_legacy_key(self) -> None:
        """R6-3/M-6：旧录像没有 api_payload/api_key_env，新请求仍要能按旧键命中。"""
        recorded = entry(seq=0, method="POST", channel="api", url="api:///chat",
                         accept="", status=200, headers={},
                         body_b64=body_b64('{"ok": true}'))
        with outlet.Replayer([recorded]) as player:
            got = player.api_request("/chat", method="POST", payload={"model": "a"},
                                     key_env="KEY_A")
        self.assertEqual(got, {"ok": True})
        self.assertEqual(player.misses, [])

    def test_ambiguous_legacy_api_entries_are_a_miss_not_wrong_response(self) -> None:
        """P3-2：同一旧键有多条录像时不能按游标静默错配，必须记 miss。"""
        from pipeline import api
        first = entry(seq=0, method="POST", channel="api", url="api:///chat",
                      accept="", status=200, headers={}, body_b64=body_b64('{"v": 1}'))
        second = entry(seq=1, method="POST", channel="api", url="api:///chat",
                       accept="", status=200, headers={}, body_b64=body_b64('{"v": 2}'))
        with outlet.Replayer([first, second]) as player:
            with self.assertRaises(api.ApiError):
                player.api_request("/chat", method="POST", payload={"model": "a"},
                                   key_env="KEY_A")
        self.assertEqual(len(player.misses), 1)


class ObserveStateTests(unittest.TestCase):
    def test_reset_false_does_not_overwrite_accumulated_state(self) -> None:
        class Outcome:
            results = []
            complete = False
            total = 0
            covered = 0
            notes = []
            observations = {}
            ledger_objects = []
            evidence_blobs = []
            facts_payload = None
            cursor = 0
            pass_seen = set()
            pass_seen_used = False
            counters = {}

        class FakeVintage:
            @staticmethod
            def compare_task(conn, task, **kwargs):
                return Outcome()

        with temp_dir() as root:
            seed = root / "seed"
            seed.mkdir()
            (seed / "marker.txt").write_text("seed", encoding="utf-8")
            run_dir = root / "run"
            task_ids = [task["id"] for _source, task in config.ALL_TASKS]
            observe.run(FakeVintage, task_id=task_ids[0], state_src=seed, run_dir=run_dir,
                        session=outlet.Replayer([]), reset=False)
            (run_dir / "marker.txt").write_text("task1", encoding="utf-8")
            observe.run(FakeVintage, task_id=task_ids[1], state_src=seed, run_dir=run_dir,
                        session=outlet.Replayer([]), reset=False)
            self.assertEqual((run_dir / "marker.txt").read_text(encoding="utf-8"), "task1")


class DiffTest(unittest.TestCase):
    def test_classify_three_way(self) -> None:
        left = {"outcome": {"complete": True, "notes": []},
                "baseline": {"meta": {"compare_mode": "page"}}}
        right = {"outcome": {"complete": False, "notes": []},
                 "baseline": {"meta": {"compare_mode": "page", "compare_contract_hash": "x"}}}
        groups = diff.classify(diff.compare(left, right))
        self.assertEqual([row["path"] for row in groups["real"]], ["outcome.complete"])
        self.assertEqual([row["path"] for row in groups["expected"]],
                         ["baseline.meta.compare_contract_hash"])

    def test_volatile_paths_are_ignored(self) -> None:
        left = {"a": 1, "b": 2}
        right = {"a": 1, "b": 3}
        groups = diff.classify(diff.compare(left, right), volatile=["b"])
        self.assertEqual(groups["real"], [])
        self.assertEqual([row["path"] for row in groups["volatile"]], ["b"])


class MutateTest(unittest.TestCase):
    def sample(self) -> list[tape.Entry]:
        urls = ["https://x.test/zh-cn/p" + str(index) + "/" for index in range(7)]
        entries = [sitemap_entry(0, urls)]
        for index, url in enumerate(urls):
            entries.append(entry(seq=index + 1, url=url,
                                 body_b64=body_b64("<html><body>" + "这是一段足够长的中文正文内容" * 20
                                                   + "<p>当前版本 1.2.3</p></body></html>")))
        entries.append(entry(seq=99, url="https://x.test/bundle.js",
                             headers={"content-type": "application/javascript"},
                             body_b64=body_b64("var a = 1;" * 900)))
        entries.append(entry(seq=100, url="https://x.test/releases",
                             headers={"content-type": "application/json"},
                             body_b64=body_b64(json.dumps([{"tag_name": "v0.9.1"}]))))
        return entries

    def test_each_mutator_changes_something(self) -> None:
        expected_notes = {"text": "页面正文", "asset": "前端包", "json": "JSON 接口",
                          "version": "版本号", "gone": "sitemap 删掉", "new": "sitemap 新增",
                          "fail": "返回 403", "truncate": "只留 3 条"}
        for name, note in expected_notes.items():
            with self.subTest(name):
                changed, description = mutate.apply(name, self.sample())
                self.assertIn(note, description)
                self.assertNotEqual([item.to_json() for item in changed],
                                    [item.to_json() for item in self.sample()])

    def test_json_mutator_targets_a_watched_key(self) -> None:
        changed, description = mutate.apply("json", self.sample(), {"https://x.test/releases"})
        self.assertIn("tag_name", description)
        patched = next(item for item in changed if item.url == "https://x.test/releases")
        self.assertEqual(json.loads(patched.body())[0]["tag_name"], "v0.9.2")

    def test_version_mutator_bumps_versions_in_the_body(self) -> None:
        page = entry(seq=300, url="https://x.test/app",
                     body_b64=body_b64("<html><body>版本 1.35.26 与 4.0.0</body></html>"))
        changed, description = mutate.apply("version", self.sample() + [page],
                                            {"https://x.test/app"})
        self.assertIn("版本号", description)
        patched = next(item for item in changed if item.url == "https://x.test/app")
        self.assertIn("1.35.27", patched.body().decode("utf-8"))
        self.assertIn("4.0.1", patched.body().decode("utf-8"))

    def test_text_mutator_inserts_a_visible_paragraph(self) -> None:
        changed, _note = mutate.apply("text", self.sample(), {"https://x.test/zh-cn/p0/"})
        page = next(item for item in changed if item.url == "https://x.test/zh-cn/p0/")
        self.assertIn("<p>" + mutate.PROBE_TOKEN, page.body().decode("utf-8"))

    def test_truncate_keeps_three_blocks(self) -> None:
        changed, _note = mutate.apply("truncate", self.sample())
        sitemap = next(item for item in changed if "sitemap" in item.url)
        self.assertEqual(sitemap.body().decode("utf-8").count("<url>"), 3)

    def test_new_adds_a_tape_entry_for_the_new_page(self) -> None:
        changed, _note = mutate.apply("new", self.sample())
        urls = {item.url for item in changed}
        self.assertIn("https://x.test/zh-cn/equiv-probe-2026/", urls)

    def test_allowed_limits_which_urls_are_touched(self) -> None:
        changed, description = mutate.apply("text", self.sample(),
                                           {"https://x.test/zh-cn/p0/"})
        self.assertIn("1 个页面正文", description)
        origin = {item.url: item.body_b64 for item in self.sample()}
        self.assertEqual({item.url: item.body_b64 for item in changed
                          if item.url != "https://x.test/zh-cn/p0/"},
                         {url: blob for url, blob in origin.items()
                          if url != "https://x.test/zh-cn/p0/"})


class VintageTest(unittest.TestCase):
    def test_load_head_as_a_separate_module(self) -> None:
        with temp_dir() as folder:
            module = vintage.load("HEAD", repo=REPO, cache_dir=Path(folder))
        self.assertTrue(hasattr(module, "compare_task"))
        self.assertIsNot(module, vintage.current())


class EndToEndTest(unittest.TestCase):
    """真比对层 + 真录像：第一轮建基线，第二轮改版本号必须判成变化。"""

    def npm_entry(self, seq: int, url: str, payload: dict) -> tape.Entry:
        return tape.Entry(seq=seq, method="GET", url=url, accept=fetch.ACCEPT_JSON,
                          referer="", conditional={}, other_names=[], task="harness.npm",
                          status=200, final_url=url, headers={"content-type": "application/json"},
                          body_b64=body_b64(json.dumps(payload)))

    def npm_tape(self, latest: str, *, with_metadata: bool = False) -> list[tape.Entry]:
        task = config.task("harness.npm")
        entries = [self.npm_entry(0, task["url"], {"latest": latest})]
        if with_metadata:
            entries.append(self.npm_entry(1, task["full_url"], {
                "time": {"1.2.3": "2026-01-01T00:00:00Z", latest: "2026-01-02T00:00:00Z"},
                "versions": {"1.2.3": {}, latest: {}},
            }))
        return entries

    def test_build_baseline_then_detect_change(self) -> None:
        module = vintage.current()
        with temp_dir() as folder:
            root = Path(folder)
            first = observe.run(module, task_id="harness.npm", state_src=None,
                                run_dir=root / "one", session=outlet.Replayer(self.npm_tape("1.2.3")))
            self.assertTrue(first["outcome"]["complete"])
            self.assertEqual(first["outcome"]["counters"]["unchanged"], 1)
            self.assertEqual(first["misses"], [])
            self.assertEqual(first["baseline"]["objects"]["npm_tags"], {"latest": "1.2.3"})

            second = observe.run(module, task_id="harness.npm", state_src=root / "one",
                                 run_dir=root / "two",
                                 session=outlet.Replayer(self.npm_tape("1.2.4", with_metadata=True)))
            self.assertTrue(second["outcome"]["complete"])
            self.assertGreaterEqual(second["outcome"]["counters"]["changed"], 1)
            signals = [signal for result in second["outcome"]["results"]
                       for signal in result["signals"]]
            self.assertIn({"kind": "release", "detail": "npm latest → 1.2.4", "version": "1.2.4"},
                          signals)

    def test_two_runs_of_same_vintage_are_identical(self) -> None:
        module = vintage.current()
        with temp_dir() as folder:
            root = Path(folder)
            runs = [observe.run(module, task_id="harness.npm", state_src=None,
                                run_dir=root / ("r" + str(index)),
                                session=outlet.Replayer(self.npm_tape("1.2.3")))
                    for index in range(2)]
        self.assertEqual(diff.compare(runs[0], runs[1]), [])


if __name__ == "__main__":
    unittest.main()
