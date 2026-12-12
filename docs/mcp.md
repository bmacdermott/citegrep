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

Over stdio, stdout carries only JSON-RPC messages. Logs go to stderr.
