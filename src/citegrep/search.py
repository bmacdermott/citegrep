"""Shared search core used identically by the CLI, HTTP ``/repo_search`` and
MCP ``tools/call``.

The serving side is read-only by construction: the database is opened with
the SQLite URI flag ``mode=ro`` (plus ``PRAGMA query_only``), every value
reaches SQL as a bound parameter, and this module imports nothing that can
spawn a process.

Ranking tiers, in order (duplicates removed, first tier wins):

1. ``symbol``  exact, ``Class.<query>`` method-name, or prefix symbol
   matches (indexed lookups on ``symbols.symbol_lower`` / ``symbol_tail``;
   Python names from ``ast``, Go/JS/TS/Nix/shell names from
   :mod:`citegrep.defs`),
2. ``content`` BM25-ranked FTS5 matches on chunk content and identifier
   terms, with tests/examples/docs/changelogs weighted by ``AUX_WEIGHT``;
   ``partial`` when only an any-word fallback matched,
3. ``trigram`` substring matches from the trigram table, used when tiers 1-2
   found nothing, or to fill up a filtered search,
4. ``path``    path-substring matches, bounded to ``PATH_MATCH_LIMIT`` files,
   so generic words such as ``src`` cannot drown out real hits.

Token budgets use ``CHARS_PER_TOKEN = 3`` (``chars/3``), which tracks the
cl100k tokenizer closely on real code.
"""

from __future__ import annotations

import fnmatch
import json
import math
import os
import re
import sqlite3
import time
from urllib.parse import quote
from typing import TYPE_CHECKING, Any, Mapping, NamedTuple

from citegrep import SCHEMA_VERSION, __version__
from citegrep.jsonio import has_surrogate

if TYPE_CHECKING:
    from citegrep.metrics import SearchMetrics

CHARS_PER_TOKEN = 3
ESTIMATOR = "chars/%d" % CHARS_PER_TOKEN
DEFAULT_LIMIT = 10
MAX_LIMIT = 50
MAX_QUERY_LEN = 512
MAX_FILTER_LEN = 512
SNIPPET_TOKENS_DEFAULT = 150
SNIPPET_TOKENS_MAX = 500
SNIPPET_HINT = ("Raise it when a result header says (partial) and the lines you need "
                "were cut off, or search for text from those lines.")
RESPONSE_TOKENS_BUDGET = 2400
PATH_MATCH_LIMIT = 20
# Tests, examples, docs, benchmarks and changelogs (``chunks.aux``) keep this
# share of their BM25 score, so source files win ties without hiding the rest.
AUX_WEIGHT = 0.5
CONTENT_PREFETCH_FACTOR = 3
CONTENT_PREFETCH_MIN = 30
# Every parameter repo_search accepts, from any transport. Anything else is
# refused (a misspelled filter would otherwise silently widen the search);
# the MCP and OpenAPI schemas are tested against this list.
SEARCH_PARAMETERS = ("query", "limit", "max_snippet_tokens", "repo", "extension", "path_glob")
FOCUS_CONTEXT_LINES = 2

_FTS_KEYWORDS = {"and", "or", "not", "near"}


class SearchError(Exception):
    """Base class; ``status`` is the HTTP status the error maps to."""

    status = 400


class ValidationError(SearchError):
    """A request parameter is missing or out of range."""


class RepositoryNotIndexedError(SearchError):
    """A requested repository is outside this snapshot."""


class InvalidQueryError(SearchError):
    """The query cannot be turned into any valid FTS5 expression."""


class IndexUnavailableError(SearchError):
    """The index database is missing, unreadable or of the wrong schema."""

    status = 500


class SearchParams:
    """Validated search parameters (a plain class: importing dataclasses
    would add measurable start-up time to every CLI query)."""

    __slots__ = ("query", "limit", "max_snippet_tokens", "repo", "extension", "path_glob")

    def __init__(
        self,
        query: str,
        limit: int = DEFAULT_LIMIT,
        max_snippet_tokens: int = SNIPPET_TOKENS_DEFAULT,
        repo: str | None = None,
        extension: str | None = None,
        path_glob: str | None = None,
    ) -> None:
        self.query = query
        self.limit = limit
        self.max_snippet_tokens = max_snippet_tokens
        self.repo = repo
        self.extension = extension
        self.path_glob = path_glob

    def __repr__(self) -> str:
        return "SearchParams(%s)" % ", ".join("%s=%r" % (k, getattr(self, k)) for k in self.__slots__)

    @property
    def has_filters(self) -> bool:
        return bool(self.repo or self.extension or self.path_glob)


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN)


