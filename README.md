# citegrep

**Code search that shows its work.**

Indexed code search for humans and AI agents, with exact commit, file and line
citations for Git repositories.

Search local directories and Git repositories through a CLI, MCP or OpenAPI.
SQLite-powered, zero runtime Python dependencies, no embeddings, no API keys.

![citegrep query output: the Command.AddCommand method from cobra's command.go, cited with its line range, branch and commit, followed by a test file that calls it](docs/images/terminal.svg)

citegrep indexes one or more local directories or Git repositories into a
single SQLite file, then serves ranked, line-numbered, token-budgeted snippets
over:

- a CLI (`citegrep query`),
- MCP over stdio (Claude Code, Codex, OpenCode, desktop clients),
- MCP over Streamable HTTP (`/mcp`),
- an OpenAPI 3.0.3 tool server (`/openapi.json`, `/repo_search`) for Open WebUI.

Every result carries `(repo, path, branch, commit, kind, symbol, start_line,
end_line)`, so an agent or a reviewer can check exactly which revision a
snippet came from. Optionally, and off by default, citegrep can also return the
exact lines a citation points to, at any commit, straight from Git
(`citegrep span`, MCP `source_span`; see
[Exact source spans](#exact-source-spans-off-by-default)).

It needs only Python 3.11+ and the `sqlite3` module that ships with it (FTS5
with the trigram tokenizer, SQLite 3.34 or newer). The server is read-only.

It is not a replacement for `rg`. [When to use it, and when not
to](#when-to-use-citegrep--and-when-not-to) is measured, not assumed.

## Mission

Citegrep helps agents and reviewers check technical claims against bounded,
attributable source evidence. Git results identify the indexed commit and
source lines. Use native search for exploration and exact Git reads to
verify citations. The [evidence pilot](benchmarks/evidence/README.md) tests
whether this workflow improves independently verifiable conclusions.

## Install

Not yet on PyPI. Install straight from GitHub:

```bash
pipx install git+https://github.com/bmacdermott/citegrep.git
citegrep --version
```

or from a clone with `pip install .` (or `pipx install .`).

## Quickstart

### Claude Code (stdio)

```bash
citegrep index . --db ~/.cache/citegrep/index.db
claude mcp add citegrep -- citegrep serve --stdio --db ~/.cache/citegrep/index.db
```

### Claude Code / OpenCode (HTTP)

```bash
citegrep serve --http --db ~/.cache/citegrep/index.db --port 8890
claude mcp add --transport http citegrep http://127.0.0.1:8890/mcp
```

### Open WebUI (OpenAPI tool server)

Open WebUI running in Docker reaches the host through the Docker bridge, so bind
the bridge gateway address as well as loopback:

```bash
citegrep serve --http --db ~/.cache/citegrep/index.db --port 8890 \
  --bind 127.0.0.1 --bind 172.17.0.1
```

Then add a tool server connection in Open WebUI pointing at
`http://host.docker.internal:8890/openapi.json` (URL `http://host.docker.internal:8890`,
OpenAPI spec path `openapi.json`).

Notes:

- `172.17.0.1` is Docker's usual default bridge gateway; check yours with
  `ip -4 addr show docker0`. Every container on that bridge can reach a server
  bound there.
- On Linux, start the Open WebUI container with
  `--add-host=host.docker.internal:host-gateway`.
- The spec documents two operations, so Open WebUI registers two tools:
  `POST /repo_search` (`repo_search`) and `GET /` (`repo_status`).
  `GET /repo_search?query=...` also works for quick checks with `curl`, but it is
  left out of the spec so there is only one search tool.

### Command reference

```text
citegrep index <path> [<path>...] --db <index.db> [--repo-name NAME] [--config repos.json]
               [--status status.json] [--force] [--max-file-bytes 4194304] [--fts-max-bytes 1048576]
citegrep query <query> --db <index.db> [--repo R] [--path-glob G] [--extension E]
               [--limit 10] [--max-snippet-tokens 150] [--json]
               [--metrics-file PATH] [--metrics-source-revision COMMIT]
citegrep serve --db <index.db> --stdio [--status status.json] [--span-repo NAME=PATH]
               [--hide-repo-list] [--metrics-file PATH] [--metrics-source-revision COMMIT]
citegrep serve --db <index.db> --http [--bind 127.0.0.1] [--port 8890] [--status status.json]
               [--allowed-origin ORIGIN] [--allowed-host HOST] [--legacy-sse] [--access-log]
               [--span-repo NAME=PATH] [--hide-repo-list]
               [--metrics-file PATH] [--metrics-source-revision COMMIT]
citegrep status --db <index.db> [--status status.json]
citegrep span <repo> <commit> <path> <start_line> <end_line> --span-repo NAME=PATH [--json]
```

`--bind`, `--allowed-origin`, `--allowed-host` and `--span-repo` can be
repeated. `--config repos.json` indexes several repositories in one build.
Relative paths are resolved against the config file:

```json
{"repos": [
  {"path": "../service-a", "name": "acme/service-a"},
  {"path": "../infra"}
]}
```

`citegrep index` prints a JSON build summary to stdout: files, chunks,
`total_bytes`, and a count per filter reason. Files dropped by the secret rules
are listed by relative path in `filters.filtered_secret_files` (the matched
text is never recorded), prefixed with `<repo>:` in the totals when more than
one repository is indexed. It exits 0 when the index was built or was already
up to date, and 1 when any repository failed; a failed build leaves the
existing index untouched.
## Benchmark

`benchmarks/compare_grep.py` compares citegrep with `rg` and `git grep` on local
clones. It reports cold index time and size, p50/p95 query latency, output size
in tokens, and whether the canonical definition is in the top 5 hits. It also
lists the queries where rg wins. Query sets for seven public repositories, each
pinned to a tag or commit, are in `benchmarks/queries/`.

```bash
git clone --depth 1 --branch 0.28.1 https://github.com/encode/httpx /tmp/bench/httpx
python benchmarks/compare_grep.py --repo /tmp/bench/httpx \
    --queries benchmarks/queries/httpx.json --out bench-results/httpx.md
```

Each query names what an agent would ask citegrep and what it would `rg` for.
For exact names, rg is given the definition pattern (`class X`, `func (c *T) M`,
`x = function`), which assumes the agent already knows how the name is
defined; for concept queries it gets one keyword. The httpx set came with the
project; the other six were written before looking at each repository's code,
and only the expected file and line were checked afterwards.

![Top-5 hits where the snippet shows the definition line, citegrep vs rg, on seven repositories](docs/images/benchmark.svg)

A hit is counted two ways:

- **Shown:** the definition line is among the lines a top-5 snippet actually
  shows. This is what an agent or a reader gets to see, and it is the headline
  number. rg prints its matching lines, so all its hits are shown.
- **Found:** the definition line is inside a top-5 result's chunk, whether or
  not its snippet shows it. This measures whether ranking found the right
  place. Results before 0.2.4 were published on this measure only, which
  overstated what citegrep delivers (see the next section).

**Results** (citegrep 0.2.4, schema 6, Python 3.13, SQLite 3.53.1,
ripgrep 14.1.0, Linux x86_64; 20 runs per query; tokens are `chars/3`
estimates and per-query medians). The first four repositories were used to
find and fix ranking problems, so they flatter citegrep; the last three were
**originally held out**: written and first run only after those fixes. They
have been rerun on every release since, so they are no longer an untouched
validation set.

| Repository | Language | Shown in top 5, citegrep / rg | Found, citegrep | Exact names shown, citegrep / rg | Concept shown, citegrep / rg | Median tokens citegrep / rg / rg -C 5 |
|---|---|---|---|---|---|---|
| httpx 0.28.1 | Python | 11/12 / 8/12 | 11/12 | 8/8 / 8/8 | 3/4 / 0/4 | 1,620 / 60 / 529 |
| cobra 1.8.1 | Go | 7/12 / 7/12 | 10/12 | 6/6 / 6/6 | 1/6 / 1/6 | 1,810 / 174 / 1,021 |
| express 4.21.2 | JavaScript | 8/12 / 7/12 | 9/12 | 7/7 / 7/7 | 1/5 / 0/5 | 1,684 / 28 / 156 |
| disko | Nix | 5/11 / 4/11 | 8/11 | 3/3 / 0/3 | 2/8 / 4/8 | 1,282 / 1,180 / 5,466 |
| bubbletea (held out) | Go | 9/12 / 7/12 | 11/12 | 7/7 / 7/7 | 2/5 / 0/5 | 1,742 / 26 / 195 |
| ky (held out) | TypeScript | 6/10 / 6/10 | 7/10 | 4/4 / 4/4 | 2/6 / 2/6 | 1,801 / 3,014 / 15,896 |
| neofetch (held out) | shell | 8/10 / 7/10 | 9/10 | 5/5 / 5/5 | 3/5 / 2/5 | 1,162 / 448 / 1,858 |

Totals, shown: 31/47 against rg's 26/47 on the first four, and 23/32 against
rg's 20/32 on the held-out three (found: 38/47 and 27/32). Per repository, cold
indexing takes 0.19–0.77 s, the database is 2.9–10.9 MiB, and the citegrep
search core answers in 1.4–1.8 ms p50 against 4.7–6.9 ms for rg (the
`citegrep query` CLI adds about 40 ms of Python start-up).

- **Exact names:** citegrep shows 40/40 and rg 37/40 (it misses disko's three
  Nix options, which have no definition keyword to grep for). When you already
  know the definition pattern, `rg 'class Foo'` or `rg 'func (c *T) Bar'`
  answers in tens of tokens where citegrep returns up to 10 ranked snippets
  (about 1,600 tokens). The gap closes when the pattern is common
  (`def stream`: 379 vs 400 tokens).
- **Concept queries:** citegrep shows the definition line for 14/39 against
  rg's 9/39. It finds the right chunk far more often (25/39), but in 11 of
  those the line falls outside the default 150-token snippet. Raising `max_snippet_tokens` (up to 500) shows
  more of each chunk; reading the cited range with `source_span` or an editor
  shows all of it.
- **Tokens** rose about 8% from 0.2.3 because each header now carries the full
  commit ID, so a citation can be passed straight to `source_span`.

- **Labels:** each query names a file and a text its target line contains; the
  harness reads the line numbers from the committed blob, counting lines as
  Git does. In 17 of the 79 queries that text occurs on more than one line
  (`keyFile` on 28 lines of disko's `luks.nix`, for one); the harness lists
  them and scores the first occurrence, as every earlier run did. Those
  labels are weaker evidence than the unambiguous ones.
- **Known misses** include `basic auth header` on httpx (ranks
  `BasicAuth._build_auth_header` second; the benchmark only counts the
  `class BasicAuth` line) and ky's hook and progress options, which are defined
  as TypeScript type members rather than functions.
- One httpx file is excluded: `tests/models/whatwg.json` (WHATWG URL test
  vectors) contains a Redis URL with a user name and password, which the DSN
  rule blocks by design. It is listed in `filtered_secret_files`.

### Earlier published results (0.2.1 to 0.2.3)

Kept as published. They count a hit when the definition line is inside a
returned chunk (the "found" measure above), even when the snippet does not
show it; an independent audit of v0.2.3 showed that this overstates what a
reader sees, most of all for concept queries (published 25/39; shown 14/39).
These hit counts did not change in 0.2.4: re-scored, v0.2.3 gives the same
found and shown counts as v0.2.4. Measured with citegrep 0.2.1; "before" is schema 4.

| Repository | Language | Top-5 hits citegrep / rg | Exact names citegrep / rg | Concept citegrep / rg | Median tokens citegrep / rg / rg -C 5 |
|---|---|---|---|---|---|
| httpx 0.28.1 | Python | 11/12 / 8/12 | 8/8 / 8/8 | 3/4 / 0/4 | 1,494 / 60 / 529 |
| cobra 1.8.1 | Go | 10/12 / 7/12 | 6/6 / 6/6 | 4/6 / 1/6 | 1,684 / 174 / 1,021 |
| express 4.21.2 | JavaScript | 9/12 / 7/12 | 7/7 / 7/7 | 2/5 / 0/5 | 1,580 / 28 / 156 |
| disko | Nix | 8/11 / 4/11 | 3/3 / 0/3 | 5/8 / 4/8 | 1,216 / 1,180 / 5,466 |
| bubbletea (held out) | Go | 11/12 / 7/12 (before: 4/12) | 7/7 / 7/7 | 4/5 / 0/5 | 1,616 / 26 / 195 |
| ky (held out) | TypeScript | 7/10 / 6/10 (before: 1/10) | 4/4 / 4/4 | 3/6 / 2/6 | 1,674 / 3,014 / 15,896 |
| neofetch (held out) | shell | 9/10 / 7/10 (before: 6/10) | 5/5 / 5/5 | 4/5 / 2/5 | 1,097 / 448 / 1,858 |

Published totals: 38/47 against rg's 26/47 on the first four, and 27/32 (up
from 11/32) against rg's 20/32 on the held-out three; concept queries 25/39
against 9/39.

### Scaling

rg reads every file on every query, so its cost grows with the size of the
tree; it starts so fast that this only matters on large corpora. citegrep pays
once to build the index and then looks things up. `benchmarks/scaling.py`
indexes httpx's source package copied 1, 4, 16 and 64 times and times each
kind of query (mean of 20 runs, in-process). The rg column searches the whole
tree for `class HTTPTransport`; rg runs as a process each time, so it includes
start-up. Measured on a 2-core Linux VM with citegrep 0.2.1 and ripgrep 14.1.0;
rg spreads its work across cores, so on a bigger machine its column grows more
slowly.

```bash
python benchmarks/scaling.py --source /tmp/bench/httpx/httpx
```

| Copies | Chunks | Build | Exact name (`HTTPTransport`) | Concept (`basic auth header`) | Common word (`request`) | rg |
|---|---|---|---|---|---|---|
| 1× | 571 | 0.15 s | 1.6 ms | 0.9 ms | 2.3 ms | 4.9 ms |
| 4× | 2,284 | 0.88 s | 1.2 ms | 0.8 ms | 1.9 ms | 4.4 ms |
| 16× | 9,136 | 2.74 s | 1.3 ms | 1.3 ms | 4.9 ms | 6.4 ms |
| 64× | 36,544 | 14.85 s | 2.0 ms | 2.4 ms | 16.2 ms | 11.6 ms |

(An earlier version of this table ran `rg -q`, which stops at the first match,
so rg searched one copy of the tree instead of all of them and its column
stayed flat at about 4 ms. Fixed in 0.2.2.)

- Exact-name and concept lookups stay roughly flat: symbol lookups are
  indexed equality and range scans on `symbols.symbol_lower` and
  `symbols.symbol_tail`, and concept queries go through the FTS5 inverted index.
  (Before schema 4, symbol lookups scanned every chunk and took 31.5 ms at 64×.)
- A common word grows with the number of chunks that contain it, because BM25
  has to score every match before it can pick the top 10. That is true of any
  BM25 engine. At 64× it is slower than rg (16 ms against 12 ms), while name
  and concept lookups stay around 2 ms as rg's time grows with the tree.
- The path-substring fallback (used only when the other tiers return fewer
  than `limit` results) still scans every chunk.
- Builds are linear in corpus size, and any change means a full rebuild; there
  are no incremental updates.
- At the sizes most people index (tens of MB), rg is fast enough that speed
  alone is not the reason to choose citegrep.

## When to Use citegrep — and When Not To

### Use citegrep when:

- **You want ranked, token-capped code search for LLMs without an embedding stack.**
  You get BM25 relevance ranking, Python AST symbols plus Go/JS/TS/Nix/shell
  definition names, trigram substring
  fallback, line numbers, and a 2,400-token budget for the results of each
  search (estimated, see design choice 3) using only Python and SQLite—no
  vector database, no GPU, no embedding API keys.
- **You need to search across multiple repositories with commit provenance.**
  Every match carries (repo, path, branch, commit SHA, line range), making it
  straightforward for an agent or reviewer to verify which revision a snippet
  came from.
- **You want to expose repositories to chat UIs (like Open WebUI) or sandboxed agents safely.**
  The server opens a pre-filtered SQLite snapshot strictly read-only (`mode=ro`),
  search runs no subprocesses, and without `--span-repo` the server never needs
  filesystem access to your live working trees or `.git` directories. Leave span
  retrieval off for chat UIs: Git history can hold secrets the index never saw.
- **You look up exact identifiers, dotted methods, or hyphenated filenames.**
  Unlike embedding search—which blurs `deploy_trees_sync_ff` into loosely related
  prose—`unicode61` with `_-.` kept inside tokens matches exact symbols cleanly.

### Do NOT use citegrep when:

These limits are measured, not assumed: the [gauntlet](benchmarks/gauntlet/)
runs 163 tasks chosen by fixed rules across the seven benchmark repositories,
with predictions committed before the harness ran
([predictions](benchmarks/gauntlet/PREDICTIONS.md),
[results](benchmarks/gauntlet/RESULTS.md)). Six of seven predictions held.
(Measured on 0.2.0. 0.2.1 did not change ranking: the benchmark gives identical hits on both.)

- **You are actively editing a single local repository in Claude Code, Codex, or your terminal.**
  Built-in ripgrep (`rg`) and `git grep` are already fast, zero-setup, and always
  reflect uncommitted edits on disk with zero indexing lag.
- **You already know the exact definition pattern.**
  `rg 'class Foo'` or `rg 'def bar'` returns one line, while citegrep returns up
  to 10 ranked snippets. On httpx that is about 24 tokens for rg against about
  1,600 for citegrep (see the [benchmark](#benchmark)).
- **You need every occurrence of something.** Results are ranked and capped,
  so citegrep returns about half the lines rg finds (median recall 0.35 at the
  default limit of 10, 0.53 at the maximum of 50) while using more tokens
  (1,603 and 2,390 against rg's 773). Before a refactor, use `rg` or an LSP
  (go-to-references).
- **You need a regular expression.** citegrep has no regex engine; a pattern
  typed as a query is searched as plain words (median recall 0.00).
- **You are searching for punctuation or operators** (`=>`, `::`, `&&`,
  `2>&1`, `${`). The tokenizer drops punctuation, so these queries are refused
  ("has no searchable terms"; recall 0.00 over 53 tasks).
- **Case matters.** Search ignores case: most results for `Request` were
  lines with `request` (median precision 0.20).
- **The file is new, uncommitted, or left out of the index.** citegrep reads
  Git repositories at their last indexed commit, and never sees files its
  filters skip. (rg has its own blind spot: it skips hidden directories such
  as `.github/` unless you pass `--hidden`.)
- **You need one search in a repository that has no index yet.** Building the
  index first made rg faster in all seven repositories.
- **You need true semantic / conceptual search across different vocabularies.**
  Searching "retry backoff" will not match a file that only uses "exponential
  sleep loop"—if you genuinely need synonym/intent matching across prose or
  unfamiliar codebases, you want embeddings.
- **You have a 100,000+ file monorepo with constant per-second churn.**
  citegrep rebuilds its SQLite snapshot per sync; for massive monorepos with
  sub-second freshness requirements, use Zoekt, Sourcegraph, or a
  language-server index.

## How it works: five design choices

![Architecture: citegrep index filters, chunks, names and indexes your repositories into one SQLite file; citegrep serve opens it read-only for MCP and OpenAPI clients](docs/images/architecture.svg)

![Query flow: symbol names, BM25 full text with fallbacks, trigram substrings and file paths, cut to a 2,400-token budget, with an annotated result header](docs/images/query-flow.svg)

### 1. SQLite FTS5 with two tokenizers

**Tokens.**

- The FTS5 table's `unicode61` tokenizer keeps `_`, `-` and `.` inside
  tokens, so `deploy_trees_sync_ff`, `RepoIndex.query` and
  `repo-index-server` are single, exactly matchable words, ranked with BM25.
- Next to the verbatim `content` column, a `terms` column holds the word parts
  of every compound identifier (`BasicAuth` → `basic auth`, `HTTPTransport` →
  `http transport`, `GZipDecoder` → `g gzip zip decoder`,
  `async_pre_call_hook` → `async pre call hook`), plus each multi-part segment
  of a dotted name whole (`exports.compileETag` → `compileetag`). Queries match
  `{content terms}`, so `basic auth header` reaches CamelCase and snake_case
  names, while snippets always come from `content`, unchanged.
- Matching is limited to those two columns, so a repo or branch name never
  matches every row.

**Search tiers**, in order:

1. **Definition names** (design choice 2): exact name, then method name, then
   prefix.
2. **BM25 full text.** If a plain-text query matches nothing, a dotted name
   such as `Command.AddCommand` is retried as its separate words, and a
   multi-word query as any of its words; those results are marked
   `match: "partial"`.
3. **Trigrams.** The same text is also in a `trigram` table, so a fragment such
   as `pre_call` still finds `async_pre_call_hook` when exact search comes up
   empty.
4. **Paths**, last and capped at 20 files, so a common word like `src` cannot
   crowd out real hits.

Tests, examples, docs, benchmarks and changelogs keep half their BM25 score
(`AUX_WEIGHT = 0.5`) and sort after source files among equal name matches, so
the file that defines something outranks the files that mention it most.

### 2. Python AST chunks, 50/10 windows for everything else

- **Python** is parsed with the standard `ast` module. Each top-level function
  is one chunk. Each class gets a header chunk (bases, docstring and
  attributes, up to the first method) plus one chunk per method, named
  `Class.method`. Remaining top-level code (imports, constants, wiring) is kept
  as `module` chunks, so files like `__init__.py` or `settings.py` are never
  dropped.
- **Everything else**, and any Python file that does not parse, is cut into
  50-line windows that overlap by 10 lines. Chunk boundaries never depend on
  fragile regex parsers.
- **Definition names, for ranking only.** Outside Python, line-anchored regexes
  find definitions: Go (`func`, methods as `Type.Method`, `type`),
  JavaScript/TypeScript (`function`, `class`, `exports.x =`,
  `X.prototype.y =`, `obj.m = function`, arrow-function constants,
  `interface`/`type`/`enum`), Nix (attributes set to
  `mkOption`/`mkEnableOption` or to a function) and shell functions (by
  extension or shebang). Comment lines and Go/JS backtick and Nix `''` strings
  are skipped. Each name is attached to the window that holds it (the later
  one, in an overlap); a match ranks that window first and starts its snippet
  at the definition. The windows never move, so a missed or false name can
  only change ranking, never which lines a result cites.

### 3. Token budgets at three characters per token

- Budgets are estimated as `chars/3`, which tracks the cl100k tokenizer closely
  on real code and errs on the safe side.
- Snippets default to 150 tokens (maximum 500), never exceed their budget, and
  are cut at whole lines only. When the matching line would fall outside the
  budget, the snippet starts just above it instead.
- The results of one search are capped at 2,400 tokens, counting each
  result's citation header and snippet (the text output's summary line and the
  JSON or MCP envelope come on top): once the next result would go over,
  citegrep stops and sets `truncated: true`.
- When as many results come back as `limit` allows, the response sets
  `limit_reached: true` (and says so in the text output): more matches may
  exist. Neither flag means the results are complete; see
  [When to use citegrep](#when-to-use-citegrep--and-when-not-to).
- Unknown search parameters are refused (a misspelled `reop` would otherwise
  silently search every repository), over MCP, the CLI and JSON request
  bodies; URL query-string keys that are not search parameters are ignored
  on `GET` and `POST /repo_search`.

Each snippet line, separated by `\n` (and only `\n`), is exactly one of two
forms:

- **A source line:** the 1-based line number right-aligned in five columns, then
  `| `, then the line's complete text (`%5d| text`). A line is shown whole or
  not at all; it is never shortened.
- **The omission marker:** a line that is exactly `…` (U+2026), with no number.
  It stands for one or more lines of the result's window that are not shown: at
  the start (the snippet begins below the window's first line), at the end, or
  in place of everything when not even the first line to show fits the budget.

Lines are counted and shown exactly as Git has them: a line ends at `\n` only,
and its text is the file's bytes as UTF-8, including a `\r` before the `\n`, a
bare `\r` and a leading byte-order mark. Line *n* of a snippet is line *n* of
`git show <commit>:<path>`. The one exception is bytes that are not valid
UTF-8 (and stray NULs): they are shown as U+FFFD. A result whose shown text
contains U+FFFD is marked `lossy: true` (and `lossy` in the text header); the
flag is conservative, so a file that really contains U+FFFD is marked too.
Exact source spans refuse a requested range containing a line that is not
valid UTF-8 (`not_utf8`) rather than show it inexactly; other ranges of the
same file are served.

The marker cannot be mistaken for source: a source line whose text is `…`
appears as `   12| …`, never as a bare `…`. Each result in the JSON also gives
`shown`: the first and last line numbers of the source lines in its snippet, as
`[first, last]`, or `null` when no whole line fit the budget. `shown` always
lies inside the window's `start_line`–`end_line`, and `snippet_truncated` is
true exactly when `shown` is `null` or does not cover that whole window.

### 4. Read-only serving, filtering before indexing

**Read-only serving.**

- The server opens the database with SQLite's `mode=ro` (plus `query_only`).
- Search never runs a subprocess: `repo_search` and `repo_status` read no
  files except the database and the optional status file. (With metrics
  enabled, the server also appends to its private metrics log and asks Git once
  at start-up for its own source commit.)
- Span retrieval runs read-only Git object commands, only for repositories
  allowlisted with `--span-repo`, and only when that flag is given; it is off by
  default. Without `--span-repo`, the server never needs your working trees or
  `.git` directories.

**Filtering before indexing.**

- Skipped without reading: denied directories (`.git`, `node_modules`, `dist`,
  `vendor`, `secrets`, Home Assistant's `.storage`, ...), symlinks, key and
  dotenv files, `secrets.yaml`/`secrets.yml`, databases, archives and media.
- Skipped by size or content: oversized, empty and binary files, and any
  whole file that looks like it contains a secret: database and broker DSNs with a
  password (`postgres`, `postgresql`, `mysql`, `redis`, `rediss`, `mongodb`,
  `mssql`, `amqp`, `amqps`, including `+driver` forms such as
  `postgresql+psycopg2://`), AWS, GitHub, GitLab, Slack, Google, Stripe live
  and npm keys, `sk-` keys, and PEM and OpenPGP private-key blocks.
- `user:password@` in an `http(s)://` URL is not a secret on its own: those are
  almost always examples in HTTP client code, docs and tests, and flagging them
  dropped whole source files (httpx's `_urls.py`, for one). A real token in
  such a URL is still caught by its own pattern.
- Files whose path is not valid UTF-8 are skipped and counted
  (`filtered_encoding`). Every file dropped as a secret is named in the build
  summary.

**HTTP hardening.**

- Binds `127.0.0.1` by default.
- DNS-rebinding defense: 403 for any non-loopback `Origin` (unless allowed with
  `--allowed-origin`) and for any `Host` header other than loopback, a bound
  address, `host.docker.internal` or an `--allowed-host` value.
- At most 64 connections at once (further connections are closed straight
  away), request bodies over 64 KiB get 413, and malformed input (a bad
  `Content-Length` or `Origin`, JSON nested over 64 levels, an unpaired UTF-16
  surrogate) gets 400, not an error trace.
- No long-lived SSE streams unless you pass `--legacy-sse`.

### 5. Atomic database swaps

- Each build writes a fresh database in a new private directory next to the
  target (`<db>.tmp.<random>/`), commits it in one transaction of parameterized
  inserts, `fsync`s it, and moves it into place with `os.replace`. Readers see
  the old index or the new one, never a half-built file.
- If any repository fails, the build stops and the live index is left
  byte-for-byte unchanged.
- A fingerprint of the inputs (Git HEADs, or file sizes and times for plain
  directories, plus settings and the citegrep version) is stored in the index,
  and unchanged inputs skip the rebuild unless you pass `--force`.

### Provenance: what gets indexed

- **Git repositories** are indexed from the `HEAD` commit (read with
  `git ls-tree` and `git cat-file`), not from the working tree, so each snippet
  matches the commit SHA it is cited with. Uncommitted and untracked changes
  are not indexed: commit them and re-run `citegrep index`. Indexing reads the
  local object store only: inherited `GIT_*` variables are dropped, `git
  replace` refs are ignored (the content is the commit's real tree), and there
  is no network access. A partial clone whose blobs are not all present fails
  with a clear error instead of fetching them.
- **Plain directories** are read from disk and recorded as `branch="local"`,
  `commit="untracked"`.

## Exact source spans (off by default)

Search returns ranked windows of the indexed `HEAD`. To dereference a citation
such as `repo@commit:path:start-end` instead, citegrep can read the exact lines
of one file at any commit from the Git object store, byte for byte as
`git show <commit>:<path>`:

```console
$ citegrep span --span-repo fixture=~/src/fixture \
    fixture 53a8a33582ff896058f8d28a44f4fdb19e7e2b1f app.py 59 61
== fixture@53a8a33582ff896058f8d28a44f4fdb19e7e2b1f:app.py:59-61 | blob 6dd0169b3714bfae377dd79a303e672bdd881ee1 | 120 line(s) | complete ==
   59| line 59 of v1
   60| line 60 of v1
   61| line 61 of v1
```

It is **disabled** unless you pass `--span-repo NAME=PATH` to `serve` or
`span`; that list is the allowlist, and callers name repositories, never paths.
With it, MCP clients get a third tool, `source_span`. Spans are capped at
1,000 lines or 256 KiB and refused, never cut, beyond that; every failure is a
typed error with no file content. Inputs, output format, error codes and the
read-only guarantees are in [docs/source-spans.md](docs/source-spans.md).

> **Warning: history can contain secrets the HEAD index never saw.** Span
> retrieval can reach any commit still in the object store, and the secret
> filter is a safety net, not a guarantee. Allowlist only repositories whose
> entire history you would show the client, and **do not enable span retrieval
> for chat UIs such as Open WebUI**.

## MCP support

Two tools, `repo_search` and `repo_status`, plus `source_span` when span
retrieval is enabled. All are annotated read-only, idempotent and closed-world,
with JSON Schema 2020-12 inputs. citegrep speaks MCP 2026-07-28 (stateless,
with `server/discover`) and the 2025-06-18 / 2025-11-25 revisions, over stdio
and Streamable HTTP. Over stdio, stdout carries only JSON-RPC; logs go to
stderr. Details per revision: [docs/mcp.md](docs/mcp.md).

The search tool's description and the server instructions (and the OpenAPI
`repo_search` description) name the indexed repositories, up to 20, so a
client knows what it can search without calling `repo_status` first. Set `--hide-repo-list` to omit this list from discovery descriptions.
Status and search can still reveal repository names, including by testing
guessed filters. For confidential names or content, limit access to the
server and index and enroll only repositories approved for that audience.

## Local retrieval metrics

Off by default. `--metrics-file PATH` on `serve` or `query` appends one JSONL
record per search to a private (`0600`) file: timings, search stages, result
counts, token estimates, truncation flags and the indexed commits. Queries and
filters are recorded only as SHA-256 digests and counts, never as text, and no
paths, snippets or credentials are stored. Use a separate file per client
(Claude Code, Codex, ...) to compare them. The record schema and setup:
[docs/metrics.md](docs/metrics.md).

## Development

The README images are generated by `python docs/images/build.py`. To refresh
the terminal screenshot, capture real output first, for example
`citegrep query "Command.AddCommand" --db index.db --limit 2 > out.txt`, then run
`python docs/images/build.py --terminal-output out.txt`.

```bash
python -m unittest discover -s tests -v
```

The suite uses only the standard library and real SQLite FTS5, and runs offline.
The Git provenance tests need a `git` binary and are skipped without one. CI
runs it on Python 3.11, 3.12 and 3.13.

## License

Apache License 2.0. See [LICENSE](LICENSE).
