"""Exact source spans (issue #6): ``source_span`` over MCP and ``citegrep span``.

Every test runs against synthetic Git repositories built here, offline. The
acceptance criteria of #6 map to the classes below:

1. Successful response, byte identity ........ SuccessfulResponseTest
2. Typed errors ................................ TypedErrorTest
3. No silent truncation (size cap) ............. SizeCapTest
4. No substitution ............................. NoSubstitutionTest
5. Historical commits, renames, deletions ...... HistoricalCommitsTest
6. Determinism ................................. DeterminismTest
7. Documentation ............................... DocumentationTest

The subprocess boundary (search never spawns; span runs only hardened,
read-only Git object commands for allowlisted repos, only when enabled) is
covered by BoundaryTest and the transports by TransportTest.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from _support import (
    ROOT,
    FixtureIndexCase,
    build,
    cli_env,
    git,
    git_available,
    git_env,
    run_cli,
    write,
)

from citegrep.mcp import McpServer, tool_definitions
from citegrep.span import (
    CHECK_REPO_ARGS,
    ERROR_CODES,
    SPAN_MAX_BYTES,
    SPAN_MAX_FILE_BYTES,
    SPAN_MAX_LINES,
    SpanError,
    SpanReader,
    format_span,
    parse_span_repos,
    run_span,
)

SECRET = "AKIA" + "IOSFODNN7EXAMPLE"  # split so this file holds no literal key

APP_V1 = "".join("line %d of v1\n" % i for i in range(1, 121))
TEXT_FILES = {
    # name: bytes; each is checked line by line against `git show`
    "crlf.txt": b"first\r\nsecond line\r\n\r\nlast\r\n",
    "no_final_newline.txt": b"alpha\nbeta\ngamma",
    "unicode.txt": "naïve café\n日本語のテキスト\nemoji 🎉 ok\nΩ≈ç√∫\n".encode("utf-8"),
    "bom.txt": "﻿start\nend\n".encode("utf-8"),
    "long_line.txt": ("short\n" + "αβγ abc " * 400 + "\nafter\n").encode("utf-8"),
    "lone_cr.txt": b"a\rb\nc\n",
    "ellipsis.txt": "…\nends with …\n".encode("utf-8"),
}


def rpc(id_, method, params=None):
    msg = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        msg["params"] = params
    return msg


def show_lines(repo: str, commit: str, path: str) -> list[bytes]:
    """Line n of `git show <commit>:<path>` is element n-1 (split on \\n)."""
    data = subprocess.run(
        ["git", "--no-replace-objects", "-C", repo, "show", "%s:%s" % (commit, path)],
        env=git_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
    ).stdout
    lines = data.split(b"\n")
    if lines[-1] == b"":
        lines.pop()
    return lines


def parse_text(text: str) -> tuple[str, list[tuple[int, str]]]:
    """Split a rendered span into its header and (line number, text) pairs."""
    header, *rest = text.split("\n")
    out = []
    for row in rest:
        m = re.match(r" *(\d+)\| ", row)
        assert m, row
        out.append((int(m.group(1)), row[m.end():]))
    return header, out


@unittest.skipUnless(git_available(), "git not installed")
class SpanRepoCase(unittest.TestCase):
    """One fixture repository with three commits:

    * ``older``: every fixture file, ``old_name.py`` and ``gone.py``;
    * ``head``: ``old_name.py`` renamed to ``new_name.py``, ``gone.py``
      deleted, line 60 of ``app.py`` changed, a submodule entry added;
    * ``dangling``: a commit on a branch that was then deleted, so no branch
      head reaches it (the object stays in the store).
    """

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.tmp = tempfile.mkdtemp(prefix="citegrep-span-")
        cls.repo = repo = os.path.join(cls.tmp, "repo")
        os.makedirs(repo)
        git(repo, "init", "-q")
        write(repo, "app.py", APP_V1)
        for name, data in TEXT_FILES.items():
            write(repo, name, data)
        write(repo, "old_name.py", "def renamed():\n    return 1\n")
        write(repo, "gone.py", "def deleted():\n    return 2\n")
        write(repo, "blob.dat", b"text\x00more\n")
        write(repo, "settings.py", 'AWS_KEY = "%s"\nDEBUG = True\n' % SECRET)
        write(repo, ".env", "TOKEN=x\n")
        write(repo, "secrets/notes.txt", "hello\n")
        write(repo, ".storage/core.config_entries", '{"data": {"entries": []}}\n')
        write(repo, "deploy/server.pem", "not really a key\n")
        write(repo, "latin1.txt", b"caf\xe9\nplain ascii\n")
        write(repo, "many.txt", "".join("%d\n" % i for i in range(1, 1501)))
        # 300 lines of exactly 1,024 bytes each (1,023 characters + "\n").
        write(repo, "wide.txt", ("w" * 1023 + "\n") * 300)
        write(repo, "huge.txt", ("y" * 99 + "\n") * (SPAN_MAX_FILE_BYTES // 100 + 1))
        write(repo, "empty.txt", "")
        write(repo, "pkg/mod.py", "X = 1\n")
        write(repo, "-n", "a file named like an option\n")
        os.symlink("app.py", os.path.join(repo, "link.py"))
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "older")
        cls.older = git(repo, "rev-parse", "HEAD")

        git(repo, "mv", "old_name.py", "new_name.py")
        git(repo, "rm", "-q", "gone.py")
        write(repo, "app.py", APP_V1.replace("line 60 of v1\n", "line 60 CHANGED in head\n"))
        git(repo, "add", "app.py")
        git(repo, "update-index", "--add", "--cacheinfo", "160000,%s,vendored" % cls.older)
        git(repo, "commit", "-qm", "head")  # not -a: that would drop the submodule entry
        cls.head = git(repo, "rev-parse", "HEAD")

        git(repo, "checkout", "-q", "-b", "side")
        write(repo, "app.py", APP_V1.replace("line 60 of v1\n", "line 60 from a deleted branch\n"))
        git(repo, "commit", "-qam", "dangling")
        cls.dangling = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
        git(repo, "branch", "-q", "-D", "side")

        cls.tree = git(repo, "rev-parse", cls.older + "^{tree}")
        cls.reader = SpanReader({"fixture": repo})

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)
        super().tearDownClass()

    def span(self, path, start, end, commit=None, repo="fixture"):
        ok, payload = run_span(self.reader, {
            "repo": repo, "commit": commit or self.older, "path": path,
            "start_line": start, "end_line": end,
        })
        return ok, payload

    def assert_identical(self, payload, commit, path, start, end):
        expected = show_lines(self.repo, commit, path)
        self.assertEqual([x["line"] for x in payload["lines"]], list(range(start, end + 1)))
        for row in payload["lines"]:
            self.assertEqual(row["text"].encode("utf-8"), expected[row["line"] - 1], (path, row["line"]))
        self.assertEqual(payload["total_lines"], len(expected))

    def assert_error(self, code, path, start, end, commit=None, repo="fixture"):
        ok, payload = self.span(path, start, end, commit, repo)
        self.assertFalse(ok, payload)
        self.assertEqual(payload["error"], code, payload)
        self.assertNotIn("lines", payload)
        return payload


# --------------------------------------------------------------------------
# 1. Successful response
# --------------------------------------------------------------------------


class SuccessfulResponseTest(SpanRepoCase):
    def test_response_fields(self):
        ok, payload = self.span("app.py", 59, 61)
        self.assertTrue(ok, payload)
        blob = git(self.repo, "rev-parse", "%s:app.py" % self.older)
        self.assertEqual(payload["repo"], "fixture")
        self.assertEqual(payload["commit"], self.older)
        self.assertEqual(payload["path"], "app.py")
        self.assertEqual(payload["blob"], blob)
        self.assertEqual(payload["total_lines"], 120)
        self.assertEqual((payload["start_line"], payload["end_line"]), (59, 61))
        self.assertEqual(payload["shown"], [59, 61])
        self.assertIs(payload["complete"], True)
        self.assertIs(payload["final_newline"], True)
        self.assertEqual(payload["lines"], [
            {"line": 59, "text": "line 59 of v1"},
            {"line": 60, "text": "line 60 of v1"},
            {"line": 61, "text": "line 61 of v1"},
        ])
        self.assertEqual(payload["bytes"], 3 * len("line 60 of v1\n"))

    def test_byte_identity_every_line(self):
        """CRLF, no final newline, UTF-8, a BOM, a 3,000+ character line, a lone
        CR (inside a Git line) and a line whose text is the omission marker."""
        self.assertGreaterEqual(max(len(x) for x in TEXT_FILES["long_line.txt"].split(b"\n")), 2000)
        for path in TEXT_FILES:
            with self.subTest(path=path):
                total = len(show_lines(self.repo, self.older, path))
                ok, payload = self.span(path, 1, total)
                self.assertTrue(ok, payload)
                self.assert_identical(payload, self.older, path, 1, total)

    def test_crlf_keeps_carriage_returns(self):
        ok, payload = self.span("crlf.txt", 1, 4)
        self.assertEqual([x["text"] for x in payload["lines"]], ["first\r", "second line\r", "\r", "last\r"])

    def test_missing_final_newline(self):
        ok, payload = self.span("no_final_newline.txt", 3, 3)
        self.assertEqual(payload["lines"], [{"line": 3, "text": "gamma"}])
        self.assertIs(payload["final_newline"], False)
        self.assertEqual(payload["bytes"], len(b"gamma"))
        self.assertIn("no final newline", format_span(payload).split("\n")[0])

    def test_rendered_text_is_byte_identical(self):
        """The MCP text result: header, then `%5d| text`, split on \\n only."""
        server = McpServer(os.devnull, span=self.reader)
        for path in TEXT_FILES:
            with self.subTest(path=path):
                total = len(show_lines(self.repo, self.older, path))
                resp = server.handle(rpc(1, "tools/call", {"name": "source_span", "arguments": {
                    "repo": "fixture", "commit": self.older, "path": path, "start_line": 1, "end_line": total,
                }}))
                result = resp["result"]
                self.assertFalse(result["isError"], result)
                header, rows = parse_text(result["content"][0]["text"])
                self.assertTrue(header.startswith("== fixture@%s:%s:1-%d | blob " % (self.older, path, total)))
                self.assertTrue(header.endswith("| complete =="))
                # A source line is always numbered, so the bare marker never appears.
                self.assertNotIn("…", result["content"][0]["text"].split("\n"))
                expected = show_lines(self.repo, self.older, path)
                self.assertEqual([n for n, _ in rows], list(range(1, total + 1)))
                self.assertEqual([t.encode("utf-8") for _, t in rows], expected)

    def test_cli_json_is_byte_identical(self):
        proc = run_cli("span", "--json", "--span-repo", "fixture=" + self.repo,
                       "fixture", self.older, "long_line.txt", "1", "3")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["complete"])
        self.assert_identical(payload, self.older, "long_line.txt", 1, 3)

    def test_cli_text(self):
        proc = run_cli("span", "--span-repo", "fixture=" + self.repo, "fixture", self.older, "crlf.txt", "2", "2")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        header, rows = parse_text(proc.stdout.decode("utf-8").rstrip("\n"))
        self.assertEqual(rows, [(2, "second line\r")])

    def test_single_line_and_whole_file(self):
        ok, payload = self.span("app.py", 120, 120)
        self.assertEqual(payload["lines"], [{"line": 120, "text": "line 120 of v1"}])
        ok, payload = self.span("app.py", 1, 120)
        self.assertEqual(len(payload["lines"]), 120)
        self.assertEqual(payload["bytes"], len(APP_V1.encode()))

    def test_bom_is_returned_not_stripped(self):
        ok, payload = self.span("bom.txt", 1, 1)
        self.assertEqual(payload["lines"][0]["text"], "﻿start")

    def test_only_span_lines_must_be_utf8(self):
        ok, payload = self.span("latin1.txt", 2, 2)
        self.assertTrue(ok, payload)
        self.assertEqual(payload["lines"], [{"line": 2, "text": "plain ascii"}])


# --------------------------------------------------------------------------
# 2. Typed errors
# --------------------------------------------------------------------------


class TypedErrorTest(SpanRepoCase):
    def test_unknown_repo(self):
        self.assert_error("unknown_repo", "app.py", 1, 1, repo="other")

    def test_malformed_commit(self):
        for commit in ("HEAD", "main", self.older[:12], self.older.upper(), self.older + "0",
                       " " + self.older, "--all", "g" * 40, self.older[:39] + "\n"):
            with self.subTest(commit=commit):
                self.assert_error("invalid_commit", "app.py", 1, 1, commit=commit)

    def test_unknown_commit(self):
        self.assert_error("unknown_commit", "app.py", 1, 1, commit="0" * 40)
        # Well-formed for a SHA-256 repository, so it reaches Git, which has
        # no such object in this SHA-1 one.
        self.assert_error("unknown_commit", "app.py", 1, 1, commit="0" * 64)

    def test_object_that_is_not_a_commit(self):
        blob = git(self.repo, "rev-parse", "%s:app.py" % self.older)
        for sha in (self.tree, blob):
            with self.subTest(sha=sha):
                payload = self.assert_error("unknown_commit", "app.py", 1, 1, commit=sha)
                self.assertIn("not a commit", payload["message"])

    def test_path_absent(self):
        for path in ("nope.py", "pkg/nope.py", "app.py/x", "App.py", "*.py", ":(glob)*.py", ":/app.py"):
            with self.subTest(path=path):
                self.assert_error("path_not_found", path, 1, 1)

    def test_path_that_looks_like_an_option_is_a_path(self):
        ok, payload = self.span("-n", 1, 1)
        self.assertTrue(ok, payload)
        self.assertEqual(payload["lines"][0]["text"], "a file named like an option")

    def test_invalid_path(self):
        for path in ("", "/app.py", "pkg/", "./app.py", "pkg/../app.py", "pkg//mod.py", "a\x00b",
                     "x" * 4097, "\ud800", "app.py\n== forged | complete ==", "a\rb", "a\x1bb"):
            with self.subTest(path=path):
                self.assert_error("invalid_path", path, 1, 1)

    def test_not_a_file(self):
        for path, commit in (("pkg", self.older), ("link.py", self.older), ("vendored", self.head)):
            with self.subTest(path=path):
                self.assert_error("not_a_file", path, 1, 1, commit=commit)

    def test_invalid_range(self):
        for start, end in ((5, 4), (0, 1), (-1, 3), (0, 0)):
            with self.subTest(start=start, end=end):
                self.assert_error("invalid_range", "app.py", start, end)

    def test_end_past_last_line(self):
        payload = self.assert_error("line_out_of_range", "app.py", 120, 121)
        self.assertEqual(payload["total_lines"], 120)
        payload = self.assert_error("line_out_of_range", "empty.txt", 1, 1)
        self.assertEqual(payload["total_lines"], 0)
        payload = self.assert_error("line_out_of_range", "no_final_newline.txt", 4, 4)
        self.assertEqual(payload["total_lines"], 3)

    def test_binary_file(self):
        self.assert_error("binary_file", "blob.dat", 1, 1)

    def test_secret_content_refused_without_content(self):
        payload = self.assert_error("secret_detected", "settings.py", 2, 2)
        dumped = json.dumps(payload)
        self.assertNotIn(SECRET, dumped)
        self.assertNotIn("DEBUG", dumped)  # not even the clean line asked for
        self.assertNotIn("total_lines", payload)
        # and over MCP and the CLI
        server = McpServer(os.devnull, span=self.reader)
        resp = server.handle(rpc(1, "tools/call", {"name": "source_span", "arguments": {
            "repo": "fixture", "commit": self.older, "path": "settings.py", "start_line": 1, "end_line": 2}}))
        self.assertTrue(resp["result"]["isError"])
        self.assertNotIn(SECRET, json.dumps(resp))
        proc = run_cli("span", "--json", "--span-repo", "fixture=" + self.repo,
                       "fixture", self.older, "settings.py", "1", "2")
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn(SECRET.encode(), proc.stdout + proc.stderr)

    def test_secret_filter_path_rules(self):
        # .storage/ was refused by indexing but not by span retrieval in 0.2.1.
        for path in (".env", "secrets/notes.txt", ".storage/core.config_entries", "deploy/server.pem"):
            with self.subTest(path=path):
                self.assert_error("excluded_path", path, 1, 1)

    def test_span_over_cap(self):
        self.assert_error("span_too_large", "many.txt", 1, SPAN_MAX_LINES + 1)

    def test_file_too_large(self):
        self.assert_error("file_too_large", "huge.txt", 1, 1)

    def test_not_utf8(self):
        self.assert_error("not_utf8", "latin1.txt", 1, 2)

    def test_invalid_arguments(self):
        good = {"repo": "fixture", "commit": self.older, "path": "app.py", "start_line": 1, "end_line": 1}
        cases = [
            {k: v for k, v in good.items() if k != "path"},
            {k: v for k, v in good.items() if k != "end_line"},
            dict(good, repo=None),
            dict(good, commit=7),
            dict(good, start_line=True),
            dict(good, start_line="one"),
            dict(good, end_line=1.5),
            dict(good, extra=1),
            dict(good, repo_path="/etc"),
            [],
        ]
        for args in cases:
            with self.subTest(args=args):
                ok, payload = run_span(self.reader, args)
                self.assertFalse(ok)
                self.assertEqual(payload["error"], "invalid_argument", payload)

    def test_integer_like_line_numbers_accepted(self):
        ok, payload = run_span(self.reader, {"repo": "fixture", "commit": self.older, "path": "app.py",
                                             "start_line": "2", "end_line": 3.0})
        self.assertTrue(ok, payload)
        self.assertEqual(payload["shown"], [2, 3])

    def test_git_error_on_unusable_repository(self):
        not_a_repo = os.path.join(self.tmp, "plain")
        os.makedirs(not_a_repo, exist_ok=True)
        ok, payload = run_span(SpanReader({"plain": not_a_repo}), {
            "repo": "plain", "commit": self.older, "path": "app.py", "start_line": 1, "end_line": 1})
        self.assertFalse(ok)
        self.assertEqual(payload["error"], "git_error")
        self.assertNotIn(not_a_repo, json.dumps(payload))  # the operator's path stays private

    def test_every_error_code_is_distinct_and_reachable(self):
        """Each code above is produced by a different failure; none is an
        empty success."""
        seen = {}
        cases = {
            "unknown_repo": dict(repo="other"),
            "invalid_commit": dict(commit="HEAD"),
            "unknown_commit": dict(commit="0" * 40),
            "invalid_path": dict(path="/app.py"),
            "path_not_found": dict(path="nope.py"),
            "not_a_file": dict(path="pkg"),
            "invalid_range": dict(start_line=2, end_line=1),
            "line_out_of_range": dict(start_line=1, end_line=500),
            "binary_file": dict(path="blob.dat"),
            "secret_detected": dict(path="settings.py"),
            "excluded_path": dict(path=".env"),
            "span_too_large": dict(path="many.txt", end_line=1001),
            "file_too_large": dict(path="huge.txt"),
            "not_utf8": dict(path="latin1.txt"),
            "invalid_argument": dict(extra=True),
        }
        for code, change in cases.items():
            args = dict({"repo": "fixture", "commit": self.older, "path": "app.py",
                         "start_line": 1, "end_line": 1}, **change)
            ok, payload = run_span(self.reader, args)
            self.assertFalse(ok, (code, payload))
            self.assertEqual(payload["error"], code)
            self.assertTrue(payload["message"])
            seen[code] = payload
        ok, payload = run_span(None, {})
        self.assertEqual(payload["error"], "span_disabled")
        seen["span_disabled"] = payload
        seen["git_error"] = None  # test_git_error_on_unusable_repository
        seen["unsafe_repo"] = None  # RepositoryBoundaryTest
        self.assertEqual(sorted(seen), sorted(ERROR_CODES))


class RepositoryBoundaryTest(unittest.TestCase):
    """Reads stay inside the allowlisted repository (v0.2.0 audit, 1A/1B)."""

    def setUp(self) -> None:
        if not git_available():
            self.skipTest("git not available")
        self.tmp = tempfile.mkdtemp(prefix="citegrep-boundary-")
        # A private repository with a commit the public one never had.
        self.private = os.path.join(self.tmp, "private")
        os.makedirs(self.private)
        git(self.private, "init", "-q")
        write(self.private, "secret_plan.txt", "private roadmap\n")
        git(self.private, "add", "-A")
        git(self.private, "commit", "-qm", "private")
        self.private_commit = git(self.private, "rev-parse", "HEAD")
        # A public repository with a docs/ subdirectory.
        self.public = os.path.join(self.tmp, "public")
        os.makedirs(self.public)
        git(self.public, "init", "-q")
        write(self.public, "README.md", "top-level readme\n")
        write(self.public, "docs/guide.md", "guide\n")
        git(self.public, "add", "-A")
        git(self.public, "commit", "-qm", "public")
        self.public_commit = git(self.public, "rev-parse", "HEAD")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def read(self, root, commit, path):
        return run_span(SpanReader({"pub": root}), {
            "repo": "pub", "commit": commit, "path": path, "start_line": 1, "end_line": 1})

    def test_alternates_cannot_reach_another_repository(self):
        ok, payload = self.read(self.public, self.public_commit, "README.md")
        self.assertTrue(ok, payload)
        alternates = os.path.join(self.public, ".git", "objects", "info", "alternates")
        os.makedirs(os.path.dirname(alternates), exist_ok=True)
        with open(alternates, "w") as fh:
            fh.write(os.path.join(self.private, ".git", "objects") + "\n")
        ok, payload = self.read(self.public, self.private_commit, "secret_plan.txt")
        self.assertFalse(ok)
        self.assertEqual(payload["error"], "unsafe_repo")
        self.assertNotIn("private roadmap", json.dumps(payload))
        self.assertNotIn(self.private, json.dumps(payload))
        # Even the repository's own commits are refused while it borrows.
        ok, payload = self.read(self.public, self.public_commit, "README.md")
        self.assertEqual(payload["error"], "unsafe_repo")

    def plant_alternates(self, content: str) -> None:
        alternates = os.path.join(self.public, ".git", "objects", "info", "alternates")
        os.makedirs(os.path.dirname(alternates), exist_ok=True)
        with open(alternates, "w") as fh:
            fh.write(content)

    def test_padded_alternates_cannot_hide_the_borrowed_store(self):
        """0.2.3 read only the first 4,096 bytes; blank lines before the
        path hid it while Git still followed it."""
        target = os.path.join(self.private, ".git", "objects")
        for padding in ("\n" * 5000, " " * 5000 + "\n", "# comment\n" * 600):
            with self.subTest(padding=repr(padding[:12])):
                self.plant_alternates(padding + target + "\n")
                ok, payload = self.read(self.public, self.private_commit, "secret_plan.txt")
                self.assertFalse(ok)
                self.assertEqual(payload["error"], "unsafe_repo")
                self.assertNotIn("private roadmap", json.dumps(payload))

    def test_any_nonempty_alternates_file_is_refused(self):
        self.plant_alternates("\n")
        ok, payload = self.read(self.public, self.public_commit, "README.md")
        self.assertEqual(payload["error"], "unsafe_repo")
        self.plant_alternates("")
        ok, payload = self.read(self.public, self.public_commit, "README.md")
        self.assertTrue(ok, payload)

    def test_alternates_is_checked_before_any_git_command(self):
        """Git itself opens objects/info/alternates (Git 2.56 does so during
        rev-parse), so the check must come before any Git process. A named
        pipe there would otherwise block until the Git timeout."""
        alternates = os.path.join(self.public, ".git", "objects", "info", "alternates")
        os.makedirs(os.path.dirname(alternates), exist_ok=True)
        os.mkfifo(alternates)
        with mock.patch.object(SpanReader, "_git", side_effect=AssertionError("git ran before the check")):
            started = time.monotonic()
            ok, payload = self.read(self.public, self.public_commit, "README.md")
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(payload["error"], "unsafe_repo")

    def test_alternates_symlinks_are_refused(self):
        alternates = os.path.join(self.public, ".git", "objects", "info", "alternates")
        os.makedirs(os.path.dirname(alternates), exist_ok=True)
        empty = os.path.join(self.tmp, "empty")
        open(empty, "w").close()
        for target in (empty, os.path.join(self.tmp, "missing")):
            with self.subTest(target=os.path.basename(target)):
                if os.path.lexists(alternates):
                    os.unlink(alternates)
                os.symlink(target, alternates)
                ok, payload = self.read(self.public, self.public_commit, "README.md")
                self.assertEqual(payload["error"], "unsafe_repo")

    def test_linked_worktree(self):
        worktree = os.path.join(self.tmp, "linked")
        git(self.public, "worktree", "add", "-q", "--detach", worktree, self.public_commit)
        ok, payload = self.read(worktree, self.public_commit, "README.md")
        self.assertTrue(ok, payload)
        # The linked worktree shares the main repository's object store, so
        # an alternates file there applies to it too.
        self.plant_alternates(os.path.join(self.private, ".git", "objects") + "\n")
        ok, payload = self.read(worktree, self.private_commit, "secret_plan.txt")
        self.assertEqual(payload["error"], "unsafe_repo")
        self.assertNotIn("private roadmap", json.dumps(payload))

    def test_separate_git_dir_names_are_taken_literally(self):
        """Git strips only the line ending from a gitdir: file, so a git
        directory whose name ends in a space is valid (round 2, R2-1)."""
        for i, name in enumerate(("metadata ", "meta data", " metadata", "metadata\t")):
            with self.subTest(name=repr(name)):
                work = os.path.join(self.tmp, "work-%d" % i)
                git_dir = os.path.join(self.tmp, "gitdirs-%d" % i, name)
                os.makedirs(work)
                os.makedirs(os.path.dirname(git_dir))
                git(work, "init", "-q", "--separate-git-dir=" + git_dir)
                write(work, "file", "ok\n")
                git(work, "add", "file")
                git(work, "commit", "-qm", "separate")
                commit = git(work, "rev-parse", "HEAD")
                ok, payload = run_span(SpanReader({"w": work}), {
                    "repo": "w", "commit": commit, "path": "file", "start_line": 1, "end_line": 1})
                self.assertTrue(ok, payload)
                # The same layout with alternates is still refused before Git runs.
                with open(os.path.join(git_dir, "objects", "info", "alternates"), "w") as fh:
                    fh.write(os.path.join(self.private, ".git", "objects") + "\n")
                with mock.patch.object(SpanReader, "_git", side_effect=AssertionError("git ran first")):
                    ok, payload = run_span(SpanReader({"w": work}), {
                        "repo": "w", "commit": self.private_commit, "path": "secret_plan.txt",
                        "start_line": 1, "end_line": 1})
                self.assertEqual(payload["error"], "unsafe_repo")

    def test_empty_ancestor_git_directory_is_not_a_repository(self):
        """An empty .git directory above a plain directory is not evidence of
        a repository: the path is still not a repository (R2-2)."""
        outer = os.path.join(self.tmp, "outer")
        plain = os.path.join(outer, "plain")
        os.makedirs(os.path.join(outer, ".git"))
        os.makedirs(plain)
        ok, payload = run_span(SpanReader({"p": plain}), {
            "repo": "p", "commit": "a" * 40, "path": "file", "start_line": 1, "end_line": 1})
        self.assertEqual(payload["error"], "git_error")

    def test_subdirectory_does_not_open_the_enclosing_repository(self):
        ok, payload = self.read(os.path.join(self.public, "docs"), self.public_commit, "README.md")
        self.assertFalse(ok)
        self.assertEqual(payload["error"], "unsafe_repo")
        self.assertNotIn("top-level readme", json.dumps(payload))

    def test_git_directory_of_a_work_tree_is_refused(self):
        ok, payload = self.read(os.path.join(self.public, ".git"), self.public_commit, "README.md")
        self.assertEqual(payload["error"], "unsafe_repo")

    def test_bare_repository_is_allowed(self):
        bare = os.path.join(self.tmp, "bare.git")
        subprocess.run(["git", "clone", "-q", "--bare", self.public, bare], check=True, env=git_env())
        ok, payload = self.read(bare, self.public_commit, "README.md")
        self.assertTrue(ok, payload)
        ok, payload = self.read(os.path.join(bare, "objects"), self.public_commit, "README.md")
        self.assertEqual(payload["error"], "unsafe_repo")


class SpanMemoryTest(SpanRepoCase):
    def test_one_line_of_a_dense_file_does_not_split_the_whole_blob(self):
        """v0.2.0 audit, 2: a 4 MiB file of empty lines cost ~62 MiB."""
        import tracemalloc
        dense = os.path.join(self.tmp, "dense")
        os.makedirs(dense)
        git(dense, "init", "-q")
        write(dense, "nl.txt", "\n" * (SPAN_MAX_FILE_BYTES - 1))
        git(dense, "add", "-A")
        git(dense, "commit", "-qm", "dense")
        commit = git(dense, "rev-parse", "HEAD")
        reader = SpanReader({"dense": dense})
        args = {"repo": "dense", "commit": commit, "path": "nl.txt",
                "start_line": 2_000_000, "end_line": 2_000_002}
        tracemalloc.start()
        ok, payload = run_span(reader, args)
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        self.assertTrue(ok, payload)
        self.assertEqual(payload["total_lines"], SPAN_MAX_FILE_BYTES - 1)
        self.assertEqual([x["text"] for x in payload["lines"]], ["", "", ""])
        self.assertLess(peak, 3 * SPAN_MAX_FILE_BYTES)


# --------------------------------------------------------------------------
# 3. No silent truncation
# --------------------------------------------------------------------------


class SizeCapTest(SpanRepoCase):
    def test_line_cap_boundary(self):
        ok, payload = self.span("many.txt", 1, SPAN_MAX_LINES)
        self.assertTrue(ok, payload)
        self.assertEqual(len(payload["lines"]), SPAN_MAX_LINES)
        self.assertEqual(payload["shown"], [1, SPAN_MAX_LINES])
        ok, payload = self.span("many.txt", 500, 500 + SPAN_MAX_LINES)
        self.assertFalse(ok)
        self.assertEqual(payload["error"], "span_too_large")
        self.assertEqual((payload["max_lines"], payload["max_bytes"]), (SPAN_MAX_LINES, SPAN_MAX_BYTES))

    def test_byte_cap_boundary(self):
        per_line = 1024
        fits = SPAN_MAX_BYTES // per_line
        ok, payload = self.span("wide.txt", 1, fits)
        self.assertTrue(ok, payload)
        self.assertEqual(payload["bytes"], SPAN_MAX_BYTES)
        self.assertTrue(all(len(x["text"]) == per_line - 1 for x in payload["lines"]))
        ok, payload = self.span("wide.txt", 1, fits + 1)
        self.assertFalse(ok)
        self.assertEqual(payload["error"], "span_too_large")
        self.assertNotIn("lines", payload)

    def test_refused_over_mcp_without_partial_lines(self):
        server = McpServer(os.devnull, span=self.reader)
        resp = server.handle(rpc(1, "tools/call", {"name": "source_span", "arguments": {
            "repo": "fixture", "commit": self.older, "path": "wide.txt", "start_line": 1, "end_line": 300}}))
        result = resp["result"]
        self.assertTrue(result["isError"])
        text = result["content"][0]["text"]
        self.assertTrue(text.startswith("source_span error [span_too_large]:"), text)
        self.assertNotIn("www", text)

    def test_success_is_always_complete(self):
        for path, end in (("app.py", 120), ("many.txt", 1000), ("long_line.txt", 3)):
            ok, payload = self.span(path, 1, end)
            self.assertTrue(payload["complete"])
            self.assertEqual(payload["shown"], [1, end])
            self.assertEqual(len(payload["lines"]), end)


# --------------------------------------------------------------------------
# 4. No substitution
# --------------------------------------------------------------------------


@unittest.skipUnless(git_available(), "git not installed")
class NoSubstitutionTest(unittest.TestCase):
    """The reproduction from the issue: a span of an old commit is read from
    that commit, never from HEAD, the working tree or the search index."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="citegrep-span-sub-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = os.path.join(self.tmp, "span-fixture")
        os.makedirs(self.repo)
        git(self.repo, "init", "-q")
        write(self.repo, "app.py", APP_V1)
        git(self.repo, "add", "app.py")
        git(self.repo, "commit", "-qm", "v1")
        self.c1 = git(self.repo, "rev-parse", "HEAD")
        write(self.repo, "app.py", APP_V1.replace("line 60 of v1\n", "line 60 CHANGED in v2\n"))
        git(self.repo, "commit", "-qam", "v2")
        self.reader = SpanReader({"fixture": self.repo})

    def read(self, commit, start=60, end=60):
        ok, payload = run_span(self.reader, {"repo": "fixture", "commit": commit, "path": "app.py",
                                             "start_line": start, "end_line": end})
        self.assertTrue(ok, payload)
        return payload

    def test_head_and_working_tree_changes_do_not_leak(self):
        before = self.read(self.c1, 1, 120)
        # Move HEAD past the target commit and leave a dirty working tree.
        write(self.repo, "app.py", APP_V1.replace("line 60 of v1\n", "line 60 v3\n"))
        git(self.repo, "commit", "-qam", "v3")
        write(self.repo, "app.py", "line 1 uncommitted\n" * 200)
        write(self.repo, "untracked.py", "x = 1\n")
        after = self.read(self.c1, 1, 120)
        self.assertEqual(after, before)
        self.assertEqual(after["lines"][59]["text"], "line 60 of v1")
        self.assertEqual([x["text"].encode() for x in after["lines"]], show_lines(self.repo, self.c1, "app.py"))
        # The index sees only HEAD; the span is independent of it.
        db = os.path.join(self.tmp, "span.db")
        code, _ = build([self.repo], db, names=["fixture"])
        self.assertEqual(code, 0)
        from citegrep.search import run_search

        status, results = run_search(db, {"query": "line 60", "path_glob": "app.py"})
        self.assertEqual(status, 200)
        self.assertTrue(results["results"])
        self.assertNotEqual({r["commit"] for r in results["results"]}, {self.c1})
        self.assertEqual(self.read(self.c1), self.read(self.c1))

    def test_detached_and_deleted_working_tree_files(self):
        os.remove(os.path.join(self.repo, "app.py"))
        self.assertEqual(self.read(self.c1)["lines"], [{"line": 60, "text": "line 60 of v1"}])
        git(self.repo, "checkout", "-q", "--detach", self.c1)
        head = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(head, self.c1)
        v2 = git(self.repo, "rev-parse", "main")
        self.assertEqual(self.read(v2)["lines"], [{"line": 60, "text": "line 60 CHANGED in v2"}])

    def test_git_replace_cannot_substitute_content(self):
        fake = subprocess.run(
            ["git", "-C", self.repo, "hash-object", "-w", "--stdin"], input=b"replaced\n" * 120,
            env=git_env(), stdout=subprocess.PIPE, check=True,
        ).stdout.decode().strip()
        blob = git(self.repo, "rev-parse", "%s:app.py" % self.c1)
        git(self.repo, "replace", blob, fake)
        # Plain `git show` now follows the replacement ...
        self.assertEqual(git(self.repo, "show", "%s:app.py" % self.c1).split("\n")[59], "replaced")
        # ... but the span does not.
        payload = self.read(self.c1)
        self.assertEqual(payload["lines"], [{"line": 60, "text": "line 60 of v1"}])
        self.assertEqual(payload["blob"], blob)

    def test_inherited_git_environment_is_ignored(self):
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        git(other, "init", "-q")
        write(other, "app.py", "other repository\n" * 120)
        git(other, "add", "app.py")
        git(other, "commit", "-qm", "other")
        hostile = {
            "GIT_DIR": os.path.join(other, ".git"),
            "GIT_WORK_TREE": other,
            "GIT_OBJECT_DIRECTORY": os.path.join(other, ".git", "objects"),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": os.path.join(other, ".git", "objects"),
            "GIT_REPLACE_REF_BASE": "refs/other/",
            "GIT_CONFIG_PARAMETERS": "'core.bare'='true'",
            "GIT_NO_REPLACE_OBJECTS": "0",
        }
        with mock.patch.dict(os.environ, hostile):
            payload = self.read(self.c1)
        self.assertEqual(payload["lines"], [{"line": 60, "text": "line 60 of v1"}])


