#!/usr/bin/env python3
"""Build the README images in docs/images/.

    python docs/images/build.py [--terminal-output FILE]

* architecture.svg  - index build path, read-only serve path and the
                      optional span path (the exact subprocess boundary)
* query-flow.svg    - the four search tiers and the anatomy of a result
* terminal.svg      - real `citegrep query` output (pass a captured file;
                      without one the checked-in capture is reused)
* benchmark.svg     - top-5 hit rates from the README benchmark table

Every image carries its own opaque background and switches palette with
``prefers-color-scheme``, so it stays legible whichever GitHub theme the
reader uses. Text uses system font stacks (an SVG shown through <img> cannot
load web fonts). No dependencies beyond the standard library.
"""

from __future__ import annotations

import argparse
import html
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))

SANS = "-apple-system, BlinkMacSystemFont, 'Segoe UI', 'Noto Sans', Helvetica, Arial, sans-serif"
MONO = "ui-monospace, SFMono-Regular, 'SF Mono', Menlo, Consolas, 'Liberation Mono', monospace"

# GitHub surfaces + the dataviz reference palette's first two categorical
# slots (blue = citegrep, orange = rg), validated for both modes.
LIGHT = {
    "bg": "#ffffff", "panel": "#f6f8fa", "card": "#ffffff", "line": "#d0d7de",
    "text": "#1f2328", "muted": "#59636e", "acc": "#257de0", "acc-soft": "#e7f1fd",
    "rg": "#f47230", "grid": "#eaeef2", "zone": "#257de0",
}
DARK = {
    "bg": "#0d1117", "panel": "#161b22", "card": "#0d1117", "line": "#30363d",
    "text": "#e6edf3", "muted": "#9198a1", "acc": "#338ced", "acc-soft": "#132a45",
    "rg": "#e76624", "grid": "#21262d", "zone": "#338ced",
}


def esc(s: str) -> str:
    return html.escape(s, quote=True)


def style(extra: str = "") -> str:
    def block(p):
        return (
            f".bg{{fill:{p['bg']}}} .panel{{fill:{p['panel']}}} .card{{fill:{p['card']}}}"
            f" .ln{{stroke:{p['line']}}} .t{{fill:{p['text']}}} .m{{fill:{p['muted']}}}"
            f" .a{{fill:{p['acc']}}} .as{{stroke:{p['acc']}}} .asoft{{fill:{p['acc-soft']}}}"
            f" .rg{{fill:{p['rg']}}} .grid{{stroke:{p['grid']}}} .zone{{stroke:{p['zone']}}}"
            f" .arrow{{stroke:{p['muted']};fill:none}} .ah{{fill:{p['muted']}}}"
        )
    return (
        "<style>"
        f"text{{font-family:{SANS}}} .mono{{font-family:{MONO}}}"
        f" {block(LIGHT)}"
        f" @media (prefers-color-scheme: dark){{ {block(DARK)} }}"
        f" {extra}</style>"
    )


def svg(w: int, h: int, title: str, desc: str, body: list[str], extra_css: str = "") -> str:
    return "\n".join(
        [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" '
            f'viewBox="0 0 {w} {h}" role="img" aria-labelledby="t d">',
            f'<title id="t">{esc(title)}</title><desc id="d">{esc(desc)}</desc>',
            style(extra_css),
            f'<rect class="bg ln" x="0.5" y="0.5" width="{w - 1}" height="{h - 1}" rx="12" stroke-width="1"/>',
            *body,
            "</svg>",
        ]
    )


def text(x, y, s, cls="t", size=13, weight=400, anchor="start", mono=False, extra=""):
    c = cls + (" mono" if mono else "")
    return (
        f'<text class="{c}" x="{x}" y="{y}" font-size="{size}" font-weight="{weight}" '
        f'text-anchor="{anchor}"{extra}>{esc(s)}</text>'
    )


def box(x, y, w, h, cls="card ln", rx=10, extra=""):
    return f'<rect class="{cls}" x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" stroke-width="1"{extra}/>'


