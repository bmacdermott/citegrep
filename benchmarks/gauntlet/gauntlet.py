#!/usr/bin/env python3
"""The gauntlet: tasks where citegrep should lose to rg.

    python benchmarks/gauntlet/gauntlet.py REPO [REPO ...] --out RESULTS.md

Implements the selection rules, metrics and categories in PREDICTIONS.md
(committed before this file). Every REPO must be a clean Git checkout. The
answer key comes from the tracked files at HEAD, read and matched in Python,
never from the tools being measured.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))  # benchmarks/, for compare_grep
import compare_grep as cg  # noqa: E402  (also puts src/ on sys.path)

from citegrep.search import format_results, run_search  # noqa: E402

SEED = 0
PER_REPO = 5
RG = shutil.which("rg")

G2_PATTERNS = [  # (regex, keyword for citegrep), from PREDICTIONS.md
    (r"os\.environ\[", "os.environ"),
    (r"except \w+ as \w+:", "except"),
    (r"def test_\w+\(", "test"),
    (r"raise \w+Error\(", "raise"),
    (r"if err != nil \{", "err"),
    (r"func \(\w+ \*\w+\) \w+\(", "func"),
    (r'errors\.New\("', "errors.New"),
    (r't\.Run\("', "t.Run"),
    (r"""require\(['"][\w./-]+['"]\)""", "require"),
    (r"throw new \w+Error\(", "throw"),
    (r"\bawait \w+\(", "await"),
    (r"mkOption \{", "mkOption"),
    (r"mkIf \w+", "mkIf"),
    (r"\$\{\w+:-", "default"),
    (r"2>&1", "2>&1"),
    (r"\[\[ -[a-z] ", "test"),
]
G3_LITERALS = ["2>&1", "!= nil", "=>", "::", "&&", "||", "->", ":-", "!==", "?.", "...", "${"]
IDENT = re.compile(r"(?<![\w])[A-Za-z_][A-Za-z0-9_]{5,}(?![\w])")
WORD = re.compile(r"(?<![\w])[A-Za-z]{3,}(?![\w])")


def whole_word(name: str) -> re.Pattern:
    return re.compile(r"(?<![\w])%s(?![\w])" % re.escape(name))


# --------------------------------------------------------------------------
# Answer key
# --------------------------------------------------------------------------

class Oracle:
    """Tracked text files at HEAD, split into lines the way rg splits them."""

    def __init__(self, repo: str) -> None:
        self.repo = repo
        status = subprocess.run(["git", "-C", repo, "status", "--porcelain"],
                                capture_output=True, text=True, check=True).stdout
        if status.strip():
            raise SystemExit("%s has uncommitted changes; the oracle needs HEAD == working tree" % repo)
        files = subprocess.run(["git", "-C", repo, "ls-files", "-z"], capture_output=True,
                               check=True).stdout.decode().split("\0")
        self.lines: dict[str, list[str]] = {}
        for rel in filter(None, files):
            full = os.path.join(repo, rel)
            if os.path.islink(full) or not os.path.isfile(full):
                continue
            data = open(full, "rb").read()
            if b"\0" in data[:8192]:
                continue
            text = data.decode("utf-8", "replace").split("\n")
            if text and text[-1] == "":
                text.pop()
            self.lines[rel] = text

    def matching(self, pred) -> set[tuple[str, int]]:
        return {(p, i + 1) for p, ls in self.lines.items() for i, ln in enumerate(ls) if pred(ln)}


# --------------------------------------------------------------------------
# Tools
# --------------------------------------------------------------------------

def rg_lines(repo: str, args: list[str]) -> tuple[set[tuple[str, int]], int, float]:
    started = time.perf_counter()
    proc = subprocess.run([RG, "-n", "--no-heading", "--color", "never", *args, "."], cwd=repo,
                          capture_output=True)
    ms = (time.perf_counter() - started) * 1000
    out = proc.stdout.decode("utf-8", "replace")
    hits = set()
    for line in out.splitlines():
        parts = line.split(":", 2)
        if len(parts) == 3 and parts[1].isdigit():
            hits.add((parts[0][2:] if parts[0].startswith("./") else parts[0], int(parts[1])))
    return hits, cg.tokens_est(out), ms


def shown_lines(result: dict) -> list[tuple[int, str]]:
    """(line number, text) for every source line a result's snippet shows."""
    out = []
    for raw in result.get("snippet", "").split("\n"):
        m = re.match(r"^\s*(\d+)\| (.*)$", raw) or re.match(r"^\s*(\d+)\|$", raw)
        if m:
            out.append((int(m.group(1)), m.group(2) if m.lastindex and m.lastindex >= 2 else ""))
    return out


