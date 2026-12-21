# Citegrep 0.2.5

Citegrep returns bounded, attributable source evidence for technical claims.
This release clarifies which lines the model actually saw and distinguishes
an unavailable repository from a search that found no indexed evidence.

- Text search headers report the displayed range separately from the indexed
  chunk. Partial excerpts mark omissions. The Git commit remains available
  for exact verification.
- An explicit repository filter outside the index returns
  `repository_not_indexed` through the CLI, MCP and HTTP. The error omits
  repository names. A scoped miss cannot establish absence from the source.
- Tool descriptions now explain when to use Citegrep to verify a claim.
  The [MCP documentation](mcp.md) shows native exploration followed by
  commit-pinned verification.

Existing schema 6 databases and MCP tool inputs are supported. The shared
response budget includes the expanded citation header for all transports.
A query can therefore return fewer ranked results, including via JSON.
See the [v0.2.4 compatibility notes](mcp.md#compatibility-with-v024).

The [evidence pilot](../benchmarks/evidence/README.md) is experimental.
It uses synthetic Git fixtures and a tool-neutral scoring rubric. The pilot
has not been run, so this release makes no claim of improved agent
effectiveness.