def arrow(points: list[tuple[float, float]], label: str | None = None, lx=0, ly=0, dashed=False):
    d = "M" + " L".join(f"{x},{y}" for x, y in points)
    (x1, y1), (x2, y2) = points[-2], points[-1]
    # arrow head pointing along the last segment
    if x2 > x1:
        head = f"{x2},{y2} {x2 - 8},{y2 - 4.5} {x2 - 8},{y2 + 4.5}"
    elif x2 < x1:
        head = f"{x2},{y2} {x2 + 8},{y2 - 4.5} {x2 + 8},{y2 + 4.5}"
    elif y2 > y1:
        head = f"{x2},{y2} {x2 - 4.5},{y2 - 8} {x2 + 4.5},{y2 - 8}"
    else:
        head = f"{x2},{y2} {x2 - 4.5},{y2 + 8} {x2 + 4.5},{y2 + 8}"
    dash = ' stroke-dasharray="4 4"' if dashed else ""
    out = [
        f'<path class="arrow" d="{d}" stroke-width="1.5"{dash}/>',
        f'<polygon class="ah" points="{head}"/>',
    ]
    if label:
        out.append(text(lx, ly, label, "m", 11.5))
    return out


def badge(cx, cy, n):
    return [
        f'<circle class="a" cx="{cx}" cy="{cy}" r="11"/>',
        f'<text x="{cx}" y="{cy + 4.5}" font-size="12" font-weight="700" text-anchor="middle" fill="#ffffff">{n}</text>',
    ]


# --------------------------------------------------------------------------
# architecture.svg
# --------------------------------------------------------------------------