def _int_param(raw: Any, name: str, default: int, maximum: int) -> int:
    if raw is None or (isinstance(raw, str) and raw.strip() == ""):
        return default
    if isinstance(raw, bool):
        raise ValidationError("%s must be an integer" % name)
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, float) and raw.is_integer():
        value = int(raw)
    elif isinstance(raw, str) and re.fullmatch(r"\s*[+-]?\d{1,9}\s*", raw):
        value = int(raw)
    else:
        raise ValidationError("%s must be an integer" % name)
    if value < 1:
        raise ValidationError("%s must be between 1 and %d (got %d)" % (name, maximum, value))
    return min(value, maximum)


def _str_param(raw: Any, name: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValidationError("%s must be a string" % name)
    if has_surrogate(raw):
        raise ValidationError("%s is not valid Unicode (unpaired surrogate)" % name)
    raw = raw.strip()
    if not raw:
        return None
    if len(raw) > MAX_FILTER_LEN:
        raise ValidationError("%s too long (max %d chars)" % (name, MAX_FILTER_LEN))
    return raw


def validate_params(raw: Mapping[str, Any]) -> SearchParams:
    """Validate untrusted parameters from any transport."""
    if not isinstance(raw, Mapping):
        raise ValidationError("parameters must be an object")
    unknown = sorted(str(k) for k in raw if k not in SEARCH_PARAMETERS)
    if unknown:
        raise ValidationError("unknown parameter(s): %s (accepted: %s)"
                              % (", ".join(unknown), ", ".join(SEARCH_PARAMETERS)))
    query = raw.get("query")
    if isinstance(query, (int, float)) and not isinstance(query, bool):
        query = str(query)
    if not isinstance(query, str) or not query.strip():
        raise ValidationError("missing required parameter: query")
    if has_surrogate(query):
        raise ValidationError("query is not valid Unicode (unpaired surrogate)")
    query = query.strip()
    if len(query) > MAX_QUERY_LEN:
        raise ValidationError("query too long (max %d chars)" % MAX_QUERY_LEN)
    extension = _str_param(raw.get("extension"), "extension")
    if extension is not None:
        extension = extension.lstrip(".").lower() or None
    return SearchParams(
        query=query,
        limit=_int_param(raw.get("limit"), "limit", DEFAULT_LIMIT, MAX_LIMIT),
        max_snippet_tokens=_int_param(
            raw.get("max_snippet_tokens"),
            "max_snippet_tokens",
            SNIPPET_TOKENS_DEFAULT,
            SNIPPET_TOKENS_MAX,
        ),
        repo=_str_param(raw.get("repo"), "repo"),
        extension=extension,
        path_glob=_str_param(raw.get("path_glob"), "path_glob"),
    )


# --------------------------------------------------------------------------
# Read-only database access
# --------------------------------------------------------------------------


def readonly_uri(db_path: str) -> str:
    """``file:`` URI with ``mode=ro``; the path is percent-encoded so names
    containing ``?``, ``#`` or ``%`` cannot inject URI parameters."""
    return "file:%s?mode=ro" % quote(os.path.abspath(db_path))


def _glob(pattern: str, path: str) -> int:
    return 1 if fnmatch.fnmatchcase(path, pattern) else 0


def open_readonly(db_path: str) -> sqlite3.Connection:
    """Open the index strictly read-only and check its schema version."""
    if not os.path.isfile(db_path):
        raise IndexUnavailableError("index database not found; run `citegrep index` first")
    try:
        conn = sqlite3.connect(readonly_uri(db_path), uri=True, check_same_thread=False)
        conn.execute("PRAGMA query_only = ON")
        row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    except sqlite3.Error as exc:
        raise IndexUnavailableError("index database unreadable: %s" % exc) from exc
    if row is None or row[0] != str(SCHEMA_VERSION):
        conn.close()
        raise IndexUnavailableError(
            "index schema %s is not supported (expected %d); rebuild with `citegrep index --force`"
            % (row[0] if row else "unknown", SCHEMA_VERSION)
        )
    conn.create_function("citegrep_glob", 2, _glob, deterministic=True)
    return conn


# Tool descriptions name at most this many indexed repositories, so a large
# index cannot bloat every client's context; repo_status lists them all.
REPO_LIST_MAX = 20
_REPO_NAME_MAX = 100
_CONTROL = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]")  # same set as header_safe