def citegrep_run(db: str, query: str, limit: int) -> tuple[list[dict], int, float, str | None]:
    started = time.perf_counter()
    code, payload = run_search(db, {"query": query, "limit": limit})
    ms = (time.perf_counter() - started) * 1000
    if code != 200:
        return [], cg.tokens_est(json.dumps(payload)), ms, payload.get("error", "error")
    return payload["results"], cg.tokens_est(format_results(payload)), ms, None


def returned_set(results: list[dict]) -> set[tuple[str, int]]:
    return {(r["path"], n) for r in results for n, _ in shown_lines(r)}


def recall(found: set, truth: set) -> float:
    return len(found & truth) / len(truth) if truth else float("nan")


# --------------------------------------------------------------------------
# Categories
# --------------------------------------------------------------------------

def g1_every_occurrence(repo, oracle, db):
    lines_per, files_per = Counter(), defaultdict(set)
    for p, ls in oracle.lines.items():
        for ln in ls:
            for name in set(m.group(0) for m in IDENT.finditer(ln)):
                lines_per[name] += 1
                files_per[name].add(p)
    cands = sorted(n for n, c in lines_per.items() if 15 <= c <= 200 and len(files_per[n]) >= 3)
    tasks = random.Random(SEED).sample(cands, min(PER_REPO, len(cands)))
    rows = []
    for name in sorted(tasks):
        rx = whole_word(name)
        truth = oracle.matching(lambda ln: rx.search(ln) is not None)
        rg_hit, rg_tok, rg_ms = rg_lines(repo, ["-w", "-F", name])
        row = {"task": name, "truth": len(truth), "rg": recall(rg_hit, truth), "rg_tok": rg_tok, "rg_ms": rg_ms}
        for label, limit in (("cg10", 10), ("cg50", 50)):
            res, tok, ms, err = citegrep_run(db, name, limit)
            row[label] = recall(returned_set(res), truth)
            row[label + "_tok"], row[label + "_ms"] = tok, ms
        rows.append(row)
    return rows


def g2_regex(repo, oracle, db):
    rows = []
    for regex, keyword in G2_PATTERNS:
        rx = re.compile(regex)
        truth = oracle.matching(lambda ln: rx.search(ln) is not None)
        if len(truth) < 3:
            continue
        rg_hit, rg_tok, rg_ms = rg_lines(repo, ["-e", regex])
        row = {"task": regex, "keyword": keyword, "truth": len(truth), "rg": recall(rg_hit, truth),
               "rg_tok": rg_tok, "rg_ms": rg_ms}
        for label, query in (("cg_regex", regex), ("cg_kw", keyword)):
            res, tok, ms, err = citegrep_run(db, query, 50)
            row[label] = recall(returned_set(res), truth)
            row[label + "_err"] = err
            row[label + "_tok"] = tok
        rows.append(row)
    return rows


def g3_punctuation(repo, oracle, db):
    rows = []
    for lit in G3_LITERALS:
        truth = oracle.matching(lambda ln: lit in ln)
        if len(truth) < 3:
            continue
        rg_hit, rg_tok, rg_ms = rg_lines(repo, ["-F", "--", lit])
        row = {"task": lit, "truth": len(truth), "rg": recall(rg_hit, truth), "rg_tok": rg_tok}
        for label, limit in (("cg10", 10), ("cg50", 50)):
            res, tok, ms, err = citegrep_run(db, lit, limit)
            row[label] = recall(returned_set(res), truth)
            row[label + "_err"] = err
            row[label + "_tok"] = tok
        rows.append(row)
    return rows


def g4_case(repo, oracle, db):
    counts = Counter()
    for ls in oracle.lines.values():
        for ln in ls:
            for w in set(m.group(0) for m in WORD.finditer(ln)):
                counts[w] += 1
    cands = sorted(w.capitalize() for w in counts
                   if w.islower() and w.capitalize() != w and counts[w] >= 5 and counts[w.capitalize()] >= 5)
    tasks = random.Random(SEED).sample(cands, min(PER_REPO, len(cands)))
    rows = []
    for word in sorted(tasks):
        rx = whole_word(word)
        rg_hit, rg_tok, _ = rg_lines(repo, ["-s", "-w", "-F", word])
        rg_prec = (sum(1 for p, n in rg_hit if rx.search(oracle.lines.get(p, [""] * n)[n - 1] or "") is not None)
                   / len(rg_hit)) if rg_hit else float("nan")
        row = {"task": word, "rg": rg_prec, "rg_tok": rg_tok}
        for label, limit in (("cg10", 10), ("cg50", 50)):
            res, tok, ms, err = citegrep_run(db, word, limit)
            good = sum(1 for r in res if any(rx.search(t) for _, t in shown_lines(r)))
            row[label] = good / len(res) if res else float("nan")
            row[label + "_n"] = len(res)
            row[label + "_tok"] = tok
        rows.append(row)
    return rows


