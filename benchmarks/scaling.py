#!/usr/bin/env python3
"""How citegrep's build and query times grow with corpus size, against rg.

Copies one source directory 1, 4, 16 and 64 times into a temporary tree,
indexes each tree, and times three kinds of query in-process (mean of
``--runs`` runs after one warm-up):

* an exact name (indexed symbol lookup),
* a multi-word concept (FTS5 inverted index),
* a common word (BM25 must score every chunk containing it),

plus ``rg`` for the exact definition pattern across the full tree (one process
per run, so it includes process start-up).

    git clone --depth 1 --branch 0.28.1 https://github.com/encode/httpx /tmp/bench/httpx
    python benchmarks/scaling.py --source /tmp/bench/httpx/httpx

Nothing is downloaded. The temporary trees are deleted afterwards.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
if os.path.isdir(SRC) and SRC not in sys.path:
    sys.path.insert(0, SRC)

from citegrep import __version__  # noqa: E402
from citegrep.indexer import RepoSpec, build_index  # noqa: E402
from citegrep.search import run_search  # noqa: E402


def mean_ms(fn, runs: int) -> float:
    fn()  # warm-up
    started = time.perf_counter()
    for _ in range(runs):
        fn()
    return (time.perf_counter() - started) / runs * 1000


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", required=True, help="directory to copy (e.g. httpx's source package)")
    parser.add_argument("--copies", default="1,4,16,64", help="comma-separated copy counts")
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--exact", default="HTTPTransport")
    parser.add_argument("--rg-pattern", default="class HTTPTransport")
    parser.add_argument("--concept", default="basic auth header")
    parser.add_argument("--common", default="request")
    args = parser.parse_args()
    rg = shutil.which("rg")

    print("citegrep %s, Python %s" % (__version__, sys.version.split()[0]))
    print()
    print("| Copies | Chunks | Build | Exact name (`%s`) | Concept (`%s`) | Common word (`%s`) | rg |"
          % (args.exact, args.concept, args.common))
    print("|---|---|---|---|---|---|---|")
    base = tempfile.mkdtemp(prefix="citegrep-scaling-")
    try:
        for n in (int(x) for x in args.copies.split(",")):
            tree = os.path.join(base, "x%d" % n)
            for i in range(n):
                shutil.copytree(args.source, os.path.join(tree, "copy%d" % i))
            db = os.path.join(base, "x%d.db" % n)
            started = time.perf_counter()
            code, summary = build_index([RepoSpec(tree, "r")], db, log=lambda _msg: None)
            build_s = time.perf_counter() - started
            if code != 0:
                print("build failed: %s" % summary, file=sys.stderr)
                return 1
            times = [mean_ms(lambda q=q: run_search(db, {"query": q}), args.runs)
                     for q in (args.exact, args.concept, args.common)]
            if rg:
                rg_ms = mean_ms(lambda: subprocess.run([rg, "--no-messages", "--", args.rg_pattern, tree],
                                                       stdout=subprocess.DEVNULL), args.runs)
                rg_cell = "%.1f ms" % rg_ms
            else:
                rg_cell = "n/a"
            print("| %d× | %s | %.2f s | %.1f ms | %.1f ms | %.1f ms | %s |"
                  % (n, format(summary.get("chunks", 0), ","), build_s, *times, rg_cell))
            shutil.rmtree(tree)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
