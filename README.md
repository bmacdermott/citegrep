# citegrep

Read-only code search for LLM agents and chat UIs. citegrep indexes one or more
local directories or Git repositories into a single SQLite file, then serves
ranked, line-numbered, commit-cited, token-budgeted snippets over:

- a CLI (`citegrep query`),
- MCP over stdio (Claude Code, Codex, OpenCode, desktop clients),
- MCP over Streamable HTTP (`/mcp`),
- an OpenAPI 3.0.3 tool server (`/openapi.json`, `/repo_search`) for Open WebUI.

It is one small Python package with **zero dependencies**: Python 3.11+ and the
`sqlite3` module that ships with it (FTS5 with the trigram tokenizer, SQLite
3.34 or newer). No vector database, no embeddings, no GPU, no API keys.

Every result carries `(repo, path, branch, commit, kind, symbol, start_line,
end_line)`, so an agent or a reviewer can check exactly which revision a
snippet came from.

## Install

From a clone (not yet published to PyPI):

```bash
pip install .            # or: pipx install .
citegrep --version
```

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
citegrep serve --db <index.db> --stdio
citegrep serve --db <index.db> --http [--bind 127.0.0.1] [--port 8890] [--status status.json]
               [--allowed-origin ORIGIN] [--allowed-host HOST] [--legacy-sse]
