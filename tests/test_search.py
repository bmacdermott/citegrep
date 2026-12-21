"""Search scenarios: exact/dotted/hyphenated ranking, malformed FTS5 input,
path-flooding resistance with bounded query counts, trigram fallback, filter
composition, and chars/3 token budgets."""

import os
import re
import shutil
import tempfile
import unittest

from _support import FixtureIndexCase, TempDirTestCase, build, write

from citegrep import search
from citegrep.search import (
    CHARS_PER_TOKEN,
    PATH_MATCH_LIMIT,
    RESPONSE_TOKENS_BUDGET,
    InvalidQueryError,
    SearchParams,
    format_results,
    SNIPPET_MARKER,
    numbered_snippet,
    open_readonly,
    run_search,
    validate_params,
)


def results(db, **params):
    code, payload = run_search(db, params)
    assert code == 200, payload
    return payload["results"]


class ExactSymbolRankingTest(FixtureIndexCase):
    """Scenario 13: exact identifiers, dotted symbols and hyphenated names
    rank first."""

    def test_s13_exact_identifier(self):
        top = results(self.db, query="deploy_trees_sync_ff")[0]
        self.assertEqual((top["kind"], top["symbol"]), ("function", "deploy_trees_sync_ff"))
        self.assertEqual(top["path"], "modules/lib/utils.py")
        self.assertEqual(top["match"], "symbol")
        self.assertEqual((top["start_line"], top["end_line"]), (7, 9))

    def test_s13_dotted_method(self):
        top = results(self.db, query="RepoIndex.async_pre_call_hook")[0]
        self.assertEqual((top["kind"], top["symbol"]), ("method", "RepoIndex.async_pre_call_hook"))

    def test_s13_bare_method_name_finds_dotted_symbol(self):
        top = results(self.db, query="async_pre_call_hook")[0]
        self.assertEqual(top["symbol"], "RepoIndex.async_pre_call_hook")

    def test_s13_hyphenated_name(self):
        hits = results(self.db, query="repo-index-server")
        self.assertEqual(hits[0]["path"], "scripts/restart.sh")
        # docs/notes.md only has the separate words "repo", "index", "server".
        self.assertNotIn("docs/notes.md", [h["path"] for h in hits])

    def test_s13_provenance_fields_present(self):
        for hit in results(self.db, query="deploy"):
            for key in ("repo", "path", "branch", "commit", "kind", "symbol", "start_line", "end_line"):
                self.assertIn(key, hit)

    def test_s13_metadata_columns_do_not_match(self):
        # "local" is every chunk's branch and "untracked" every commit; neither
        # appears in content, so neither may match anything.
        self.assertEqual(results(self.db, query="local"), [])
        self.assertEqual(results(self.db, query="untracked"), [])


class MalformedQueryTest(FixtureIndexCase):
    """Scenario 14: malformed FTS5 input never crashes."""

    QUERIES = ["()", '"""', "---", "AND OR NOT", "foo:bar:baz", "foo*", "NEAR(", "a OR", "*", "^", '"unterminated']

    def test_s14_graceful_fallback_or_clean_error(self):
        for query in self.QUERIES:
            with self.subTest(query=query):
                code, payload = run_search(self.db, {"query": query})
                self.assertIn(code, (200, 400), payload)
                if code == 400:
                    self.assertIn("error", payload)
                    self.assertNotIn("No active exception", payload["error"])

    def test_s14_invalid_query_error_type(self):
        conn = open_readonly(self.db)
        try:
            with self.assertRaises(InvalidQueryError):
                search.search(conn, SearchParams(query="()"))
            payload = search.search(conn, SearchParams(query="foo*"))
            self.assertIsInstance(payload["results"], list)
        finally:
            conn.close()

    def test_s14_dotted_and_colon_queries_fall_back_to_phrase(self):
        self.assertTrue(results(self.db, query="services.fixture.enable"))
        self.assertIsInstance(results(self.db, query="http:8080"), list)


