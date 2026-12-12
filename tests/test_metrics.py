"""Local retrieval metrics over the CLI and both MCP transports."""

import hashlib
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from _support import FixtureIndexCase, HttpServerCase, git, git_available, run_cli

from citegrep import __version__
from citegrep.metrics import SearchMetrics, indexed_revisions

REVISION = "ab" * 20
CLIENT_META = "io.modelcontextprotocol/clientInfo"
VERSION_META = "io.modelcontextprotocol/protocolVersion"
LATEST = "2026-07-28"


def rpc(method, params, ident=1):
    return {"jsonrpc": "2.0", "id": ident, "method": method, "params": params}


def tool(query, **params):
    return {"name": "repo_search", "arguments": {"query": query}, **params}


def records(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines()]


class MetricsTest(FixtureIndexCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=self.tmp)
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "metrics.jsonl"
        self.options = ("--metrics-file", str(self.path), "--metrics-source-revision", REVISION)

    def stdio(self, *messages, enabled=True):
        return run_cli(
            "serve", "--stdio", "--db", self.db,
            *(self.options if enabled else ()),
            input=b"".join(json.dumps(m).encode() + b"\n" for m in messages),
        )

    def test_opt_in_does_not_change_stdout_and_records_only_retrieval(self):
        args = tool("RepoIndex.query", _meta={
            VERSION_META: LATEST,
            CLIENT_META: {"name": "codex-mcp-client", "version": "0.174.0", "title": "/private/client-path"},
            "session_id": "arbitrary-client-session",
        })
        args["arguments"]["max_snippet_tokens"] = 5
        messages = (
            rpc("server/discover", {}),
            rpc("tools/list", {}, 2),
            rpc("tools/call", args, 3),
            rpc("tools/call", {"name": "repo_status"}, 4),
        )
        before = self.stdio(*messages, enabled=False)
        self.assertEqual(before.returncode, 0, before.stderr)
        self.assertFalse(self.path.exists())
        after = self.stdio(*messages)
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertEqual(before.stdout, after.stdout)

        event, = records(self.path)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(event["schema_version"], 2)
        self.assertIsNone(event["citegrep_source_dirty"])  # explicit revision: unknown
        self.assertEqual(event["request_seq"], 1)
        self.assertIsNotNone(datetime.fromisoformat(event["index_built_at"].replace("Z", "+00:00")))
        self.assertEqual(event["request"], {
            "query_sha256": hashlib.sha256(b"RepoIndex.query").hexdigest(),
            "query_chars": len("RepoIndex.query"),
            "query_terms": 1,
            "limit": 10,
            "max_snippet_tokens": 5,
            "repo_filter_sha256": None,
            "extension_filter_sha256": None,
            "path_glob_filter_sha256": None,
        })
        self.assertIsNotNone(datetime.fromisoformat(event["timestamp"]).tzinfo)
        self.assertGreaterEqual(event["elapsed_ms"], 0)
        self.assertEqual(event["transport"], "mcp_stdio")
        self.assertEqual(event["client_name"], "codex-mcp-client")
        self.assertEqual(event["client_version"], "0.174.0")
        self.assertEqual(event["citegrep_version"], __version__)
        self.assertEqual(event["citegrep_source_revision"], REVISION)
        self.assertEqual(event["indexed_revisions"], indexed_revisions([
            {"name": "fixture-repo", "commit": "untracked"},
            {"name": "other-repo", "commit": "untracked"},
        ]))
        self.assertIn("symbol", event["search_strategies"])
        self.assertIn("fts5", event["search_strategies"])
        self.assertGreater(event["result_count"], 0)
        self.assertGreater(event["estimated_returned_tokens"], 0)
        self.assertTrue(event["snippet_truncated"])
        self.assertFalse(event["zero_results"])
        self.assertIsNone(event["error"])
        self.assertRegex(event["session_id"], r"^[0-9a-f]{32}$")
        for private in ("RepoIndex.query", "utils.py", "fixture-repo", self.db, "/private", "arbitrary-client-session"):
            self.assertNotIn(private, self.path.read_text())

    def test_legacy_client_zero_results_and_validation_error(self):
        for version in ("2025-06-18", "2025-11-25"):
            with self.subTest(version=version):
                before = len(records(self.path)) if self.path.exists() else 0
                invalid = tool("query-containing-secret")
                invalid["arguments"]["limit"] = 0
                proc = self.stdio(
                    rpc("initialize", {
                        "protocolVersion": version, "capabilities": {},
                        "clientInfo": {"name": "claude-code", "version": "2.1.336"},
                    }),
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    rpc("tools/list", {}, 2),
                    rpc("tools/call", tool("nohitsf9b4b0b3"), 3),
                    rpc("tools/call", invalid, 4),
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                for response in map(json.loads, proc.stdout.splitlines()):
                    self.assertNotIn("resultType", response["result"])
                zero, invalid = records(self.path)[before:]
                self.assertEqual(zero["client_name"], "claude-code")
                self.assertEqual(zero["client_version"], "2.1.336")
                self.assertEqual(zero["session_id"], invalid["session_id"])
                self.assertTrue(zero["zero_results"])
                self.assertEqual(zero["result_count"], 0)
                self.assertEqual(zero["estimated_returned_tokens"], 0)
                self.assertIn("trigram", zero["search_strategies"])
                self.assertIsNone(invalid["zero_results"])
                self.assertIsNone(invalid["indexed_revisions"])
                self.assertEqual(invalid["status_code"], 400)
                self.assertEqual(invalid["error"], "ValidationError")
                # A rejected request is still described, from its raw values.
                self.assertEqual(invalid["request"]["limit"], 0)
                self.assertEqual(invalid["request"]["query_sha256"],
                                 hashlib.sha256(b"query-containing-secret").hexdigest())
                self.assertEqual((zero["request_seq"], invalid["request_seq"]), (1, 2))
                self.assertNotIn("query-containing-secret", self.path.read_text())

    def test_absent_or_unsafe_identity_and_isolated_stdio_sessions(self):
        for info in (None, {"name": "/sensitive/client", "version": "token-with-no-version"}):
            proc = self.stdio(rpc("tools/call", tool("RepoIndex.query", _meta={CLIENT_META: info})))
            self.assertEqual(proc.returncode, 0, proc.stderr)
        first, second = records(self.path)
        for event in (first, second):
            self.assertIsNone(event["client_name"])
            self.assertIsNone(event["client_version"])
        self.assertNotEqual(first["session_id"], second["session_id"])
        # each stdio process numbers its own searches from 1
        self.assertEqual((first["request_seq"], second["request_seq"]), (1, 1))

    def test_bad_destination_is_non_fatal_and_never_writes_index(self):
        original = Path(self.db).read_bytes()
        os.link(self.db, self.path)
        proc = self.stdio(
            rpc("tools/call", tool("RepoIndex.query")),
            rpc("tools/call", tool("search"), 2),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr.count(b"could not append retrieval metrics"), 1)
        for line in proc.stdout.splitlines():
            self.assertFalse(json.loads(line)["result"]["isError"])
        self.assertEqual(Path(self.db).read_bytes(), original)

    def test_cli_metrics_agree_with_retrieval_payload(self):
        args = ("query", "deploy", "--limit", "1", "--db", self.db, "--json")
        plain = run_cli(*args)
        enabled = run_cli(*args, *self.options)
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        self.assertEqual(plain.stdout, enabled.stdout)
        result = json.loads(enabled.stdout)
        event, = records(self.path)
        self.assertEqual(event["transport"], "cli")
        self.assertEqual(event["result_count"], result["total"])
        self.assertEqual(event["estimated_returned_tokens"], result["budget"]["response_tokens"])
        self.assertEqual(event["response_budget_truncated"], result["truncated"])
        self.assertTrue(event["result_limit_truncated"])
        self.assertIsNone(event["session_id"])

    def test_filters_are_digests_joinable_with_indexed_revisions(self):
        args = ("query", "deploy", "--repo", "fixture-repo", "--extension", "py",
                "--path-glob", "src/*", "--limit", "3", "--db", self.db, "--json")
        self.assertEqual(run_cli(*args, *self.options).returncode, 0)
        event, = records(self.path)
        request = event["request"]
        self.assertEqual(request["limit"], 3)
        self.assertEqual(request["query_terms"], 1)
        self.assertIn(request["repo_filter_sha256"], event["indexed_revisions"])
        self.assertEqual(request["extension_filter_sha256"], hashlib.sha256(b"py").hexdigest())
        self.assertEqual(request["path_glob_filter_sha256"], hashlib.sha256(b"src/*").hexdigest())
        for private in ("fixture-repo", "src/*", '"py"', "deploy"):
            self.assertNotIn(private, self.path.read_text())

    def test_repo_metadata_keeps_only_alias_hash_and_revision(self):
        name = "/private/repo"
        self.assertEqual(
            indexed_revisions([{"name": name, "commit": REVISION, "branch": "private/branch"}]),
            {hashlib.sha256(name.encode()).hexdigest(): REVISION},
        )


class HttpMetricsTest(HttpServerCase):
    def test_modern_legacy_and_openapi_retrieval(self):
        with tempfile.TemporaryDirectory(dir=self.tmp) as directory:
            path = Path(directory) / "metrics.jsonl"
            sink = SearchMetrics(str(path), REVISION)
            self.server.config.metrics = self.server.mcp.metrics = sink
            self.addCleanup(setattr, self.server.config, "metrics", None)
            self.addCleanup(setattr, self.server.mcp, "metrics", None)
            self.assertEqual(self.request("GET", "/repo_search?query=deploy")[0], 200)
            self.assertEqual(self.request("POST", "/repo_search", {"query": "deploy"})[0], 200)
            modern = tool("deploy", _meta={CLIENT_META: {"name": "http-client", "version": "1.0"}})
            self.assertEqual(self.request("POST", "/mcp", rpc("tools/call", modern), headers={
                "MCP-Protocol-Version": LATEST, "Mcp-Method": "tools/call", "Mcp-Name": "repo_search",
            })[0], 200)
            self.assertEqual(self.request("POST", "/mcp", rpc("tools/call", tool("deploy")), headers={
                "MCP-Protocol-Version": "2025-11-25",
            })[0], 200)
            events = records(path)
            self.assertEqual([e["transport"] for e in events], ["http", "http", "mcp_http", "mcp_http"])
            self.assertEqual([e["client_name"] for e in events], [None, None, "http-client", None])
            self.assertTrue(all(e["session_id"] is None and e["result_count"] > 0 for e in events))


class SourceProvenanceTest(unittest.TestCase):
    """``citegrep_source_dirty`` for an editable install: the checkout's HEAD
    plus whether its working tree differs from it."""

    def test_clean_then_dirty_checkout(self):
        import citegrep.metrics as m

        if not git_available():
            self.skipTest("git not installed")
        with tempfile.TemporaryDirectory() as root:
            module = Path(root, "src", "citegrep", "metrics.py")
            module.parent.mkdir(parents=True)
            module.write_text("# stand-in\n")
            git(root, "init", "-q")
            git(root, "add", "-A")
            git(root, "commit", "-q", "-m", "init")
            head = git(root, "rev-parse", "HEAD").strip()
            original = m.__file__
            self.addCleanup(setattr, m, "__file__", original)
            m.__file__ = str(module)
            self.assertEqual(m._source_provenance(), (head, False))
            Path(root, "src", "citegrep", "new_module.py").write_text("x = 1\n")
            self.assertEqual(m._source_provenance(), (head, True))
            sink = SearchMetrics(os.path.join(root, "m.jsonl"))
            self.assertEqual((sink.source_revision, sink.source_dirty), (head, True))
            explicit = SearchMetrics(os.path.join(root, "m.jsonl"), REVISION)
            self.assertEqual((explicit.source_revision, explicit.source_dirty), (REVISION, None))


class ConcurrentMetricsTest(unittest.TestCase):
    def test_request_seq_is_unique_across_threads(self):
        import threading
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "m.jsonl")
            sink = SearchMetrics(path, REVISION)
            barrier = threading.Barrier(16)

            def worker():
                barrier.wait()
                for _ in range(50):
                    sink.write(os.path.join(root, "index.db"), {"session_id": None}, [], None)

            threads = [threading.Thread(target=worker) for _ in range(16)]
            # Switch threads as often as possible so an unlocked
            # read-increment-write of the counter actually interleaves.
            interval = sys.getswitchinterval()
            sys.setswitchinterval(1e-6)
            try:
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
            finally:
                sys.setswitchinterval(interval)
            with open(path) as fh:
                seqs = [json.loads(line)["request_seq"] for line in fh]
            self.assertEqual(sorted(seqs), list(range(1, 16 * 50 + 1)))
