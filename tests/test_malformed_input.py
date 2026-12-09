"""Malformed input gets a typed error, never an unhandled exception
(v0.2.0 security audit, findings 3 and 9A-9C)."""

import http.client
import json
import socket
import threading
import time
import unittest

from _support import FixtureIndexCase, HttpServerCase, run_cli

from citegrep import http_server, jsonio

DEEP = b"[" * 100_000 + b"]" * 100_000
# The escape is written out in the JSON text, as a client would send it.
SURROGATE_QUERY = b'{"query": "\\ud800"}'
SURROGATE_CALL = (b'{"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": '
                  b'{"name": "repo_search", "arguments": {"query": "x", "path_glob": "\\udfff"}}}')
PING = b'{"jsonrpc": "2.0", "id": 1, "method": "ping"}'


class JsonIoTest(unittest.TestCase):
    def test_rejections(self):
        for data in (DEEP, b"{", b"\xff", SURROGATE_QUERY, b'{"\\ud800": 1}',
                     b"[" * (jsonio.MAX_JSON_DEPTH + 1) + b"]" * (jsonio.MAX_JSON_DEPTH + 1)):
            with self.subTest(data=data[:20]):
                with self.assertRaises(jsonio.JsonInputError):
                    jsonio.loads(data)

    def test_accepts_ordinary_json(self):
        self.assertEqual(jsonio.loads('{"q": "na\\u00efve \\ud83d\\ude00"}'), {"q": "naïve 😀"})
        nested = "[" * jsonio.MAX_JSON_DEPTH + "]" * jsonio.MAX_JSON_DEPTH
        jsonio.loads(nested)

    def test_dumps_always_encodes(self):
        jsonio.dumps({"text": "bad \udcff byte"}).encode("utf-8")
        self.assertEqual(jsonio.dumps({"t": "é"}), '{"t": "é"}')


class HttpMalformedInputTest(HttpServerCase):
    def raw(self, request: bytes) -> bytes:
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
            sock.sendall(request)
            chunks = []
            while True:
                data = sock.recv(65536)
                if not data:
                    break
                chunks.append(data)
        return b"".join(chunks)

    def status_of(self, response: bytes) -> int:
        self.assertTrue(response.startswith(b"HTTP/1."), response[:80])
        return int(response.split(b" ", 2)[1])

    def post(self, path, body, extra=b""):
        return self.raw(
            b"POST " + path + b" HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
            + extra + b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(body) + body)

    def assert_alive(self):
        status, _, _ = self.request("GET", "/")
        self.assertEqual(status, 200)

    def test_malformed_origin(self):
        for origin in (b"http://[", b"http://[::1", b"https://[zz]:80"):
            with self.subTest(origin=origin):
                response = self.raw(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nOrigin: " + origin
                                    + b"\r\nConnection: close\r\n\r\n")
                self.assertEqual(self.status_of(response), 403)
        self.assert_alive()

    def test_malformed_content_length(self):
        for value in ("²".encode("latin-1"), b"9" * 5000, b"-1", b"1e3", b"0x10"):
            with self.subTest(value=value[:10]):
                response = self.raw(b"POST /repo_search HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                                    b"Content-Length: " + value + b"\r\nConnection: close\r\n\r\n")
                self.assertEqual(self.status_of(response), 400)
        self.assert_alive()

    def test_deeply_nested_json(self):
        for path in (b"/repo_search", b"/mcp"):
            with self.subTest(path=path):
                http_server.MAX_BODY_BYTES, saved = 1 << 20, http_server.MAX_BODY_BYTES
                try:
                    response = self.post(path, DEEP)
                finally:
                    http_server.MAX_BODY_BYTES = saved
                self.assertEqual(self.status_of(response), 400)
                self.assertIn(b"nested too deeply", response)
        self.assert_alive()

    def test_unpaired_surrogates(self):
        response = self.post(b"/repo_search", SURROGATE_QUERY)
        self.assertEqual(self.status_of(response), 400)
        self.assertIn(b"surrogate", response)
        response = self.post(b"/mcp", SURROGATE_CALL, b"Accept: application/json\r\n")
        self.assertEqual(self.status_of(response), 400)
        self.assertIn(b"-32700", response)
        self.assert_alive()

    def test_dropped_connections_are_not_logged_as_errors(self):
        import contextlib, io
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            try:
                raise ConnectionResetError(104, "Connection reset by peer")
            except ConnectionResetError:
                self.server.handle_error(None, ("127.0.0.1", 1))
        self.assertEqual(stderr.getvalue(), "")

    def test_idle_connections_cannot_exhaust_threads(self):
        before = threading.active_count()
        sockets = []
        try:
            for _ in range(http_server.MAX_CONNECTIONS + 100):
                sockets.append(socket.create_connection(("127.0.0.1", self.port), timeout=10))
            time.sleep(0.5)
            self.assertLessEqual(threading.active_count() - before, http_server.MAX_CONNECTIONS + 2)
        finally:
            for sock in sockets:
                sock.close()
        # Slots come back once the idle connections close.
        deadline = time.monotonic() + 10
        while True:
            try:
                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
                conn.request("GET", "/")
                if conn.getresponse().status == 200:
                    break
            except (OSError, http.client.HTTPException):
                pass
            finally:
                conn.close()
            self.assertLess(time.monotonic(), deadline, "server did not recover")
            time.sleep(0.1)


class StdioMalformedInputTest(FixtureIndexCase):
    def test_bad_lines_get_errors_and_the_session_continues(self):
        lines = [DEEP, SURROGATE_CALL, b'{"jsonrpc": "2.0", "id": 3, "method": "ping", "x": "\\ud800"}', PING]
        proc = run_cli("serve", "--stdio", "--db", self.db, input=b"\n".join(lines) + b"\n")
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        self.assertNotIn(b"Traceback", proc.stderr)
        responses = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual(len(responses), 4)
        for response in responses[:3]:
            self.assertEqual(response["error"]["code"], -32700)
        self.assertEqual(responses[3]["id"], 1)
        self.assertIn("result", responses[3])


if __name__ == "__main__":
    unittest.main()