class PathFloodingTest(TempDirTestCase):
    """Scenario 15: 40 files under modules/ cannot drown the real symbol hit,
    and the number of SQL statements per query is bounded."""

    def setUp(self):
        super().setUp()
        repo = self.path("repo")
        for i in range(40):
            write(repo, "modules/mod_%02d.nix" % i, "{ value = %d; }\n" % i)
        write(repo, "lib/loader.py", "def modules_loader():\n    return load_all()\n")
        self.db = self.path("index.db")
        self.assertEqual(build(repo, self.db)[0], 0)

    def test_s15_symbol_ranks_first_and_path_hits_are_bounded(self):
        hits = results(self.db, query="modules", limit=50)
        self.assertEqual(hits[0]["symbol"], "modules_loader")
        path_hits = [h for h in hits if h["match"] == "path"]
        self.assertLessEqual(len(path_hits), PATH_MATCH_LIMIT)
        self.assertLess(len(hits), 41)

    def test_s15_query_count_is_bounded(self):
        statements = []
        conn = open_readonly(self.db)
        conn.set_trace_callback(statements.append)
        try:
            search.search(conn, validate_params({"query": "modules", "limit": 50}))
        finally:
            conn.close()
        selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
        self.assertLessEqual(len(selects), 8, selects)


class TrigramFallbackTest(FixtureIndexCase):
    """Scenario 16: substrings inside identifiers are found via trigrams."""

    def test_s16_substring_inside_identifier(self):
        hits = results(self.db, query="pre_call")
        self.assertTrue(hits)
        self.assertEqual(hits[0]["symbol"], "RepoIndex.async_pre_call_hook")
        self.assertEqual(hits[0]["match"], "trigram")

    def test_s16_short_queries_skip_trigram(self):
        self.assertFalse([h for h in results(self.db, query="ff") if h["match"] == "trigram"])


class FilterCompositionTest(FixtureIndexCase):
    """Scenario 17: repo, extension and path_glob filters, alone and combined."""

    def test_s17_repo(self):
        hits = results(self.db, query="deploy", repo="other-repo")
        self.assertTrue(hits)
        self.assertEqual({h["repo"] for h in hits}, {"other-repo"})

    def test_s17_extension_variants(self):
        for ext in ("py", ".py", "PY", ".Py"):
            with self.subTest(ext=ext):
                hits = results(self.db, query="deploy", extension=ext)
                self.assertTrue(hits)
                self.assertTrue(all(h["path"].endswith(".py") for h in hits))
        hits = results(self.db, query="fixture", extension="nix")
        self.assertEqual([h["path"] for h in hits], ["modules/example.nix"])

    def test_s17_path_glob(self):
        hits = results(self.db, query="deploy", path_glob="*scripts/*.sh")
        self.assertTrue(hits)
        self.assertTrue(all(h["path"] == "modules/scripts/deploy-trees-sync.sh" for h in hits))

    def test_s17_combined(self):
        hits = results(self.db, query="deploy", repo="fixture-repo", extension="py", path_glob="modules/*")
        self.assertTrue(hits)
        for h in hits:
            self.assertEqual(h["repo"], "fixture-repo")
            self.assertTrue(h["path"].startswith("modules/") and h["path"].endswith(".py"))

    def test_s17_negative(self):
        code, payload = run_search(self.db, {"query": "deploy", "repo": "nope/nowhere"})
        self.assertEqual(code, 400)
        self.assertTrue(payload["error"].startswith("repository_not_indexed:"))
        self.assertEqual(results(self.db, query="deploy", extension="rs"), [])
        self.assertEqual(results(self.db, query="deploy", path_glob="*.java"), [])
        self.assertEqual(results(self.db, query="deploy", repo="other-repo", extension="sh"), [])

    def test_s17_filtered_trigram_supplement(self):
        hits = results(self.db, query="sync_ff", extension="sh")
        self.assertEqual([h["path"] for h in hits], ["modules/scripts/deploy-trees-sync.sh"])

    def test_s17_empty_filters_are_ignored(self):
        self.assertEqual(
            results(self.db, query="deploy", repo="", extension="", path_glob=""),
            results(self.db, query="deploy"),
        )


