"""Regression coverage at the real collection entry point; network and delivery are simulated."""

from __future__ import annotations

from contextlib import redirect_stdout
from hashlib import sha256
import io
import json
import shutil
import time
import unittest
from unittest import mock

from pipeline import baseline_audit, compare, config, contract, evidence, fetch, i18n_facts, judge_material, run, store
from pipeline.tests import test_compare as fixture
from pipeline.tests.support import cleanup, temp_dir


class FullCaptureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("pipeline-full-capture-")
        self.addCleanup(cleanup, self.root)
        self.clock = 0
        self.docs = dict(config.task("docs.pages"), extra_pages=())
        self.chat = config.task("chat.page")

    def collect(self, task, reply, *, full=True, budget=None, workers=1):
        minute = self.clock
        self.clock += 1
        now = f"2026-12-17T08:{minute:02}:00+08:00"
        source = task["id"].split(".", 1)[0]
        args = ["--source", source, "--data-dir", str(self.root),
                "--dry-run", "--no-judge", "--no-publish", "--no-notify", "--force"]
        if full:
            args.append("--full")
        if budget is not None:
            args += ["--budget", str(budget)]
        with (mock.patch.object(run, "_due_tasks", return_value=[(source, task)]),
              mock.patch.object(compare, "now_iso", return_value=now),
              mock.patch.object(fetch, "fetch_with_retry", side_effect=reply),
              mock.patch.object(fetch, "fetch", side_effect=reply),
              mock.patch.object(fetch, "FETCH_WORKERS", workers),
              mock.patch.object(run, "_snapshot_evidence_backup"),
              mock.patch.object(run, "_prune_cycle_reports"),
              mock.patch.object(run.notify, "alert") as alert,
              redirect_stdout(io.StringIO())):
            code = run.run_once(run._parse_args(args))
            alert.assert_not_called()
        with store.open_db(config.data_paths(self.root).db) as conn:
            latest = conn.execute("SELECT complete, detail_json FROM cycle_reports "
                                  "WHERE source = ? ORDER BY id DESC LIMIT 1", (source,)).fetchone()
            return code, bool(latest["complete"]), json.loads(latest["detail_json"])

    def events(self):
        with store.open_db(config.data_paths(self.root).db) as conn:
            return [(json.loads(e["evidence_json"]), run._load_judge_input(conn, e["id"]))
                    for e in store.list_unjudged(conn)]

    def docs_reply(self, *, text="A", gone=False, fail_b=False, assets=None):
        assets = assets or {}
        def reply(url, **_kw):
            if url == self.docs["sitemap"]:
                sitemap = fixture.SITEMAP
                if gone:
                    sitemap = sitemap.split("<url><loc>https://api-docs.deepseek.com/b/")[0] + "</urlset>"
                return fixture.xml_response(sitemap)
            if url.endswith("/a/"):
                refs = "".join(f'<script src="/{name}"></script>' for name in assets)
                page = fixture.PAGE_A.replace("旧的正文内容", text + "正文内容")
                return fixture.html_response(page.replace("</body>", refs + "</body>"))
            if url.endswith("/b/"):
                if fail_b:
                    raise fetch.FetchError(url, "模拟超时")
                return fixture.html_response(fixture.PAGE_B)
            return fixture.FakeConn(body=assets[url.rsplit("/", 1)[-1]])
        return reply

    def test_harness_pending_packs_recheck_current_runtime_before_bulk_assets(self):
        task = config.task("harness.page")

        def collect_round(runtime_hash, chunk_hash, *, fail_runtime=False):
            clock = [1.0]
            requests = []
            runtime = f"https://www.deepseek.com/_next/static/chunks/webpack-{runtime_hash}.js"
            manifest = ("{" + ",".join(
                f'{chunk}:"{chunk_hash}"' for chunk, _ in config.I18N_PACKS) + "}").encode()
            packs, gaps = i18n_facts.resolve(i18n_facts.chunk_urls(manifest.decode(), runtime),
                                             config.I18N_PACKS)
            self.assertFalse(gaps)
            pack_urls = {entry["url"] for entry in packs}
            def reply(url, **kw):
                timeout = fetch._bounded_timeout(url, 30)
                requests.append(url)
                if url == task["url"]:
                    refs = f'<script src="{runtime}"></script>' + "".join(
                        f'<script src="/helper{i}.js"></script>' for i in range(6))
                    return fixture.html_response(fixture.PAGE_A.replace("</body>", refs + "</body>"))
                if url == runtime:
                    if fail_runtime:
                        raise fetch.FetchError(url, "ordinary network failure")
                    return fixture.FakeConn(body=manifest)
                cost = 1 if url in pack_urls else 10
                clock[0] += min(cost, timeout)
                if cost > timeout:
                    raise fetch.FetchBudgetExceeded(url, "mock local deadline")
                return fixture.FakeConn(body=b"const v=1")
            with mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]):
                report = self.collect(task, reply, budget=60)
            return report, requests, runtime, pack_urls

        cold, first, _, stale = collect_round("abcdef", "aabbccddeeff0011")
        self.assertFalse(cold[1])
        self.assertTrue(stale.isdisjoint(first))
        self.assertEqual(cold[2]["asset_coverage"]["saved"], 7)

        blocked, blocked_calls, failed, _ = collect_round(
            "fedcba", "bbbbccddeeff0011", fail_runtime=True)
        self.assertFalse(blocked[1])
        self.assertEqual(blocked_calls.count(failed), 1)

        recovered, requests, runtime, current = collect_round("fedcba", "bbbbccddeeff0011")
        self.assertFalse(recovered[1])  # 60 s does not cover 6×10 s plus 6 packs.
        self.assertEqual(requests[1], runtime)
        self.assertEqual(requests.count(runtime), 1)
        self.assertEqual(set(requests[2:2 + len(current)]), current)
        self.assertTrue(stale.isdisjoint(requests))
        self.assertEqual(recovered[2]["asset_coverage"]["saved"], 12)
        self.assertTrue(all(item["url"].endswith("helper5.js")
                            for item in recovered[2]["asset_coverage"]["pending"]))

    def test_shared_pending_asset_only_needs_one_priority_parent(self):
        urls = [f"https://api-docs.deepseek.com/p{i:02}/" for i in range(12)]
        asset = "https://api-docs.deepseek.com/shared.js"
        urls = list(compare.normalize_page_urls(urls))
        sitemap = "<urlset>" + "".join(f"<url><loc>{url}</loc></url>" for url in urls) + "</urlset>"
        ready = False
        def reply(url, **kw):
            if url == self.docs["sitemap"]:
                return fixture.xml_response(sitemap)
            if url == asset:
                if not ready:
                    raise fetch.HTTPStatusError(url, "temporary unavailability", status=503)
                return fixture.FakeConn(body=b"const v=1")
            marker = '<script src="/shared.js"></script></body>'
            return fixture.html_response(fixture.PAGE_A.replace("</body>", marker))

        self.assertFalse(self.collect(self.docs, reply)[1])
        ready = True
        with mock.patch.object(fetch, "fetch_many", wraps=fetch.fetch_many) as batches:
            self.assertTrue(self.collect(self.docs, reply, workers=16)[1])
        page_batches = [[job.url for job in call.args[0]] for call in batches.call_args_list]
        self.assertIn(urls[1:], page_batches)

    def test_flat_pending_assets_keep_existing_parallel_prefetch(self):
        two = [f"https://chat.deepseek.com/helper{i}.js" for i in range(2)]
        ready = False
        def reply(url, **kw):
            if url == self.chat["url"]:
                refs = "".join(f'<script src="/helper{i}.js"></script>' for i in range(6))
                page = fixture.CHAT_PAGE.format(name="11111111")
                return fixture.html_response(page.replace("</body>", refs + "</body>"))
            if not ready and url in two:
                raise fetch.HTTPStatusError(url, "temporary unavailability", status=503)
            return fixture.FakeConn(body=b"const v=1")

        self.assertFalse(self.collect(self.chat, reply)[1])
        ready = True
        with mock.patch.object(fetch, "fetch_many", wraps=fetch.fetch_many) as batches:
            self.assertTrue(self.collect(self.chat, reply, workers=16)[1])
        asset_batches = [[job.url for job in call.args[0]] for call in batches.call_args_list]
        self.assertTrue(any(urls[:2] == two for urls in asset_batches), asset_batches)

    def test_docs_rebuild_compares_adjacent_full_and_light_observations(self):
        for script, body, full in (
                ("switch.11111111.js", b'const flag="ON";', True),
                ("switch.22222222.js", b'const flag="ON";', False),
                ("switch.22222222.js", b'const flag="OFF";', True),
                ("switch.33333333.js", b'const flag="ON";', False)):
            self.collect(self.docs, self.docs_reply(assets={script: body}), full=full)
        _, package = self.events()[-1]
        renames = [item for item in package["signals"] if item.get("action") == "rename"]
        self.assertTrue(renames, package)
        self.assertTrue(any("与上一版不同" in item["detail"] for item in renames), renames)
        self.assertFalse(any(item.get("rebuild") for item in renames), renames)
        observed = compare.Baseline(self.docs["id"], self.root).load().meta["asset_content"]
        self.assertEqual(next(v["sha"] for u, v in observed.items()
                              if u.endswith("switch.22222222.js")), sha256(b'const flag="OFF";').hexdigest())
        self.assertEqual(next(v["sha"] for u, v in observed.items()
                              if u.endswith("switch.33333333.js")), sha256(b'const flag="ON";').hexdigest())

    def test_current_css_child_is_not_consumed_as_another_assets_rename(self):
        def reply(add_direct):
            def get(url, **kw):
                if url == self.chat["url"]:
                    more = '<script src="/extra.22222222.js"></script>' if add_direct else ''
                    html = fixture.CHAT_PAGE.format(name="11111111")
                    return fixture.html_response(html.replace(
                        '</body>', more + '<link rel="stylesheet" href="/base.css"></body>'))
                if url.endswith("base.css"):
                    return fixture.FakeConn(body=b'body{background:url(/extra.11111111.js)}')
                return fixture.FakeConn(body=b'const v=1')
            return get
        self.assertTrue(self.collect(self.chat, reply(False))[1])
        _, complete, report = self.collect(self.chat, reply(True))
        self.assertTrue(complete)
        self.assertGreaterEqual(report["asset_coverage"]["saved"], 4)
        _, package = self.events()[-1]
        facts = package["signals"]
        self.assertTrue(any(f.get("action") == "add" and "extra.22222222.js" in f.get("path", "")
                            for f in facts), facts)
        self.assertFalse(any(f.get("action") == "rename" and "extra.22222222.js" in f.get("path", "")
                             for f in facts), facts)

    def test_docs_first_pass_progress_is_not_snapshot_promotion(self):
        urls = [f"https://api-docs.deepseek.com/zh-cn/p{i}/" for i in range(1, 7)]
        def collect_with_pages(count, budget):
            clock = [1.0]
            raw = "<urlset>" + "".join(f"<url><loc>{url}</loc></url>"
                                        for url in urls[:count]) + "</urlset>"
            def reply(url, **kw):
                fetch._bounded_timeout(url, 30)
                if url == self.docs["sitemap"]:
                    return fixture.xml_response(raw)
                clock[0] += 10
                return fixture.html_response(fixture.PAGE_A)
            with mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]):
                return self.collect(self.docs, reply, budget=budget)
        for _ in range(3):
            _, complete, _ = collect_with_pages(5, 20)
            self.assertFalse(complete)
            self.assertFalse(evidence.latest_version("docs"))
        self.assertTrue(collect_with_pages(6, 100)[1])
        self.assertIn(urls[-1], {s.get("page") for _, package in self.events()
                                 for s in package["signals"] if s.get("kind") == "new_page"})

    def test_docs_reverted_url_pairs_with_previous_observation_not_retired_same_path(self):
        initial = {"switch.11111111.js": b'const flag="A";'}
        changed = {"switch.22222222.js": b'const flag="B";'}
        self.collect(self.docs, self.docs_reply(assets=initial))
        self.collect(self.docs, self.docs_reply(assets=changed), full=False)
        self.collect(self.docs, self.docs_reply(assets=initial), full=False)
        refs, package = self.events()[-1]
        bundle = judge_material.bundle_for_refs(refs, [], package["signals"])
        self.assertTrue(any(old in changed.values() and new in initial.values()
                            for _, _, old, new in bundle.pairs), bundle.pairs)

    def test_light_addition_keeps_still_referenced_omitted_asset_out_of_backfill(self):
        first = "extra.11111111.js"
        second = "extra.22222222.js"
        def reply(add):
            def get(url, **kw):
                if url == self.chat["url"]:
                    names = [first, second] if add else [first]
                    refs = "".join(f'<script src="/{name}"></script>' for name in names)
                    html = fixture.CHAT_PAGE.format(name="11111111")
                    return fixture.html_response(html.replace('</body>', refs + '</body>'))
                filename = url.rsplit("/", 1)[-1]
                return fixture.FakeConn(body={first:b'const variant="A";',
                                              second:b'const variant="B";'}
                                        .get(filename, b'const main=1'))
            return get
        self.collect(self.chat, reply(False))
        self.collect(self.chat, reply(True), full=False)
        refs, package = self.events()[-1]
        bundle = judge_material.bundle_for_refs(refs, [], package["signals"])
        self.assertFalse(any(old and old.endswith(first) and new and new.endswith(second)
                             for old, new, _, _ in bundle.pairs), bundle.pairs)
        self.assertTrue(any(new and new.endswith(second) and old is None
                            for old, new, _, _ in bundle.pairs), bundle.pairs)

    def test_docs_multiple_rename_directories_do_not_invent_missing_original(self):
        initial = {"dir1/main.11111111.js": b'const left="A";',
                   "dir2/vendor.11111111.js": b'const right="A";'}
        changed = {"dir1/main.22222222.js": b'const left="B";',
                   "dir2/vendor.22222222.js": b'const right="B";'}
        def reply(assets):
            def get(url, **kw):
                if url == self.docs["sitemap"]:
                    return fixture.xml_response(
                        '<urlset><url><loc>https://api-docs.deepseek.com/a/</loc></url></urlset>')
                if url.endswith("/a/"):
                    refs = "".join(f'<script src="/{name}"></script>' for name in assets)
                    return fixture.html_response(fixture.PAGE_A.replace("</body>", refs + "</body>"))
                return fixture.FakeConn(body=assets[url.split(".com/", 1)[1]])
            return get
        self.collect(self.docs, reply(initial))
        self.collect(self.docs, reply(changed), full=False)
        refs, package = self.events()[-1]
        bundle = judge_material.bundle_for_refs(refs, [], package["signals"])
        self.assertFalse(bundle.missing_old, bundle.missing_old)
        self.assertTrue(all(any(old == before and new == after for _, _, old, new in bundle.pairs)
                            for before, after in zip(initial.values(), changed.values())), bundle.pairs)

    def test_light_304_after_interrupted_new_request_reports_first_verified_addition(self):
        def reply(stage):
            def get(url, **kw):
                then_new = stage > 0
                if url == self.chat["url"]:
                    if stage == 2:
                        return fixture.FakeConn(status=304)
                    return fixture.html_response(
                        fixture.CHAT_PAGE.format(name="22222222" if then_new else "11111111"))
                if stage == 1:
                    return fixture.FakeConn(status=304)
                return fixture.FakeConn(body=b'const value="B";' if then_new else b'const value="A";')
            return get
        self.assertTrue(self.collect(self.chat, reply(0))[1])
        self.assertFalse(self.collect(self.chat, reply(1), full=False)[1])
        self.assertTrue(self.collect(self.chat, reply(2), full=False)[1])
        _, package = self.events()[-1]
        self.assertTrue(any(s.get("action") == "add" and "main.22222222.js" in s.get("path", "")
                            for s in package["signals"]), package["signals"])

    def test_two_page_rebuild_does_not_steal_confirmed_same_url_byte_change(self):
        name_a, name_b = "shared.11111111.js", "shared.22222222.js"
        def reply(change):
            def get(url, **kw):
                if url == self.docs["sitemap"]:
                    return fixture.xml_response(fixture.SITEMAP)
                if url.endswith(("/a/", "/b/")):
                    script = name_a if change or url.endswith("/b/") else name_b
                    return fixture.html_response(fixture.PAGE_A.replace(
                        "</body>", f'<script src="/{script}"></script></body>'))
                if url.endswith(name_b):
                    return fixture.FakeConn(body=b'const variant="B";')
                return fixture.FakeConn(body=b'const variant="A2";' if change
                                        else b'const variant="A1";')
            return get
        self.collect(self.docs, reply(False))
        self.collect(self.docs, reply(True))
        refs, package = self.events()[-1]
        bundle = judge_material.bundle_for_refs(refs, [], package["signals"])
        self.assertTrue(any(old == b'const variant="A1";' and new == b'const variant="A2";'
                            and old_rel == new_rel for old_rel, new_rel, old, new in bundle.pairs),
                        bundle.pairs)
        self.assertFalse(any(old == b'const variant="B";' and new == b'const variant="A2";'
                             for _, _, old, new in bundle.pairs), bundle.pairs)
        self.assertIn(b'const variant="B";', bundle.unpaired_old.values())

    def test_d50_v2_shadow_receipt_then_explicit_v3_accept(self):
        original = self.root
        asset = "static.11111111.js"
        reply = self.docs_reply(assets={asset: b'const label="steady";'})
        baseline_path = "baseline/docs.pages.json"
        current = contract.fingerprint(self.docs)
        with mock.patch.object(contract, "CONTRACT_VERSION", 2):
            old = contract.fingerprint(self.docs)
            self.assertTrue(self.collect(self.docs, reply)[1])
        self.assertNotEqual(old, current)
        original_bytes = (original / baseline_path).read_bytes()
        self.assertEqual(json.loads(original_bytes)["meta"][contract.META_KEY], old)

        shadow = temp_dir("pipeline-d50-shadow-")
        self.addCleanup(cleanup, shadow)
        shutil.copytree(original, shadow, dirs_exist_ok=True)
        self.root = shadow
        audit_args = ["--data-dir", str(shadow)]
        accept_args = audit_args + ["--accept-contract", "--task", self.docs["id"]]
        selection = [("docs", self.docs)]
        with (mock.patch.object(config, "ALL_TASKS", selection),
              mock.patch.object(config, "task", return_value=self.docs),
              redirect_stdout(io.StringIO())):
            self.assertEqual(baseline_audit.main(audit_args), 1)
            with (store.open_db(config.data_paths(shadow).db) as conn,
                  mock.patch.object(fetch, "fetch_with_retry") as unexpected):
                blocked = compare.compare_task(conn, self.docs, data_dir=shadow, full=True)
                unexpected.assert_not_called()
            self.assertFalse(blocked.complete)
            self.assertTrue(any(contract.MISMATCH_PREFIX in n for n in blocked.notes), blocked.notes)

            code, complete, report = self.collect(self.docs, reply)
            self.assertEqual(code, 0)
            self.assertTrue(complete)
            self.assertEqual((report["covered"], report["total"]), (2, 2))
            self.assertEqual(report["asset_coverage"]["saved"], 1)
            self.assertEqual(self.events(), [])
            observed = (shadow / baseline_path).read_bytes()
            self.assertEqual(json.loads(observed)["meta"][contract.META_KEY], old)
            self.assertEqual(baseline_audit.main(accept_args), 1)
            self.assertEqual((shadow / baseline_path).read_bytes(), observed)

            self.assertEqual(baseline_audit.main(accept_args + ["--yes"]), 0)
            self.assertEqual(baseline_audit.main(audit_args), 0)
        self.assertEqual(json.loads((shadow / baseline_path).read_bytes())["meta"][contract.META_KEY],
                         current)
        self.assertEqual((original / baseline_path).read_bytes(), original_bytes)
        self.assertTrue(self.collect(self.docs, reply)[1])
        self.assertEqual(self.events(), [])
        changed = self.docs_reply(assets={asset: b'const label="real change";'})
        self.assertTrue(self.collect(self.docs, changed)[1])
        self.assertEqual(len(self.events()), 1)

    def test_partial_full_saves_verified_observation_but_not_complete_snapshot(self):
        self.assertTrue(self.collect(self.docs, self.docs_reply())[1])
        latest = evidence.latest_version("docs")
        self.assertFalse(self.collect(self.docs, self.docs_reply(text="B", fail_b=True))[1])
        self.assertEqual(evidence.latest_version("docs"), latest)
        self.assertEqual(len(evidence.pending_rounds("docs", after=latest)), 1)
        self.assertTrue(self.collect(self.docs, self.docs_reply(), full=False)[1])
        self.assertEqual(len(self.events()), 2)
        refs, package = self.events()[-1]
        bundle = judge_material.bundle_for_refs(refs, [], package["signals"])
        self.assertTrue(any(b"B" in old and b"A" in new for _, _, old, new in bundle.pairs
                            if old and new))

    def test_empty_response_preserves_last_verifiable_html(self):
        self.collect(self.docs, self.docs_reply())
        healthy = self.docs_reply()
        def empty(url, **kw):
            return fixture.html_response("") if url.endswith("/a/") else healthy(url, **kw)
        self.assertFalse(self.collect(self.docs, empty)[1])
        self.assertTrue(self.collect(self.docs, self.docs_reply(text="C"))[1])
        refs, package = self.events()[-1]
        bundle = judge_material.bundle_for_refs(refs, [], package["signals"])
        self.assertTrue(any(b"A" in old and b"C" in new for _, _, old, new in bundle.pairs
                            if old and new))
        self.assertFalse(bundle.missing_old)

    def test_light_timestamp_filter_does_not_move_chat_evidence_anchor(self):
        def replies(n, label):
            def reply(url, **_kw):
                if url == self.chat["url"]:
                    return fixture.html_response(fixture.CHAT_PAGE.format(name="11111111"))
                return fixture.FakeConn(body=(
                    f'const cfg={{"server_time":170000000{n},"label":"{label}"}};').encode())
            return reply
        self.collect(self.chat, replies(0, "old"))
        self.collect(self.chat, replies(1, "old"), full=False)
        self.collect(self.chat, replies(2, "new"))
        refs, package = self.events()[-1]
        bundle = judge_material.bundle_for_refs(refs, [], package["signals"])
        self.assertFalse(bundle.missing_old)
        self.assertEqual([(old, new) for a, b, old, new in bundle.pairs
                          if a and a.endswith(".js")],
                         [(b'const cfg={"server_time":1700000000,"label":"old"};',
                           b'const cfg={"server_time":1700000002,"label":"new"};')])

    def test_partial_snapshot_does_not_guess_added_removed_js_rename(self):
        self.collect(self.docs, self.docs_reply(assets={"nav.js": b'const x="Help"'}))
        self.collect(self.docs, self.docs_reply(assets={"app.js": b'const x="Download"'}, fail_b=True))
        refs, package = self.events()[-1]
        bundle = judge_material.bundle_for_refs(refs, [], package["signals"])
        self.assertFalse(any(a and b and a.endswith("nav.js") and b.endswith("app.js")
                             for a, b, _, _ in bundle.pairs))

    def test_full_budget_keeps_other_tasks_and_consumes_every_prefetched_page(self):
        for count, page_cost in ((7, 15), (8, 15), (13, 13)):
            with self.subTest(pages=count):
                clock = [1.]
                calls = []
                urls = [f"https://api-docs.deepseek.com/p{i}/" for i in range(count)]
                sitemap = "<urlset>" + "".join(f"<url><loc>{p}</loc></url>" for p in urls) + "</urlset>"
                def reply(url, **_kw):
                    limit = fetch._bounded_timeout(url, 30.)
                    if url == self.docs["sitemap"]:
                        return fixture.xml_response(sitemap)
                    if url == self.chat["url"]:
                        clock[0] += 3
                        return fixture.html_response(fixture.CHAT_PAGE.format(name="11111111"))
                    if url.endswith(".js"):
                        return fixture.FakeConn(body=b"const x=1")
                    calls.append(url.rsplit("/", 2)[-2])
                    if page_cost > limit:
                        clock[0] += limit
                        raise fetch.FetchBudgetExceeded(url, "模拟本机任务期限")
                    clock[0] += page_cost
                    return fixture.html_response(fixture.PAGE_A)
                args = run._parse_args(["--full", "--force", "--budget", "180", "--dry-run",
                                        "--no-judge", "--no-publish", "--no-notify",
                                        "--data-dir", str(self.root)])
                with (mock.patch.object(run, "_due_tasks", return_value=[
                        ("docs", self.docs), ("chat", self.chat)]),
                      mock.patch.object(compare, "now_iso", return_value=f"2026-12-17T09:{count:02}:00+08:00"),
                      mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
                      mock.patch.object(fetch, "fetch_with_retry", side_effect=reply),
                      mock.patch.object(fetch, "fetch", side_effect=reply),
                      mock.patch.object(fetch, "FETCH_WORKERS", 1),
                      mock.patch.object(run, "_snapshot_evidence_backup"),
                      mock.patch.object(run, "_prune_cycle_reports"),
                      mock.patch.object(run.notify, "alert") as alert,
                      redirect_stdout(io.StringIO())):
                    self.assertEqual(run.run_once(args), 0)
                    alert.assert_not_called()
                self.assertCountEqual(calls, [f"p{i}" for i in range(count)])
                with store.open_db(config.data_paths(self.root).db) as conn:
                    rows = conn.execute("SELECT complete FROM cycle_reports ORDER BY id DESC LIMIT 2")
                    self.assertEqual([row["complete"] for row in rows], [1, 1])

    def test_full_docs_prioritizes_parent_of_deferred_asset(self):
        calls = []
        waiting = True
        def reply(url, **kw):
            if url == self.docs["sitemap"]:
                return fixture.xml_response("<urlset>" + "".join(
                    f"<url><loc>https://api-docs.deepseek.com/p{i}/</loc></url>"
                    for i in range(8)) + "</urlset>")
            calls.append(url.rstrip("/").rsplit("/", 1)[-1])
            if url.endswith("last.js"):
                if waiting:
                    raise fetch.FetchBudgetExceeded(url, "测试截断")
                return fixture.FakeConn(body=b"const x=1")
            if url.endswith("/p7/"):
                return fixture.html_response(fixture.PAGE_A.replace(
                    "</body>", '<script src="/last.js"></script></body>'))
            return fixture.html_response(fixture.PAGE_A)
        self.assertFalse(self.collect(self.docs, reply)[1])
        waiting = False
        calls.clear()
        self.assertTrue(self.collect(self.docs, reply)[1])
        self.assertEqual(calls[:2], ["p7", "last.js"])
        self.assertEqual(len(calls), len(set(calls)))

    def test_full_css_confirms_deferred_child_before_other_assets(self):
        calls = []
        waiting = True
        def reply(url, **kw):
            calls.append(url.rsplit("/", 1)[-1])
            if url == self.chat["url"]:
                return fixture.html_response(fixture.CHAT_PAGE.format(name="11111111").replace(
                    "</body>", '<link rel="stylesheet" href="/page.css"><img src="/direct.png"></body>'))
            if url.endswith(".css"):
                return fixture.FakeConn(body=b'body{background:url("/child.png")}')
            if url.endswith("child.png") and waiting:
                raise fetch.FetchBudgetExceeded(url, "测试截断")
            return fixture.FakeConn(body=b"fake body")
        self.assertFalse(self.collect(self.chat, reply)[1])
        waiting = False
        calls.clear()
        self.assertTrue(self.collect(self.chat, reply)[1])
        self.assertLess(calls.index("page.css"), calls.index("child.png"))
        self.assertLess(calls.index("child.png"), calls.index("direct.png"))
        self.assertEqual(len(calls), len(set(calls)))

    def test_sitemap_budget_is_not_an_upstream_failure(self):
        def unavailable(url, **_kw):
            raise fetch.FetchBudgetExceeded(url, "模拟本机预算")
        rc, complete, detail = self.collect(self.docs, unavailable)
        self.assertFalse(complete)
        self.assertEqual(rc, 1)
        self.assertEqual(detail["budget"], 1)
        self.assertEqual([row["status"] for row in detail["objects"]], ["truncated"])

    def test_consecutive_full_runs_confirm_gone(self):
        self.collect(self.docs, self.docs_reply())
        self.assertFalse(self.collect(self.docs, self.docs_reply(gone=True))[1])
        self.assertFalse(self.events())
        self.assertTrue(self.collect(self.docs, self.docs_reply(gone=True))[1])
        self.assertEqual([s["kind"] for _, p in self.events() for s in p["signals"]], ["gone_page"])

    def test_full_checks_all_docs_references_even_on_first_round_and_ref_list_change(self):
        assets = {f"app{i:02}.js": b'const label = "Download";' for i in range(33)}
        first = self.collect(self.docs, self.docs_reply(assets=assets))
        self.assertEqual(first[2]["asset_coverage"]["saved"], 33)
        self.assertTrue(first[1])
        assets.update({"app32.js": b'const label = "Download desktop";',
                       "navbar.js": b'const label = "Help";'})
        second = self.collect(self.docs, self.docs_reply(assets=assets))
        self.assertEqual(second[2]["asset_coverage"]["saved"], 34)
        self.assertTrue(second[1])
        refs, package = self.events()[-1]
        bundle = judge_material.bundle_for_refs(refs, [], package["signals"])
        edited = [(a, b, old, new) for a, b, old, new in bundle.pairs if b and b.endswith("app32.js")]
        self.assertEqual(len(edited), 1)
        old_path, new_path, old, new = edited[0]
        self.assertEqual(old_path, new_path)
        self.assertIn(b'"Download"', old)
        self.assertIn(b'"Download desktop"', new)

    def test_same_stem_urls_are_both_fetched_without_guessing_their_lineage(self):
        self.collect(self.docs, self.docs_reply(assets={"app.11111111.js": b"first"}))
        changed = {"app.22222222.js": b"first", "app.33333333.js": b"other"}
        code, complete, detail = self.collect(self.docs, self.docs_reply(assets=changed))
        self.assertTrue(complete)
        self.assertEqual(detail["asset_coverage"]["saved"], 2)
        self.assertFalse(any(s.get("rebuild") for _, p in self.events() for s in p["signals"]))

    def test_mirror_full_keeps_raw_only_assets_and_retires_css_and_html_children(self):
        retired = []
        def replies(n):
            def reply(url, **_kw):
                if url == self.chat["url"]:
                    html = fixture.CHAT_PAGE.format(name="11111111").replace(
                        "</body>", f'<link rel="stylesheet" href="/main.css"><img src="/logo{n}.png"></body>')
                    return fixture.html_response(html)
                if url.endswith(".css"):
                    return fixture.FakeConn(body=f'body{{background:url("/bg{n}.png")}}'.encode())
                if url.endswith(".js"):
                    return fixture.FakeConn(body=f'const x={{"server_time":170000000{n}}}'.encode())
                if not url.endswith(f"{n}.png"):
                    retired.append(url)
                    raise fetch.HTTPStatusError(url, "retired", 404)
                return fixture.FakeConn(body=b"png body")
            return reply
        self.assertTrue(self.collect(self.chat, replies(0))[1])
        _, complete, detail = self.collect(self.chat, replies(1))
        latest = evidence.latest_version("chat")
        self.assertTrue(complete)
        self.assertEqual(retired, [])
        self.assertEqual(detail["asset_coverage"]["saved"], 4)
        files = evidence.read_manifest("chat", latest)["files"]
        script = next(p for p in files if p.endswith(".js"))
        self.assertIn(b"1700000001", evidence.read_file("chat", script, latest))

    def test_budget_not_misclassified_and_next_full_prioritizes_the_missing_url(self):
        calls = []
        def replies(exc=None):
            def reply(url, **_kw):
                if url == self.chat["url"]:
                    html = fixture.CHAT_PAGE.format(name="11111111").replace(
                        "</body>", '<script src="/helper0.js"></script><script src="/helper1.js"></script></body>')
                    return fixture.html_response(html)
                calls.append(url.rsplit("/", 1)[-1])
                if url.endswith("helper1.js") and exc:
                    raise exc(url, "test failure")
                return fixture.FakeConn(body=b"const x=1")
            return reply
        for exc, category in ((fetch.HTTPStatusError, "http"), (fetch.TooLarge, "too_large"),
                              (fetch.FetchBudgetExceeded, "budget")):
            with self.subTest(category=category):
                code, complete, detail = self.collect(self.chat, replies(exc))
                self.assertFalse(complete)
                self.assertEqual(detail["asset_coverage"]["pending"][0]["reason"], category)
                self.assertEqual(code, 1 if category == "budget" else 0)
        calls.clear()
        self.assertTrue(self.collect(self.chat, replies())[1])
        self.assertLess(calls.index("helper1.js"), calls.index("helper0.js"))