def indexed_repo_names(db_path: str) -> list[str]:
    """Names of the indexed repositories, in index order; [] if the index
    cannot be read (a missing index is reported elsewhere)."""
    try:
        conn = open_readonly(db_path)
        try:
            repos = read_meta(conn).get("repos")
        finally:
            conn.close()
    except (SearchError, sqlite3.Error, OSError, ValueError):
        return []
    if not isinstance(repos, list):
        return []
    return [r["name"] for r in repos if isinstance(r, dict) and isinstance(r.get("name"), str)]


def describe_repos(names: list[str]) -> str:
    """One sentence naming the indexed repositories for tool descriptions,
    capped at REPO_LIST_MAX names; "" when there are none."""
    clean = [_CONTROL.sub(" ", n)[:_REPO_NAME_MAX] for n in names]
    if not clean:
        return ""
    text = ", ".join(clean[:REPO_LIST_MAX])
    if len(clean) > REPO_LIST_MAX:
        text += ", and %d more (repo_status lists them all)" % (len(clean) - REPO_LIST_MAX)
    return " Indexed repositories: %s." % text


def read_meta(conn: sqlite3.Connection) -> dict:
    meta = {}
    for key, value in conn.execute("SELECT key, value FROM meta"):
        if key in ("repos", "settings"):
            try:
                value = json.loads(value)
            except ValueError:
                pass
        meta[key] = value
    return meta


# --------------------------------------------------------------------------
# Query building
# --------------------------------------------------------------------------


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _filters(params: SearchParams, repo_col: str, path_col: str) -> tuple[str, list]:
    clauses, args = [], []
    if params.repo:
        clauses.append("%s = ?" % repo_col)
        args.append(params.repo)
    if params.extension:
        clauses.append("lower(%s) LIKE ? ESCAPE '\\'" % path_col)
        args.append("%." + _like_escape(params.extension))
    if params.path_glob:
        clauses.append("citegrep_glob(?, %s)" % path_col)
        args.append(params.path_glob)
    return "".join(" AND " + c for c in clauses), args


MATCH_COLUMNS = "{content terms}"


def fts_query_forms(query: str) -> list[str]:
    """The three FTS5 forms tried in order, each scoped to the ``content``
    and ``terms`` columns so repo/path/branch/commit metadata never produce
    matches. ``content`` is the verbatim chunk text; ``terms`` holds the word
    parts of its compound identifiers (``BasicAuth`` -> ``basic auth``), so
    multi-word queries reach CamelCase and snake_case names.

    1. the raw query (FTS5 syntax: phrases, OR, NOT, prefix ``*``),
    2. one quoted phrase, for dotted/colon tokens like ``RepoIndex.query``,
    3. ``"t1" AND "t2"`` over ``[A-Za-z0-9_]+`` runs, minus bare operators.
    """
    forms = [
        "%s : (%s)" % (MATCH_COLUMNS, query),
        '%s : ("%s")' % (MATCH_COLUMNS, query.replace('"', '""')),
    ]
    tokens = [t for t in re.findall(r"[A-Za-z0-9_]+", query) if t.lower() not in _FTS_KEYWORDS]
    if tokens:
        forms.append("%s : (%s)" % (MATCH_COLUMNS, " AND ".join('"%s"' % t for t in tokens)))
    return forms


def _meta_term(query: str) -> str:
    """The query as a literal for symbol/path matching: surrounding quotes
    and a trailing prefix ``*`` removed, lower-cased."""
    term = query.strip()
    if len(term) >= 2 and term[0] == term[-1] == '"':
        term = term[1:-1]
    return term.rstrip("*").strip().lower()


def _focus_terms(query: str) -> list[str]:
    terms = [
        t.lower()
        for t in re.findall(r"\w[\w.\-]*\w|\w", query)
        if t.lower() not in _FTS_KEYWORDS
    ]
    return sorted(set(terms), key=len, reverse=True)


_CHUNK_COLS = (
    "c.id, c.repo, c.path, f.branch, f.revision, f.content, "
    "c.kind, c.symbol, c.start_line, c.end_line, c.bytes"
)


def _row_to_hit(row: tuple, match: str, score: float | None = None) -> dict:
    return {
        "id": row[0],
        "repo": row[1],
        "path": row[2],
        "branch": row[3],
        "commit": row[4],
        "content": row[5],
        "kind": row[6],
        "symbol": row[7],
        "start_line": row[8],
        "end_line": row[9],
        "bytes": row[10],
        "match": match,
        "score": score,
    }