class TokenBudgetTest(unittest.TestCase):
    """Scenario 18: chars/3 per-snippet clamps, whole-line truncation,
    response-level truncation, and rejection of bad limits."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="citegrep-budget-")
        repo = os.path.join(cls.tmp, "repo")
        for i in range(30):
            body = "".join(
                "budgetword line %d of file %d with enough text to be long %s\n" % (n, i, "x" * 40)
                for n in range(60)
            )
            write(repo, "docs/file_%02d.txt" % i, body)
        cls.db = os.path.join(cls.tmp, "index.db")
        assert build(repo, cls.db)[0] == 0

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_s18_constants(self):
        self.assertEqual(CHARS_PER_TOKEN, 3)
        self.assertEqual(RESPONSE_TOKENS_BUDGET, 2400)
        code, payload = run_search(self.db, {"query": "budgetword"})
        self.assertEqual(payload["budget"]["estimator"], "chars/3")
        self.assertIn("chars/3", format_results(payload))

    def test_s18_per_snippet_clamp_and_whole_lines(self):
        code, payload = run_search(self.db, {"query": "budgetword", "max_snippet_tokens": 20, "limit": 5})
        self.assertEqual(code, 200)
        for hit in payload["results"]:
            snippet = hit["snippet"]
            self.assertLessEqual(len(snippet), 20 * CHARS_PER_TOKEN)
            self.assertLessEqual(hit["tokens"], 20)
            self.assertTrue(hit["snippet_truncated"])
            self.assertTrue(snippet.endswith("\n" + SNIPPET_MARKER) or snippet == SNIPPET_MARKER)
            for line in snippet.split("\n"):
                if line != SNIPPET_MARKER:
                    self.assertRegex(line, r"^\s*\d+\| ")

    def test_s18_whole_line_truncation(self):
        content = "alpha line\nbeta line\ngamma line\ndelta line"
        snippet, truncated = numbered_snippet(content, 10, 43)
        self.assertTrue(truncated)
        self.assertEqual(snippet, "   10| alpha line\n   11| beta line\n…")
        full, truncated = numbered_snippet(content, 10, 1000)
        self.assertFalse(truncated)
        self.assertEqual(full.split("\n")[-1], "   13| delta line")

    def test_s18_response_budget(self):
        code, payload = run_search(self.db, {"query": "budgetword", "limit": 50, "max_snippet_tokens": 500})
        self.assertEqual(code, 200)
        self.assertTrue(payload["truncated"])
        self.assertLessEqual(payload["budget"]["response_tokens"], RESPONSE_TOKENS_BUDGET)
        self.assertLess(payload["total"], 50)
        text = format_results(payload)
        self.assertLessEqual(len(text) / CHARS_PER_TOKEN, RESPONSE_TOKENS_BUDGET + 100)

    def test_s18_rejects_bad_limits(self):
        for params in (
            {"limit": 0},
            {"limit": -5},
            {"limit": "abc"},
            {"limit": True},
            {"limit": 2.5},
            {"max_snippet_tokens": 0},
            {"max_snippet_tokens": -1},
        ):
            with self.subTest(params=params):
                code, payload = run_search(self.db, dict(query="budgetword", **params))
                self.assertEqual(code, 400)
                self.assertRegex(payload["error"], r"limit|max_snippet_tokens")

    def test_s18_caps_large_values(self):
        code, payload = run_search(self.db, {"query": "budgetword", "limit": 500, "max_snippet_tokens": 9999})
        self.assertEqual(code, 200)
        self.assertEqual(payload["limit"], 50)
        self.assertEqual(payload["max_snippet_tokens"], 500)

    def test_s18_string_integers_from_query_strings(self):
        code, payload = run_search(self.db, {"query": "budgetword", "limit": "3"})
        self.assertEqual((code, payload["limit"]), (200, 3))

    def test_s18_focus_line_is_visible(self):
        content = "\n".join(["filler %d" % i for i in range(40)] + ["needle_here = 1"])
        snippet, truncated = numbered_snippet(content, 1, 90, ["needle_here"])
        self.assertTrue(truncated)
        self.assertIn("needle_here", snippet)
        self.assertLessEqual(len(snippet), 90)


class ValidationTest(unittest.TestCase):
    def test_query_required_and_bounded(self):
        for raw in ({}, {"query": ""}, {"query": "   "}, {"query": None}, {"query": ["x"]}, {"query": "x" * 513}):
            with self.subTest(raw=raw):
                with self.assertRaises(search.ValidationError):
                    validate_params(raw)

    def test_no_stray_estimator_strings(self):
        bad = re.compile("chars/" + "4")
        src = os.path.dirname(search.__file__)
        for name in os.listdir(src):
            if name.endswith(".py"):
                with open(os.path.join(src, name), encoding="utf-8") as fh:
                    self.assertIsNone(bad.search(fh.read()), name)


class IndexedSymbolLookupTest(TempDirTestCase):
    """Symbol lookups are index lookups, not chunk-table scans, and keep
    the exact -> method-name -> prefix order."""

    SRC = (
        "class URL:\n"
        "    def copy_with(self):\n"
        "        pass\n\n"
        "class Client:\n"
        "    def copy_with(self):\n"
        "        pass\n\n"
        "def copy_with_defaults():\n"
        "    pass\n\n"
        "def copy_withdrawn():\n"
        "    pass\n\n"
        "def under_score_name():\n"
        "    pass\n\n"
        "def underXscoreYname():\n"
        "    pass\n\n"
        "def Ünïcode_Thing():\n"
        "    pass\n"
    )

    def setUp(self):
        super().setUp()
        repo = self.path("repo")
        write(repo, "pkg/mod.py", self.SRC)
        self.db = self.path("index.db")
        code, summary = build(repo, self.db)
        self.assertEqual(code, 0, summary)

    def test_symbol_keys(self):
        from citegrep.indexer import symbol_keys

        self.assertEqual(symbol_keys("URL.copy_with"), ("url.copy_with", "copy_with"))
        self.assertEqual(symbol_keys("HTTPTransport"), ("httptransport", ""))
        self.assertEqual(symbol_keys(""), ("", ""))

    def test_order_exact_then_method_then_prefix(self):
        syms = [h["symbol"] for h in results(self.db, query="copy_with")]
        self.assertEqual(set(syms[:2]), {"URL.copy_with", "Client.copy_with"})
        self.assertEqual(set(syms[2:4]), {"copy_with_defaults", "copy_withdrawn"})
        top = results(self.db, query="URL.copy_with")[0]
        self.assertEqual((top["symbol"], top["match"]), ("URL.copy_with", "symbol"))

    def test_prefix_is_literal_and_case_insensitive(self):
        # "_" is not a wildcard: under_score must not match underXscore.
        syms = {h["symbol"] for h in results(self.db, query="under_score") if h["match"] == "symbol"}
        self.assertEqual(syms, {"under_score_name"})
        self.assertEqual(results(self.db, query="URL.COPY_WITH")[0]["symbol"], "URL.copy_with")
        self.assertEqual(results(self.db, query="ünïcode_thing")[0]["symbol"], "Ünïcode_Thing")

    def test_query_plans_use_indexes(self):
        from citegrep.search import _PREFIX_END

        conn = open_readonly(self.db)
        try:
            for where, args in (
                ("s.symbol_lower = ?", ["x"]),
                ("s.symbol_tail = ?", ["x"]),
                ("s.symbol_lower >= ? AND s.symbol_lower < ?", ["x", "x" + _PREFIX_END]),
            ):
                plan = " | ".join(
                    r[3]
                    for r in conn.execute(
                        "EXPLAIN QUERY PLAN SELECT c.id FROM symbols AS s "
                        "JOIN chunks AS c ON c.id = s.chunk_id "
                        "JOIN fts AS f ON f.rowid = c.id WHERE " + where, args
                    )
                )
                with self.subTest(where=where):
                    self.assertRegex(plan, r"SEARCH s USING (COVERING )?INDEX idx_symbols_")
                    self.assertNotIn("SCAN s", plan)
                    self.assertNotIn("SCAN c", plan)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
