"""Split a file into bounded, line-addressed chunks.

* Python (``.py``/``.pyi``) is parsed with :mod:`ast`:

  - top-level ``def`` / ``async def``  -> one ``function`` / ``async function``
    chunk (capped at ``MAX_CHUNK_LINES``; any overflow is windowed),
  - ``class``                          -> one ``class`` chunk covering the
    header, bases, docstring and attributes up to the first method, plus one
    ``method`` chunk per direct method (``symbol = "Class.method"``). Class
    body lines after the first method that are not inside a method (late
    attributes, nested classes) become extra ``class`` chunks, so nothing is
    indexed twice and nothing is dropped,
  - every other top-level line (imports, constants, wiring, ``__main__``
    blocks) -> ``module`` chunks, windowed at 50/10 when long.

  A file that does not parse falls back to plain 50/10 windows.

* Everything else is cut into deterministic 50-line windows with a 10-line
  overlap (``window`` chunks).

Line numbers are 1-based and count ``\\n``, ``\\r\\n`` and ``\\r`` as line
breaks, exactly like Python's own tokenizer and most editors.
"""

from __future__ import annotations

import ast
import re
import warnings
from dataclasses import dataclass

WIN_SIZE = 50
WIN_OVERLAP = 10
MAX_CHUNK_LINES = 200
PYTHON_SUFFIXES = (".py", ".pyi")

_LINE_BREAK = re.compile(r"\r\n|\r|\n")


@dataclass(frozen=True)
class Chunk:
    kind: str  # function | async function | class | method | module | window
    symbol: str  # "" when the chunk has no symbol
    start_line: int  # 1-based, inclusive
    end_line: int  # 1-based, inclusive
    content: str

    @property
    def bytes(self) -> int:
        return len(self.content.encode("utf-8"))


def split_lines(text: str) -> list[str]:
    lines = _LINE_BREAK.split(text)
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def window_ranges(first: int, last: int) -> list[tuple[int, int]]:
    """50-line windows with a 10-line overlap covering ``first..last``."""
    ranges = []
    start = first
    while start <= last:
        end = min(start + WIN_SIZE - 1, last)
        ranges.append((start, end))
        if end >= last:
            break
        start += WIN_SIZE - WIN_OVERLAP
    return ranges


class _Builder:
    def __init__(self, lines: list[str]) -> None:
        self.lines = lines
        self.chunks: list[Chunk] = []

    def emit(self, kind: str, symbol: str, start: int, end: int) -> None:
        content = "\n".join(self.lines[start - 1 : end])
        self.chunks.append(Chunk(kind, symbol, start, end, content))

    def emit_windows(self, kind: str, symbol: str, first: int, last: int) -> None:
        for start, end in window_ranges(first, last):
            self.emit(kind, symbol, start, end)

    def emit_definition(self, kind: str, symbol: str, start: int, end: int) -> None:
        """One chunk per definition, capped at MAX_CHUNK_LINES; lines past the
        cap stay searchable as plain windows."""
        head_end = min(end, start + MAX_CHUNK_LINES - 1)
        self.emit(kind, symbol, start, head_end)
        if head_end < end:
            self.emit_windows("window", "", head_end + 1, end)

    def emit_segments(self, kind: str, symbol: str, line_numbers: list[int]) -> None:
        """Group line numbers into contiguous runs, trim blank edges, and emit
        each run (windowed when longer than WIN_SIZE)."""
        for first, last in _runs(line_numbers):
            first, last = self.trim(first, last)
            if first > last:
                continue
            if last - first + 1 <= WIN_SIZE:
                self.emit(kind, symbol, first, last)
            else:
                self.emit_windows(kind, symbol, first, last)

    def trim(self, first: int, last: int) -> tuple[int, int]:
        while first <= last and not self.lines[first - 1].strip():
            first += 1
        while last >= first and not self.lines[last - 1].strip():
            last -= 1
        return first, last


def _runs(numbers: list[int]) -> list[tuple[int, int]]:
    runs: list[tuple[int, int]] = []
    for n in sorted(numbers):
        if runs and n == runs[-1][1] + 1:
            runs[-1] = (runs[-1][0], n)
        else:
            runs.append((n, n))
    return runs


def _span(node: ast.AST) -> tuple[int, int]:
    """Line span of a definition including its decorators."""
    start = node.lineno
    for decorator in getattr(node, "decorator_list", ()):
        start = min(start, decorator.lineno)
    end = node.end_lineno or node.lineno
    return start, end


_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)


def chunk_python(text: str) -> list[Chunk] | None:
    """AST chunks for Python source, or ``None`` if it does not parse."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None

    lines = split_lines(text)
    n = len(lines)
    b = _Builder(lines)
    covered = [False] * (n + 2)

    def cover(start: int, end: int) -> None:
        for i in range(start, min(end, n) + 1):
            covered[i] = True

    for node in tree.body:
        if isinstance(node, _DEFS):
            start, end = _span(node)
            end = min(end, n)
            kind = "async function" if isinstance(node, ast.AsyncFunctionDef) else "function"
            b.emit_definition(kind, node.name, start, end)
            cover(start, end)
        elif isinstance(node, ast.ClassDef):
            start, end = _span(node)
            end = min(end, n)
            cover(start, end)
            methods = [child for child in node.body if isinstance(child, _DEFS)]
            class_covered = set()
            if methods:
                header_end = _span(methods[0])[0] - 1
            else:
                header_end = end
            # The header starts at the class (or decorator) line and stops at
            # the last non-blank line before the first method.
            _, head_last = b.trim(start, header_end)
            head_last = max(head_last, start)
            b.emit_definition("class", node.name, start, head_last)
            class_covered.update(range(start, header_end + 1))
            for method in methods:
                m_start, m_end = _span(method)
                m_end = min(m_end, n)
                b.emit_definition("method", "%s.%s" % (node.name, method.name), m_start, m_end)
                class_covered.update(range(m_start, m_end + 1))
            leftovers = [i for i in range(start, end + 1) if i not in class_covered]
            b.emit_segments("class", node.name, leftovers)

    module_lines = [i for i in range(1, n + 1) if not covered[i]]
    b.emit_segments("module", "", module_lines)
    return sorted(b.chunks, key=lambda c: (c.start_line, c.end_line))


def chunk_windows(text: str) -> list[Chunk]:
    lines = split_lines(text)
    b = _Builder(lines)
    if lines:
        b.emit_windows("window", "", 1, len(lines))
    return b.chunks


def is_python(path: str) -> bool:
    return path.lower().endswith(PYTHON_SUFFIXES)


def chunk_file(path: str, text: str) -> list[Chunk]:
    """Chunk one file. Never raises for odd input; never returns chunks that
    duplicate each other's lines except for the documented 10-line window
    overlap."""
    if is_python(path):
        chunks = chunk_python(text)
        if chunks is not None:
            return chunks
    return chunk_windows(text)