# Upper bound for an index range scan over every string that starts with a
# prefix: U+10FFFF sorts after every other code point in SQLite's BINARY
# (UTF-8 byte order) collation.
_PREFIX_END = "\U0010ffff"


def _symbol_hits(conn, params: SearchParams, term: str) -> list[dict]:
    """Exact, method-name and prefix symbol matches, in that order.

    Each step is one indexed lookup on ``symbols.symbol_lower`` or
    ``symbols.symbol_tail`` (equality or a ``>= / <`` range), so the cost
    grows with the number of matching names, not the size of the index.
    Within a step, source files come before tests, examples and docs.
    The hit carries the matched name and its line (``focus_line``), so a
    window that defines several names is cited by the one that matched.
    """
    fsql, fargs = _filters(params, "c.repo", "c.path")
    base = (
        "SELECT %s, s.symbol, s.line FROM symbols AS s "
        "JOIN chunks AS c ON c.id = s.chunk_id JOIN fts AS f ON f.rowid = c.id "
        "WHERE %%s%s ORDER BY c.aux, length(s.symbol), c.repo, c.path, s.line LIMIT ?"
    ) % (_CHUNK_COLS, fsql)
    steps = [("s.symbol_lower = ?", [term])]
    if "." not in term:
        steps.append(("s.symbol_tail = ?", [term]))
    steps.append(("s.symbol_lower >= ? AND s.symbol_lower < ?", [term, term + _PREFIX_END]))
    hits: list[dict] = []
    seen: set[int] = set()
    for where, args in steps:
        for row in conn.execute(base % where, [*args, *fargs, params.limit]):
            if row[0] not in seen:
                seen.add(row[0])
                hit = _row_to_hit(row, "symbol")
                hit["symbol"] = row[11]
                hit["focus_line"] = row[12]
                hits.append(hit)
        if len(hits) >= params.limit:
            break
    return hits[: params.limit]


def _plain_words(query: str) -> list[str] | None:
    """The query's words when it is plain text (words joined by spaces or
    ``. - : /``, no FTS5 operators, quotes or prefixes), else ``None``."""
    if not re.fullmatch(r"[\w\s.\-:/]+", query):
        return None
    words = re.findall(r"[A-Za-z0-9_]+", query)
    if not words or any(w.lower() in _FTS_KEYWORDS for w in words):
        return None
    return words


def _content_hits(conn, params: SearchParams, limit: int, strategies: list[str] | None = None) -> list[dict]:
    """BM25 matches on ``{content terms}``, re-ranked so tests, examples,
    docs and changelogs (``chunks.aux``) score ``AUX_WEIGHT`` times their
    BM25 score. Fallbacks for plain-text queries that match nothing:

    * a dotted or punctuated name (``Command.AddCommand``) is retried as its
      words ANDed, since many languages never write it in that form;
    * several words are retried as any-of (OR), marked ``match: "partial"``,
      so one word missing from the code no longer means zero results.
    """
    fsql, fargs = _filters(params, "repo", "path")
    sql = (
        "SELECT h.rowid, h.repo, h.path, h.branch, h.revision, h.content, "
        "c.kind, c.symbol, c.start_line, c.end_line, c.bytes, h.rank, c.aux "
        "FROM (SELECT rowid, repo, path, branch, revision, content, rank FROM fts "
        "WHERE fts MATCH ?%s ORDER BY rank LIMIT ?) AS h "
        "JOIN chunks AS c ON c.id = h.rowid ORDER BY h.rank"
    ) % fsql
    fetch = max(limit * CONTENT_PREFETCH_FACTOR, CONTENT_PREFETCH_MIN)
    words = _plain_words(params.query)
    forms = [(form, "content") for form in fts_query_forms(params.query)]
    if words and len(words) > 1:
        forms.append(
            ("%s : (%s)" % (MATCH_COLUMNS, " OR ".join('"%s"' % w for w in words)), "partial")
        )
    valid = False
    for i, (form, match) in enumerate(forms):
        if match == "partial" and len(words or []) < 2:
            continue
        if strategies is not None:
            strategy = "fts5_retry" if i else "fts5"
            strategies.append("fts5_partial" if match == "partial" else strategy)
        try:
            rows = conn.execute(sql, [form, *fargs, fetch]).fetchall()
        except sqlite3.OperationalError:
            continue
        valid = True
        if rows or not words:
            break
    if not valid:
        raise InvalidQueryError(
            "invalid query %r: not valid FTS5 syntax and no searchable terms after cleanup"
            % params.query
        )
    if not rows:
        return []
    scored = [(-r[11] * (AUX_WEIGHT if r[12] else 1.0), r) for r in rows]
    scored.sort(key=lambda pair: -pair[0])
    return [_row_to_hit(r, match, round(score, 4)) for score, r in scored[:limit]]


