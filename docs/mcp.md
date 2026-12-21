# MCP support

[← README](../README.md)

citegrep exposes two tools: `repo_search` and `repo_status`, plus
`source_span` when span retrieval is enabled with `--span-repo`. The
`repo_search` description and the server instructions end with
`Indexed repositories: a, b, c.` (at most 20 names, then "and N more"), read
from the index on each request, so a newly indexed repository appears without
a restart; `--hide-repo-list` leaves the sentence out. All are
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

Over stdio, stdout carries only JSON-RPC messages. Logs go to stderr. Each
message is one line of at most 1 MiB (1,048,576 bytes, counting the
terminating newline). A longer line is answered with a JSON-RPC parse error
(`-32700`, "line too long"), skipped without being held in memory, and the
session continues with the next line.

`repo_search` refuses arguments it does not accept (`query`, `limit`,
`max_snippet_tokens`, `repo`, `extension`, `path_glob`), naming them in the
error. The same holds for the JSON body of `POST /repo_search` on the OpenAPI
server; URL query-string keys on `GET` and `POST /repo_search` that are not
search parameters are ignored, so a cache-busting key does not break a
request.

## Verifying a technical claim

In a Git checkout of Citegrep, use native search to locate the response
budget and then record the commit you are investigating.

```sh
rg -n -F RESPONSE_TOKENS_BUDGET src/citegrep/search.py
git rev-parse HEAD
```

If that revision is indexed under `citegrep`, search for contextual evidence.

```json
{"repo":"citegrep","query":"RESPONSE_TOKENS_BUDGET","path_glob":"src/citegrep/search.py"}
```

Check the commit on the returned result. Cite the displayed lines that
support your claim. If the excerpt omits the controlling condition, request
the exact surrounding lines with `source_span` where enabled, or use
`git show <full-commit>:src/citegrep/search.py` to inspect the same revision.

## Compatibility with v0.2.4

- An explicit unavailable repository filter returns HTTP 400 with an error
  string beginning `repository_not_indexed:`, MCP `isError`, or a nonzero
  CLI exit. A known repository with no indexed files still returns an empty
  success. The error omits both indexed names and the requested name.
  `--hide-repo-list` only suppresses the discovery list. Status and searches
  can reveal membership. Restrict server and index access as appropriate.
- Text headers retain the chunk range and append `shown N-M` or `shown none`.
  A `(partial)` label and standalone … lines identify omissions within a
  chunk. Ranked misses cannot establish absence from the source.
- The shared 2,400-token estimate counts text citation headers and snippets,
  even for JSON and OpenAPI responses that do not print the text headers.
  The added range text can reduce `total` and change `truncated` and
  `budget.response_tokens`. Successful JSON field definitions remain the same.
- This release reads existing schema 6 indexes. The version participates in
  the index build fingerprint. A later index invocation can rebuild, including
  one started by an existing timer or other scheduled refresh. Serving alone
  does not rebuild an index.
