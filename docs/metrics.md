# Local retrieval metrics

[← README](../README.md)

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

Use an absolute path, as above: clients pass these args to citegrep as they
are, without a shell, so `~` is not expanded. On macOS the home directory is
`/Users/YOU`.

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
know (`printf %s acme/service-a | sha256sum`). A digest of a short query or filter can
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

## Agent-side measurements already on disk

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