def g5_freshness(repo, oracle, work):
    name = os.path.basename(repo)
    clone = os.path.join(work, name + "-fresh")
    subprocess.run(["git", "clone", "-q", "--no-hardlinks", repo, clone], check=True)
    for k, v in (("user.name", "gauntlet"), ("user.email", "gauntlet@example.invalid")):
        subprocess.run(["git", "-C", clone, "config", k, v], check=True)
    exts = (".py", ".go", ".js", ".ts", ".nix", ".sh")
    target = next((p for p in sorted(oracle.lines) if p.endswith(exts) and "/" not in p), None) \
        or next((p for p in sorted(oracle.lines) if p.endswith(exts)), None) or sorted(oracle.lines)[0]
    db = os.path.join(work, name + "-fresh.db")
    cg.build_index(cg.make_specs([clone]), db, force=True, log=lambda _m: None)
    token = "gauntletfreshtoken7f3a"
    with open(os.path.join(clone, target), "a", encoding="utf-8") as fh:
        fh.write("\n# %s\n" % token)

    def found():
        res, _, _, _ = citegrep_run(db, token, 10)
        hits, _, _ = rg_lines(clone, ["-F", token])
        return bool(res), bool(hits)

    row = {"file": target}
    row["cg_uncommitted"], row["rg_uncommitted"] = found()
    subprocess.run(["git", "-C", clone, "commit", "-q", "-am", "fresh"], check=True)
    row["cg_committed"], row["rg_committed"] = found()
    started = time.perf_counter()
    cg.build_index(cg.make_specs([clone]), db, log=lambda _m: None)
    row["reindex_s"] = time.perf_counter() - started
    row["cg_reindexed"], row["rg_reindexed"] = found()
    return [row]


def g6_left_out(repo, oracle, db):
    import sqlite3
    conn = sqlite3.connect(db)
    indexed = {r[0] for r in conn.execute("SELECT DISTINCT path FROM chunks")}
    conn.close()
    owners = defaultdict(set)
    for p, ls in oracle.lines.items():
        for ln in ls:
            for m in IDENT.finditer(ln):
                owners[m.group(0)].add(p)
    rows = []
    for path in sorted(p for p in oracle.lines if p not in indexed):
        unique = sorted(n for n in {m.group(0) for ln in oracle.lines[path] for m in IDENT.finditer(ln)}
                        if owners[n] == {path})
        if not unique:
            continue
        word = unique[0]
        res, _, _, _ = citegrep_run(db, word, 50)
        hits, _, _ = rg_lines(repo, ["-w", "-F", word])
        rows.append({"file": path, "word": word, "cg": any(r["path"] == path for r in res),
                     "rg": any(p == path for p, _ in hits)})
        if len(rows) >= PER_REPO:
            break
    return rows


def g7_one_off(repo, query, work):
    db = os.path.join(work, os.path.basename(repo) + "-oneoff.db")
    t_index, _ = cg.run([sys.executable, "-m", "citegrep", "index", repo, "--db", db])
    t_query, _ = cg.run([sys.executable, "-m", "citegrep", "query", query, "--db", db])
    t_rg, _ = cg.run([RG, "-n", "-w", "-F", query, "."], cwd=repo)
    return [{"query": query, "cg_index_ms": t_index, "cg_query_ms": t_query, "rg_ms": t_rg}]


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------

def med(rows, key):
    vals = [r[key] for r in rows if isinstance(r.get(key), (int, float)) and r[key] == r[key]]
    return statistics.median(vals) if vals else float("nan")


