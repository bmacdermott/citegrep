"""Chunker scenarios: Python AST extraction, no dropped files, no class/method
duplication, SyntaxError degradation, and 50/10 window boundaries."""

import ast
import sqlite3
import unittest

from _support import TempDirTestCase, build, write

from citegrep.chunker import MAX_CHUNK_LINES, chunk_file, chunk_python, split_lines
from citegrep.search import run_search


def spans(chunks):
    return [(c.kind, c.symbol, c.start_line, c.end_line) for c in chunks]


AST_SOURCE = '''import os


def top(a):
    return a


async def fetch(url):
    return url


@decorator
class Widget(Base):
    """Doc."""
    size = 3

    def render(self):
        return self.size

    @property
    def area(self):
        return 9
'''


class PythonAstExtractionTest(unittest.TestCase):
    """Scenario 1: function / async function / class / Class.method with exact
    1-based line ranges."""

    def test_s01_exact_kinds_symbols_and_lines(self):
        chunks = chunk_file("pkg/widget.py", AST_SOURCE)
        self.assertEqual(
            spans(chunks),
            [
                ("module", "", 1, 1),
                ("function", "top", 4, 5),
                ("async function", "fetch", 8, 9),
                ("class", "Widget", 12, 15),
                ("method", "Widget.render", 17, 18),
                ("method", "Widget.area", 20, 22),
            ],
        )
        lines = split_lines(AST_SOURCE)
        for chunk in chunks:
            self.assertEqual(chunk.content, "\n".join(lines[chunk.start_line - 1 : chunk.end_line]))

    def test_s01_crlf_and_cr_line_endings_count_like_python(self):
        source = AST_SOURCE.replace("\n", "\r\n")
        self.assertEqual(spans(chunk_file("a.py", source)), spans(chunk_file("a.py", AST_SOURCE)))

    def test_s01_long_function_is_capped_and_overflow_stays_indexed(self):
        body = "".join("    x%d = %d\n" % (i, i) for i in range(260))
        source = "def huge():\n" + body
        chunks = chunk_file("big.py", source)
        head = chunks[0]
        self.assertEqual((head.kind, head.symbol, head.start_line), ("function", "huge", 1))
        self.assertEqual(head.end_line, MAX_CHUNK_LINES)
        covered = set()
        for chunk in chunks:
            covered.update(range(chunk.start_line, chunk.end_line + 1))
        self.assertEqual(covered, set(range(1, 262)))


class NoDroppedPythonFilesTest(TempDirTestCase):
    """Scenario 2: .py files with zero def/class are indexed, not dropped."""

    def test_s02_constants_only_module_is_chunked(self):
        source = "import os\nfrom pathlib import Path\n\nDATABASE_TIMEOUT = 30\nDEBUG = False\n"
        chunks = chunk_file("settings.py", source)
        self.assertEqual(spans(chunks), [("module", "", 1, 5)])

    def test_s02_constants_only_module_is_searchable(self):
        repo = self.path("repo")
        write(repo, "app/settings.py", "import os\n\nDATABASE_TIMEOUT = 30\nDEBUG = False\n")
        write(repo, "app/__init__.py", "from .settings import DATABASE_TIMEOUT\n")
        db = self.path("index.db")
        code, summary = build(repo, db)
        self.assertEqual(code, 0, summary)
        self.assertEqual(summary["files"], 2)
        code, payload = run_search(db, {"query": "DATABASE_TIMEOUT"})
        self.assertEqual(code, 200)
        paths = {(r["path"], r["kind"]) for r in payload["results"]}
        self.assertIn(("app/settings.py", "module"), paths)
        self.assertIn(("app/__init__.py", "module"), paths)

    def test_s02_module_lines_between_definitions_are_kept(self):
        source = "A = 1\n\n\ndef f():\n    return A\n\n\nB = f()\n\nif __name__ == '__main__':\n    print(B)\n"
        chunks = chunk_file("m.py", source)
        self.assertEqual(
            spans(chunks),
            [("module", "", 1, 1), ("function", "f", 4, 5), ("module", "", 8, 11)],
        )


def _three_method_class() -> str:
    lines = ["class Service:", '    """Service docs."""', "    retries = 3", "    timeout = 10", ""]
    for name in ("alpha", "beta", "gamma"):
        lines.append("    def %s(self):" % name)
        for i in range(79):
            lines.append("        v%d = %d  # %s" % (i, i, name))
        lines.append("        return '%s-end'" % name)
        lines.append("")
    return "\n".join(lines[:-1]) + "\n"


