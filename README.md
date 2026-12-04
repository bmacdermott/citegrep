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
`async pre call hook`). Queries match `{content terms}`, so a multi-word query
such as `basic auth header` reaches CamelCase and snake_case names, while
returned snippets always come from `content` and are unchanged. The same text also goes into a
`trigram` table, so a fragment such as `pre_call` still finds
`async_pre_call_hook` when the exact search comes up empty. Python symbol names,
including `Class.method`, are stored next to each chunk and matched first. Path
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
lists the queries where rg wins. A 12-query set for httpx is included in
`benchmarks/queries/httpx.json`.

```bash
git clone --depth 1 --branch 0.28.1 https://github.com/encode/httpx /tmp/bench/httpx
python benchmarks/compare_grep.py --repo /tmp/bench/httpx --out bench-results/httpx.md
```

**Results** (citegrep 0.1.0, schema 4, Python 3.13, SQLite 3.53.1,
ripgrep 14.1.0, Linux x86_64; 12 queries × 20 runs; tokens are `chars/3`
estimates and per-query medians):

| Repository | Cold index | DB size | p50 citegrep / rg / git grep | Top-5 hits citegrep / rg | Tokens per query citegrep / rg / rg -C 5 |
|---|---|---|---|---|---|
| httpx 0.28.1 (Python, 125 files) | 0.37 s | 5.80 MiB | 1.1 ms / 5.4 ms / 4.1 ms | 11/12 / 8/12 | 1,504 / 60 / 529 |
| infra/config repo (multi-language) | pending | pending | pending | pending | pending |

The p50 for citegrep is the in-process search core; the `citegrep query` CLI is
34.2 ms p50 because it includes Python interpreter start-up.

Split by query type, the picture is very different:

| httpx query type | Top-5 hits citegrep / rg | Median tokens citegrep / rg / rg -C 5 |
|---|---|---|
| Symbol and dotted (8), rg given `class X` / `def y` | 8/8 / 8/8 | 1,571 / 24 / 219 |
| Concept (4), rg given one keyword | 3/4 / 0/4 | 986 / 1,742 / 9,856 |

- When you already know the exact definition pattern, `rg 'class Foo'` or
  `rg 'def bar'` finds it with a median of about 1.5% of citegrep's output,
  because citegrep returns up to 10 ranked snippets rather than one line. The
  gap closes when the pattern is common (`def stream`: 379 vs 390 tokens).
- For concept queries citegrep finds the definition rg misses and returns
  5–50× fewer tokens than `rg -C 5`.
- The one remaining miss, `basic auth header`, ranks
  `BasicAuth._build_auth_header` second, but the benchmark only counts a hit
  whose line range includes `class BasicAuth`, and the class header chunk is
  not in the top 5.
- One httpx file is still excluded: `tests/models/whatwg.json` (WHATWG URL test
  vectors) contains a `redis://user:password@` URL, which the DSN rule blocks
  by design. It is listed in `filtered_secret_files`.

### Scaling

rg reads every file on every query, so its cost grows with the size of the
tree; it starts so fast that this only matters on large corpora. citegrep pays
once to build the index and then looks things up. The table below indexes the
httpx source package copied 1, 4, 16 and 64 times (about 75,000 chunks at 64×)
and times each kind of query (mean of 20 runs, in-process; the rg column
includes about 3 ms of process start-up).

| Copies | Build | Exact name (`HTTPTransport`) | Concept (`basic auth header`) | Common word (`request`) | rg |
|---|---|---|---|---|---|
| 1× | 0.10 s | 0.6 ms | 0.4 ms | 0.8 ms | 4.5 ms |
| 4× | 0.39 s | 0.7 ms | 0.5 ms | 1.6 ms | 4.2 ms |
| 16× | 1.92 s | 0.6 ms | 0.7 ms | 2.7 ms | 5.4 ms |
| 64× | 7.60 s | 1.1 ms | 1.6 ms | 8.4 ms | 5.1 ms |

- Exact-name and concept lookups stay roughly flat: symbol lookups are
  indexed equality and range scans on `chunks.symbol_lower` and
  `chunks.symbol_tail`, and concept queries go through the FTS5 inverted index.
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
  You get BM25 relevance ranking, Python AST symbol extraction, trigram substring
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