class EvidenceCommitTests(unittest.TestCase):
    def test_mismatch_cannot_publish_and_later_equal_capture_recovers_old_disk_loss(self):
        root = temp_dir("pipeline-full-binding-")
        self.addCleanup(cleanup, root)
        evidence.configure(root)
        payload = [("docs.pages/a.html", b"<p>A</p>"), ("docs.pages/app.js", b"original")]
        old = "2026-12-17T08:00:00+08:00"
        stage = evidence.stage_candidate("docs", old, payload)
        expected = {row["path"]: {"sha256": row["sha256"], "size": row["size"]} for row in stage["files"]}
        first = evidence.finalize_source("docs", old, complete=True, expected_files=expected)
        for i, defect in enumerate(("missing", "wrong_hash", "extra"), 1):
            with self.subTest(defect=defect):
                now = f"2026-12-17T08:0{i}:00+08:00"
                evidence.stage_candidate("docs", now, payload)
                pending = evidence.candidate_dir("docs", now) / "files" / "docs.pages"
                if defect != "extra":
                    (pending / "app.js").unlink()
                if defect == "wrong_hash":
                    (pending / "app.js").write_bytes(b"corrupt!")
                if defect == "extra":
                    (pending / "new.js").write_bytes(b"extra")
                self.assertEqual(evidence.finalize_source("docs", now, complete=True,
                                                          expected_files=expected)["status"], "mismatch")
                self.assertEqual(evidence.latest_version("docs"), first["version"])
        (evidence.source_dir("docs") / first["version"] / "files" / payload[-1][0]).unlink()
        now = "2026-12-17T08:04:00+08:00"
        evidence.stage_candidate("docs", now, payload)
        final = evidence.finalize_source("docs", now, complete=True, expected_files=expected)
        self.assertEqual(final["status"], "promoted")
        self.assertTrue(final["previous_damaged"])
        self.assertEqual(evidence.read_file("docs", payload[-1][0]), payload[-1][1])
        self.assertEqual(evidence.read_file("docs", payload[-1][0], first["version"]), payload[-1][1])

    def test_changed_path_with_missing_old_does_not_guess_from_recent_unrelated_file(self):
        root = temp_dir("pipeline-exact-old-")
        self.addCleanup(cleanup, root)
        evidence.configure(root)
        task = "docs.pages"
        url = "https://api-docs.deepseek.com/app.js"
        rel = compare._asset_evidence_rel(task, url, "js")
        other = compare._asset_evidence_rel(task, "https://api-docs.deepseek.com/nav.js", "js")
        old, new = b'"Download"', b'"Download desktop"'
        signal = {"kind": "file_change", "action": "change", "path": rel, "asset": url,
                  "before_sha": sha256(old).hexdigest(), "after_sha": sha256(new).hexdigest()}
        bundle = judge_material._from_snapshots(
            "docs", "", task, {other: b'"Help"'}, {rel: new},
            full=False, recent_old={other}, allow_fetch=False, changes=None, signals=[signal])
        self.assertIn(rel, bundle.missing_old)
        self.assertEqual(bundle.unpaired_new[rel], new)
        self.assertFalse(bundle.pairs)
        stage = evidence.stage_pending_unique("docs", "2026-12-17T08:01:00+08:00", [(rel, old)])
        self.assertEqual(stage["files"][0]["sha256"], signal["before_sha"])
        repaired = judge_material._from_snapshots(
            "docs", "", task, {other: b'"Help"'}, {rel: new},
            full=False, recent_old={other}, allow_fetch=False, changes=None, signals=[signal])
        self.assertEqual(repaired.pairs, [(rel, rel, old, new)])
        self.assertFalse(repaired.missing_old)