def _trigram_hits(conn, params: SearchParams, term: str, limit: int) -> list[dict]:
    phrase = '"%s"' % term.replace('"', '""')
    # The repo/extension/path filters apply inside the ranked query, before
    # its LIMIT (v0.2.3 filtered the top 500 matches afterwards, which could
    # drop the only match in scope when many out-of-scope chunks ranked higher).
    fsql, fargs = _filters(params, "c.repo", "c.path")
    sql = (
        "SELECT %s FROM fts_symbols AS t JOIN chunks AS c ON c.id = t.rowid "
        "JOIN fts AS f ON f.rowid = c.id WHERE fts_symbols MATCH ?%s ORDER BY t.rank LIMIT ?"
    ) % (_CHUNK_COLS, fsql)
    try:
        rows = conn.execute(sql, [phrase, *fargs, limit]).fetchall()
    except sqlite3.OperationalError:
        return []
    return [_row_to_hit(r, "trigram") for r in rows]


def _path_hits(conn, params: SearchParams, term: str) -> list[dict]:
    fsql, fargs = _filters(params, "repo", "path")
    sql = (
        "SELECT %s FROM chunks AS c JOIN fts AS f ON f.rowid = c.id "
        "WHERE c.id IN (SELECT min(id) FROM chunks "
        "WHERE lower(path) LIKE ? ESCAPE '\\'%s "
        "GROUP BY repo, path ORDER BY length(path), path LIMIT ?) "
        "ORDER BY length(c.path), c.path, c.repo"
    ) % (_CHUNK_COLS, fsql)
    rows = conn.execute(sql, ["%" + _like_escape(term) + "%", *fargs, PATH_MATCH_LIMIT]).fetchall()
    return [_row_to_hit(r, "path") for r in rows]


# --------------------------------------------------------------------------
# Snippets and budgets
# --------------------------------------------------------------------------


# A line of a snippet is either a source line, ``"%5d| " % n`` followed by the
# complete text of source line n, or this marker, which stands for one or more
# omitted lines. Source lines always carry the number prefix, so no source line
# (not even one whose text is "…") renders as the bare marker.
SNIPPET_MARKER = "…"


def numbered_line(number: int, text: str) -> str:
    """One source line of a snippet or span: ``%5d| `` and the line's full text."""
    return "%5d| %s" % (number, text)


class Snippet(NamedTuple):
    text: str
    truncated: bool
    # 1-based, inclusive line numbers of the source lines in ``text``; None
    # when the budget left room for no whole line.
    shown: tuple[int, int] | None


def _render(lines: list[str], start_line: int, begin: int, max_chars: int) -> Snippet:
    """Whole lines from index ``begin`` while they fit in ``max_chars``. A
    line that does not fit is never shown in part: it and everything after it
    are replaced by one marker line, as is a skipped head (``begin > 0``)."""
    n = len(lines)
    out = [SNIPPET_MARKER] if begin > 0 else []
    used = len(SNIPPET_MARKER) if begin > 0 else 0
    tail_reserve = len(SNIPPET_MARKER) + 1
    i = begin
    while i < n:
        line = numbered_line(start_line + i, lines[i])
        cost = len(line) + (1 if out else 0)
        if used + cost + (tail_reserve if i + 1 < n else 0) > max_chars:
            break
        out.append(line)
        used += cost
        i += 1
    if i == begin:
        return Snippet(SNIPPET_MARKER, True, None)
    if i < n:
        out.append(SNIPPET_MARKER)
    return Snippet("\n".join(out), begin > 0 or i < n, (start_line + begin, start_line + i - 1))


def _render_focused(lines: list[str], start_line: int, focus: int, floor: int, max_chars: int) -> Snippet:
    """Start up to ``FOCUS_CONTEXT_LINES`` above line index ``focus``, but drop
    context lines that would keep the focus line itself out of the budget."""
    attempts = [
        _render(lines, start_line, begin, max_chars)
        for begin in range(max(floor, focus - FOCUS_CONTEXT_LINES), focus + 1)
    ]
    for snip in attempts:
        if snip.shown is not None and snip.shown[1] >= start_line + focus:
            return snip
    return attempts[0]