class NoClassMethodDuplicationTest(unittest.TestCase):
    """Scenario 3: a 3-method class spanning 250 lines; the class chunk stops
    before method 1 and every method is intact."""

    def test_s03_class_header_then_intact_methods(self):
        source = _three_method_class()
        total = len(split_lines(source))
        self.assertGreaterEqual(total, 250)
        chunks = chunk_file("service.py", source)
        tree = ast.parse(source)
        methods = [n for n in tree.body[0].body if isinstance(n, ast.FunctionDef)]

        klass = [c for c in chunks if c.kind == "class"]
        self.assertEqual(len(klass), 1)
        self.assertEqual((klass[0].start_line, klass[0].end_line), (1, 4))
        self.assertLess(klass[0].end_line, methods[0].lineno)
        self.assertNotIn("def alpha", klass[0].content)

        method_chunks = [c for c in chunks if c.kind == "method"]
        self.assertEqual([c.symbol for c in method_chunks], ["Service.alpha", "Service.beta", "Service.gamma"])
        for chunk, node in zip(method_chunks, methods):
            self.assertEqual((chunk.start_line, chunk.end_line), (node.lineno, node.end_lineno))
        self.assertTrue(method_chunks[2].content.endswith("return 'gamma-end'"))

        seen = {}
        for chunk in chunks:
            for line in range(chunk.start_line, chunk.end_line + 1):
                self.assertNotIn(line, seen, "line %d indexed twice" % line)
                seen[line] = chunk
        self.assertEqual(len(chunks), 4)

    def test_s03_class_attributes_after_methods_are_not_lost(self):
        source = "class A:\n    x = 1\n\n    def f(self):\n        pass\n\n    y = 2\n"
        self.assertEqual(
            spans(chunk_file("a.py", source)),
            [("class", "A", 1, 2), ("method", "A.f", 4, 5), ("class", "A", 7, 7)],
        )


class SyntaxErrorDegradationTest(TempDirTestCase):
    """Scenario 4: broken Python degrades to 50/10 windows; the build succeeds."""

    BROKEN = "def ok():\n    return 1\n\ndef broken(:\n" + "".join("line_%d = %d\n" % (i, i) for i in range(116))

    def test_s04_windows_on_syntax_error(self):
        self.assertIsNone(chunk_python(self.BROKEN))
        chunks = chunk_file("broken.py", self.BROKEN)
        self.assertEqual(
            spans(chunks),
            [("window", "", 1, 50), ("window", "", 41, 90), ("window", "", 81, 120)],
        )

    def test_s04_build_does_not_fail(self):
        repo = self.path("repo")
        write(repo, "broken.py", self.BROKEN)
        write(repo, "good.py", "def fine():\n    return 2\n")
        db = self.path("index.db")
        code, summary = build(repo, db)
        self.assertEqual(code, 0, summary)
        conn = sqlite3.connect(db)
        kinds = dict(conn.execute("SELECT path, group_concat(DISTINCT kind) FROM chunks GROUP BY path"))
        conn.close()
        self.assertEqual(kinds, {"broken.py": "window", "good.py": "function"})


class WindowBoundaryTest(unittest.TestCase):
    """Scenario 5: 120-line .sh / .nix files -> 1-50, 41-90, 81-120."""

    def test_s05_windows_overlap_by_exactly_ten(self):
        text = "".join("echo line %d\n" % i for i in range(1, 121))
        for name in ("deploy.sh", "module.nix"):
            with self.subTest(name=name):
                chunks = chunk_file(name, text)
                self.assertEqual(
                    spans(chunks),
                    [("window", "", 1, 50), ("window", "", 41, 90), ("window", "", 81, 120)],
                )
                for prev, nxt in zip(chunks, chunks[1:]):
                    self.assertEqual(prev.end_line - nxt.start_line + 1, 10)
                self.assertTrue(chunks[0].content.startswith("echo line 1\n"))
                self.assertTrue(chunks[-1].content.endswith("echo line 120"))

    def test_s05_short_file_is_one_window(self):
        self.assertEqual(spans(chunk_file("a.sh", "a\nb\nc\n")), [("window", "", 1, 3)])


if __name__ == "__main__":
    unittest.main()