def architecture() -> str:
    W, H = 900, 708
    b: list[str] = []
    b.append(text(28, 42, "How citegrep works", size=20, weight=700))
    b.append(text(28, 66, "Build a filtered SQLite snapshot of your repositories once, then serve it "
                  "read-only to any MCP or OpenAPI client.", "m", 13.5))

    # --- row 1: repos -> index pipeline ------------------------------------
    b.append(box(28, 96, 190, 188, "panel ln"))
    b.append(text(44, 122, "Your repositories", size=14, weight=600))
    rows = [("Git repos", "read from the HEAD commit"),
            ("Plain folders", "read from disk"),
            ("Many at once", "one index, one search")]
    for i, (h1, h2) in enumerate(rows):
        y = 156 + i * 42
        b.append(text(44, y, h1, size=13, weight=600))
        b.append(text(44, y + 17, h2, "m", 12))

    b += arrow([(218, 190), (260, 190)])
    b.append(box(262, 96, 404, 188, "panel ln"))
    b.append(text(278, 122, "citegrep index", size=14, weight=600, mono=True))
    b.append(text(650, 122, "re-run any time", "m", 12, anchor="end"))
    steps = [
        ("Filter", "binary, size, secrets", "dropped files are listed"),
        ("Chunk", "Python: functions, classes", "others: 50-line windows"),
        ("Name", "where things are defined", "Python, Go, JS/TS, Nix, sh"),
        ("Index", "BM25 text + split names", "trigrams, symbol table"),
    ]
    for i, (h1, l1, l2) in enumerate(steps):
        cx = 278 + (i % 2) * 192
        cy = 134 + (i // 2) * 72
        b.append(box(cx, cy, 182, 64, "card ln", 8))
        b += badge(cx + 20, cy + 19, i + 1)
        b.append(text(cx + 38, cy + 24, h1, size=13, weight=600))
        b.append(text(cx + 12, cy + 43, l1, "m", 11.5))
        b.append(text(cx + 12, cy + 58, l2, "m", 11.5))

    # --- read-only zone -------------------------------------------------------
    b.append(f'<rect class="zone" x="262" y="300" width="610" height="196" rx="12" '
             f'fill="none" stroke-width="1.5" stroke-dasharray="6 5"/>')
    b.append(text(278, 322, "INDEX IS READ-ONLY AT SERVE TIME", "a", 11.5, weight=700,
                  extra=' letter-spacing="0.6"'))

    # index.db cylinder
    cx, top, cw, ch = 790, 336, 120, 112
    x0 = cx - cw / 2
    b.append(f'<path class="card as" d="M{x0},{top + 12} v{ch - 24} a{cw / 2},12 0 0 0 {cw},0 '
             f'v-{ch - 24}" stroke-width="1.5"/>')
    b.append(f'<ellipse class="asoft as" cx="{cx}" cy="{top + 12}" rx="{cw / 2}" ry="12" stroke-width="1.5"/>')
    b.append(text(cx, top + 62, "index.db", size=14, weight=600, anchor="middle", mono=True))
    b.append(text(cx, top + 82, "one SQLite file", "m", 11.5, anchor="middle"))
    b.append(text(cx, top + 98, "atomic swap", "m", 11.5, anchor="middle"))
    b += arrow([(666, 180), (790, 180), (790, 334)])
    b.append(text(800, 230, "rebuilt only", "m", 11.5))
    b.append(text(800, 246, "when sources", "m", 11.5))
    b.append(text(800, 262, "change", "m", 11.5))

    # serve box
    b.append(box(278, 338, 404, 142, "card ln"))
    b.append(text(294, 364, "citegrep serve", size=14, weight=600, mono=True))
    b.append(text(294, 386, "search reads only index.db (mode=ro), never runs a", "m", 12))
    b.append(text(294, 403, "subprocess, never reads your working trees or .git", "m", 12))
    b.append(box(294, 418, 182, 46, "asoft", 8))
    b.append(text(308, 438, "MCP over stdio", size=12.5, weight=600))
    b.append(text(308, 455, "repo_search, repo_status", "m", 11, mono=True))
    b.append(box(486, 418, 182, 46, "asoft", 8))
    b.append(text(500, 438, "HTTP: OpenAPI + /mcp", size=12.5, weight=600))
    b.append(text(500, 455, "loopback or Docker bridge", "m", 11.5))
    b += arrow([(730, 392), (684, 392)])

    # clients
    b.append(text(28, 330, "Clients", size=14, weight=600))
    b.append(box(28, 346, 190, 56, "panel ln"))
    b.append(text(44, 370, "Claude Code", size=13, weight=600))
    b.append(text(44, 388, "and other MCP clients", "m", 12))
    b.append(box(28, 424, 190, 56, "panel ln"))
    b.append(text(44, 448, "Open WebUI", size=13, weight=600))
    b.append(text(44, 466, "and OpenAPI tool servers", "m", 12))
    b += arrow([(294, 441), (256, 441), (256, 374), (220, 374)])
    b += arrow([(577, 464), (577, 486), (240, 486), (240, 452), (220, 452)])

    # --- optional span path: the only Git calls made to answer a request ----
    b.append(f'<rect class="card ln" x="262" y="512" width="610" height="112" rx="12" '
             f'stroke-width="1.5" stroke-dasharray="6 5"/>')
    b.append(text(278, 536, "SPAN RETRIEVAL · OFF BY DEFAULT", "m", 11.5, weight=700,
                  extra=' letter-spacing="0.6"'))
    b.append(text(856, 536, "source_span  ·  citegrep span", "m", 11.5, anchor="end", mono=True))
    span_lines = [
        "Exact lines of one file at any full commit SHA, whole lines only, secret filter applied.",
        "Runs read-only Git object commands (git cat-file, git ls-tree), only for repos",
        "allowlisted with --span-repo NAME=PATH, and only when that flag is given.",
        "History can hold secrets the HEAD index never saw: keep it off for chat UIs.",
    ]
    for j, ln in enumerate(span_lines):
        b.append(text(278, 560 + 18 * j, ln, "t" if j == 3 else "m", 12, weight=600 if j == 3 else 400))
    b += arrow([(28, 262), (14, 262), (14, 568), (260, 568)], dashed=True)
    b += arrow([(650, 512), (650, 482)], dashed=True)

    b.append(text(28, 660, "Every result is cited:  repo : path : line range  ·  symbol  ·  "
                  "branch@commit  ·  how it matched", "m", 12.5))
    b.append(text(28, 684, "Optional: --metrics-file appends one private JSONL record per search "
                  "(counts and hashes, no query or code text).", "m", 12.5))
    return svg(W, H, "How citegrep works",
               "Repositories are filtered, chunked, named and indexed into one SQLite file by "
               "citegrep index. citegrep serve opens that file read-only; search never runs a "
               "subprocess and never touches the repositories. Span retrieval, off by default, "
               "runs read-only Git object commands (git cat-file, git ls-tree) only for "
               "repositories allowlisted with --span-repo, and only when that flag is given; "
               "history can hold secrets the HEAD index never saw, so keep it off for chat UIs.", b)


# --------------------------------------------------------------------------
# query-flow.svg
# --------------------------------------------------------------------------

def query_flow(header: str) -> str:
    W, H = 900, 640
    b: list[str] = []
    b.append(text(28, 42, "How a query is answered", size=20, weight=700))
    b.append(text(28, 66, "Four tiers, most precise first. Hits are merged, de-duplicated and cut to "
                  "the token budget.", "m", 13.5))

    b.append(box(28, 88, 300, 36, "asoft", 18))
    b.append(text(46, 111, 'repo_search("Command.AddCommand")', "t", 13, mono=True))
    b += arrow([(178, 124), (178, 142)])

    tiers = [
        ("Symbol names", "queries without spaces",
         ["Exact name, then method name, then prefix, from an indexed",
          "table of definitions. The snippet starts at the definition."]),
        ("Full text, BM25", "every query",
         ["Code text plus split identifiers (BasicAuth → basic auth).",
          "Tests, examples and docs count half, so definitions win.",
          "No match? Dotted names retry as words, then any word (partial)."]),
        ("Trigram", "no spaces, nothing found yet",
         ["Substring fallback: pre_call finds async_pre_call_hook."]),
        ("Path", "no spaces, still under the limit",
         ["File-name matches, at most 20."]),
    ]
    y = 144
    mids = []
    for i, (name, when, lines) in enumerate(tiers):
        h = 38 + 18 * len(lines)
        mids.append(y + h / 2)
        b.append(box(28, y, 560, h, "panel ln"))
        b += badge(52, y + 22, i + 1)
        b.append(text(72, y + 27, name, size=14, weight=600))
        b.append(text(572, y + 27, "runs on: " + when, "m", 11.5, anchor="end"))
        for j, ln in enumerate(lines):
            b.append(text(72, y + 50 + 18 * j, ln, "m", 12.5))
        y += h + 10
    tiers_bottom = y - 10

    # right column: budget -> results
    b.append(box(624, 144, 248, 92, "panel ln"))
    b.append(text(640, 170, "Token budget", size=14, weight=600))
    b.append(text(640, 194, "2,400 tokens by default,", "m", 12.5))
    b.append(text(640, 212, "estimated as characters ÷ 3", "m", 12.5))
    for m in mids:
        b.append(f'<path class="arrow" d="M588,{m} H602" stroke-width="1.5"/>')
    b.append(f'<path class="arrow" d="M602,{mids[0]} V{mids[-1]}" stroke-width="1.5"/>')
    b += arrow([(602, 190), (622, 190)])
    b += arrow([(748, 236), (748, 262)])
    b.append(box(624, 264, 248, 112, "asoft", 10))
    b.append(text(640, 290, "Cited results", size=14, weight=600))
    for j, ln in enumerate(["up to 10 ranked snippets with", "line numbers, pinned to the",
                            "commit they came from"]):
        b.append(text(640, 314 + 18 * j, ln, "m", 12.5))

    # anatomy of a result
    ay = tiers_bottom + 40
    b.append(text(28, ay, "Anatomy of a result header", size=14, weight=600))
    hy = ay + 34
    b.append(box(28, hy - 24, 844, 38, "panel ln", 8))
    # Headers carry the full commit ID; shorten it here (and say so) so the
    # line fits without squeezing. terminal.svg shows the real output.
    header = re.sub(r"@([0-9a-f]{7})[0-9a-f]{33,}", r"@\1…", header)
    hw = 812
    b.append(f'<text class="a mono" x="44" y="{hy}" font-size="13" font-weight="600" '
             f'textLength="{hw}" lengthAdjust="spacingAndGlyphs">{esc(header)}</text>')
    cw = hw / len(header)

    def span(sub: str, label: str, row: int):
        i = header.index(sub)
        x1 = 44 + i * cw
        x2 = 44 + (i + len(sub)) * cw
        by = hy + 16
        # Labels alternate between two rows so neighbours never collide.
        return [
            f'<path class="arrow" d="M{x1:.1f},{by} v6 H{x2:.1f} v-6" stroke-width="1.2"/>',
            text((x1 + x2) / 2, by + 24 + row * 20, label, "m", 12, anchor="middle"),
        ]

    # Four fixed segments, then optional ones such as "shown A-B (partial)".
    parts = header.strip("= ").split(" | ")
    loc, kind, rev, match = parts[:4]
    b += span(loc, "repo : path : lines", 0)
    b += span(kind, "chunk kind + symbol", 1)
    b += span(rev, "branch @ commit (full ID in output)", 0)
    b += span(match, "tier", 1)
    for extra in parts[4:]:
        if extra.startswith("shown "):
            b += span(extra, "lines shown", 0)
    return svg(W, H, "How a citegrep query is answered",
               "A query goes through four tiers: symbol names, BM25 full text with fallbacks, "
               "trigram substrings and file paths. Results are merged, cut to a 2,400-token "
               "budget and returned with repo, path, line range, symbol, branch and commit.", b)


# --------------------------------------------------------------------------
# terminal.svg
# --------------------------------------------------------------------------

TERM = {"bg": "#0d1117", "bar": "#161b22", "line": "#30363d", "text": "#e6edf3",
        "muted": "#7d8590", "acc": "#58a6ff", "prompt": "#3fb950"}


def terminal(command: str, output: str) -> str:
    lines = [ln.replace("\t", "    ") for ln in output.rstrip("\n").split("\n")]
    lh, fs, pad = 19, 13, 20
    W = 900
    # A fixed-width terminal (0.62em per cell covers SF Mono, Menlo, DejaVu
    # and Consolas) that wraps long lines at the last space that fits, so a
    # timestamp, path or identifier is never split across two lines.
    cols = int((W - 2 * pad) / (fs * 0.62))
    wrapped: list[str] = []
    for ln in lines:
        while len(ln) > cols:
            cut = ln.rfind(" ", 0, cols + 1)
            if cut <= cols // 2:
                cut = cols  # no usable space: wrap hard, as a terminal would
            wrapped.append(ln[:cut].rstrip())
            ln = ln[cut:].lstrip(" ") if cut < len(ln) and ln[cut] == " " else ln[cut:]
        wrapped.append(ln)
    lines = wrapped
    H = 44 + pad + lh * (len(lines) + 2) + pad
    b = [
        f'<rect x="0.5" y="0.5" width="{W - 1}" height="{H - 1}" rx="12" fill="{TERM["bg"]}" '
        f'stroke="{TERM["line"]}"/>',
        f'<path d="M12.5,0.5 H{W - 12.5} a12,12 0 0 1 12,12 V36 H0.5 V12.5 a12,12 0 0 1 12,-12 z" '
        f'fill="{TERM["bar"]}"/>',
        f'<line x1="0.5" y1="36" x2="{W - 0.5}" y2="36" stroke="{TERM["line"]}"/>',
    ]
    for i, c in enumerate(("#ff5f57", "#febc2e", "#28c840")):
        b.append(f'<circle cx="{22 + i * 20}" cy="18" r="6" fill="{c}"/>')
    b.append(f'<text x="{W / 2}" y="23" font-size="12.5" text-anchor="middle" fill="{TERM["muted"]}">'
             f'citegrep query</text>')
    y = 44 + pad
    b.append(f'<text class="mono" x="{pad}" y="{y}" font-size="{fs}" xml:space="preserve">'
             f'<tspan fill="{TERM["prompt"]}">$ </tspan><tspan fill="{TERM["text"]}">'
             f'{esc(command)}</tspan></text>')
    y += lh * 2
    prev = None
    for ln in lines:
        if ln.startswith("== "):
            fill, weight = TERM["acc"], 600
            body = f'<tspan fill="{fill}" font-weight="{weight}">{esc(ln)}</tspan>'
        elif ln.startswith("repo_search ") or (prev or "").startswith("repo_search "):
            body = f'<tspan fill="{TERM["muted"]}">{esc(ln)}</tspan>'
        elif "| " in ln[:7]:
            num, rest = ln.split("|", 1)
            body = (f'<tspan fill="{TERM["muted"]}">{esc(num)}|</tspan>'
                    f'<tspan fill="{TERM["text"]}">{esc(rest)}</tspan>')
        else:
            body = f'<tspan fill="{TERM["text"]}">{esc(ln)}</tspan>'
        if ln.strip():
            b.append(f'<text class="mono" x="{pad}" y="{y}" font-size="{fs}" xml:space="preserve">'
                     f'{body}</text>')
        y += lh
        prev = ln
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" '
        f'role="img" aria-labelledby="t d">',
        '<title id="t">citegrep query output</title>',
        f'<desc id="d">{esc("$ " + command + chr(10) + output)}</desc>',
        f"<style>text{{font-family:{SANS}}} .mono{{font-family:{MONO}}}</style>",
        *b,
        "</svg>",
    ]
    return "\n".join(out)