def render_snippet(
    content: str,
    start_line: int,
    max_chars: int,
    focus_terms: list[str] | None = None,
    focus_line: int | None = None,
) -> Snippet:
    """Line-numbered snippet of at most ``max_chars`` characters, cut at whole
    lines only. Each source line is ``%5d| text`` with its full text; omitted
    lines are marked by a line that is exactly ``…`` (``SNIPPET_MARKER``).
    When the first line mentioning a focus term (or the ``focus_line``
    definition) would be cut off, the snippet starts just above that line
    instead, with a leading marker for the skipped head. If not even the first
    line to show fits, the snippet is the marker alone and ``shown`` is None."""
    lines = content.split("\n")
    if focus_line is not None and focus_line > start_line:
        # Start at the definition (with a little context above it for doc
        # comments) instead of the top of the window that contains it.
        focus = min(focus_line - start_line, len(lines) - 1)
        if focus - FOCUS_CONTEXT_LINES > 0:
            return _render_focused(lines, start_line, focus, 1, max_chars)
    snip = _render(lines, start_line, 0, max_chars)
    if snip.truncated and focus_terms:
        focus = next(
            (i for i, line in enumerate(lines) if any(t in line.lower() for t in focus_terms)),
            None,
        )
        shown_until = snip.shown[1] - start_line + 1 if snip.shown else 0
        if focus is not None and focus > 0 and focus >= shown_until:
            snip = _render_focused(lines, start_line, focus, 1, max_chars)
    return snip


def numbered_snippet(
    content: str,
    start_line: int,
    max_chars: int,
    focus_terms: list[str] | None = None,
    focus_line: int | None = None,
) -> tuple[str, bool]:
    """``(text, truncated)`` of :func:`render_snippet`."""
    snip = render_snippet(content, start_line, max_chars, focus_terms, focus_line)
    return snip.text, snip.truncated


_HEADER_UNSAFE = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]")


def header_safe(value: str) -> str:
    """Metadata as shown in a text header: control and line-separator
    characters escaped (\\n, \\x1b, ...), so a file or symbol name cannot
    start a new header or a fake numbered line. JSON keeps the raw value."""
    return _HEADER_UNSAFE.sub(lambda m: m.group().encode("unicode_escape").decode("ascii"), value)


def citation_header(hit: Mapping[str, Any]) -> str:
    """Chunk coordinates and, for search results, the displayed range,
    with the full commit ID, so a text citation can be passed straight to
    source_span."""
    what = hit["kind"] + (" " + hit["symbol"] if hit.get("symbol") else "")
    header = "== %s:%s:%d-%d | %s | %s@%s | %s" % (
        header_safe(hit["repo"]),
        header_safe(hit["path"]),
        hit["start_line"],
        hit["end_line"],
        header_safe(what),
        header_safe(hit["branch"]),
        hit["commit"],
        hit["match"],
    )
    if "shown" in hit:
        shown = hit["shown"]
        header += " | shown " + ("%d-%d" % tuple(shown) if shown else "none")
        if hit["snippet_truncated"]:
            header += " (partial)"
    if hit.get("lossy"):
        header += " | lossy: contains U+FFFD, which may stand for bytes that are not valid UTF-8"
    return header + " =="


# --------------------------------------------------------------------------
# Search
# --------------------------------------------------------------------------


