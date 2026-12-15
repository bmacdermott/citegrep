# Exact source spans (off by default)

[← README](../README.md)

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
| `unsafe_repo` | The allowlisted path is not the repository's top level (a subdirectory, or a work tree's `.git` directory), or its `.git` entry is neither a directory nor a `gitdir:` file, or the repository has an `objects/info/alternates` entry that is not an empty regular file (any content, a symlink, a pipe), through which Git would read another repository's objects. This is checked from the directory layout before any Git command runs, because Git opens that file itself |
| `git_error` | Git failed or timed out, or the allowlisted path is not a usable repository |

**Read-only guarantees.**

- Exactly four Git commands, each run as `git -C <allowlisted path>` without
  a shell and with a 10-second timeout: `git rev-parse` (the path is the
  repository itself, not a directory inside one, and Git agrees on where its
  alternates file is; that file is checked from the directory layout before
  any Git command runs), `git cat-file --batch-check` (the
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