def fmt(x, pct=False):
    if isinstance(x, bool):
        return "yes" if x else "no"
    if x != x:
        return "n/a"
    return "%.2f" % x if pct else ("%d" % x if float(x).is_integer() else "%.1f" % x)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("repos", nargs="+")
    ap.add_argument("--out", required=True)
    ap.add_argument("--json")
    args = ap.parse_args()
    if not RG:
        raise SystemExit("rg is required")
    allr: dict[str, dict[str, list]] = {}
    with tempfile.TemporaryDirectory(prefix="gauntlet-") as work:
        for repo in map(os.path.abspath, args.repos):
            name = os.path.basename(repo)
            print("==", name, file=sys.stderr)
            oracle = Oracle(repo)
            db = os.path.join(work, name + ".db")
            code, summary = cg.build_index(cg.make_specs([repo]), db, force=True, log=lambda _m: None)
            if code != 0:
                raise SystemExit("indexing %s failed" % repo)
            r = allr[name] = {}
            r["commit"] = cg.head_commit(repo)
            r["g1"] = g1_every_occurrence(repo, oracle, db)
            r["g2"] = g2_regex(repo, oracle, db)
            r["g3"] = g3_punctuation(repo, oracle, db)
            r["g4"] = g4_case(repo, oracle, db)
            r["g5"] = g5_freshness(repo, oracle, work)
            r["g6"] = g6_left_out(repo, oracle, db)
            r["g7"] = g7_one_off(repo, (r["g1"][0]["task"] if r["g1"] else "error"), work)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(allr, fh, indent=1, default=str)
    with open(args.out, "w", encoding="utf-8") as fh:
        fh.write(report(allr))
    print(report(allr).split("## Per repository")[0])
    return 0