citegrep status --db <index.db> [--status status.json]
```

`--config repos.json` indexes several repositories in one build. Relative paths
are resolved against the config file:

```json
{"repos": [
  {"path": "../service-a", "name": "acme/service-a"},
  {"path": "../infra"}
]}
```

`citegrep index` prints a JSON build summary to stdout (files, chunks,
`total_bytes`, and per-reason filter counts). Files dropped by the secret
rules are also listed by relative path in `filters.filtered_secret_files`
(sorted; the matched text is never recorded), both per repository and in the
top-level totals, where each path is prefixed with `<repo>:` when more than
one repository is indexed. It exits 0 when the index was
built or was already up to date, and 1 when any repository failed. A failed
build leaves the existing index untouched.

## How it works: five design choices

**1. SQLite FTS5 with two tokenizers.** Chunk text goes into an FTS5 table whose
`unicode61` tokenizer keeps `_`, `-` and `.` inside tokens. That makes
`deploy_trees_sync_ff`, `RepoIndex.query` and `repo-index-server` single,
exactly matchable words, ranked with BM25. Next to the verbatim `content`
column, a `terms` column holds the word parts of every compound identifier in
the chunk (`BasicAuth` → `basic auth`, `HTTPTransport` → `http transport`,
`GZipDecoder` → `g gzip zip decoder`, `async_pre_call_hook` →
`async pre call hook`), plus each multi-part segment of a dotted name whole
(`exports.compileETag` → `compileetag`), so a bare name reaches a definition
written with a prefix. Queries match `{content terms}`, so a multi-word query
such as `basic auth header` reaches CamelCase and snake_case names, while
returned snippets always come from `content` and are unchanged. The same text also goes into a
`trigram` table, so a fragment such as `pre_call` still finds
`async_pre_call_hook` when the exact search comes up empty. Definition names
(see design choice 2) are matched first, by exact name, then method name, then
prefix. When a plain-text query matches nothing, a dotted name such as
`Command.AddCommand` is retried as its separate words, and a multi-word query
is retried as any-of its words; those results are marked `match: "partial"`.
Tests, examples, docs, benchmarks and changelogs keep half their BM25 score
(`AUX_WEIGHT = 0.5`) and sort after source files among equal name matches, so
the file that defines something outranks the files that mention it most. Path
matches come last and are capped at 20 files, so a common word like `src`
cannot crowd out real hits. Matching is limited to the `content` and `terms`
columns, so a repo or branch name never matches every row.

**2. Python AST chunks, 50/10 windows for everything else.** Python files are
parsed with the standard `ast` module. Each top-level function is one chunk.
Each class gets a header chunk (bases, docstring and attributes, up to the first
method) plus one chunk per method, named `Class.method`. All remaining
top-level code (imports, constants, wiring) is kept as `module` chunks, so files
like `__init__.py` or `settings.py` are never dropped. Every other file, and any
Python file that does not parse, is cut into 50-line windows that overlap by 10
lines. Chunk boundaries never depend on fragile regex parsers.

Outside Python, line-anchored regexes find definition names for **ranking
only**: Go (`func`, methods as `Type.Method`, `type`), JavaScript/TypeScript
(`function`, `class`, `exports.x =`, `X.prototype.y =`, `obj.m = function`,
arrow-function constants, `interface`/`type`/`enum`), Nix (attributes set to
`mkOption`/`mkEnableOption` or to a function) and shell functions (by extension
or shebang). Comment lines and Go/JS backtick and Nix `''` strings are skipped.
Each name is stored with its line in a `symbols` table and attached to the
window that holds it (the later one, in an overlap); a match on that name ranks
the window first and starts its snippet at the definition. The windows
themselves never move, so a missed or false name can only change ranking, never
which lines a result cites.

**3. Token budgets measured at three characters per token.** Budgets are
estimated as `chars/3`, which tracks the cl100k tokenizer closely on real code
and errs on the safe side. Snippets default to 150 tokens (maximum 500) and are
cut at whole lines, each prefixed with its 1-based line number, with a trailing
`…` line when cut. When the matching line would fall outside the budget, the
snippet starts just above it instead. A whole response is capped at 2,400
tokens: once the next result would go over, citegrep stops and sets
`truncated: true`.

**4. Read-only serving with filtering before indexing.** The server opens the
database with SQLite's `mode=ro` (plus `query_only`), runs no subprocesses, and
reads no files except the database and the optional status file. It never needs
your working trees or `.git` directories. Before anything is indexed, citegrep
skips denied directories (`.git`, `node_modules`, `dist`, `vendor`, `secrets`,
...), symlinks, binary files, empty files, oversized files, key and dotenv
files, archives and media. It also drops any whole file that looks like it contains
a secret: database and broker DSNs with a password (`postgres`, `postgresql`,
`mysql`, `redis`, `mongodb`, `mssql`, `amqp`, `amqps`, including `+driver`
forms such as `postgresql+psycopg2://`), AWS, GitHub, GitLab, Slack and Google
keys, `sk-` keys, and PEM private-key blocks. `user:password@` in an
`http(s)://` URL is not treated as a secret on its own: those are almost
always examples in HTTP client code, docs and tests, and flagging them dropped
whole source files (httpx's `_urls.py`, for one). A real token in such a URL is
still caught by its own pattern. Every dropped file is named in the build
summary. Over HTTP it binds `127.0.0.1` by default. To block DNS
rebinding it answers 403 to any non-loopback `Origin` (unless allowed with
`--allowed-origin`) and to any `Host` header other than loopback, a bound
address, `host.docker.internal` or an `--allowed-host` value. It
rejects request bodies over 64 KiB with 413, and does not hold long-lived SSE
streams open unless you pass `--legacy-sse`.

**5. Atomic database swaps.** Each build writes a fresh database next to the
target (`<db>.tmp.<pid>`), commits it in one transaction of parameterized
inserts, `fsync`s it, and moves it into place with `os.replace`. Readers see
either the old index or the new one, never a half-built file. If any
repository fails, the build stops and the live index is left byte-for-byte
unchanged. A fingerprint of the inputs (Git HEADs, or file sizes and times for
plain directories, plus settings) is stored in the index, and unchanged inputs
skip the rebuild unless you pass `--force`.

### Provenance: what gets indexed

- **Git repositories** are indexed from the `HEAD` commit (read with
  `git ls-tree` and `git cat-file`), not from the working tree. Each snippet
  then matches the commit SHA it is cited with. Uncommitted and untracked
  changes are not indexed. Commit them and re-run `citegrep index`.
- **Plain directories** are read from disk and recorded as `branch="local"`,
  `commit="untracked"`.

## MCP support

citegrep exposes two tools: `repo_search` and `repo_status`. Both are annotated
`readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true` and
`openWorldHint: false`, and both use JSON Schema 2020-12 input schemas. Tool
errors, such as a bad `limit` or an unusable query, come back as results with
`isError: true`.

- **2026-07-28 (stateless).** `server/discover` returns `supportedVersions`,
  `capabilities`, `instructions` and the server name and version under
  `_meta["io.modelcontextprotocol/serverInfo"]`. Results carry
  `resultType: "complete"`, and `tools/list` adds `ttlMs` and
  `cacheScope: "public"`. Over HTTP, a request with
  `MCP-Protocol-Version: 2026-07-28` must send `Mcp-Method` (and, for
  `tools/call`, `Mcp-Name`) headers that match the JSON-RPC body; a missing or
  mismatched header gets HTTP 400 with JSON-RPC error `-32020`. `GET /mcp`
  returns 405.
- **2025-06-18 / 2025-11-25.** `initialize`, `notifications/initialized` (HTTP
  202 with an empty body), `ping`, `tools/list`, `tools/call`. POST responses use
  SSE framing (`X-Accel-Buffering: no`) when the client accepts only
  `text/event-stream`, and plain JSON otherwise. Responses keep the 2025 shape
  (no `resultType`).

Over HTTP, the revision is taken from each request's `MCP-Protocol-Version`
header; a request without one is answered in the 2025 shape. Over stdio, a
session that opens with `initialize` keeps the version it negotiated, and any
other session is treated as 2026-07-28.

Over stdio, stdout carries only JSON-RPC messages. Logs go to stderr.

## Benchmark

`benchmarks/compare_grep.py` compares citegrep with `rg` and `git grep` on local
clones. It reports cold index time and size, p50/p95 query latency, output size
in tokens, and whether the canonical definition is in the top 5 hits. It also
lists the queries where rg wins. Query sets for seven public repositories are in
`benchmarks/queries/`.

```bash
git clone --depth 1 --branch 0.28.1 https://github.com/encode/httpx /tmp/bench/httpx
python benchmarks/compare_grep.py --repo /tmp/bench/httpx --out bench-results/httpx.md
```

Each query names what an agent would ask citegrep and what it would `rg` for.
For exact names, rg is given the definition pattern (`class X`, `func (c *T) M`,
`x = function`), which assumes the agent already knows how the name is
defined; for concept queries it gets one keyword. All queries were written
before looking at the code; only the expected file and line were checked
afterwards.

**Results** (citegrep 0.1.0, schema 5, Python 3.13, SQLite 3.53.1,
ripgrep 14.1.0, Linux x86_64; 20 runs per query; tokens are `chars/3`
estimates and per-query medians). The first four repositories were used to
find and fix ranking problems, so they flatter citegrep; the last three are a
**held-out** set, written and run only after those fixes, with "before" showing
schema 4 on the same queries.

| Repository | Language | Top-5 hits citegrep / rg | Exact names citegrep / rg | Concept citegrep / rg | Median tokens citegrep / rg / rg -C 5 |
|---|---|---|---|---|---|
| httpx 0.28.1 | Python | 11/12 / 8/12 | 8/8 / 8/8 | 3/4 / 0/4 | 1,500 / 59 / 529 |
| cobra 1.8.1 | Go | 10/12 / 7/12 | 6/6 / 6/6 | 4/6 / 1/6 | 1,675 / 174 / 1,021 |
| express 4.21.2 | JavaScript | 9/12 / 7/12 | 7/7 / 7/7 | 2/5 / 0/5 | 1,594 / 28 / 156 |
| disko | Nix | 8/11 / 4/11 | 3/3 / 0/3 | 5/8 / 4/8 | 1,227 / 1,180 / 5,466 |
| bubbletea (held out) | Go | 11/12 / 7/12 (before: 4/12) | 7/7 / 7/7 | 4/5 / 0/5 | 1,596 / 26 / 195 |
| ky (held out) | TypeScript | 7/10 / 6/10 (before: 1/10) | 4/4 / 4/4 | 3/6 / 2/6 | 1,643 / 3,013 / 15,896 |
| neofetch (held out) | shell | 9/10 / 7/10 (before: 6/10) | 5/5 / 5/5 | 4/5 / 2/5 | 1,106 / 447 / 1,858 |

Totals: 38/47 against rg's 26/47 on the first four, and 27/32 (up from 11/32)
against rg's 20/32 on the held-out three. Per repository, cold indexing takes
0.16–0.56 s, the database is 2.9–10.9 MiB, and the citegrep search core answers
in 1.1–1.5 ms p50 against 4.7–6.7 ms for rg (the `citegrep query` CLI adds about
33 ms of Python start-up).

- **Exact names:** citegrep finds 40/40 and rg 37/40 (it misses disko's three
  Nix options, which have no definition keyword to grep for). When you already
  know the definition pattern, `rg 'class Foo'` or `rg 'func (c *T) Bar'` answers in
  tens of tokens where citegrep returns up to 10 ranked snippets (about 1,500
  tokens). The gap closes when the pattern is common (`def stream`: 379 vs 390
  tokens).
- **Concept queries:** citegrep finds 25/39 against rg's 9/39, usually with far
  fewer tokens than `rg -C 5`.
- **Known misses** include `basic auth header` on httpx (ranks
  `BasicAuth._build_auth_header` second; the benchmark only counts the
  `class BasicAuth` line) and ky's hook and progress options, which are defined
  as TypeScript type members rather than functions.
- One httpx file is still excluded: `tests/models/whatwg.json` (WHATWG URL test
  vectors) contains a Redis URL with a user name and password, which the DSN
  rule blocks by design. It is listed in `filtered_secret_files`.

### Scaling

rg reads every file on every query, so its cost grows with the size of the
tree; it starts so fast that this only matters on large corpora. citegrep pays
once to build the index and then looks things up. The table below indexes the
httpx source package copied 1, 4, 16 and 64 times (about 75,000 chunks at 64×)
and times each kind of query (mean of 20 runs, in-process; the rg column
includes about 3 ms of process start-up).

| Copies | Build | Exact name (`HTTPTransport`) | Concept (`basic auth header`) | Common word (`request`) | rg |
|---|---|---|---|---|---|
| 1× | 0.12 s | 0.7 ms | 0.4 ms | 1.1 ms | 4.1 ms |
| 4× | 0.45 s | 1.2 ms | 0.7 ms | 1.8 ms | 4.4 ms |
| 16× | 2.20 s | 1.1 ms | 1.2 ms | 2.8 ms | 4.4 ms |
| 64× | 9.04 s | 1.4 ms | 1.7 ms | 8.7 ms | 4.4 ms |

- Exact-name and concept lookups stay roughly flat: symbol lookups are
  indexed equality and range scans on `symbols.symbol_lower` and
  `symbols.symbol_tail`, and concept queries go through the FTS5 inverted index.
  (Before schema 4, symbol lookups scanned every chunk and took 31.5 ms at 64×.)
- A common word grows with the number of chunks that contain it, because BM25
  has to score every match before it can pick the top 10. That is true of any
  BM25 engine.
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
  fallback, line numbers, and a hard 2,400-token response cap using only Python
  and SQLite—no vector database, no GPU, no embedding API keys.
- **You need to search across multiple repositories with commit provenance.**
  Every match carries (repo, path, branch, commit SHA, line range), making it
  straightforward for an agent or reviewer to verify which revision a snippet
  came from.
- **You want to expose repositories to chat UIs (like Open WebUI) or sandboxed agents safely.**
  The server opens a pre-filtered SQLite snapshot strictly read-only (`mode=ro`),
  runs zero subprocesses, and never needs filesystem access to your live working
  trees or `.git` directories.
- **You look up exact identifiers, dotted methods, or hyphenated filenames.**
  Unlike embedding search—which blurs `deploy_trees_sync_ff` into loosely related
  prose—`unicode61` with `_-.` kept inside tokens matches exact symbols cleanly.

### Do NOT use citegrep when:

- **You are actively editing a single local repository in Claude Code, Codex, or your terminal.**
  Built-in ripgrep (`rg`) and `git grep` are already fast, zero-setup, and always
  reflect uncommitted edits on disk with zero indexing lag.
- **You already know the exact definition pattern.**
  `rg 'class Foo'` or `rg 'def bar'` returns one line, while citegrep returns up
  to 10 ranked snippets. On httpx that is about 24 tokens for rg against about
  1,500 for citegrep (see the benchmark above).
- **You need arbitrary regular expressions or exhaustive caller lists.**
  FTS5 is not a regex engine, and citegrep intentionally truncates output at a
  token budget. If you need every occurrence of `foo_bar` before a refactor, use
  `rg` or an LSP (go-to-references).
- **You need true semantic / conceptual search across different vocabularies.**
  Searching "retry backoff" will not match a file that only uses "exponential
  sleep loop"—if you genuinely need synonym/intent matching across prose or
  unfamiliar codebases, you want embeddings.
- **You have a 100,000+ file monorepo with constant per-second churn.**
  citegrep rebuilds its SQLite snapshot per sync; for massive monorepos with
  sub-second freshness requirements, use Zoekt, Sourcegraph, or a
  language-server index.

## Development

```bash
python -m unittest discover -s tests -v
```

The suite uses only the standard library and real SQLite FTS5, and runs offline.
The Git provenance tests need a `git` binary and are skipped without one. CI
runs it on Python 3.11, 3.12 and 3.13.

## License

Apache License 2.0. See [LICENSE](LICENSE).
