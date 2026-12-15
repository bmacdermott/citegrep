"""End-to-end differential tests with Git as the independent oracle.

Every citation citegrep produces is checked against what Git itself says the
commit contains (``git show <commit>:<path>``, split on ``\\n`` exactly as
Git counts lines):

* every stored chunk is the blob's lines ``start..end``;
* every numbered line in every search snippet is that line of the blob,
  byte for byte (or the result is marked ``lossy`` when the file is not valid
  UTF-8);
* every search result's citation round-trips through ``source_span``, using
  only what the result itself provides (repo, full commit, path, lines);
* the text output carries the full commit ID that ``source_span`` needs.

The fixture files are chosen to break a line model that differs from Git's:
CRLF, a bare CR, a byte-order mark, invalid UTF-8, characters
``str.splitlines`` treats as line breaks, no final newline, and Python files
whose parser counts lines differently.
"""

import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

from _support import build, git, git_available

from citegrep.search import format_results, run_search
from citegrep.span import SpanReader, run_span

FILES = {
    "lf.txt": b"alpha needle_lf\nbeta\n",
    "crlf.txt": b"first\r\nneedle_crlf second\r\nthird\r\n",
    "bare_cr.txt": b"a\rb needle_barecr_early\nneedle_barecr after\nend\n",
    "bom.txt": b"\xef\xbb\xbfneedle_bom first\nsecond\n",
    "invalid.txt": b"needle_invalid \xff\xfe bytes\nok line\n",
    "no_final_newline.txt": b"one\nneedle_nofinal",
    "separators.txt": "x\x0cy\x0bz\x1cw\x85v u  needle_seps\nnext needle_seps2\n".encode(),
    "crlf.py": b"import os\r\n\r\ndef needle_crlf_py():\r\n    return 1\r\n",
    "bare_cr.py": b"x = 1\rdef needle_barecr_py():\n    return 2\n",
    "tabs.go": b"package main\n\nfunc needle_go() {\n\treturn\n}\n",
    "bom.py": b"\xef\xbb\xbfclass Tiny:\n    def needle_bom_py(self):\n        return 3\n",
    "bom.js": b"\xef\xbb\xbffunction needle_bom_js() {\n  return 1;\n}\n",
    "literal.txt": "needle_literal keeps a real \ufffd character\n".encode(),
}
QUERIES = ["needle_lf", "needle_crlf", "needle_barecr_early", "needle_barecr", "needle_bom",
           "needle_invalid", "needle_nofinal", "needle_seps", "needle_seps2", "needle_crlf_py",
           "needle_barecr_py", "needle_go", "needle_bom_py", "needle_bom_js", "needle_literal"]
NUMBERED = re.compile(r"^ *(\d+)\| (.*)$", re.S)


class GitOracleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not git_available():
            raise unittest.SkipTest("git not available")
        cls.tmp = tempfile.mkdtemp(prefix="citegrep-oracle-")
        cls.repo = os.path.join(cls.tmp, "oracle")
        os.makedirs(cls.repo)
        git(cls.repo, "init", "-q")
        git(cls.repo, "config", "core.autocrlf", "false")
        for name, data in FILES.items():
            with open(os.path.join(cls.repo, name), "wb") as fh:
                fh.write(data)
        git(cls.repo, "add", "-A")
        git(cls.repo, "commit", "-qm", "oracle")
        cls.commit = git(cls.repo, "rev-parse", "HEAD")
        cls.db = os.path.join(cls.tmp, "index.db")
        code, summary = build([cls.repo], cls.db, names=["oracle"])
        assert code == 0, summary
        cls.reader = SpanReader({"oracle": cls.repo})

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def blob_lines(self, path):
        data = subprocess.run(["git", "-C", self.repo, "show", "%s:%s" % (self.commit, path)],
                              stdout=subprocess.PIPE, check=True).stdout
        lines = data.split(b"\n")
        if lines and lines[-1] == b"":
            lines.pop()
        return lines

    def results(self, query):
        code, payload = run_search(self.db, {"query": query, "limit": 20})
        self.assertEqual(code, 200, payload)
        return payload["results"]

    def test_every_chunk_is_the_blob_lines_it_cites(self):
        conn = sqlite3.connect(self.db)
        rows = conn.execute("SELECT c.path, c.start_line, c.end_line, f.content FROM chunks c "
                            "JOIN fts f ON c.id = f.rowid").fetchall()
        conn.close()
        self.assertEqual({r[0] for r in rows}, set(FILES))
        for path, start, end, content in rows:
            with self.subTest(path=path, lines=(start, end)):
                lines = self.blob_lines(path)
                self.assertLessEqual(end, len(lines))
                expected = b"\n".join(lines[start - 1:end]).decode("utf-8", "replace")
                self.assertEqual(content, expected)

    def test_every_snippet_line_is_the_blob_line(self):
        for query in QUERIES:
            for result in self.results(query):
                lines = self.blob_lines(result["path"])
                with self.subTest(query=query, path=result["path"]):
                    self.assertEqual(result["commit"], self.commit)
                    self.assertLessEqual(result["end_line"], len(lines))
                    for row in result["snippet"].split("\n"):
                        if row == "…":
                            continue
                        number, text = NUMBERED.match(row).groups()
                        blob_line = lines[int(number) - 1]
                        if result.get("lossy"):
                            self.assertEqual(text, blob_line.decode("utf-8", "replace"))
                        else:
                            self.assertEqual(text.encode("utf-8"), blob_line)

    def test_lossy_is_set_exactly_when_the_file_is_not_utf8(self):
        for query in QUERIES:
            for result in self.results(query):
                with self.subTest(path=result["path"]):
                    # lossy is conservative: it is set whenever the shown text
                    # contains U+FFFD, including a literal one (literal.txt).
                    self.assertEqual(bool(result.get("lossy")), "\ufffd" in result["snippet"])
                    if result["path"] == "invalid.txt":
                        self.assertTrue(result["lossy"])

    def test_each_needle_is_cited_on_its_git_line(self):
        for query in QUERIES:
            with self.subTest(query=query):
                hits = [(r["path"], number) for r in self.results(query)
                        for number, text in (NUMBERED.match(row).groups()
                                             for row in r["snippet"].split("\n") if row != "…")
                        if re.search(r"\b%s\b" % query, text)]
                self.assertTrue(hits, "no visible line contains %s" % query)
                for path, number in hits:
                    line = self.blob_lines(path)[int(number) - 1]
                    self.assertRegex(line.decode("utf-8", "replace"), r"\b%s\b" % query)

    def test_citations_round_trip_through_source_span(self):
        for query in QUERIES:
            for result in self.results(query):
                if result["shown"] is None:
                    continue
                first, last = result["shown"]
                args = {"repo": result["repo"], "commit": result["commit"], "path": result["path"],
                        "start_line": first, "end_line": last}
                ok, span = run_span(self.reader, args)
                with self.subTest(query=query, path=result["path"]):
                    if result["path"] == "invalid.txt":
                        self.assertEqual(span["error"], "not_utf8")
                        continue
                    self.assertTrue(ok, span)
                    shown = {int(n): t for n, t in (NUMBERED.match(row).groups()
                                                    for row in result["snippet"].split("\n")
                                                    if row != "…")}
                    self.assertEqual({x["line"]: x["text"] for x in span["lines"]}, shown)

    def test_bom_python_keeps_its_ast_symbols(self):
        """The BOM stays in the shown text but not in the parser input, so a
        BOM-prefixed Python file keeps method-level chunks (Pass B, B03)."""
        code, payload = run_search(self.db, {"query": "Tiny.needle_bom_py"})
        self.assertEqual(code, 200)
        top = payload["results"][0]
        self.assertEqual((top["path"], top["match"], top["symbol"]), ("bom.py", "symbol", "Tiny.needle_bom_py"))

    def test_bom_on_a_first_line_definition(self):
        code, payload = run_search(self.db, {"query": "needle_bom_js"})
        self.assertEqual(code, 200)
        self.assertEqual((payload["results"][0]["path"], payload["results"][0]["match"]), ("bom.js", "symbol"))

    def test_text_output_carries_the_full_commit(self):
        code, payload = run_search(self.db, {"query": "needle_lf"})
        self.assertEqual(code, 200)
        header = next(line for line in format_results(payload).split("\n") if line.startswith("== "))
        self.assertIn(self.commit, header)


if __name__ == "__main__":
    unittest.main()


class UpgradeTest(unittest.TestCase):
    """An index built before 0.2.4 counted lines differently (a bare CR was a
    line break), so it is refused, with a rebuild message, rather than
    served with wrong citations (Pass B, B02)."""

    def test_pre_024_index_is_refused_then_rebuilt(self):
        if not git_available():
            self.skipTest("git not available")
        tmp = tempfile.mkdtemp(prefix="citegrep-upgrade-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        repo = os.path.join(tmp, "repo")
        os.makedirs(repo)
        git(repo, "init", "-q")
        with open(os.path.join(repo, "mix"), "wb") as fh:
            fh.write(b"A\rB\nProbe")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "mix")
        db = os.path.join(tmp, "index.db")
        self.assertEqual(build([repo], db)[0], 0)
        # Mark it as written by 0.2.3 (schema 5, the old line model).
        conn = sqlite3.connect(db)
        conn.execute("UPDATE meta SET value = '5' WHERE key = 'schema_version'")
        conn.commit()
        conn.close()
        code, payload = run_search(db, {"query": "Probe"})
        self.assertEqual(code, 500)  # the existing status for a missing or wrong-schema index
        self.assertIn("citegrep index", payload["error"])
        # Indexing again replaces it (the producer version is in the fingerprint).
        self.assertEqual(build([repo], db)[0], 0)
        code, payload = run_search(db, {"query": "Probe"})
        self.assertEqual(code, 200)
        self.assertEqual(payload["results"][0]["end_line"], 2)
