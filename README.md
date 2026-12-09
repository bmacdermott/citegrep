# citegrep

Read-only code search for LLM agents and chat UIs. citegrep indexes one or more
local directories or Git repositories into a single SQLite file, then serves
ranked, line-numbered, commit-cited, token-budgeted snippets over:

- a CLI (`citegrep query`),
- MCP over stdio (Claude Code, Codex, OpenCode, desktop clients),
- MCP over Streamable HTTP (`/mcp`),
- an OpenAPI 3.0.3 tool server (`/openapi.json`, `/repo_search`) for Open WebUI.

Optionally, and off by default, it can also return the exact lines a citation
points to, at any commit, straight from Git (`citegrep span`, MCP
`source_span`; see [Exact source spans](#exact-source-spans-off-by-default)).

It is one small Python package with **zero dependencies**: Python 3.11+ and the
`sqlite3` module that ships with it (FTS5 with the trigram tokenizer, SQLite
3.34 or newer). No vector database, no embeddings, no GPU, no API keys.

Every result carries `(repo, path, branch, commit, kind, symbol, start_line,
end_line)`, so an agent or a reviewer can check exactly which revision a
snippet came from.

![citegrep query output: the Command.AddCommand method from cobra's command.go, cited with its line range, branch and commit, followed by a test file that calls it](docs/images/terminal.svg)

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
citegrep serve --db <index.db> --stdio [--span-repo NAME=PATH]
citegrep serve --db <index.db> --http [--bind 127.0.0.1] [--port 8890] [--status status.json]
               [--allowed-origin ORIGIN] [--allowed-host HOST] [--legacy-sse] [--span-repo NAME=PATH]
citegrep status --db <index.db> [--status status.json]
citegrep span <repo> <commit> <path> <start_line> <end_line> --span-repo NAME=PATH [--json]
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
`total_bytes`, and per-reason filter counts; `filtered_encoding` counts files
skipped because their path is not valid UTF-8). Files dropped by the secret
rules are also listed by relative path in `filters.filtered_secret_files`
(sorted; the matched text is never recorded), both per repository and in the
top-level totals, where each path is prefixed with `<repo>:` when more than
one repository is indexed. It exits 0 when the index was
built or was already up to date, and 1 when any repository failed. A failed
build leaves the existing index untouched.

## How it works: five design choices

![Architecture: citegrep index filters, chunks, names and indexes your repositories into one SQLite file; citegrep serve opens it read-only for MCP and OpenAPI clients](docs/images/architecture.svg)

![Query flow: symbol names, BM25 full text with fallbacks, trigram substrings and file paths, cut to a 2,400-token budget, with an annotated result header](docs/images/query-flow.svg)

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
and errs on the safe side. Snippets default to 150 tokens (maximum 500) and
never exceed their budget. They are cut at whole lines only. When the matching
line would fall outside the budget, the snippet starts just above it instead.
A whole response is capped at 2,400 tokens: once the next result would go
over, citegrep stops and sets `truncated: true`.

Each snippet line, separated by `\n` (and only `\n`), is exactly one of two
forms:

- **A source line:** the 1-based line number right-aligned in five columns, then
  `| `, then the line's complete text, byte for byte (`%5d| text`). A line is
  shown whole or not at all; it is never shortened.
- **The omission marker:** a line that is exactly `…` (U+2026), with no number.
  It stands for one or more lines of the result's window that are not shown: at
  the start (the snippet begins below the window's first line), at the end, or
  in place of everything when not even the first line to show fits the budget.

The marker cannot be mistaken for source. Every source line starts with its
number and `| `, so a source line whose text is `…` (or ends in `…`) appears as
`   12| …`, never as a bare `…`. Each result in the JSON also gives `shown`: the
first and last line numbers of the source lines in its snippet, as
`[first, last]`, or `null` when no whole line fit the budget. `shown` always
lies inside the window's `start_line`–`end_line`. `snippet_truncated` is true
exactly when `shown` is `null` or does not cover that whole window.

**4. Read-only serving with filtering before indexing.** The server opens the
database with SQLite's `mode=ro` (plus `query_only`). Search never runs a
subprocess: `repo_search` and `repo_status` read no files except the database
and the optional status file (with metrics enabled, the server also appends to
its private metrics log and asks Git once at start-up for its own source
commit). Span retrieval runs read-only Git object commands (`git cat-file` and
`git ls-tree`), only for repositories allowlisted with `--span-repo`, and only
when that flag is given; it is off by default (see
[Exact source spans](#exact-source-spans-off-by-default)). Without
`--span-repo`, the server never needs your working trees or `.git`
directories. Before anything is indexed, citegrep
skips denied directories (`.git`, `node_modules`, `dist`, `vendor`, `secrets`,
Home Assistant's `.storage`, ...), symlinks, binary files, empty files,
oversized files, key and dotenv files, `secrets.yaml`/`secrets.yml`, archives
and media. It also drops any whole file that looks like it contains
a secret: database and broker DSNs with a password (`postgres`, `postgresql`,
`mysql`, `redis`, `rediss`, `mongodb`, `mssql`, `amqp`, `amqps`, including
`+driver` forms such as `postgresql+psycopg2://`), AWS, GitHub, GitLab, Slack,
Google, Stripe live and npm keys, `sk-` keys, and PEM and OpenPGP private-key
blocks. `user:password@` in an
`http(s)://` URL is not treated as a secret on its own: those are almost
always examples in HTTP client code, docs and tests, and flagging them dropped
whole source files (httpx's `_urls.py`, for one). A real token in such a URL is
still caught by its own pattern. Every dropped file is named in the build
summary. Over HTTP it binds `127.0.0.1` by default. To block DNS
rebinding it answers 403 to any non-loopback `Origin` (unless allowed with
`--allowed-origin`) and to any `Host` header other than loopback, a bound
address, `host.docker.internal` or an `--allowed-host` value. It
handles at most 64 connections at once (further connections are closed
straight away), rejects request bodies over 64 KiB with 413, answers malformed
input (a bad `Content-Length` or `Origin`, JSON nested over 64 levels, or an
unpaired UTF-16 surrogate in a JSON string) with 400 instead of an error trace,
and does not hold long-lived SSE streams open unless you pass `--legacy-sse`.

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
  Indexing reads the local object store only, with the same isolation as
  span retrieval: inherited `GIT_*` variables are dropped, `git replace`
  refs are ignored (so the content is the commit's real tree), and there is
  no network access. A partial clone whose blobs are not all present fails
  with a clear error instead of fetching them.
- **Plain directories** are read from disk and recorded as `branch="local"`,
  `commit="untracked"`.

## Exact source spans (off by default)

Search returns ranked windows of the indexed `HEAD`. To dereference a citation
such as `repo@commit:path:start-end` instead, citegrep can read the exact lines
of one file at any commit from the Git object store:

```console
$ citegrep span --span-repo fixture=~/src/fixture \
    fixture 53a8a33582ff896058f8d28a44f4fdb19e7e2b1f app.py 59 61
== fixture@53a8a33582ff896058f8d28a44f4fdb19e7e2b1f:app.py:59-61 | blob 6dd0169b3714bfae377dd79a303e672bdd881ee1 | 120 line(s) | complete ==
   59| line 59 of v1
   60| line 60 of v1
   61| line 61 of v1
```

Span retrieval is **disabled** unless you pass `--span-repo NAME=PATH`
(repeatable) to `serve` or `span`. That list is the allowlist: the caller names
a repository, and its path comes only from your flags, never from the caller.
The index stores repository names and commits but not their locations, and span
retrieval never reads it (`citegrep span` takes no `--db`). With
`--span-repo`, `serve` (stdio or HTTP `/mcp`) lists a third MCP tool,
`source_span`, whose `repo` input is limited to the allowlisted names. It is
not in the OpenAPI document.

**Inputs.** `repo` (an allowlisted name), `commit` (a full lowercase hex
commit ID: 40 characters, or 64 in SHA-256 repositories created with
`git init --object-format=sha256`; refs and abbreviated IDs are refused), `path` (relative to
the repository root, for example `src/app.py`), and `start_line` and
`end_line` (1-based, inclusive).

**Output.** A header naming the repository, commit, path, range, blob SHA and
the file's total line count, then each line in the snippet format of
`repo_search` (`%5d| text`). `citegrep span --json` prints the same as JSON:
`repo`, `commit`, `path`, `blob`, `total_lines`, `final_newline`,
`start_line`, `end_line`, `shown`, `complete`, `bytes` and `lines` (a list of
`{"line": n, "text": ...}`). Line *n* is line *n* of
`git show <commit>:<path>`: lines are split on `\n` only, and each line's text
is its exact bytes as UTF-8, with a `\r` before the `\n` and a leading BOM
kept. A span is returned whole or not at all, so `complete` is always `true`,
`shown` always equals the requested range, and the `…` omission marker never
appears. (Search also treats a lone `\r` as a line break, so in a file with
old Mac line endings its line numbers differ from Git's and from spans.)
Repeated calls with the same arguments return identical bytes.

**Size cap.** At most **1,000 lines or 256 KiB (262,144 bytes)** of source
text, counted as the span's bytes in the file, line endings included,
whichever limit comes first. A larger span is refused with `span_too_large`,
never cut. Files over 4 MiB are refused (`file_too_large`) before they are
read.

**Errors.** Every failure is a typed error with no file content: an MCP result
with `isError: true` and the text `source_span error [<code>]: <message>`, or
for the CLI the same line on stderr (`--json` also prints
`{"error": "<code>", "message": ...}`) and exit status 2 (1 for `git_error`).

| Code | Meaning |
|---|---|
| `span_disabled` | No `--span-repo` was given |
| `invalid_argument` | An argument is missing, has the wrong type, or is not one of the five inputs |
| `unknown_repo` | `repo` is not on the allowlist |
| `invalid_commit` | `commit` is not a full lowercase hex commit ID (40 characters, or 64 for SHA-256) |
| `invalid_path` | `path` is empty, absolute, over 4,096 characters, contains a control character such as a newline, or has an empty, `.` or `..` component |
| `invalid_range` | `start_line` is below 1 or above `end_line` |
| `span_too_large` | Over 1,000 lines or 262,144 bytes |
| `excluded_path` | The file name (dotenv, key and keystore files, databases, archives, media, binaries) or a `secrets/` or `.storage/` directory is denied by the secret filter's name rules |
| `unknown_commit` | The commit is not in the object store, or the object is not a commit |
| `path_not_found` | Nothing exists at `path` in that commit |
| `not_a_file` | `path` is a directory, symlink or submodule in that commit |
| `file_too_large` | The file is over 4 MiB |
| `binary_file` | The file contains a NUL byte |
| `secret_detected` | The file's content matches a secret pattern (nothing about it is returned, not even its length) |
| `line_out_of_range` | `end_line` is past the file's last line (the error gives `total_lines`) |
| `not_utf8` | A line in the span is not valid UTF-8 |
| `unsafe_repo` | The allowlisted path is not the repository's top level (a subdirectory, or a work tree's `.git` directory), or the repository borrows objects from another one through `objects/info/alternates` |
| `git_error` | Git failed or timed out, or the allowlisted path is not a usable repository |

**Read-only guarantees.**

- Exactly four Git commands, each run as `git -C <allowlisted path>` without
  a shell and with a 10-second timeout: `git rev-parse` (the path is the
  repository itself, not a directory inside one, and where its alternates
  file is), `git cat-file --batch-check` (the
  commit exists and is a commit), `git ls-tree --full-tree -z --long <commit> --
  <path>` (the file's blob, mode and size) and `git cat-file blob <blob>`.
- Every inherited `GIT_*` environment variable is removed, then
  `GIT_NO_REPLACE_OBJECTS=1` (a `git replace` ref cannot swap in other
  content), `GIT_LITERAL_PATHSPECS=1` (the path is never pathspec magic),
  `GIT_NO_LAZY_FETCH=1` and `-c protocol.allow=never` (no network access, even
  in a partial clone) are set.
- Nothing is written, and the working tree, `HEAD` and the search index are
  never read.
- The secret filter is applied before anything is returned: the name rules
  before any Git command runs, then the binary and secret-content rules on the
  whole file, not just the requested lines.
- Git's own error output, which can name the repository path, goes to the
  server's stderr, never to the caller.

> **Warning: history can contain secrets the HEAD index never saw.** The
> search index reads only each repository's latest commit, but span retrieval
> can reach any commit still in the object store, including commits no branch
> points to. A file removed from `HEAD`, such as an accidentally committed
> config backup, is still in history, and the secret filter does not recognize
> every format. It is a safety net, not a guarantee. Allowlist only
> repositories whose entire history you would show the client, and **do not
> enable span retrieval for chat UIs such as Open WebUI**, or for any client
> whose users should not read that history.

## MCP support

citegrep exposes two tools: `repo_search` and `repo_status`, plus
`source_span` when span retrieval is enabled with `--span-repo`. All are
annotated `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`
and `openWorldHint: false`, and all use JSON Schema 2020-12 input schemas. Tool
errors, such as a bad `limit` or an unusable query, come back as results with
`isError: true`.

- **2026-07-28 (stateless).** `server/discover` returns `supportedVersions`,
  `capabilities`, `instructions`, `ttlMs`, `cacheScope` and the server name and version under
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

## Local retrieval metrics

Metrics are off by default. Add `--metrics-file PATH` to `serve` (stdio or
HTTP) or `query` to append one JSONL record per search that reaches the search
engine. The parent directory must already exist. citegrep creates the file
with mode `0600` and requires an existing destination to be an owner-only
regular file. Append failures leave search responses intact and produce at
most one generic stderr warning per server process. The index stays read-only,
and stdio stdout carries only JSON-RPC. The log grows until you rotate or
remove it.

For separate Codex and Claude Code logs, append the following flags to the
**existing** citegrep server arguments in each client's active registration,
keeping the same launcher and database:

| Client | Additional args |
|---|---|
| Codex (`[mcp_servers.citegrep].args` in `~/.codex/config.toml`) | `"--metrics-file", "/home/YOU/.cache/citegrep/codex-search.jsonl"` |
| Claude Code (the active `citegrep` registration's `args` array) | `"--metrics-file", "/home/YOU/.cache/citegrep/claude-search.jsonl"` |

Restart the clients after changing their registrations. For a fresh
registration, put the extra args after the server command in
`codex mcp add citegrep -- citegrep serve --stdio --db …` or
`claude mcp add --scope user citegrep -- citegrep serve --stdio --db …`.
User-scoped Claude Code registration can be overridden by a project-specific
one. Separate destinations identify the installation even when MCP client
metadata is unavailable.

Each schema-version-2 record includes the completion timestamp (UTC),
monotonic search time in milliseconds (validation through result construction,
excluding metrics I/O and transport), citegrep version and source commit,
indexed revisions, search stages attempted in order, returned count, the
existing `chars/3` estimate for snippets and citations, three truncation flags
(response budget, result limit, and any returned snippet), and a zero-result
flag for successful empty responses. Errors contain the status and a fixed
category. Success-only fields are `null` on errors. Version 2 adds a
`request` object describing what was asked without storing it: the SHA-256 of
the query plus its length and word count, the `limit` and `max_snippet_tokens`
in effect, and SHA-256 digests of any `repo`, `extension` and `path_glob`
filters (`null` when absent). For rejected requests these come from the raw
values. It also adds `request_seq` (1, 2, 3, … per stdio session, per process
for HTTP and CLI), `index_built_at` from the index that answered, and
`citegrep_source_dirty` (below). The result-limit flag
describes candidates collected by the ranked search. `repo_status` and
requests rejected by transport or JSON-RPC validation do not write records.

Indexed revisions map SHA-256 hashes of the repository aliases to full commit
IDs or `untracked` for plain directories. The repo filter digest uses the same
hash, so the two can be joined; to identify a hash, compute it for a name you
know (`printf %s medina | sha256sum`). A digest of a short query or filter can
be confirmed by guessing, so treat the log as private. They come from the index opened for
that search and are `null` if its metadata could not be read. The source commit
comes from the loaded checkout's Git HEAD or installed VCS provenance when
available. For a checkout (including an editable install, where the working
tree is the running code), `citegrep_source_dirty` is `true` when the working
tree differs from HEAD, untracked files included; it is `null` when unknown.
Both are read once at start-up by running `git`, the only subprocess the server
starts apart from span retrieval (which is off by default), and only when
metrics are enabled without
`--metrics-source-revision`. For a known build
without provenance, pass `--metrics-source-revision FULL_COMMIT_ID` using the
commit actually built. Otherwise the field is `null`.

Client name and version come from the individual request's MCP `clientInfo`
metadata for 2026-07-28, or the `initialize` request for legacy stdio. These are
self-reported fields. Legacy HTTP cannot associate its initialize request with
later requests, and HTTP OpenAPI and CLI calls have no MCP identity. Missing
or malformed values are `null`. Each stdio connection gets a random
`session_id`, which groups queries within that connection. It is independent
of the harness conversation ID and is `null` for HTTP and CLI. Records omit
queries, filters, repository aliases, branches, paths, source snippets,
request IDs, credentials, and error messages; queries and filters appear
only as the digests and counts described above.

### Agent-side measurements already on disk

The following fields were observed in local Codex 0.174.0 and Claude Code
2.1.336 records. Availability depends on the client version and whether it
persisted the session. These records can contain prompts, tool arguments, and
tool outputs. citegrep does not read them.

- **Codex** writes rollouts under `~/.codex/sessions/`. The `token_count`
  events expose `last_token_usage` and cumulative `total_token_usage` with
  input, cached input, cache-write input, output, reasoning output, and total
  tokens. Use the latest cumulative snapshot for a session total. Function
  and custom tool calls are paired with their outputs by `call_id`. In the
  local `thread_history_1.sqlite`, `thread_items` also has `mcpToolCall` items
  with server, tool, completion status, and duration, keyed by thread and
  turn. `state_5.sqlite` has a per-thread `tokens_used` field.
- **Claude Code** writes transcripts under `~/.claude/projects/`.
  Assistant messages carry model and usage data, including input, output,
  cache-read input, and cache-creation input tokens. Usage may repeat across
  transcript rows for one response. Group by session and assistant
  `message.id` before aggregating and use the final usage for each message.
  Count distinct `tool_use.id` values by tool name and join to
  `tool_result.tool_use_id` for completion and error data. Use transcript
  timestamps for approximate timing when needed.
  [Claude Code session documentation](https://code.claude.com/docs/en/how-claude-code-works#work-with-sessions)

The harness counters measure model usage across a conversation. citegrep's
estimate measures only returned retrieval content. You can compare events
by installation, timestamps, and tool order, but the MCP connection ID
does not provide an exact join to harness records.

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
defined; for concept queries it gets one keyword. The httpx set came with the
project; the other six were written before looking at each repository's code,
and only the expected file and line were checked afterwards.

![Top-5 hit rates for citegrep and rg on seven repositories](docs/images/benchmark.svg)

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

- **You are actively editing a single local repository in Claude Code, Codex, or your terminal.**
  Built-in ripgrep (`rg`) and `git grep` are already fast, zero-setup, and always
  reflect uncommitted edits on disk with zero indexing lag.
- **You already know the exact definition pattern.**
  `rg 'class Foo'` or `rg 'def bar'` returns one line, while citegrep returns up
  to 10 ranked snippets. On httpx that is about 24 tokens for rg against about
  1,500 for citegrep (see the benchmark above).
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
