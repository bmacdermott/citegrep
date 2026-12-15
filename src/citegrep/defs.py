"""Definition names for non-Python files, and the source/auxiliary path split.

Both feed **ranking only**. Chunk boundaries for non-Python files are still
the fixed 50/10 windows from :mod:`citegrep.chunker`; nothing here decides
which lines a snippet covers or what line numbers it carries. A wrong guess
costs ranking quality, never a wrong or missing line:

* a missed definition behaves as if this module did not exist,
* a false one (a signature inside an unusual string or a commented-out
  block the heuristics do not catch) only lifts that window in the ranking.

Patterns are anchored at the start of a line (after indentation). Comment
lines are skipped, and lines inside multi-line strings are skipped where the
language makes that cheap to track: Go raw strings and JS/TS template
literals (backticks), and Nix indented strings (``''``).
"""

from __future__ import annotations

import re

from citegrep.chunker import split_lines

# --------------------------------------------------------------------------
# Language patterns
# --------------------------------------------------------------------------

_GO = (
    # func (r *Recv) Name(  /  func (r Recv[T]) Name[
    (re.compile(r"func\s+\(\s*\w+\s+\*?(\w+)(?:\[[^\]]*\])?\s*\)\s*(\w+)\s*[\[(]"), "{0}.{1}"),
    (re.compile(r"func\s+(\w+)\s*[\[(]"), "{0}"),
    (re.compile(r"type\s+(\w+)\s"), "{0}"),
)

_JS = (
    (re.compile(r"(?:export\s++(?:default\s++)?)?(?:async\s++)?function\s*+\*?\s*+(\w+)\s*+\("), "{0}"),
    (re.compile(r"(?:export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+(\w+)"), "{0}"),
    (re.compile(r"(?:module\.)?exports\.(\w+)\s*="), "{0}"),
    (re.compile(r"(\w+)\.prototype\.(\w+)\s*="), "{0}.{1}"),
    (re.compile(r"(\w+)\.(\w+)\s*=\s*(?:async\s+)?function\b"), "{0}.{1}"),
    (
        re.compile(
            r"(?:export\s+)?(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s+)?"
            r"(?:function\b|\([^)]*\)\s*(?::\s*[^=]+)?=>|\w+\s*=>)"
        ),
        "{0}",
    ),
    (re.compile(r"(?:export\s+)?(?:interface|type|enum)\s+(\w+)\b"), "{0}"),
)

_NIX = (
    # options.foo.bar = lib.mkOption {   /   keyFile = mkOption {
    (re.compile(r"([A-Za-z_][\w.\-]*)\s*=\s*(?:lib\.)?mk(?:Option|EnableOption|PackageOption)\b"), "{0}"),
    # name = { a, b }: ...   /   name = arg: ...
    (re.compile(r"([A-Za-z_][\w\-]*)\s*=\s*(?:\{[^}]*\}|[A-Za-z_][\w\-]*)\s*:(?!\S*//)"), "{0}"),
)

_SH = (
    # Possessive quantifiers (*+, ++): a long run of spaces or word
    # characters that does not end in a definition fails in linear time.
    # The greedy forms backtracked cubically (a 1,600-character line took
    # over four seconds).
    (re.compile(r"function\s++([A-Za-z_][\w\-]*+)\s*+(?:\(\s*+\))?\s*+\{?\s*+$"), "{0}"),
    (re.compile(r"([A-Za-z_][\w\-]*+)\s*+\(\s*+\)\s*+\{?\s*+$"), "{0}"),
)

_LANGS = {
    "go": (_GO, ("//",), "`"),
    "js": (_JS, ("//", "/*", "*"), "`"),
    "nix": (_NIX, ("#",), "''"),
    "sh": (_SH, ("#",), None),
}

_EXT_LANG = {
    ".go": "go",
    ".js": "js", ".mjs": "js", ".cjs": "js", ".jsx": "js",
    ".ts": "js", ".tsx": "js", ".mts": "js", ".cts": "js",
    ".nix": "nix",
    ".sh": "sh", ".bash": "sh", ".zsh": "sh",
}

_SHEBANG_SH = re.compile(r"#!.*\b(?:ba|z|k|da)?sh\b")
_JS_KEYWORDS = {"if", "for", "while", "switch", "catch", "return", "function"}


def language_for(path: str, text: str) -> str | None:
    name = path.rsplit("/", 1)[-1]
    dot = name.rfind(".")
    if dot > 0:
        lang = _EXT_LANG.get(name[dot:].lower())
        if lang:
            return lang
    if text.startswith("#!") and _SHEBANG_SH.match(text.split("\n", 1)[0]):
        return "sh"
    return None


def find_definitions(path: str, text: str) -> list[tuple[int, str]]:
    """``(line, name)`` for each definition found, 1-based line numbers, in
    file order. Empty for unsupported languages (and for Python, whose
    symbols come from :mod:`ast` in the chunker)."""
    lang = language_for(path, text)
    if lang is None:
        return []
    patterns, comments, fence = _LANGS[lang]
    out: list[tuple[int, str]] = []
    in_string = False
    for number, raw in enumerate(split_lines(text), 1):
        if number == 1:
            raw = raw.removeprefix("\ufeff")  # a byte-order mark is not code
        line = raw.strip()
        toggles = raw.count(fence) % 2 == 1 if fence else False
        if in_string:
            if toggles:
                in_string = False
            continue
        if toggles:
            in_string = True  # the opening line itself may still define something
        if not line or line.startswith(comments):
            continue
        for pattern, fmt in patterns:
            m = pattern.match(line)
            if m:
                name = fmt.format(*m.groups())
                if lang == "js" and name in _JS_KEYWORDS:
                    break
                out.append((number, name))
                break
    return out


# --------------------------------------------------------------------------
# Source vs. auxiliary paths
# --------------------------------------------------------------------------

_AUX_DIRS = {
    "test", "tests", "__tests__", "testing", "testdata", "spec", "specs",
    "example", "examples", "demo", "demos", "sample", "samples",
    "doc", "docs", "documentation",
    "benchmark", "benchmarks", "bench", "fixtures",
}
_AUX_NAME = re.compile(
    r"(?:^test_.*\.py$|_test\.(?:py|go)$|\.(?:test|spec)\.[cm]?[jt]sx?$|^conftest\.py$"
    r"|\.(?:md|rst|adoc|txt)$|^(?:changelog|history|news|changes)(?:\.|$))",
    re.IGNORECASE,
)


def is_auxiliary(path: str) -> bool:
    """True for tests, examples, docs, benchmarks and changelogs: files that
    mention names a lot without defining them. Used to rank them below source
    files, never to exclude them."""
    parts = path.lower().split("/")
    if any(part in _AUX_DIRS for part in parts[:-1]):
        return True
    return bool(_AUX_NAME.search(parts[-1]))