def search(conn: sqlite3.Connection, params: SearchParams, observation: dict | None = None) -> dict:
    """Run the ranked search on an open read-only connection."""
    if not re.search(r"\w", params.query):
        raise InvalidQueryError("query %r has no searchable terms" % params.query)
    meta = read_meta(conn)
    strategies = None
    if observation is not None:
        observation["repos"] = meta.get("repos")
        observation["index_built_at"] = meta.get("built_at")
        strategies = observation["search_strategies"]
    # Check the same snapshot as the search, including repos with zero chunks.
    if params.repo:
        repos = meta.get("repos")
        if not isinstance(repos, list) or any(
            not isinstance(repo, dict) or not isinstance(repo.get("name"), str) or not repo["name"]
            for repo in repos
        ):
            raise IndexUnavailableError("repository metadata unavailable")
        if not any(r["name"] == params.repo for r in repos):
            raise RepositoryNotIndexedError("repository_not_indexed: requested repository unavailable in this index")
    term = _meta_term(params.query)
    single_token = bool(term) and not re.search(r"\s", term)

    hits: list[dict] = []
    seen: set[int] = set()

    def take(batch: list[dict]) -> None:
        for hit in batch:
            if hit["id"] not in seen:
                seen.add(hit["id"])
                hits.append(hit)

    if single_token and len(term) >= 2:
        if strategies is not None:
            strategies.append("symbol")
        take(_symbol_hits(conn, params, term))
    take(_content_hits(conn, params, params.limit + len(hits), strategies))
    primary = len(hits)
    trigram_ok = single_token and len(term) >= 3
    if trigram_ok and (primary == 0 or (params.has_filters and primary < params.limit)):
        if strategies is not None:
            strategies.append("trigram")
        take(_trigram_hits(conn, params, term, params.limit))
    if single_token and len(term) >= 2 and len(hits) < params.limit:
        if strategies is not None:
            strategies.append("path")
        take(_path_hits(conn, params, term))

    focus = _focus_terms(params.query)
    if term and term not in focus:
        focus.append(term)
    max_chars = params.max_snippet_tokens * CHARS_PER_TOKEN
    results = []
    response_tokens = 0
    truncated = False
    for hit in hits[: params.limit]:
        snip = render_snippet(
            hit["content"],
            hit["start_line"],
            max_chars,
            None if hit["match"] == "symbol" else focus,
            hit.get("focus_line"),
        )
        lossy = "\ufffd" in snip.text
        evidence = dict(hit, lossy=lossy, shown=snip.shown, snippet_truncated=snip.truncated)
        cost = estimate_tokens(citation_header(evidence) + "\n" + snip.text + "\n")
        if response_tokens + cost > RESPONSE_TOKENS_BUDGET:
            truncated = True
            break
        response_tokens += cost
        results.append(
            {
                "repo": hit["repo"],
                "path": hit["path"],
                "branch": hit["branch"],
                "commit": hit["commit"],
                "kind": hit["kind"],
                "symbol": hit["symbol"],
                "start_line": hit["start_line"],
                "end_line": hit["end_line"],
                "match": hit["match"],
                "score": hit["score"],
                "snippet": snip.text,
                "snippet_truncated": snip.truncated,
                "shown": list(snip.shown) if snip.shown else None,
                # The shown text differs from the file's bytes: it contains
                # U+FFFD, which may stand for bytes that are not valid UTF-8.
                "lossy": lossy,
                "tokens": estimate_tokens(snip.text),
                "bytes": hit["bytes"],
            }
        )

    if observation is not None:
        observation["result_limit_truncated"] = len(hits) > params.limit

    return {
        "query": params.query,
        "limit": params.limit,
        "max_snippet_tokens": params.max_snippet_tokens,
        "filters": {
            "repo": params.repo,
            "extension": params.extension,
            "path_glob": params.path_glob,
        },
        "index": {
            "schema_version": int(meta.get("schema_version", SCHEMA_VERSION)),
            "built_at": meta.get("built_at"),
        },
        "total": len(results),
        "truncated": truncated,
        # As many results as the limit allows were returned, so more matches
        # may exist. Distinct from truncated (the token budget ran out).
        "limit_reached": len(results) == params.limit,
        "budget": {
            "per_result_tokens": params.max_snippet_tokens,
            "per_result_max_tokens": SNIPPET_TOKENS_MAX,
            "response_tokens": response_tokens,
            "response_tokens_budget": RESPONSE_TOKENS_BUDGET,
            "chars_per_token": CHARS_PER_TOKEN,
            "estimator": ESTIMATOR,
        },
        "results": results,
    }


