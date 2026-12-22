# Citegrep 0.2.6

A maintenance release with fixes from Gemini's review of 0.2.5. Search
results, schema 6 databases and tool inputs are unchanged.

- `POST /repo_search` now refuses an unknown key even when its value is
  `null`, as MCP already did and as the OpenAPI schema says. A `null` value
  for an accepted parameter is still treated as absent.
- `source_span` checks the `.git` or `commondir` file it actually opened,
  so a file swapped after the first check is refused rather than read.
- Repository names in tool descriptions drop the same Unicode line
  separators that result headers escape.
- `docs/images/build.py` reads the 0.2.5 header, including its
  `shown` segment. The README images were rebuilt from real 0.2.5 output.
- The `max_snippet_tokens` description now tells models to raise it, or
  search for text from the missing lines, when a header says `(partial)`.
  In a real Open WebUI audit, a model stopped at partial config blocks
  without trying either.
- Two test classes that sat after `unittest.main()` now run when their
  files are run directly. CI already ran them.
