"""Scenarios 22-24: DNS-rebinding Origin/Host checks, the 64 KiB body cap,
and read-only enforcement (plus fail-loud startup)."""

import ast
import json
import os
import sqlite3
import subprocess
import sys
import time
import unittest

from _support import HttpServerCase, cli_env

import citegrep
from citegrep.http_server import ServerConfig
from citegrep.search import open_readonly


class OriginCheckTest(HttpServerCase):
    """Scenario 22: disallowed Origin -> 403 on every endpoint."""

    allowed_origins = ("https://webui.example.test",)

    def test_s22_evil_origin_rejected_everywhere(self):
        evil = {"Origin": "https://evil.example"}
        cases = [
            ("GET", "/", None),
            ("GET", "/openapi.json", None),
            ("GET", "/repo_search?query=deploy", None),
            ("POST", "/repo_search", {"query": "deploy"}),
            ("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}),
            ("HEAD", "/mcp", None),
            ("OPTIONS", "/mcp", None),
        ]
        for method, path, body in cases:
            with self.subTest(method=method, path=path):
                status, _, _ = self.request(method, path, body, headers=dict(evil))
                self.assertEqual(status, 403)

    def test_s22_loopback_origins_allowed(self):
        for origin in ("http://127.0.0.1:3000", "http://localhost:8080", "http://[::1]:5173", "http://localhost"):
            with self.subTest(origin=origin):
                status, headers, _ = self.request("GET", "/", headers={"Origin": origin})
                self.assertEqual(status, 200)
                self.assertEqual(headers.get("access-control-allow-origin"), origin)

    def test_s22_lookalike_origins_rejected(self):
        for origin in ("http://localhost.evil.example", "http://127.0.0.1.evil.example",
                       "http://evil.example@127.0.0.1.evil.example", "null", "file://", "ftp://127.0.0.1"):
            with self.subTest(origin=origin):
                self.assertEqual(self.request("GET", "/", headers={"Origin": origin})[0], 403)

    def test_s22_explicit_allowed_origin(self):
        status, _, _ = self.request("GET", "/", headers={"Origin": "https://webui.example.test"})
        self.assertEqual(status, 200)

    def test_s22_no_origin_is_allowed(self):
        self.assertEqual(self.request("GET", "/")[0], 200)

    def test_s22_rebinding_host_header_rejected(self):
        # Same-origin GETs after DNS rebinding carry no Origin, but do carry
        # the attacker's host name.
        status, _, _ = self.request("GET", "/repo_search?query=deploy", headers={"Host": "evil.example:8890"})
        self.assertEqual(status, 403)
        for host in ("127.0.0.1:%d" % self.port, "localhost:%d" % self.port, "host.docker.internal:8890"):
            with self.subTest(host=host):
                self.assertEqual(self.request("GET", "/", headers={"Host": host})[0], 200)

    def test_s22_preflight_for_allowed_origin(self):
        status, headers, body = self.request(
            "OPTIONS", "/repo_search", headers={"Origin": "http://localhost:3000",
                                                "Access-Control-Request-Method": "POST"}
        )
        self.assertEqual(status, 204)
        self.assertEqual(body, b"")
        self.assertIn("POST", headers["access-control-allow-methods"])
        self.assertIn("Mcp-Method", headers["access-control-allow-headers"])

    def test_s22_config_unit(self):
        config = ServerConfig(db_path="x", bind_addresses=("127.0.0.1", "172.30.0.1"))
        self.assertTrue(config.host_allowed("172.30.0.1:8890"))
        self.assertFalse(config.host_allowed("10.1.2.3:8890"))
        self.assertTrue(ServerConfig(db_path="x", allowed_hosts=("*",)).host_allowed("anything"))


class BodySizeTest(HttpServerCase):
    """Scenario 23: oversized bodies are refused before they are read."""

    def test_s23_large_content_length_rejected_without_reading(self):
        for path in ("/repo_search", "/mcp"):
            with self.subTest(path=path):
                started = time.monotonic()
                status, body = self.raw_headers_only(
                    "POST", path, {"Content-Length": "1000000", "Content-Type": "application/json"}
                )
                self.assertEqual(status, 413)
                self.assertIn(b"too large", body)
                self.assertLess(time.monotonic() - started, 5)

    def test_s23_exactly_64k_is_accepted(self):
        # Padded with JSON whitespace: unknown keys are refused since 0.2.4.
        body = json.dumps({"query": "deploy"})
        body = body + " " * (65536 - len(body))
        self.assertEqual(len(body), 65536)
        status, _, _ = self.request("POST", "/repo_search", body, headers={"Content-Type": "application/json"})
        self.assertEqual(status, 200)

    def test_s23_missing_or_bad_content_length(self):
        status, _ = self.raw_headers_only("POST", "/mcp", {"Content-Type": "application/json"})
        self.assertEqual(status, 411)
        status, _ = self.raw_headers_only("POST", "/mcp", {"Content-Length": "-5"})
        self.assertEqual(status, 400)
        status, _ = self.raw_headers_only("POST", "/mcp", {"Content-Length": "abc"})
        self.assertEqual(status, 400)
        status, _ = self.raw_headers_only("POST", "/mcp", {"Transfer-Encoding": "chunked"})
        self.assertEqual(status, 411)

    def test_s23_non_json_content_type_rejected(self):
        status, _, _ = self.request("POST", "/repo_search", b'{"query":"x"}', headers={"Content-Type": "text/plain"})
        self.assertEqual(status, 415)


class ReadOnlyTest(HttpServerCase):
    """Scenario 24: the serving connection cannot write; startup fails loudly."""

    def test_s24_connection_rejects_writes(self):
        conn = open_readonly(self.db)
        try:
            for statement in (
                "INSERT INTO meta(key, value) VALUES ('x', 'y')",
                "DELETE FROM chunks",
                "DROP TABLE fts",
                "CREATE TABLE evil (x)",
            ):
                with self.subTest(statement=statement):
                    with self.assertRaises(sqlite3.OperationalError) as ctx:
                        conn.execute(statement)
                    self.assertRegex(str(ctx.exception), "readonly|read-only|query_only")
        finally:
            conn.close()

    def test_s24_readonly_without_query_only_pragma(self):
        from citegrep.search import readonly_uri

        conn = sqlite3.connect(readonly_uri(self.db), uri=True)
        try:
            with self.assertRaisesRegex(sqlite3.OperationalError, "attempt to write a readonly database"):
                conn.execute("INSERT INTO meta(key, value) VALUES ('x', 'y')")
        finally:
            conn.close()

    def test_s24_missing_db_fails_startup(self):
        for mode in ("--http", "--stdio"):
            with self.subTest(mode=mode):
                proc = subprocess.run(
                    [sys.executable, "-m", "citegrep", "serve", mode, "--port", "0",
                     "--db", os.path.join(self.tmp, "nope.db")] if mode == "--http" else
                    [sys.executable, "-m", "citegrep", "serve", mode, "--db", os.path.join(self.tmp, "nope.db")],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=cli_env(),
                    timeout=30,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(b"not found", proc.stderr)

    def test_s24_unreadable_db_fails_startup(self):
        bogus = os.path.join(self.tmp, "bogus.db")
        with open(bogus, "wb") as fh:
            fh.write(b"this is not a sqlite database" * 10)
        proc = subprocess.run(
            [sys.executable, "-m", "citegrep", "serve", "--http", "--port", "0", "--db", bogus],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=cli_env(), timeout=30,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"cannot serve", proc.stderr)

    def test_s24_serving_modules_never_spawn_processes(self):
        pkg = os.path.dirname(citegrep.__file__)
        for name in ("search.py", "mcp.py", "stdio_server.py", "http_server.py"):
            with self.subTest(module=name):
                with open(os.path.join(pkg, name), encoding="utf-8") as fh:
                    source = fh.read()
                tree = ast.parse(source)
                imported = set()
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        imported.update(alias.name.split(".")[0] for alias in node.names)
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        imported.add(node.module)
                self.assertNotIn("subprocess", imported)
                self.assertNotIn("citegrep.indexer", imported)
                self.assertNotIn("os.system", source)

    def test_s24_default_bind_is_loopback(self):
        from citegrep.cli import build_parser
        from citegrep.http_server import DEFAULT_BIND

        self.assertEqual(DEFAULT_BIND, "127.0.0.1")
        args = build_parser().parse_args(["serve", "--http", "--db", "x"])
        self.assertIsNone(args.bind)
        self.assertEqual(ServerConfig(db_path="x").bind_addresses, ("127.0.0.1",))


class HeaderShapeTest(HttpServerCase):
    """A Host or Origin with userinfo, a path or a bad port is refused, even
    when its host name is loopback (urlsplit's hostname ignores the rest)."""

    def test_malformed_host_headers_rejected(self):
        for host in ("evil@127.0.0.1", "evil@127.0.0.1:%d" % self.port, "127.0.0.1/evil",
                     "127.0.0.1:%d/x#y" % self.port, "127.0.0.1?x", "127.0.0.1:99999",
                     "127.0.0.1:port", "127.0.0.1 evil"):
            with self.subTest(host=host):
                self.assertEqual(self.request("GET", "/openapi.json", headers={"Host": host})[0], 403)

    def test_malformed_origins_rejected(self):
        for origin in ("http://evil@localhost", "http://localhost/evil", "http://localhost?x",
                       "http://localhost#x", "http://localhost:99999", "http://local host"):
            with self.subTest(origin=origin):
                self.assertEqual(self.request("GET", "/", headers={"Origin": origin})[0], 403)

    def test_valid_forms_still_allowed(self):
        config = ServerConfig(db_path="x")
        for host in ("127.0.0.1", "127.0.0.1:8890", "localhost:8890", "[::1]:8890", "LOCALHOST"):
            with self.subTest(host=host):
                self.assertTrue(config.host_allowed(host))
        for origin in ("http://localhost", "http://localhost/", "https://127.0.0.1:3000", "http://[::1]:5173"):
            with self.subTest(origin=origin):
                self.assertTrue(config.origin_allowed(origin))

    def test_openapi_server_url_is_the_checked_host(self):
        status, _, body = self.request("GET", "/openapi.json", headers={"Host": "127.0.0.1:%d" % self.port})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["servers"], [{"url": "http://127.0.0.1:%d" % self.port}])

if __name__ == "__main__":
    unittest.main()