def run_search(
    db_path: str,
    raw_params: Mapping[str, Any],
    *,
    metrics: SearchMetrics | None = None,
    transport: str = "cli",
    client_info: object = None,
    session_id: str | None = None,
) -> tuple[int, dict]:
    """Validate, search and map errors to an HTTP-style status code."""
    observation = {"search_strategies": []} if metrics is not None else None
    started = time.perf_counter() if metrics is not None else None
    code, payload, error = 500, {}, "internal_error"
    params = None
    try:
        params = validate_params(raw_params)
        conn = open_readonly(db_path)
        try:
            results = search(conn, params, observation)
        finally:
            conn.close()
        code, payload, error = 200, results, None
    except SearchError as exc:
        code, payload, error = exc.status, {"error": str(exc)}, type(exc).__name__
    except sqlite3.Error as exc:
        payload, error = {"error": "index read failed: %s" % exc}, "sqlite_error"
    finally:
        if metrics is not None:
            from citegrep.metrics import request_fields

            result_count = payload.get("total")
            metrics.write(db_path, {
                "request": request_fields(raw_params, params),
                "index_built_at": observation.get("index_built_at"),
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
                "transport": transport,
                "session_id": session_id,
                "search_strategies": observation["search_strategies"],
                "result_count": result_count,
                "estimated_returned_tokens": payload.get("budget", {}).get("response_tokens"),
                "token_estimator": ESTIMATOR,
                "response_budget_truncated": payload.get("truncated"),
                "result_limit_truncated": observation.get("result_limit_truncated"),
                "snippet_truncated": (
                    any(hit["snippet_truncated"] for hit in payload["results"]) if code == 200 else None
                ),
                "zero_results": result_count == 0 if code == 200 else None,
                "status_code": code,
                "error": error,
            }, observation.get("repos"), client_info)
    return code, payload


# --------------------------------------------------------------------------
# Status
# --------------------------------------------------------------------------

_PUBLIC_STATUS_KEYS = ("status", "ok", "ran_at", "built_at", "fail_count", "reason")


def read_status_file(status_path: str | None) -> dict | None:
    """The indexer's last-run summary, reduced to non-sensitive fields."""
    if not status_path:
        return None
    try:
        with open(status_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"error": "status file unreadable"}
    if not isinstance(data, dict):
        return {"error": "status file malformed"}
    return {k: data[k] for k in _PUBLIC_STATUS_KEYS if k in data}


def index_status(db_path: str, status_path: str | None = None) -> dict:
    conn = open_readonly(db_path)
    try:
        meta = read_meta(conn)
        chunk_count = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
    finally:
        conn.close()
    repos = meta.get("repos") if isinstance(meta.get("repos"), list) else []
    return {
        "service": "citegrep",
        "version": __version__,
        "schema_version": int(meta.get("schema_version", 0)),
        "built_with": meta.get("citegrep_version"),
        "built_at": meta.get("built_at"),
        "chunk_count": chunk_count,
        "file_count": int(meta.get("file_count", 0)),
        "total_bytes": int(meta.get("total_bytes", 0)),
        "repos": repos,
        "estimator": ESTIMATOR,
        "last_run": read_status_file(status_path),
    }


# --------------------------------------------------------------------------
# Text formatting (CLI and MCP)
# --------------------------------------------------------------------------


def format_results(payload: Mapping[str, Any]) -> str:
    results = payload.get("results") or []
    filters = payload.get("filters") or {}
    if not results:
        if payload.get("truncated"):
            return "repo_search: response budget reached before any result could be displayed"
        return ("repo_search %s: no matches in indexed evidence (repo=%s, extension=%s, path_glob=%s)"
                " — absence from source is unverified") % (
            json.dumps(payload.get("query"), ensure_ascii=False),
            header_safe(filters.get("repo") or "-"),
            header_safe(filters.get("extension") or "-"),
            header_safe(filters.get("path_glob") or "-"),
        )
    budget = payload.get("budget") or {}
    lines = [
        "repo_search %s: %d result(s), ~%d tokens (%s estimate, budget %d), index built %s"
        % (
            json.dumps(payload.get("query"), ensure_ascii=False),
            len(results),
            budget.get("response_tokens", 0),
            ESTIMATOR,
            RESPONSE_TOKENS_BUDGET,
            (payload.get("index") or {}).get("built_at") or "unknown",
        )
    ]
    for result in results:
        lines.append("")
        lines.append(citation_header(result))
        lines.append(result["snippet"])
    if payload.get("truncated"):
        lines.append("")
        lines.append(
            "[truncated: the %d-token response budget was reached; narrow the query "
            "or add repo/extension/path_glob filters]" % RESPONSE_TOKENS_BUDGET
        )
    elif payload.get("limit_reached"):
        lines.append("")
        lines.append(
            "[limit reached: %d result(s) returned and more matches may exist; raise limit "
            "or narrow the query]" % len(results)
        )
    return "\n".join(lines)


def format_error(code: int, payload: Mapping[str, Any]) -> str:
    return "repo_search error (%d): %s" % (code, payload.get("error", "unknown error"))