def report(allr: dict) -> str:
    def flat(cat):
        return [dict(row, repo=n) for n, r in allr.items() for row in r[cat]]

    g1, g2, g3, g4 = flat("g1"), flat("g2"), flat("g3"), flat("g4")
    g5, g6, g7 = flat("g5"), flat("g6"), flat("g7")
    md = ["# Gauntlet results", "",
          "Generated by `benchmarks/gauntlet/gauntlet.py` against the predictions in "
          "`PREDICTIONS.md`, which were committed first. Medians across all tasks in the "
          "seven repositories; `n` is the number of tasks.", ""]
    md += ["| Category | n | rg | citegrep (limit 10) | citegrep (limit 50) | Predicted | Prediction held? |",
           "|---|---|---|---|---|---|---|"]

    def held(ok):
        return "yes" if ok else "**no**"

    m = {k: med(g1, k) for k in ("rg", "cg10", "cg50")}
    md.append("| G1 every occurrence: line recall | %d | %s | %s | %s | rg ≥ 0.95; cg10 ≤ 0.50; cg50 ≤ 0.80 | %s |" % (
        len(g1), fmt(m["rg"], 1), fmt(m["cg10"], 1), fmt(m["cg50"], 1),
        held(m["rg"] >= 0.95 and m["cg10"] <= 0.50 and m["cg50"] <= 0.80)))
    m2 = {k: med(g2, k) for k in ("rg", "cg_regex", "cg_kw")}
    md.append("| G2 regex: line recall (citegrep: regex as query / keyword, limit 50) | %d | %s | %s | %s | rg ≥ 0.95; citegrep ≤ 0.30 | %s |" % (
        len(g2), fmt(m2["rg"], 1), fmt(m2["cg_regex"], 1), fmt(m2["cg_kw"], 1),
        held(m2["rg"] >= 0.95 and m2["cg_regex"] <= 0.30 and m2["cg_kw"] <= 0.30)))
    m3 = {k: med(g3, k) for k in ("rg", "cg10", "cg50")}
    md.append("| G3 punctuation: line recall | %d | %s | %s | %s | rg ≥ 0.95; citegrep ≤ 0.20 | %s |" % (
        len(g3), fmt(m3["rg"], 1), fmt(m3["cg10"], 1), fmt(m3["cg50"], 1),
        held(m3["rg"] >= 0.95 and m3["cg10"] <= 0.20 and m3["cg50"] <= 0.20)))
    m4 = {k: med(g4, k) for k in ("rg", "cg10", "cg50")}
    md.append("| G4 case-sensitive: precision | %d | %s | %s | %s | rg 1.00; citegrep < 0.80 | %s |" % (
        len(g4), fmt(m4["rg"], 1), fmt(m4["cg10"], 1), fmt(m4["cg50"], 1),
        held(m4["rg"] >= 0.999 and m4["cg10"] < 0.80 and m4["cg50"] < 0.80)))
    f = lambda k: sum(1 for r in g5 if r[k])  # noqa: E731
    md.append("| G5 freshness: found (uncommitted / committed / re-indexed) | %d | %d / %d / %d | %d / %d / %d | | rg finds all; citegrep only after re-index | %s |" % (
        len(g5), f("rg_uncommitted"), f("rg_committed"), f("rg_reindexed"),
        f("cg_uncommitted"), f("cg_committed"), f("cg_reindexed"),
        held(f("rg_uncommitted") == f("rg_committed") == len(g5) and f("cg_uncommitted") == 0
             and f("cg_committed") == 0 and f("cg_reindexed") == len(g5))))
    md.append("| G6 left out of the index: found | %d | %d | | %d | citegrep 0; rg most | %s |" % (
        len(g6), sum(r["rg"] for r in g6), sum(r["cg"] for r in g6),
        held(sum(r["cg"] for r in g6) == 0 and sum(r["rg"] for r in g6) * 2 > len(g6))))
    faster = sum(1 for r in g7 if r["rg_ms"] < r["cg_index_ms"] + r["cg_query_ms"])
    md.append("| G7 one search, no index yet: rg faster | %d | %d/%d | | | rg faster in all | %s |" % (
        len(g7), faster, len(g7), held(faster == len(g7))))
    md += ["", "Median tokens per task (G1, G3): rg %s / %s; citegrep limit 10 %s / %s; limit 50 %s / %s." % (
        fmt(med(g1, "rg_tok")), fmt(med(g3, "rg_tok")), fmt(med(g1, "cg10_tok")), fmt(med(g3, "cg10_tok")),
        fmt(med(g1, "cg50_tok")), fmt(med(g3, "cg50_tok"))), ""]

    md += ["## Per repository", ""]
    for name, r in allr.items():
        md += ["### %s @ %s" % (name, r["commit"][:12]), ""]
        if r["g1"]:
            md += ["**G1 every occurrence** (line recall; tokens)", "",
                   "| Name | Lines | rg | citegrep 10 | citegrep 50 |", "|---|---|---|---|---|"]
            md += ["| `%s` | %d | %s (%d) | %s (%d) | %s (%d) |" % (
                x["task"], x["truth"], fmt(x["rg"], 1), x["rg_tok"], fmt(x["cg10"], 1), x["cg10_tok"],
                fmt(x["cg50"], 1), x["cg50_tok"]) for x in r["g1"]] + [""]
        if r["g2"]:
            md += ["**G2 regex** (line recall)", "", "| Regex | Lines | rg | citegrep: regex | citegrep: keyword |",
                   "|---|---|---|---|---|"]
            md += ["| `%s` | %d | %s | %s%s | %s (`%s`) |" % (
                x["task"].replace("|", "\\|"), x["truth"], fmt(x["rg"], 1), fmt(x["cg_regex"], 1),
                " (%s)" % x["cg_regex_err"] if x["cg_regex_err"] else "", fmt(x["cg_kw"], 1), x["keyword"])
                for x in r["g2"]] + [""]
        if r["g3"]:
            md += ["**G3 punctuation** (line recall)", "", "| String | Lines | rg | citegrep 10 | citegrep 50 |",
                   "|---|---|---|---|---|"]
            md += ["| `%s` | %d | %s | %s%s | %s |" % (
                x["task"].replace("|", "\\|"), x["truth"], fmt(x["rg"], 1), fmt(x["cg10"], 1),
                " (%s)" % x["cg10_err"] if x["cg10_err"] else "", fmt(x["cg50"], 1)) for x in r["g3"]] + [""]
        if r["g4"]:
            md += ["**G4 case-sensitive** (precision; results returned)", "",
                   "| Word | rg | citegrep 10 | citegrep 50 |", "|---|---|---|---|"]
            md += ["| `%s` | %s | %s (%d) | %s (%d) |" % (
                x["task"], fmt(x["rg"], 1), fmt(x["cg10"], 1), x["cg10_n"], fmt(x["cg50"], 1), x["cg50_n"])
                for x in r["g4"]] + [""]
        for x in r["g5"]:
            md += ["**G5 freshness** in `%s`: rg %s/%s/%s, citegrep %s/%s/%s (uncommitted / committed / "
                   "re-indexed); re-index took %.2f s." % (
                       x["file"], *(fmt(x[k]) for k in ("rg_uncommitted", "rg_committed", "rg_reindexed",
                                                         "cg_uncommitted", "cg_committed", "cg_reindexed")),
                       x["reindex_s"]), ""]
        if r["g6"]:
            md += ["**G6 left out of the index**", "", "| File | Unique word | rg | citegrep |", "|---|---|---|---|"]
            md += ["| `%s` | `%s` | %s | %s |" % (x["file"], x["word"], fmt(x["rg"]), fmt(x["cg"])) for x in r["g6"]]
            md += [""]
        for x in r["g7"]:
            md += ["**G7 one search, no index yet** (`%s`): citegrep %.0f ms to index + %.0f ms to query; "
                   "rg %.0f ms." % (x["query"], x["cg_index_ms"], x["cg_query_ms"], x["rg_ms"]), ""]
    return "\n".join(md) + "\n"


if __name__ == "__main__":
    sys.exit(main())
