#!/usr/bin/env python3
"""Reproducible citegrep vs. ripgrep / git grep benchmark.

Measures, for each local repository you point it at:

1. Index cost: cold ``citegrep index`` wall-clock time, resulting .db size,
   and raw size of the indexed tree.
2. Query latency (p50 / p95 over ``--runs`` runs per query) for the citegrep
   search core (in-process), the ``citegrep query`` CLI (subprocess, includes
   interpreter start-up), ``rg`` and ``git grep``.
3. Context efficiency and hit quality over a fixed query set: output size in
   tokens (chars/3, plus cl100k via ``tiktoken`` if it happens to be
   installed) and whether the canonical definition is in the top 5 hits for
   ``rg``, ``rg -C 5`` and citegrep.

It prints a Markdown report (and writes it with ``--out``), including the
queries where rg wins. Nothing is downloaded: clone the repositories
yourself at the ref named in the query file, e.g.::

    git clone --depth 1 --branch 0.28.1 https://github.com/encode/httpx /tmp/bench/httpx
    python benchmarks/compare_grep.py --repo /tmp/bench/httpx \\
        --queries benchmarks/queries/httpx.json --out bench-results/httpx.md

Query files are JSON::

    {"repo": "httpx", "ref": "0.28.1", "queries": [
      {"category": "symbol",     # symbol | dotted | concept
       "query": "HTTPTransport", # what citegrep is asked
       "rg_pattern": "class HTTPTransport",  # optional: what an agent would rg for
       "expect": {"path": "httpx/_transports/default.py",
                  "contains": "class HTTPTransport"}}]}

``expect.contains`` is located in ``expect.path`` on disk to find the
canonical definition line; a hit is a result whose line (rg) or line range
(citegrep) includes it.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
if os.path.isdir(SRC) and SRC not in sys.path:
    sys.path.insert(0, SRC)

from citegrep import __version__  # noqa: E402
from citegrep.indexer import build_index, make_specs  # noqa: E402
from citegrep.search import CHARS_PER_TOKEN, format_results, run_search  # noqa: E402

TOP_K = 5

try:  # optional, never required
    import tiktoken  # type: ignore

    _ENC = tiktoken.get_encoding("cl100k_base")
except Exception:  # noqa: BLE001
    _ENC = None


def tokens_est(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN)


def tokens_real(text: str) -> int | None:
    return len(_ENC.encode(text)) if _ENC is not None else None


def percentile(samples: list[float], pct: float) -> float:
    ordered = sorted(samples)
    if not ordered:
        return float("nan")
    k = (len(ordered) - 1) * pct / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


def _cli_env() -> dict:
    env = dict(os.environ)
    if os.path.isdir(SRC):
        env["PYTHONPATH"] = SRC + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


CLI_ENV = _cli_env()


def run(cmd: list[str], cwd: str | None = None) -> tuple[float, str]:
    started = time.perf_counter()
    proc = subprocess.run(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=CLI_ENV)
    elapsed = (time.perf_counter() - started) * 1000
    return elapsed, proc.stdout.decode("utf-8", "replace")


def tree_size(repo: str) -> tuple[int, int]:
    """(bytes, files) of the tree citegrep indexes (HEAD for Git repos)."""
    if os.path.exists(os.path.join(repo, ".git")):
        out = subprocess.run(
            ["git", "-C", repo, "ls-tree", "-r", "-l", "HEAD"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
        ).stdout.decode("utf-8", "replace")
        total = files = 0
        for line in out.splitlines():
            parts = line.split(None, 4)
            if len(parts) >= 4 and parts[1] == "blob" and parts[3].isdigit():
                total += int(parts[3])
                files += 1
        return total, files
    total = files = 0
    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for name in filenames:
            path = os.path.join(dirpath, name)
            if not os.path.islink(path):
                total += os.path.getsize(path)
                files += 1
    return total, files


def head_commit(repo: str) -> str:
    proc = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, check=False)
    return proc.stdout.decode().strip() or "untracked"


def expected_lines(repo: str, expect: dict, git_mode: bool | None = None) -> list[int]:
    """Every line number containing ``expect["contains"]`` in
    ``expect["path"]``, counted as Git counts lines (split on ``\\n`` only).
    In Git mode (decided once per run by the caller; detected here when not
    given) the committed blob in ``HEAD`` is read, which is what citegrep
    indexes: a path that is not a file in ``HEAD`` is an unavailable label,
    and any other Git failure stops the run. Otherwise the file on disk."""
    path = expect["path"]
    if git_mode is None:
        git_mode = os.path.exists(os.path.join(repo, ".git"))
    if git_mode:
        # Literal pathspecs and a NUL-separated listing: ':note', '*star' or
        # a name of spaces is that file, not pathspec magic or blank output.
        env = dict(os.environ, GIT_LITERAL_PATHSPECS="1")
        listed = subprocess.run(["git", "-C", repo, "ls-tree", "-z", "--full-tree", "HEAD", "--", path],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, check=False)
        if listed.returncode != 0:
            raise SystemExit("git ls-tree failed in %s: %s" % (repo, listed.stderr.decode(errors="replace")))
        entries = [e.split(b"\t", 1) for e in listed.stdout.split(b"\0") if e]
        is_file = any(len(e) == 2 and e[1] == path.encode() and e[0].split()[1] == b"blob" for e in entries)
        if not is_file:
            return []
        data = subprocess.run(["git", "-C", repo, "show", "HEAD:%s" % path],
                              stdout=subprocess.PIPE, check=True).stdout
    else:
        try:
            with open(os.path.join(repo, *path.split("/")), "rb") as fh:
                data = fh.read()
        except FileNotFoundError:
            return []
    needle = expect["contains"].encode("utf-8")
    return [n for n, line in enumerate(data.split(b"\n"), 1) if needle in line]


def expected_line(repo: str, expect: dict) -> int | None:
    """The first line containing the expected text (see expected_lines)."""
    lines = expected_lines(repo, expect)
    return lines[0] if lines else None


def window_hit(results: list[dict], path: str, target: int, k: int = 5) -> bool:
    """The target line is inside a top-k result's chunk (start_line..end_line).
    This measures whether retrieval found the right place; the snippet may
    still not show the line (see visible_hit)."""
    return any(r["path"] == path and r["start_line"] <= target <= r["end_line"] for r in results[:k])


def visible_hit(results: list[dict], path: str, target: int, k: int = 5) -> bool:
    """The target line is among the lines a top-k snippet actually shows
    (its ``shown`` range). A result whose snippet shows no whole line
    (``shown`` is null) shows nothing, so it never counts."""
    return any(
        r["path"] == path and r.get("shown") and r["shown"][0] <= target <= r["shown"][1]
        for r in results[:k]
    )


def rg_matches(output: str) -> list[tuple[str, int]]:
    """Parse ``path:line:text`` match lines (context lines use ``-``)."""
    hits = []
    for line in output.splitlines():
        parts = line.split(":", 2)
        if len(parts) == 3 and parts[1].isdigit():
            hits.append((parts[0].removeprefix("./"), int(parts[1])))
    return hits


def bench_repo(repo: str, query_file: str, runs: int, work: str) -> str:
    with open(query_file, encoding="utf-8") as fh:
        qspec = json.load(fh)
    queries = qspec["queries"]
    name = os.path.basename(os.path.abspath(repo))
    rg = shutil.which("rg")
    is_git = os.path.exists(os.path.join(repo, ".git"))
    db = os.path.join(work, name + ".db")

    # 1. index cost (cold, forced)
    started = time.perf_counter()
    code, summary = build_index(make_specs([repo]), db, force=True, log=lambda _m: None)
    index_s = time.perf_counter() - started
    if code != 0:
        raise SystemExit("indexing %s failed: %s" % (repo, summary.get("errors")))
    db_bytes = os.path.getsize(db)
    raw_bytes, raw_files = tree_size(repo)

    # 2. latency
    lat: dict[str, list[float]] = {"citegrep core": [], "citegrep CLI": []}
    if rg:
        lat["rg"] = []
    if is_git:
        lat["git grep"] = []
    env_cli = [sys.executable, "-m", "citegrep", "query"]
    for q in queries:
        pattern = q.get("rg_pattern", q["query"])
        for _ in range(runs):
            t0 = time.perf_counter()
            run_search(db, {"query": q["query"]})
            lat["citegrep core"].append((time.perf_counter() - t0) * 1000)
            ms, _ = run(env_cli + [q["query"], "--db", db])
            lat["citegrep CLI"].append(ms)
            if rg:
                lat["rg"].append(run([rg, "-n", "--no-heading", "--color", "never", "-F", pattern, "."], cwd=repo)[0])
            if is_git:
                lat["git grep"].append(run(["git", "-C", repo, "grep", "-n", "-F", pattern])[0])

    # 3. context efficiency & hit quality
    rows = []
    ambiguous: list[tuple[str, str, list[int]]] = []
    for i, q in enumerate(queries, 1):
        pattern = q.get("rg_pattern", q["query"])
        candidates = expected_lines(repo, q["expect"], is_git)
        target = candidates[0] if candidates else None
        if len(candidates) > 1:
            ambiguous.append((q["query"], q["expect"]["path"], candidates))
        row = {"n": i, "category": q["category"], "query": q["query"], "pattern": pattern, "target": target}
        if rg:
            out = run([rg, "-n", "--no-heading", "--color", "never", "--sort", "path", "-F", pattern, "."], cwd=repo)[1]
            out_c5 = run([rg, "-n", "--no-heading", "--color", "never", "--sort", "path", "-C", "5", "-F", pattern,
                             "."], cwd=repo)[1]
            top = rg_matches(out)[:TOP_K]
            row["rg_hit"] = target is not None and (q["expect"]["path"], target) in top
            row["rg_tok"] = tokens_est(out)
            row["rg_c5_tok"] = tokens_est(out_c5)
            row["rg_tok_real"] = tokens_real(out)
            row["rg_c5_tok_real"] = tokens_real(out_c5)
        code, payload = run_search(db, {"query": q["query"]})
        text = format_results(payload) if code == 200 else json.dumps(payload)
        results = payload.get("results", []) if code == 200 else []
        row["cg_hit"] = target is not None and window_hit(results, q["expect"]["path"], target, TOP_K)
        row["cg_visible"] = target is not None and visible_hit(results, q["expect"]["path"], target, TOP_K)
        row["cg_tok"] = tokens_est(text)
        row["cg_tok_real"] = tokens_real(text)
        rows.append(row)

    # report
    def tok(est, real):
        return "%d" % est if real is None else "%d (%d)" % (est, real)

    def yes(flag):
        return "yes" if flag else "no"

    out = []
    out.append("## %s @ %s" % (qspec.get("repo", name), head_commit(repo)[:12]))
    out.append("")
    out.append("| Index cost | Value |")
    out.append("|---|---|")
    out.append("| Cold index time | %.2f s |" % index_s)
    out.append("| Index DB size | %.2f MiB |" % (db_bytes / 1048576))
    out.append("| Raw tree size | %.2f MiB (%d files) |" % (raw_bytes / 1048576, raw_files))
    out.append("| Files indexed / chunks | %d / %d |" % (summary["files"], summary["chunks"]))
    out.append("")
    out.append("| Query latency (ms, %d queries x %d runs) | p50 | p95 |" % (len(queries), runs))
    out.append("|---|---|---|")
    for tool, samples in lat.items():
        out.append("| %s | %.1f | %.1f |" % (tool, percentile(samples, 50), percentile(samples, 95)))
    out.append("")
    unit = "tokens: chars/3" + (" (cl100k)" if _ENC is not None else "")
    # "citegrep top-5" counts the target inside a returned chunk (window);
    # "citegrep visible" counts it only when the snippet shows that line.
    # rg prints its matching line, so its hits are always visible.
    header = ("| # | Category | Query | rg pattern | rg top-5 | rg %s | rg -C 5 %s | citegrep top-5 "
              "| citegrep visible | citegrep %s |")
    out.append(header % (unit, unit, unit))
    out.append("|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        if r["target"] is None:
            out.append("| %d | %s | `%s` | `%s` | n/a | | | n/a | n/a | expectation not found in tree |"
                       % (r["n"], r["category"], r["query"], r["pattern"]))
            continue
        out.append(
            "| %d | %s | `%s` | `%s` | %s | %s | %s | %s | %s | %s |"
            % (
                r["n"], r["category"], r["query"], r["pattern"],
                yes(r.get("rg_hit")) if rg else "n/a",
                tok(r["rg_tok"], r["rg_tok_real"]) if rg else "n/a",
                tok(r["rg_c5_tok"], r["rg_c5_tok_real"]) if rg else "n/a",
                yes(r["cg_hit"]),
                yes(r["cg_visible"]),
                tok(r["cg_tok"], r["cg_tok_real"]),
            )
        )
    if rg:
        wins = [
            r for r in rows
            if r["target"] is not None and (
                (r["rg_hit"] and not r["cg_visible"])
                or (r["rg_hit"] and r["cg_visible"] and r["rg_tok"] < r["cg_tok"])
            )
        ]
        out.append("")
        out.append("**Queries where rg wins** (rg shows the definition line and citegrep's top 5 "
                   "do not, or both do and rg's output is smaller):")
        out.append("")
        if wins:
            for r in wins:
                if not r["cg_hit"]:
                    reason = "citegrep missed it"
                elif not r["cg_visible"]:
                    reason = "citegrep's chunk held it, but the snippet did not show the line"
                else:
                    reason = "smaller output (%d vs %d tokens)" % (r["rg_tok"], r["cg_tok"])
                out.append("- `%s`: %s" % (r["query"], reason))
        else:
            out.append("- none in this query set")
    if ambiguous:
        out.append("")
        out.append("**Ambiguous labels** (the expected text is on several lines; the first is scored):")
        out.append("")
        for query, path, lines in ambiguous:
            out.append("- `%s`: %s lines %s" % (query, path, ", ".join(map(str, lines))))
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", action="append", required=True, help="local clone to benchmark (repeatable)")
    parser.add_argument("--queries", action="append", default=[],
                        help="query file for the --repo in the same position "
                             "(default: benchmarks/queries/<repo dir name>.json)")
    parser.add_argument("--runs", type=int, default=20, help="latency runs per query (default 20)")
    parser.add_argument("--out", help="also write the Markdown report here")
    args = parser.parse_args()

    query_files = []
    for i, repo in enumerate(args.repo):
        if i < len(args.queries):
            query_files.append(args.queries[i])
        else:
            default = os.path.join(HERE, "queries", os.path.basename(os.path.abspath(repo)) + ".json")
            if not os.path.isfile(default):
                parser.error("no --queries for %s and no %s" % (repo, default))
            query_files.append(default)

    rg = shutil.which("rg")
    rg_version = run([rg, "--version"])[1].splitlines()[0] if rg else "not installed"
    lines = [
        "# citegrep benchmark",
        "",
        "- Date: %s" % datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "- citegrep %s, Python %s, SQLite %s" % (__version__, platform.python_version(), sqlite3.sqlite_version),
        "- %s; %s" % (rg_version, platform.platform()),
        "- Token counts: chars/3 estimate%s" % (", cl100k in parentheses" if _ENC is not None else ""),
        "",
    ]
    with tempfile.TemporaryDirectory(prefix="citegrep-bench-") as work:
        for repo, qfile in zip(args.repo, query_files):
            lines.append(bench_repo(repo, qfile, args.runs, work))
            lines.append("")
    report = "\n".join(lines)
    print(report)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(report + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