# --------------------------------------------------------------------------
# 5. Historical commits
# --------------------------------------------------------------------------


class Sha256RepositoryTest(unittest.TestCase):
    """Repositories created with ``git init --object-format=sha256`` name
    commits with 64 hex characters. Search already cites them that way, so a
    span must accept them; a 40-character ID is simply not in such a store."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.tmp = tempfile.mkdtemp(prefix="citegrep-span256-")
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        cls.repo = repo = os.path.join(cls.tmp, "repo")
        os.makedirs(repo)
        try:
            git(repo, "init", "-q", "--object-format=sha256")
        except subprocess.CalledProcessError:
            raise unittest.SkipTest("this git cannot create SHA-256 repositories")
        write(repo, "app.py", "first = 1\nsecond = 2\nthird = 3\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "v1")
        cls.older = git(repo, "rev-parse", "HEAD").strip()
        write(repo, "app.py", "first = 1\nsecond = CHANGED\nthird = 3\n")
        git(repo, "commit", "-q", "-am", "v2")
        cls.head = git(repo, "rev-parse", "HEAD").strip()
        cls.reader = SpanReader({"fixture": repo})

    def read(self, **overrides):
        args = {"repo": "fixture", "commit": self.older, "path": "app.py",
                "start_line": 1, "end_line": 3, **overrides}
        return self.reader.read(args)

    def test_64_character_commits_are_read_exactly(self):
        self.assertEqual(len(self.older), 64)
        for commit in (self.older, self.head):
            with self.subTest(commit=commit):
                payload = self.read(commit=commit)
                expected = show_lines(self.repo, commit, "app.py")
                self.assertEqual([x["text"].encode() for x in payload["lines"]], expected)
                self.assertEqual(payload["commit"], commit)
                self.assertEqual(len(payload["blob"]), 64)
                self.assertTrue(payload["complete"])
        self.assertEqual(self.read(start_line=2, end_line=2)["lines"][0]["text"], "second = 2")

    def test_wrong_length_or_unknown_ids(self):
        for commit in ("0" * 40, "0" * 64):
            with self.subTest(commit=commit):
                with self.assertRaises(SpanError) as ctx:
                    self.read(commit=commit)
                self.assertEqual(ctx.exception.code, "unknown_commit")
        for commit in (self.older[:63], self.older + "0", self.older.upper()):
            with self.subTest(commit=commit):
                with self.assertRaises(SpanError) as ctx:
                    self.read(commit=commit)
                self.assertEqual(ctx.exception.code, "invalid_commit")


class HistoricalCommitsTest(SpanRepoCase):
    def test_older_commit(self):
        ok, payload = self.span("app.py", 60, 60, commit=self.older)
        self.assertEqual(payload["lines"], [{"line": 60, "text": "line 60 of v1"}])
        self.assert_identical(payload, self.older, "app.py", 60, 60)

    def test_head(self):
        head = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(head, self.head)
        ok, payload = self.span("app.py", 59, 61, commit=head)
        self.assertEqual(payload["lines"][1], {"line": 60, "text": "line 60 CHANGED in head"})
        self.assert_identical(payload, head, "app.py", 59, 61)

    def test_commit_unreachable_from_any_branch(self):
        self.assertEqual(git(self.repo, "for-each-ref", "--contains", self.dangling, "refs/heads/"), "")
        self.assertEqual(git(self.repo, "cat-file", "-t", self.dangling), "commit")
        ok, payload = self.span("app.py", 60, 60, commit=self.dangling)
        self.assertTrue(ok, payload)
        self.assertEqual(payload["lines"], [{"line": 60, "text": "line 60 from a deleted branch"}])
        self.assert_identical(payload, self.dangling, "app.py", 60, 60)

    def test_renamed_path(self):
        ok, payload = self.span("old_name.py", 1, 2, commit=self.older)
        self.assertTrue(ok, payload)
        self.assert_identical(payload, self.older, "old_name.py", 1, 2)
        self.assert_error("path_not_found", "old_name.py", 1, 2, commit=self.head)
        ok, payload = self.span("new_name.py", 1, 2, commit=self.head)
        self.assertTrue(ok, payload)
        self.assertEqual(payload["lines"][0]["text"], "def renamed():")
        self.assert_error("path_not_found", "new_name.py", 1, 2, commit=self.older)

    def test_deleted_path(self):
        ok, payload = self.span("gone.py", 1, 2, commit=self.older)
        self.assertTrue(ok, payload)
        self.assertEqual(payload["lines"][0]["text"], "def deleted():")
        self.assert_error("path_not_found", "gone.py", 1, 2, commit=self.head)
        self.assert_error("path_not_found", "gone.py", 1, 2, commit=self.dangling)


# --------------------------------------------------------------------------
# 6. Determinism
# --------------------------------------------------------------------------


class DeterminismTest(SpanRepoCase):
    def test_repeated_calls_are_byte_identical(self):
        args = {"repo": "fixture", "commit": self.older, "path": "unicode.txt", "start_line": 1, "end_line": 4}
        first = json.dumps(run_span(self.reader, args), ensure_ascii=False)
        for reader in (self.reader, SpanReader({"fixture": self.repo})):
            for _ in range(3):
                self.assertEqual(json.dumps(run_span(reader, args), ensure_ascii=False), first)

    def test_repeated_mcp_and_cli_calls_are_byte_identical(self):
        server = McpServer(os.devnull, span=self.reader)
        for args in (
            {"repo": "fixture", "commit": self.dangling, "path": "app.py", "start_line": 1, "end_line": 120},
            {"repo": "fixture", "commit": self.older, "path": "settings.py", "start_line": 1, "end_line": 1},
        ):
            message = rpc(7, "tools/call", {"name": "source_span", "arguments": args})
            first = json.dumps(server.handle(message, "2026-07-28"))
            self.assertEqual(json.dumps(server.handle(message, "2026-07-28")), first)
        cli = ["span", "--json", "--span-repo", "fixture=" + self.repo, "fixture", self.older, "crlf.txt", "1", "4"]
        first = run_cli(*cli)
        second = run_cli(*cli)
        self.assertEqual((first.returncode, first.stdout), (second.returncode, second.stdout))


# --------------------------------------------------------------------------
# 7. Documentation
# --------------------------------------------------------------------------


class DocumentationTest(unittest.TestCase):
    def setUp(self) -> None:
        def flat(name):
            with open(os.path.join(ROOT, name), encoding="utf-8") as fh:
                # Line wrapping and blockquote markers are not content.
                return " ".join(re.sub(r"(?m)^> ?", "", fh.read()).split())

        self.readme = flat("README.md")
        self.spec = flat(os.path.join("docs", "source-spans.md"))
        self.tool = next(t for t in tool_definitions(SpanReader({"a": ROOT})) if t["name"] == "source_span")

    def test_spec_documents_span(self):
        for needle in ("citegrep span", "--span-repo NAME=PATH", "source_span", "1,000 lines",
                       "256 KiB", "262,144 bytes", "start_line", "end_line", "git cat-file",
                       "git ls-tree", "git rev-parse", "GIT_NO_REPLACE_OBJECTS", "Open WebUI"):
            self.assertIn(needle, self.spec)
        for code in ERROR_CODES:
            self.assertIn("`%s`" % code, self.spec)

    def test_readme_summarizes_span_and_links_the_spec(self):
        for needle in ("--span-repo NAME=PATH", "source_span", "1,000 lines", "256 KiB",
                       "(docs/source-spans.md)"):
            self.assertIn(needle, self.readme)

    def test_readme_states_the_subprocess_boundary(self):
        for clause in (
            "Search never runs a subprocess",
            "Span retrieval runs read-only Git object commands",
            "only for repositories allowlisted with `--span-repo`",
            "only when that flag is given",
            "Warning: history can contain secrets the HEAD index never saw",
            "do not enable span retrieval for chat UIs such as Open WebUI",
        ):
            self.assertIn(clause, self.readme)

    def test_tool_description(self):
        description = self.tool["description"]
        for needle in ("repo", "commit", "path", "start_line", "end_line", str(SPAN_MAX_LINES),
                       str(SPAN_MAX_BYTES), "Read-only", "never writes", "working tree"):
            self.assertIn(needle, description)
        for code in ERROR_CODES:
            self.assertIn(code, description)
        schema = self.tool["inputSchema"]
        self.assertEqual(schema["required"], ["repo", "commit", "path", "start_line", "end_line"])
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["properties"]["repo"]["enum"], ["a"])
        self.assertEqual(schema["properties"]["commit"]["pattern"], "^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
        self.assertEqual(self.tool["annotations"]["readOnlyHint"], True)
        self.assertEqual(self.tool["annotations"]["openWorldHint"], False)


# --------------------------------------------------------------------------
# The subprocess boundary
# --------------------------------------------------------------------------


class BoundaryTest(FixtureIndexCase):
    """Search stays SQLite-only; span runs hardened Git only when enabled."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.repo = os.path.join(cls.tmp, "span-repo")
        os.makedirs(cls.repo)
        cls.commit = "0" * 40
        if git_available():
            git(cls.repo, "init", "-q")
            write(cls.repo, "app.py", APP_V1)
            git(cls.repo, "add", "app.py")
            git(cls.repo, "commit", "-qm", "v1")
            cls.commit = git(cls.repo, "rev-parse", "HEAD")

    def args(self, **change):
        return dict({"repo": "fixture", "commit": self.commit, "path": "app.py",
                     "start_line": 1, "end_line": 2}, **change)

    def test_off_by_default(self):
        server = McpServer(self.db)
        names = [t["name"] for t in server.handle(rpc(1, "tools/list"))["result"]["tools"]]
        self.assertEqual(names, ["repo_search", "repo_status"])
        self.assertNotIn("source_span", server.discover()["instructions"])
        with mock.patch("subprocess.Popen", side_effect=AssertionError("spawned")):
            resp = server.handle(rpc(2, "tools/call", {"name": "source_span", "arguments": {}}))
        self.assertTrue(resp["result"]["isError"])
        self.assertIn("[span_disabled]", resp["result"]["content"][0]["text"])
        self.assertEqual(McpServer(self.db, span=SpanReader({})).tools, server.tools)
        from citegrep.cli import build_parser

        self.assertEqual(build_parser().parse_args(["serve", "--stdio", "--db", "x"]).span_repo, [])

    def test_listed_when_enabled(self):
        server = McpServer(self.db, span=SpanReader({"b": self.repo, "a": self.repo}))
        tools = server.handle(rpc(1, "tools/list"))["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], ["repo_search", "repo_status", "source_span"])
        self.assertEqual(tools[2]["inputSchema"]["properties"]["repo"]["enum"], ["a", "b"])
        self.assertIn("source_span", server.discover()["instructions"])
        self.assertNotIn(self.repo, json.dumps(tools))  # paths never leave the server

    def test_search_and_status_never_spawn_processes(self):
        """With span enabled, repo_search, repo_status and listing run with
        every process-spawning call patched to fail."""
        server = McpServer(self.db, span=SpanReader({"fixture": self.repo}))
        blocked = PermissionError("process spawning is blocked in this test")
        patches = [mock.patch("subprocess.Popen", side_effect=blocked)] + [
            mock.patch("os." + name, side_effect=blocked)
            for name in ("system", "fork", "posix_spawn", "posix_spawnp", "execv", "execve", "popen")
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        for message in (
            rpc(1, "tools/list"),
            rpc(2, "server/discover"),
            rpc(3, "tools/call", {"name": "repo_search", "arguments": {"query": "deploy_trees_sync_ff"}}),
            rpc(4, "tools/call", {"name": "repo_status", "arguments": {}}),
        ):
            resp = server.handle(message, "2026-07-28")
            self.assertNotIn("error", resp, resp)
            self.assertFalse(resp["result"].get("isError"), resp)
        # The patch is effective: span retrieval, which does run git, fails.
        resp = server.handle(rpc(5, "tools/call", {"name": "source_span", "arguments": self.args()}))
        self.assertTrue(resp["result"]["isError"])
        self.assertIn("[git_error]", resp["result"]["content"][0]["text"])

    def test_serving_modules_do_not_load_the_git_module(self):
        code = (
            "import sys\n"
            "import citegrep.search, citegrep.mcp, citegrep.http_server, citegrep.stdio_server, citegrep.cli\n"
            "print(sorted(m for m in ('citegrep.span', 'citegrep.indexer') if m in sys.modules))\n"
        )
        out = subprocess.run([sys.executable, "-c", code], env=cli_env(), stdout=subprocess.PIPE, check=True)
        self.assertEqual(out.stdout.strip(), b"[]")
        with open(os.path.join(ROOT, "src", "citegrep", "search.py"), encoding="utf-8") as fh:
            self.assertNotIn("citegrep.span", fh.read())

    @unittest.skipUnless(git_available(), "git not installed")
    def test_git_invocations_are_hardened(self):
        calls = []
        real_run = subprocess.run

        def spy(cmd, **kwargs):
            calls.append((cmd, kwargs))
            return real_run(cmd, **kwargs)

        reader = SpanReader({"fixture": self.repo})
        with mock.patch.dict(os.environ, {"GIT_DIR": "/nonexistent", "GIT_TRACE": "1"}), \
                mock.patch("citegrep.span.subprocess.run", side_effect=spy):
            ok, payload = run_span(reader, self.args())
        self.assertTrue(ok, payload)
        verbs = []
        for cmd, kwargs in calls:
            self.assertEqual(cmd[:5], ["git", "-c", "protocol.allow=never", "-C", self.repo])
            self.assertIs(kwargs["shell"], False)
            self.assertGreater(kwargs["timeout"], 0)
            env = kwargs["env"]
            self.assertEqual(
                sorted(k for k in env if k.startswith("GIT_")),
                ["GIT_LITERAL_PATHSPECS", "GIT_NO_LAZY_FETCH", "GIT_NO_REPLACE_OBJECTS", "GIT_TERMINAL_PROMPT"],
            )
            self.assertEqual(env["GIT_NO_REPLACE_OBJECTS"], "1")
            verbs.append(cmd[5:])
        blob = payload["blob"]
        self.assertEqual(verbs, [
            CHECK_REPO_ARGS,
            ["cat-file", "--batch-check"],
            ["ls-tree", "--full-tree", "-z", "--long", self.commit, "--", "app.py"],
            ["cat-file", "blob", blob],
        ])

    def test_rejected_requests_run_no_git(self):
        reader = SpanReader({"fixture": self.repo})
        with mock.patch("citegrep.span.subprocess.run", side_effect=AssertionError("ran git")):
            for change, code in (
                (dict(repo=self.repo), "unknown_repo"),  # a path is never a repo name
                (dict(repo="/"), "unknown_repo"),
                (dict(commit="HEAD"), "invalid_commit"),
                (dict(commit="--output=/tmp/x" + "0" * 25), "invalid_commit"),
                (dict(path="../../etc/passwd"), "invalid_path"),
                (dict(start_line=3), "invalid_range"),
                (dict(end_line=5000), "span_too_large"),
                (dict(path=".env"), "excluded_path"),
            ):
                with self.subTest(code=code):
                    ok, payload = run_span(reader, self.args(**change))
                    self.assertEqual(payload["error"], code)

    def test_timeout_is_a_git_error(self):
        reader = SpanReader({"fixture": self.repo}, timeout=0.5)
        with mock.patch("citegrep.span.subprocess.run",
                        side_effect=subprocess.TimeoutExpired(["git"], 0.5)):
            ok, payload = run_span(reader, self.args())
        self.assertEqual(payload["error"], "git_error")
        self.assertIn("timed out", payload["message"])

    def test_missing_git_is_a_git_error(self):
        reader = SpanReader({"fixture": self.repo})
        with mock.patch("citegrep.span.subprocess.run", side_effect=FileNotFoundError("git")):
            ok, payload = run_span(reader, {"repo": "fixture", "commit": "0" * 40, "path": "a",
                                            "start_line": 1, "end_line": 1})
        self.assertEqual(payload["error"], "git_error")

    def test_span_repo_parsing(self):
        self.assertEqual(parse_span_repos(["x=" + self.repo]), {"x": self.repo})
        self.assertEqual(parse_span_repos(None), {})
        for specs in (["x"], ["=" + self.repo], ["x="], ["x=" + self.repo, "x=" + self.repo],
                      ["x=" + os.path.join(self.tmp, "missing")], [" x=" + self.repo]):
            with self.subTest(specs=specs):
                with self.assertRaises(ValueError):
                    parse_span_repos(specs)

    def test_cli_usage_errors(self):
        proc = run_cli("span", "--span-repo", "nope", "r", "0" * 40, "a", "1", "1")
        self.assertEqual(proc.returncode, 2)
        self.assertIn(b"NAME=PATH", proc.stderr)
        proc = run_cli("span", "r", "0" * 40, "a", "1", "1")
        self.assertEqual(proc.returncode, 2)
        self.assertIn(b"[span_disabled]", proc.stderr)
        proc = run_cli("serve", "--stdio", "--db", self.db, "--span-repo", "x=" + os.path.join(self.tmp, "no"),
                       input=b"")
        self.assertEqual(proc.returncode, 2)
        self.assertIn(b"not a directory", proc.stderr)

    def test_span_error_codes_are_documented(self):
        with self.assertRaises(AssertionError):
            SpanError("made_up", "x")
        self.assertEqual(SpanError("git_error", "x").internal, True)
        self.assertEqual(SpanError("unknown_repo", "x").internal, False)


# --------------------------------------------------------------------------
# Transports
# --------------------------------------------------------------------------


@unittest.skipUnless(git_available(), "git not installed")
class TransportTest(FixtureIndexCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.repo = os.path.join(cls.tmp, "span-repo")
        os.makedirs(cls.repo)
        git(cls.repo, "init", "-q")
        write(cls.repo, "app.py", APP_V1)
        git(cls.repo, "add", "app.py")
        git(cls.repo, "commit", "-qm", "v1")
        cls.commit = git(cls.repo, "rev-parse", "HEAD")
        cls.call = {"name": "source_span", "arguments": {
            "repo": "fixture", "commit": cls.commit, "path": "app.py", "start_line": 60, "end_line": 61}}

    def test_stdio(self):
        lines = [rpc(1, "tools/list"), rpc(2, "tools/call", self.call),
                 rpc(3, "tools/call", {"name": "repo_search", "arguments": {"query": "deploy_trees_sync_ff"}})]
        proc = subprocess.run(
            [sys.executable, "-m", "citegrep", "serve", "--stdio", "--db", self.db,
             "--span-repo", "fixture=" + self.repo],
            input=("\n".join(json.dumps(m) for m in lines) + "\n").encode(),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=cli_env(), timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(b"source_span enabled for fixture", proc.stderr)
        by_id = {m["id"]: m for m in map(json.loads, proc.stdout.decode().splitlines())}
        self.assertIn("source_span", [t["name"] for t in by_id[1]["result"]["tools"]])
        span = by_id[2]["result"]
        self.assertFalse(span["isError"], span)
        _, rows = parse_text(span["content"][0]["text"])
        self.assertEqual(rows, [(60, "line 60 of v1"), (61, "line 61 of v1")])
        self.assertFalse(by_id[3]["result"]["isError"])

    def test_http_mcp(self):
        import http.client
        import threading

        from citegrep.http_server import ServerConfig, build_openapi, make_server

        config = ServerConfig(db_path=self.db, span=SpanReader({"fixture": self.repo}))
        server = make_server("127.0.0.1", 0, config)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
        self.addCleanup(conn.close)
        conn.request("POST", "/mcp", json.dumps(rpc(1, "tools/call", self.call)), {
            "Content-Type": "application/json", "Accept": "application/json",
            "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/call", "Mcp-Name": "source_span",
        })
        body = json.loads(conn.getresponse().read())
        self.assertFalse(body["result"]["isError"], body)
        self.assertIn("   60| line 60 of v1", body["result"]["content"][0]["text"])
        # OpenAPI (Open WebUI's tool server) does not offer span retrieval.
        self.assertNotIn("span", json.dumps(build_openapi()))



class AdminFileReadTest(unittest.TestCase):
    """The file opened is checked again, so swapping it after lstat (for a
    FIFO or a longer file) cannot change what is read."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.small = os.path.join(self.dir, "small")
        with open(self.small, "w") as fh:
            fh.write("gitdir: x\n")

    def read_with_lstat_of_small(self, path):
        from unittest import mock
        from citegrep import span
        small = os.lstat(self.small)
        real = os.lstat
        with mock.patch.object(span.os, "lstat", lambda p: small if p == path else real(p)):
            return span._read_admin_file(path)

    def test_regular_file(self):
        from citegrep import span
        self.assertEqual(span._read_admin_file(self.small), "gitdir: x")

    def test_swapped_for_fifo(self):
        fifo = os.path.join(self.dir, "fifo")
        os.mkfifo(fifo)
        self.assertIsNone(self.read_with_lstat_of_small(fifo))

    def test_swapped_for_longer_file(self):
        from citegrep import span
        big = os.path.join(self.dir, "big")
        with open(big, "w") as fh:
            fh.write("x" * (span._ADMIN_FILE_MAX + 10))
        self.assertIsNone(self.read_with_lstat_of_small(big))

if __name__ == "__main__":
    unittest.main()