# --------------------------------------------------------------------------
# benchmark.svg
# --------------------------------------------------------------------------

BENCH = [
    ("Used to tune ranking", [
        ("httpx", "Python", 11, 8, 12),
        ("cobra", "Go", 7, 7, 12),
        ("express", "JavaScript", 8, 7, 12),
        ("disko", "Nix", 5, 4, 11),
    ]),
    ("Held out: queries written after tuning", [
        ("bubbletea", "Go", 9, 7, 12),
        ("ky", "TypeScript", 6, 6, 10),
        ("neofetch", "shell", 8, 7, 10),
    ]),
]


def benchmark() -> str:
    W = 900
    x0, x1 = 200, 812
    bar_h, gap, row_h = 12, 2, 46
    n_rows = sum(len(g) for _, g in BENCH)
    H = 150 + n_rows * row_h + len(BENCH) * 34 + 104
    b: list[str] = []
    b.append(text(28, 42, "Right definition line shown in the top 5 results", size=20, weight=700))
    b.append(text(28, 66, "79 queries across 7 public repositories, citegrep vs. a single rg search",
                  "m", 13.5))
    # legend (two series: legend + direct value labels)
    lx = 28
    for cls, name in (("a", "citegrep"), ("rg", "rg")):
        b.append(f'<rect class="{cls}" x="{lx}" y="86" width="12" height="12" rx="3"/>')
        b.append(text(lx + 18, 97, name, size=13, weight=600))
        lx += 110

    top = 132
    # gridlines + axis labels
    plot_h = n_rows * row_h + len(BENCH) * 34
    for k in range(5):
        gx = x0 + (x1 - x0) * k / 4
        b.append(f'<line class="grid" x1="{gx}" y1="{top - 8}" x2="{gx}" y2="{top + plot_h}" stroke-width="1"/>')
        b.append(text(gx, top + plot_h + 18, f"{k * 25}%", "m", 11.5, anchor="middle"))
    y = top
    for title, rows in BENCH:
        y += 22
        b.append(text(28, y, title.upper(), "m", 11, weight=700, extra=' letter-spacing="0.5"'))
        y += 12
        for name, lang, cg, rg, n in rows:
            cy = y + 6
            b.append(text(28, cy + 10, name, size=13.5, weight=600))
            b.append(text(28, cy + 27, lang, "m", 11.5))
            for k, (cls, v) in enumerate((("a", cg), ("rg", rg))):
                by = cy + k * (bar_h + gap)
                w = (x1 - x0) * v / n
                # 4px rounded data end, square at the baseline
                b.append(f'<path class="{cls}" d="M{x0},{by} H{x0 + w - 4} a4,4 0 0 1 4,4 '
                         f'V{by + bar_h - 4} a4,4 0 0 1 -4,4 H{x0} z"/>')
                b.append(text(x0 + w + 8, by + 10.5, f"{v}/{n}", size=12, weight=600 if k == 0 else 400))
            y += row_h
    fy = top + plot_h + 46
    notes = [
        "rg got the definition pattern for exact names (class X, func (c *T) M) and one keyword for "
        "concept queries.",
        "Counted only when a snippet shows the line (citegrep 0.2.4). Totals: citegrep 31/47 vs rg 26/47 "
        "tuning set; 23/32 vs 20/32 held out.",
        "Counting any returned chunk that contains the line, as published before 0.2.4: 38/47 and 27/32. "
        "Method: README, Benchmark.",
    ]
    for j, ln in enumerate(notes):
        b.append(text(28, fy + 18 * j, ln, "m", 12))
    return svg(W, H, "citegrep vs rg: right definition line shown in the top 5",
               "Top-5 hits where the snippet shows the definition line, per repository. Tuned: httpx "
               "11/12 vs 8/12, cobra 7/12 vs 7/12, express 8/12 vs 7/12, disko 5/11 vs 4/11. Held out: "
               "bubbletea 9/12 vs 7/12, ky 6/10 vs 6/10, neofetch 8/10 vs 7/10.", b)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--terminal-output", help="captured `citegrep query` stdout")
    ap.add_argument("--terminal-command",
                    default='citegrep query "Command.AddCommand" --db index.db --limit 2')
    args = ap.parse_args()
    capture = os.path.join(HERE, "terminal-output.txt")
    if args.terminal_output:
        with open(args.terminal_output, encoding="utf-8") as fh:
            data = fh.read()
        with open(capture, "w", encoding="utf-8") as fh:
            fh.write(data)
    with open(capture, encoding="utf-8") as fh:
        output = fh.read()
    header = next(ln for ln in output.splitlines() if ln.startswith("== "))
    files = {
        "architecture.svg": architecture(),
        "query-flow.svg": query_flow(header),
        "terminal.svg": terminal(args.terminal_command, output),
        "benchmark.svg": benchmark(),
    }
    for name, content in files.items():
        with open(os.path.join(HERE, name), "w", encoding="utf-8") as fh:
            fh.write(content + "\n")
        print("wrote", name)


if __name__ == "__main__":
    main()
