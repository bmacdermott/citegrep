"""Whole-line snippet contract (issue #5): a snippet line is either a complete,
numbered source line or the bare omission marker, never part of a line; each
result reports the exact range of lines it shows."""

import os
import random
import re
import shutil
import tempfile
import unittest

from _support import build, write

from citegrep.search import (
    CHARS_PER_TOKEN,
    SNIPPET_MARKER,
    SNIPPET_TOKENS_MAX,
    numbered_snippet,
    render_snippet,
    run_search,
)

NUMBERED = re.compile(r"^ *(\d+)\| ")

# Line lengths straddling the default (450 chars) and other budget edges.
LENGTHS = (0, 1, 79, 80, 81, 449, 450, 451, 703, 2000)
SPECIAL_LINES = (
    "…",  # source line that is only the marker character
    "value = compute(x) …",  # source line ending in the marker character
    "line with CRLF ending\r",  # CRLF content, split on "\n" only
    "héllo — naïve ✓ 日本語 🙂",  # non-ASCII
    "\tindented with a tab",
    "   12| looks like a numbered line",
)


def _corpus() -> list[tuple[str, int]]:
    """(content, start_line) pairs from a fixed seed, plus hand-made cases."""
    rng = random.Random(20261205)
    corpus = []
    for _ in range(14):
        lines = []
        for _ in range(rng.randint(1, 14)):
            if rng.random() < 0.25:
                lines.append(rng.choice(SPECIAL_LINES))
            else:
                n = rng.choice(LENGTHS)
                lines.append("".join(rng.choice("abc xyz_()=…") for _ in range(n)))
        corpus.append(("\n".join(lines), rng.choice((1, 9, 99, 99999))))
    every_edge = [x for pair in zip(SPECIAL_LINES, ("q" * n for n in LENGTHS)) for x in pair]
    every_edge += ["q" * n for n in LENGTHS[len(SPECIAL_LINES):]]
    corpus += [
        ("\n".join(every_edge), 7),
        ("A" * 600 + "TAIL\nnext line", 201),
        ("ends with ellipsis …\nx", 1),
        ("\n".join(["pad %d" % k for k in range(8)]
                   + ["guard = " + "G" * 600 + "TAIL", "x", "def target():", "after"]), 1),
        ("", 1),
        ("…", 1),
        ("…\n…\n…", 50),
    ]
    return corpus


CORPUS = _corpus()


class SnippetContractMixin:
    def assertContract(self, snip, content, start_line, max_chars):
        lines = content.split("\n")
        last = start_line + len(lines) - 1
        out = snip.text.split("\n")
        self.assertLessEqual(len(snip.text), max_chars)
        numbers = []
        for line in out:
            if line == SNIPPET_MARKER:
                continue
            m = NUMBERED.match(line)
            self.assertIsNotNone(m, "neither a source line nor the marker: %r" % line)
            n = int(m.group(1))
            # The whole source line, byte for byte: never a part of it.
            self.assertEqual(line, "%5d| " % n + lines[n - start_line])
            numbers.append(n)
        for a, b in zip(out, out[1:]):
            self.assertFalse(a == b == SNIPPET_MARKER, "adjacent markers")
        if snip.shown is None:
            self.assertEqual(snip.text, SNIPPET_MARKER)
            self.assertTrue(snip.truncated)
            return
        first, end = snip.shown
        self.assertEqual(numbers, list(range(first, end + 1)))
        self.assertEqual(out[0] == SNIPPET_MARKER, first > start_line)
        self.assertEqual(out[-1] == SNIPPET_MARKER, end < last)
        self.assertEqual(snip.truncated, (first, end) != (start_line, last))


