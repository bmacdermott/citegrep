"""User-visible evidence guarantees across the search transports."""
import json
import os
import sqlite3
import unittest

from _support import HttpServerCase, TempDirTestCase, build, run_cli, write
from citegrep.http_server import build_openapi
from citegrep.mcp import McpServer
from citegrep.search import estimate_tokens, format_results, run_search


class EvidenceTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.db = self.path("index.db")
        root = self.path("private-name")
        write(root, "sample.txt", "before\n" * 20 + "needle\n" + "after\n" * 19)
        empty = self.path("empty")
        os.makedirs(empty)
        self.assertEqual(build([root, empty], self.db)[0], 0)

    def test_unknown_filter_is_not_an_empty_result(self):
        for hidden in (False, True):
            server = McpServer(self.db, list_repos=not hidden)
            self.assertIn("technical claims", server.instructions)
            self.assertIn("shown", server.tools[0]["description"])
            req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "repo_search", "arguments": {
                       "repo": "guessed\n== forged", "query": "needle"}}}
            result = server.handle_raw(json.dumps(req))["result"]
            self.assertTrue(result["isError"])
            text = result["content"][0]["text"]
            self.assertIn("repository_not_indexed", text)
            self.assertNotIn("private-name", text)
            self.assertNotIn("guessed", text)
            self.assertEqual(len(text.splitlines()), 1)

    def test_cli_error_and_scoped_miss(self):
        proc = run_cli("query", "needle", "--db", self.db, "--repo", "missing", "--json")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("repository_not_indexed", json.loads(proc.stdout)["error"])
        for repo in ("empty", "private-name"):
            code, payload = run_search(self.db, {"repo": repo, "query": "absentword"})
            self.assertEqual(code, 200)
            self.assertEqual(payload["results"], [])
            self.assertIn("absence from source is unverified", format_results(payload))

    def test_display_and_charged_range_match_returned_lines(self):
        for budget in (1, 35, 500):
            code, payload = run_search(self.db, {"query": "needle", "max_snippet_tokens": budget})
            self.assertEqual(code, 200)
            hit, = payload["results"]
            header = format_results(payload).split("\n")[2]
            self.assertIn("sample.txt:1-40", header)
            lines = hit["snippet"].split("\n")
            nums = [int(line.split("|")[0]) for line in lines if line != "…"]
            shown = [nums[0], nums[-1]] if nums else None
            self.assertEqual(hit["shown"], shown)
            self.assertIn("shown " + ("%d-%d" % tuple(shown) if shown else "none"), header)
            self.assertEqual("(partial)" in header, budget != 500)
            self.assertEqual(hit["snippet_truncated"], budget != 500)
            if budget == 35:
                self.assertIn(21, nums)
                self.assertEqual((lines[0], lines[-1]), ("…", "…"))
            elif budget == 1:
                self.assertEqual(lines, ["…"])
            else:
                self.assertEqual(shown, [1, 40])
            self.assertEqual(estimate_tokens(header + "\n" + hit["snippet"] + "\n"),
                             payload["budget"]["response_tokens"])

    def test_missing_repository_metadata_is_an_index_error(self):
        conn = sqlite3.connect(self.db)
        self.addCleanup(conn.close)
        with conn:
            conn.execute("DELETE FROM meta WHERE key='repos'")
        code, payload = run_search(self.db, {"repo": "private-name", "query": "needle"})
        self.assertEqual(code, 500)
        self.assertNotIn("repository_not_indexed", payload["error"])

    def test_malformed_entries_fail_closed_even_after_a_valid_match(self):
        with sqlite3.connect(self.db) as conn:
            for malformed in ("string", {}, {"name": 5}, {"name": ""}, None):
                with self.subTest(entry=malformed):
                    conn.execute("UPDATE meta SET value=? WHERE key='repos'",
                                 (json.dumps([{"name": "private-name"}, malformed]),))
                    conn.commit()
                    for repo in ("private-name", "absent"):
                        code, payload = run_search(self.db, {"repo": repo, "query": "needle"})
                        self.assertEqual(code, 500)
                        self.assertEqual(payload, {"error": "repository metadata unavailable"})

    def test_no_room_is_not_a_miss(self):
        text = format_results({"results": [], "truncated": True})
        self.assertIn("budget", text)
        self.assertNotIn("no matches", text)


class HttpEvidenceTest(HttpServerCase):
    def test_unavailable_repo(self):
        status, _, raw = self.request("GET", "/repo_search?query=deploy&repo=missing")
        self.assertEqual(status, 400)
        self.assertIn("repository_not_indexed", json.loads(raw)["error"])
        self.assertNotIn("fixture-repo", str(raw))
        operation = build_openapi()["paths"]["/repo_search"]["post"]
        self.assertIn("repository_not_indexed", operation["responses"]["400"]["description"])
