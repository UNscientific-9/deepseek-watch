"""资源预取窗口：抓取仍然并发、顺序不变，但响应体不再一次性全留在内存里。"""
from __future__ import annotations

import unittest
from unittest import mock

from pipeline import compare, fetch

HOST = "https://chat.deepseek.com"


def _refs(count: int) -> list[dict]:
    return [{"url": HOST + "/static/chunk" + str(index) + ".js", "kind": "js",
             "role": "chunk", "size": 100} for index in range(count)]


def _response(url: str) -> fetch.Response:
    return fetch.Response(url=url, final_url=url, status=200, body=b"x" * 10)


def _prefetch(refs: list[dict], window: int) -> compare._AssetPrefetch:
    return compare._AssetPrefetch(
        {"id": "chat.page", "allowed_hosts": (HOST,)}, refs, {},
        full=False, known_optional_missing=set(),
        mirror=compare._MirrorPrefetch(), window=window)


class PrefetchWindowTests(unittest.TestCase):
    def test_batches_never_exceed_window(self) -> None:
        refs = _refs(10)
        batches: list[int] = []

        def fake_many(jobs, *, allowed_hosts):
            batches.append(len(jobs))
            return [_response(job.url) for job in jobs]

        with mock.patch.object(fetch, "fetch_many", side_effect=fake_many):
            prefetch = _prefetch(refs, 3)
            taken = [prefetch.take(str(ref["url"])) for ref in refs]
        self.assertTrue(all(item is not None for item in taken))
        self.assertTrue(all(size <= 3 for size in batches))
        self.assertEqual(sum(batches), 10)

    def test_each_url_is_fetched_once_in_planned_order(self) -> None:
        refs = _refs(7)
        seen: list[str] = []

        def fake_many(jobs, *, allowed_hosts):
            seen.extend(job.url for job in jobs)
            return [_response(job.url) for job in jobs]

        with mock.patch.object(fetch, "fetch_many", side_effect=fake_many):
            prefetch = _prefetch(refs, 2)
            for ref in refs:
                prefetch.take(str(ref["url"]))
        self.assertEqual(seen, [str(ref["url"]) for ref in refs])

    def test_failure_is_returned_not_raised(self) -> None:
        refs = _refs(2)
        failure = fetch.FetchError(str(refs[1]["url"]), "boom", status=500)

        def fake_many(jobs, *, allowed_hosts):
            return [_response(job.url) if index == 0 else failure
                    for index, job in enumerate(jobs)]

        with mock.patch.object(fetch, "fetch_many", side_effect=fake_many):
            prefetch = _prefetch(refs, 4)
            first = prefetch.take(str(refs[0]["url"]))
            second = prefetch.take(str(refs[1]["url"]))
        self.assertIsInstance(first, fetch.Response)
        self.assertIs(second, failure)

    def test_unknown_url_returns_none(self) -> None:
        def fake_many(jobs, *, allowed_hosts):
            return [_response(job.url) for job in jobs]

        with mock.patch.object(fetch, "fetch_many", side_effect=fake_many):
            prefetch = _prefetch(_refs(2), 2)
            missing = prefetch.take(HOST + "/static/nope.js")
        self.assertIsNone(missing)

    def test_url_appended_after_construction_is_fetched(self) -> None:
        refs = _refs(1)
        appended = {"url": HOST + "/static/extra.css", "kind": "css", "role": "asset"}

        def fake_many(jobs, *, allowed_hosts):
            return [_response(job.url) for job in jobs]

        with mock.patch.object(fetch, "fetch_many", side_effect=fake_many):
            prefetch = _prefetch(refs, 2)
            refs.append(appended)
            extra = prefetch.take(str(appended["url"]))
        self.assertIsNotNone(extra)

    def test_fetched_body_is_released_after_take(self) -> None:
        refs = _refs(4)

        def fake_many(jobs, *, allowed_hosts):
            return [_response(job.url) for job in jobs]

        with mock.patch.object(fetch, "fetch_many", side_effect=fake_many):
            prefetch = _prefetch(refs, 2)
            first = prefetch.take(str(refs[0]["url"]))
            self.assertIsNotNone(first)
            # 取走的响应体不再留在窗口里：同一地址不会被重复交付，也不占内存。
            self.assertIsNone(prefetch._buffer.get(str(refs[0]["url"])))
