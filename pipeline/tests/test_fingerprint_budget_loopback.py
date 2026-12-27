from __future__ import annotations

import datetime
import json
import os
import ssl
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from pipeline import api, compare, config, fetch, store
from pipeline.tests.support import cleanup, temp_dir

_HOST = "api.pr31.invalid"
_OK = {"data": [{"id": "deepseek-flash"}]}
_CATALOG = config.MODEL_CATALOG_PATH
_ENV_KEYS = (
    config.API_KEY_ENV, "DEEPSEEK_API_KEY_2",
    config.FINGERPRINT_SWITCH_ENV, config.FINGERPRINT_OBSERVER_MODE_ENV,
)


def _tls_fixture():
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    root = temp_dir("pr31-tls-")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, _HOST)])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc))
        .not_valid_after(datetime.datetime(2040, 1, 1, tzinfo=datetime.timezone.utc))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(_HOST)]), False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = root / "cert.pem", root / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption()))
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(str(cert_path), str(key_path))
    client_context = ssl.create_default_context(cadata=cert_path.read_text("ascii"))
    client_context.sslsocket_class = fetch._DeadlineSSLSocket
    return root, server_context, client_context


def _reply(handler, payload, *, delay=0.0, chunk=0, interval=0.0, status=200):
    raw = json.dumps(payload).encode()
    handler.send_response(status)
    handler.send_header("Content-Length", str(len(raw)))
    handler.send_header("Connection", "close")
    handler.end_headers()
    if delay:
        handler.server.stop_event.wait(delay)
    step = chunk or len(raw)
    for offset in range(0, len(raw), step):
        handler.wfile.write(raw[offset:offset + step])
        if chunk:
            handler.server.stop_event.wait(interval)


def _drip_headers(handler, _body):
    raw = (b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nX-Pad: "
           + b"x" * 200 + b"\r\nConnection: close\r\n\r\n")
    for offset in range(0, len(raw), 4):
        handler.connection.sendall(raw[offset:offset + 4])
        handler.server.stop_event.wait(0.02)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        server = self.server
        server.count += 1
        try:
            server.respond(self, self.rfile.read(
                int(self.headers.get("Content-Length", "0"))))
        except (OSError, ssl.SSLError):
            pass

    do_POST = do_GET
    def log_message(self, *_args): pass


class FingerprintBudgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tls_error = None
        try:
            root, cls.server_context, client_context = _tls_fixture()
        except ImportError as exc:
            cls.tls_error = exc
            return
        cls.addClassCleanup(cleanup, root)
        cls.addClassCleanup(setattr, fetch, "_SSL_CONTEXT", fetch._SSL_CONTEXT)
        fetch._SSL_CONTEXT = client_context

    def setUp(self):
        old_host = config.API_HOST
        config.API_HOST = _HOST
        self.addCleanup(setattr, config, "API_HOST", old_host)
        for name in _ENV_KEYS:
            old = os.environ.get(name)
            self.addCleanup(
                os.environ.pop if old is None else os.environ.__setitem__,
                name, old)
        os.environ[config.API_KEY_ENV] = "local-test-key"
        os.environ[config.FINGERPRINT_SWITCH_ENV] = "1"
        os.environ[config.FINGERPRINT_OBSERVER_MODE_ENV] = config.FINGERPRINT_OBSERVER_MODE_ROTATE
        os.environ.pop("DEEPSEEK_API_KEY_2", None)
        fetch.clear_round_deadline()
        self.addCleanup(fetch.clear_round_deadline)
        fetch._DNS_CACHE.pop(_HOST, None)
        self.addCleanup(fetch._DNS_CACHE.pop, _HOST, None)
        self.addCleanup(setattr, fetch, "_PINNED_PORT", fetch._PINNED_PORT)
        self.addCleanup(fetch.reset_pool)

    def _fixture(self):
        data_dir = temp_dir("pr31-data-")
        self.addCleanup(cleanup, data_dir)
        conn = store.open_db(config.data_paths(data_dir).db)
        self.addCleanup(conn.close)
        baseline = compare.Baseline("fingerprint.fp", data_dir)
        old = {"deepseek-flash": "fp-old", "deepseek-v4-pro": "fp-old"}
        baseline.put("models", list(old))
        baseline.put("probes", old)
        baseline.put("observers", {"A": old})
        baseline.put("reported", old)
        baseline.meta["compare_mode"] = "fingerprint"
        baseline.save()
        path = baseline.path
        return data_dir, conn, path, path.read_bytes(), path.stat().st_mtime_ns

    @staticmethod
    def _task(fallback_path=None):
        task = config.task("fingerprint.fp")
        task["api"].update(max_models=2, max_paid_requests_per_round=4)
        if fallback_path is not None:
            task["api"]["fallback_path"] = fallback_path
        return task

    def _assert_truncated_clean(self, outcome, path, original, mtime):
        self.assertEqual((outcome.signals, outcome.count(compare.STATUS_CHANGED)), ([], 0))
        self.assertGreaterEqual(outcome.count(compare.STATUS_TRUNCATED), 1)
        self.assertTrue(any(fetch.is_budget_detail(x.detail) for x in outcome.results))
        self.assertFalse(outcome.complete)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), (original, mtime))

    def _serve(self, address, respond, port=0):
        if self.tls_error is not None:
            self.skipTest("需要 cryptography 生成本机证书")
        httpd = ThreadingHTTPServer((address, port), _Handler)
        httpd.stop_event, httpd.respond, httpd.count = (
            threading.Event(), respond, 0)
        httpd.socket = self.server_context.wrap_socket(
            httpd.socket, server_side=True)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.addCleanup(httpd.stop_event.set)
        threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.02},
            daemon=True).start()
        fetch._PINNED_PORT = httpd.server_address[1]
        return httpd

    @staticmethod
    def _dns(*ips): fetch._DNS_CACHE[_HOST] = (time.monotonic(), list(ips))

    def _pair(self, first, second):
        left = self._serve("127.0.0.1", first)
        return left, self._serve("127.0.0.2", second, left.server_address[1])

    def test_expired_stops_before_dns_and_keeps_baseline(self):
        fetch.set_round_deadline(0.02)
        time.sleep(0.06)
        with self.assertRaises(fetch.FetchBudgetExceeded):
            api.request(_CATALOG, timeout=0.1)
        self.assertNotIn(_HOST, fetch._DNS_CACHE)
        data_dir, conn, path, original, mtime = self._fixture()
        outcome = compare.compare_task(conn, self._task(), data_dir=data_dir)
        self._assert_truncated_clean(outcome, path, original, mtime)

    def test_delayed_body_and_address_fallback(self):
        first = self._serve(
            "127.0.0.1", lambda h, _: _reply(h, _OK, delay=0.03))
        self._dns("127.0.0.1")
        fetch.set_round_deadline(1.0)
        self.assertEqual(api.request(_CATALOG, timeout=0.5), _OK)
        self.assertEqual(first.count, 1)
        fetch.clear_round_deadline()
        first.respond = lambda h, _: h.server.stop_event.wait(2.0)
        first.count = 0
        second = self._serve(
            "127.0.0.2", lambda h, _: _reply(h, _OK),
            first.server_address[1])
        self._dns("127.0.0.1", "127.0.0.2")
        fetch.set_round_deadline(1.0)
        self.assertEqual(api.request(_CATALOG, timeout=0.12), _OK)
        self.assertEqual((first.count, second.count), (1, 1))

    def test_slow_headers_and_body_stop_without_retry(self):
        first, second = self._pair(
            lambda h, _: None, lambda h, _: _reply(h, _OK))
        self._dns("127.0.0.1", "127.0.0.2")
        cases = (
            ("body", lambda h, _: _reply(
                h, {"pad": "x" * 300}, chunk=2, interval=0.02)),
            ("headers", _drip_headers),
        )
        for name, respond in cases:
            with self.subTest(name):
                first.respond = respond
                first.count = second.count = 0
                fetch.set_round_deadline(0.5)
                started = time.monotonic()
                with self.assertRaises(fetch.FetchBudgetExceeded):
                    api.request(_CATALOG, timeout=1.0)
                self.assertEqual((first.count, second.count), (1, 0))
                self.assertLess(time.monotonic() - started, 1.2)
                fetch.clear_round_deadline()

    def test_real_error_and_no_budget_are_not_budget(self):
        server = self._serve(
            "127.0.0.1", lambda h, _: _reply(h, {}, status=500))
        self._dns("127.0.0.1")
        fetch.set_round_deadline(0.8)
        with self.assertRaises(api.ApiError):
            api.request(_CATALOG, timeout=0.3)
        self.assertEqual(server.count, 1)
        fetch.clear_round_deadline()
        server.respond = lambda h, _: h.server.stop_event.wait(2.0)
        server.count = 0
        with self.assertRaises(api.ApiError):
            api.request(_CATALOG, timeout=0.08)
        self.assertEqual(server.count, 1)

    def test_mid_round_budget_exhaustion_keeps_baseline_and_emits_nothing(self):
        def respond(handler, body):
            if json.loads(body)["model"] == "deepseek-v4-pro":
                handler.server.stop_event.wait(2.0)
            else:
                _reply(handler, {"system_fingerprint": "fp-new"})

        server = self._serve("127.0.0.1", respond)
        self._dns("127.0.0.1")
        data_dir, conn, path, original, mtime = self._fixture()
        self.addCleanup(setattr, api, "TIMEOUT", api.TIMEOUT)
        api.TIMEOUT = 1.0
        fetch.set_round_deadline(1.0)
        fetch.set_task_deadline(0.6)
        outcome = compare.compare_task(
            conn, self._task(fallback_path=""), data_dir=data_dir)
        self._assert_truncated_clean(outcome, path, original, mtime)
        self.assertEqual(server.count, 2)


if __name__ == "__main__":
    unittest.main()