class SeededCorpusTest(SnippetContractMixin, unittest.TestCase):
    """Every corpus entry at every budget from 1 to 500 tokens, with and
    without focus_line / focus_terms."""

    def test_corpus_every_budget(self):
        for idx, (content, start_line) in enumerate(CORPUS):
            n = len(content.split("\n"))
            variants = [
                ("plain", {}),
                ("focus_line", {"focus_line": start_line + n - 1}),
                ("focus_line_mid", {"focus_line": start_line + n // 2}),
                ("focus_terms", {"focus_terms": ["target", "…", "xyz"]}),
            ]
            for tokens in range(1, SNIPPET_TOKENS_MAX + 1):
                max_chars = tokens * CHARS_PER_TOKEN
                for name, kwargs in variants:
                    with self.subTest(entry=idx, tokens=tokens, variant=name):
                        snip = render_snippet(content, start_line, max_chars, **kwargs)
                        self.assertContract(snip, content, start_line, max_chars)
                        again = render_snippet(content, start_line, max_chars, **kwargs)
                        self.assertEqual(snip, again)  # deterministic

    def test_corpus_has_its_edge_cases(self):
        lengths = {len(line) for content, _ in CORPUS for line in content.split("\n")}
        self.assertTrue(set(LENGTHS) <= lengths, set(LENGTHS) - lengths)
        text = "\n".join(content for content, _ in CORPUS)
        for line in SPECIAL_LINES:
            self.assertIn(line, text)


class RegressionTest(SnippetContractMixin, unittest.TestCase):
    """The reproductions from issue #5 and the cases it lists."""

    def test_a_first_line_longer_than_budget(self):
        content = "A" * 600 + "TAIL\nnext line"
        snip = render_snippet(content, 201, 450)
        self.assertEqual(snip, (SNIPPET_MARKER, True, None))
        self.assertNotIn("A", snip.text)
        self.assertEqual(numbered_snippet(content, 201, 450), (SNIPPET_MARKER, True))

    def test_b_source_line_ending_in_marker_character(self):
        content = "ends with ellipsis …\nx"
        self.assertEqual(render_snippet(content, 1, 1000), ("    1| ends with ellipsis …\n    2| x", False, (1, 2)))
        # Cut after it: the marker is a separate, unnumbered line.
        snip = render_snippet(content + "\n" + "y" * 100, 1, 40)
        self.assertEqual(snip, ("    1| ends with ellipsis …\n    2| x\n…", True, (1, 2)))
        self.assertContract(snip, content + "\n" + "y" * 100, 1, 40)

    def test_source_line_that_is_only_the_marker_character(self):
        content = "a\n…\n" + "b" * 50
        snip = render_snippet(content, 1, 30)
        self.assertEqual(snip, ("    1| a\n    2| …\n…", True, (1, 2)))
        self.assertNotEqual("    2| …", SNIPPET_MARKER)

    def test_c_overlong_context_line_above_focus(self):
        lines = ["pad %d" % k for k in range(8)] + ["guard = " + "G" * 600 + "TAIL", "x", "def target():", "after"]
        content = "\n".join(lines)
        expected = ("…\n   10| x\n   11| def target():\n   12| after", True, (10, 12))
        for kwargs in ({"focus_line": 11}, {"focus_terms": ["target"]}):
            with self.subTest(**kwargs):
                snip = render_snippet(content, 1, 300, **kwargs)
                self.assertEqual(snip, expected)  # the focus line is kept; the guard is not cut
                self.assertContract(snip, content, 1, 300)

    def test_overlong_line_at_focus_position(self):
        lines = ["pad %d" % k for k in range(10)] + ["def target(): " + "C" * 600, "after"]
        content = "\n".join(lines)
        for kwargs in ({"focus_line": 11}, {"focus_terms": ["target"]}):
            with self.subTest(**kwargs):
                snip = render_snippet(content, 1, 300, **kwargs)
                self.assertEqual(snip, ("…\n    9| pad 8\n   10| pad 9\n…", True, (9, 10)))
                self.assertNotIn("C", snip.text)
                self.assertContract(snip, content, 1, 300)

    def test_overlong_line_at_focus_at_top_of_window(self):
        content = "def target(): " + "C" * 600 + "\nafter"
        for kwargs in ({"focus_line": 1}, {"focus_terms": ["target"]}):
            with self.subTest(**kwargs):
                self.assertEqual(render_snippet(content, 1, 300, **kwargs), (SNIPPET_MARKER, True, None))

    def test_smallest_budget_stays_within_budget(self):
        snip = render_snippet("abcdef\nghi", 1, 1 * CHARS_PER_TOKEN)
        self.assertEqual(snip, (SNIPPET_MARKER, True, None))
        self.assertLessEqual(len(snip.text), CHARS_PER_TOKEN)


class ShownRangeJsonTest(unittest.TestCase):
    """`shown` in search results: present on every result, consistent with the
    snippet text, inside the cited window, and null when nothing fits."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="citegrep-snippets-")
        repo = os.path.join(cls.tmp, "repo")
        write(repo, "long_first.txt", "shownword " + "L" * 2000 + "TAIL\nsecond line shownword\n")
        write(repo, "short.txt", "".join("shownword line %d\n" % n for n in range(1, 31)))
        write(repo, "many.txt", "".join("shownword %d %s\n" % (n, "m" * 60) for n in range(1, 61)))
        cls.db = os.path.join(cls.tmp, "index.db")
        assert build(repo, cls.db)[0] == 0

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def hits(self, **params):
        code, payload = run_search(self.db, dict({"query": "shownword", "limit": 20}, **params))
        self.assertEqual(code, 200, payload)
        return {hit["path"]: hit for hit in payload["results"]}, payload

    def test_shown_matches_snippet_text(self):
        for tokens in (1, 5, 50, 150, 500):
            hits, _ = self.hits(max_snippet_tokens=tokens)
            self.assertEqual(set(hits), {"long_first.txt", "short.txt", "many.txt"})
            for path, hit in hits.items():
                with self.subTest(tokens=tokens, path=path):
                    self.assertIn("shown", hit)
                    numbers = [int(m.group(1)) for m in map(NUMBERED.match, hit["snippet"].split("\n")) if m]
                    if hit["shown"] is None:
                        self.assertEqual(hit["snippet"], SNIPPET_MARKER)
                        self.assertTrue(hit["snippet_truncated"])
                    else:
                        first, end = hit["shown"]
                        self.assertEqual(numbers, list(range(first, end + 1)))
                        self.assertLessEqual(hit["start_line"], first)
                        self.assertLessEqual(end, hit["end_line"])

    def test_overlong_first_line_reports_nothing_shown(self):
        hits, _ = self.hits()
        hit = hits["long_first.txt"]
        self.assertEqual((hit["snippet"], hit["shown"], hit["snippet_truncated"]), (SNIPPET_MARKER, None, True))
        self.assertNotIn("TAIL", hit["snippet"])

    def test_complete_window(self):
        hits, _ = self.hits(max_snippet_tokens=500)
        hit = hits["short.txt"]
        self.assertFalse(hit["snippet_truncated"])
        self.assertEqual(hit["shown"], [hit["start_line"], hit["end_line"]])


if __name__ == "__main__":
    unittest.main()
