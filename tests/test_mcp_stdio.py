"""Scenario 19: MCP over stdio, end to end, as a real subprocess."""

import json
import os
import subprocess
import sys
import unittest

from _support import FixtureIndexCase, cli_env, run_cli

import citegrep
from citegrep import SCHEMA_VERSION
from citegrep.mcp import McpServer


def rpc(id_, method, params=None):
    msg = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        msg["params"] = params
    return json.dumps(msg)


class StdioEndToEndTest(FixtureIndexCase):
    def run_session(self, lines):
        payload = ("\n".join(lines) + "\n").encode("utf-8")
        proc = subprocess.run(
            [sys.executable, "-m", "citegrep", "serve", "--stdio", "--db", self.db],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=cli_env(),
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def test_s19_full_session(self):
        lines = [
            rpc(1, "server/discover"),
            rpc(2, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                  "clientInfo": {"name": "test", "version": "0"}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            rpc(3, "tools/list"),
            rpc(4, "tools/call", {"name": "repo_search", "arguments": {"query": "deploy_trees_sync_ff", "limit": 2}}),
            rpc(5, "tools/call", {"name": "repo_search", "arguments": {"query": "deploy", "limit": 0}}),
            rpc(6, "tools/call", {"name": "repo_search", "arguments": {"query": "()"}}),
            rpc(7, "ping"),
            rpc(8, "no/such/method"),
            rpc(9, "tools/call", {"name": "repo_status", "arguments": {}}),
            "this is not json",
            "",
        ]
        proc = self.run_session(lines)

        # Every stdout line is a JSON-RPC message; nothing else is printed.
        raw_lines = proc.stdout.decode("utf-8").splitlines()
        messages = [json.loads(line) for line in raw_lines]
        self.assertTrue(all(m.get("jsonrpc") == "2.0" for m in messages))
        self.assertTrue(proc.stdout.endswith(b"\n"))
        by_id = {m["id"]: m for m in messages}
        # 9 requests + 1 parse error; the notification gets no response.
        self.assertEqual(len(messages), 10)
        self.assertEqual(sorted(k for k in by_id if k is not None), list(range(1, 10)))

        discover = by_id[1]["result"]
        self.assertEqual(discover["resultType"], "complete")
        self.assertEqual(discover["supportedVersions"], ["2026-07-28", "2025-11-25", "2025-06-18"])
        self.assertEqual(discover["capabilities"], {"tools": {"listChanged": False}})
        self.assertIsInstance(discover["instructions"], str)
        self.assertIs(type(discover["ttlMs"]), int)
        self.assertEqual(discover["ttlMs"], 300_000)
        self.assertEqual(discover["cacheScope"], "public")
        self.assertEqual(
            discover["_meta"]["io.modelcontextprotocol/serverInfo"],
            {"name": "citegrep", "version": citegrep.__version__},
        )
        self.assertNotIn("protocolVersion", discover)

        init = by_id[2]["result"]
        self.assertEqual(init["protocolVersion"], "2025-06-18")
        self.assertEqual(init["serverInfo"]["name"], "citegrep")
        # After a 2025-06-18 initialize the session keeps the legacy shapes.
        for legacy_id in (2, 3, 4, 5, 6, 7, 9):
            self.assertNotIn("resultType", by_id[legacy_id]["result"])

        tools = by_id[3]["result"]
        self.assertEqual([t["name"] for t in tools["tools"]], ["repo_search", "repo_status"])
        # ttlMs and cacheScope are 2026-07-28 fields (docs/mcp.md).
        self.assertNotIn("ttlMs", tools)
        self.assertNotIn("cacheScope", tools)
        search_tool = tools["tools"][0]
        self.assertEqual(
            search_tool["annotations"]["readOnlyHint"], True
        )
        self.assertEqual(search_tool["annotations"]["destructiveHint"], False)
        self.assertEqual(search_tool["inputSchema"]["$schema"], "https://json-schema.org/draft/2020-12/schema")
        self.assertIn("chars/3", search_tool["description"])

        ok = by_id[4]["result"]
        self.assertIs(ok["isError"], False)
        self.assertIn("deploy_trees_sync_ff", ok["content"][0]["text"])
        self.assertIn("modules/lib/utils.py:7-9", ok["content"][0]["text"])

        for bad in (5, 6):
            result = by_id[bad]["result"]
            self.assertIs(result["isError"], True, result)
            self.assertIn("error (400)", result["content"][0]["text"])

        self.assertEqual(by_id[7]["result"], {})
        self.assertEqual(by_id[8]["error"]["code"], -32601)
        self.assertIs(by_id[9]["result"]["isError"], False)
        self.assertEqual(json.loads(by_id[9]["result"]["content"][0]["text"])["schema_version"], SCHEMA_VERSION)
        self.assertEqual(by_id[None]["error"]["code"], -32700)

    def test_s19_stateless_session_marks_results_complete(self):
        lines = [
            rpc(1, "server/discover"),
            rpc(2, "tools/list"),
            rpc(3, "tools/call", {"name": "repo_search", "arguments": {"query": "RepoIndex.query"}}),
            rpc(4, "tools/call", {"name": "repo_search", "arguments": {"query": "()"}}),
            rpc(5, "ping"),
            rpc(6, "tools/call", {"name": "repo_status", "arguments": {}}),
        ]
        proc = self.run_session(lines)
        by_id = {m["id"]: m for m in map(json.loads, proc.stdout.decode("utf-8").splitlines())}
        for i in range(1, 7):
            self.assertEqual(by_id[i]["result"]["resultType"], "complete", by_id[i])
        self.assertIsInstance(by_id[2]["result"]["ttlMs"], int)
        self.assertEqual(by_id[2]["result"]["cacheScope"], "public")
        self.assertIs(by_id[3]["result"]["isError"], False)
        self.assertIs(by_id[4]["result"]["isError"], True)
        self.assertEqual(by_id[5]["result"], {"resultType": "complete"})
        self.assertIs(by_id[6]["result"]["isError"], False)
        for call_id in (3, 4, 6):
            self.assertNotIn("ttlMs", by_id[call_id]["result"])
            self.assertNotIn("cacheScope", by_id[call_id]["result"])

    def test_legacy_initialize_and_list_tools(self):
        for version in ("2025-06-18", "2025-11-25"):
            with self.subTest(version=version):
                proc = self.run_session([
                    rpc(1, "initialize", {
                        "protocolVersion": version,
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "0"},
                    }),
                    json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                    rpc(2, "tools/list"),
                ])
                init, tools = [json.loads(line)["result"] for line in proc.stdout.splitlines()]
                self.assertEqual(init["protocolVersion"], version)
                self.assertNotIn("resultType", init)
                self.assertNotIn("resultType", tools)
                self.assertEqual([tool["name"] for tool in tools["tools"]], ["repo_search", "repo_status"])

    def test_s19_unknown_tool_is_protocol_error(self):
        proc = self.run_session([rpc(1, "tools/call", {"name": "rm_rf", "arguments": {}})])
        msg = json.loads(proc.stdout)
        self.assertEqual(msg["error"]["code"], -32602)

    def test_s19_missing_db_exits_nonzero_with_clean_stdout(self):
        proc = run_cli("serve", "--stdio", "--db", os.path.join(self.tmp, "missing.db"), input=b"")
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"")
        self.assertIn(b"cannot serve", proc.stderr)

    def test_s19_stray_print_cannot_reach_protocol_stream(self):
        import io

        from citegrep import stdio_server

        out = io.BytesIO()
        original = McpServer.handle

        def noisy(self, message, protocol_version=None):
            print("debug noise that must not hit stdout")
            return original(self, message, protocol_version)

        import contextlib

        err = io.StringIO()
        McpServer.handle = noisy
        try:
            with contextlib.redirect_stderr(err):
                stdio_server.serve_stdio(
                    self.db, stdin=io.BytesIO((rpc(1, "ping") + "\n").encode()), stdout=out
                )
        finally:
            McpServer.handle = original
        self.assertEqual(
            json.loads(out.getvalue()), {"jsonrpc": "2.0", "id": 1, "result": {"resultType": "complete"}}
        )
        self.assertIn("debug noise", err.getvalue())


if __name__ == "__main__":
    unittest.main()
