"""Exact source spans from the Git object store: the MCP ``source_span`` tool
and ``citegrep span``.

This is the only code in citegrep that runs a subprocess to answer a request,
and it is off unless repositories are allowlisted with ``--span-repo
NAME=PATH``. Search (``repo_search``, ``repo_status``) never imports this
module: the CLI builds a :class:`SpanReader` and hands it to the server.

Guarantees:

* **Allowlist only.** The caller names a repository; the path comes from the
  operator's ``--span-repo`` list, never from the caller and never from the
  index (which does not store repository paths).
* **Object store only.** Three read-only Git commands, each run as
  ``git -C <allowlisted path>`` with ``shell=False`` and a timeout:
  ``cat-file --batch-check`` (the commit exists and is a commit),
  ``ls-tree --full-tree -z --long <commit> -- <path>`` (the blob, its mode and
  size) and ``cat-file blob <blob>`` (the content). The working tree, ``HEAD``
  and the search index are never read; nothing is written and nothing is
  fetched (``protocol.allow=never``, ``GIT_NO_LAZY_FETCH``).
* **Clean environment.** Every inherited ``GIT_*`` variable is removed, then
  ``GIT_NO_REPLACE_OBJECTS=1`` (``git replace`` cannot substitute content) and
  ``GIT_LITERAL_PATHSPECS=1`` (the path is a path, never pathspec magic).
* **Filtered.** Paths the indexer's name rules deny, paths under a
  ``secrets/`` or ``.storage/`` directory (the indexer's ``SECRET_DIRS``),
  binary blobs and blobs matching a secret pattern
  are refused without returning any content.
* **Whole lines, exact bytes, no partial spans.** Lines are split on ``\\n``
  only, so line *n* is line *n* of ``git show <commit>:<path>``; a line's text
  is its bytes as strict UTF-8 (a CR before the ``\\n`` and a BOM are kept).
  A span over :data:`SPAN_MAX_LINES` lines or :data:`SPAN_MAX_BYTES` bytes is
  refused, never cut.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
from typing import Any, Mapping

from citegrep.filter import (
    DEFAULT_MAX_FILE_BYTES,
    SECRET_DIRS,
    decode_text,
    find_secret,
    is_denied_name,
)
from citegrep.search import header_safe, numbered_line

SPAN_MAX_LINES = 1000
SPAN_MAX_BYTES = 256 * 1024
SPAN_MAX_FILE_BYTES = DEFAULT_MAX_FILE_BYTES
GIT_TIMEOUT_SECONDS = 10.0
MAX_PATH_LEN = 4096

# A full commit ID: 40 hex digits (SHA-1 repositories) or 64 (SHA-256,
# `git init --object-format=sha256`). The repository decides which is real:
# the wrong length for it is simply not in its object store.
COMMIT_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_OID_RE = re.compile(rb"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
SPAN_ARGUMENTS = ("repo", "commit", "path", "start_line", "end_line")
_REGULAR_MODES = (b"100644", b"100755")

# Every error the operation can return, in the order the checks run. Each is
# distinct, and none carries file content.
ERROR_CODES = {
    "span_disabled": "span retrieval is not enabled (no --span-repo was given)",
    "invalid_argument": "an argument is missing, has the wrong type, or is not one of "
    + ", ".join(SPAN_ARGUMENTS),
    "unknown_repo": "repo is not on the span allowlist",
    "invalid_commit": "commit is not a full lowercase hex commit ID (40 characters, or 64 for "
    "SHA-256 repositories)",
    "invalid_path": "path is empty, absolute, too long, has a control character, or has an "
    "empty, '.' or '..' component",
    "invalid_range": "start_line is less than 1 or greater than end_line",
    "span_too_large": "the span is over %d lines or %d bytes" % (SPAN_MAX_LINES, SPAN_MAX_BYTES),
    "excluded_path": "the file name, or a secrets/ or .storage/ directory, is denied by the "
    "secret filter",
    "unknown_commit": "the commit is not in the repository's object store, or is not a commit",
    "path_not_found": "nothing exists at path in that commit",
    "not_a_file": "path is a directory, symlink or submodule in that commit",
    "file_too_large": "the file is over %d bytes" % SPAN_MAX_FILE_BYTES,
    "binary_file": "the file contains a NUL byte",
    "secret_detected": "the file's content matches a secret pattern; no content is returned",
    "line_out_of_range": "end_line is past the file's last line",
    "not_utf8": "a line in the span is not valid UTF-8",
    "unsafe_repo": "the allowlisted path is not a repository's top level, or its object store "
    "borrows objects from another repository (objects/info/alternates)",
    "git_error": "git failed or timed out, or the allowlisted path is not a usable repository",
}


class SpanError(Exception):
    """A refused span request. ``code`` is one of :data:`ERROR_CODES`."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        assert code in ERROR_CODES, code
        super().__init__(message)
        self.code = code
        self.details = details

    @property
    def internal(self) -> bool:
        """True when the server, not the request, is at fault."""
        return self.code == "git_error"

    def payload(self) -> dict:
        return {"error": self.code, "message": str(self), **self.details}


# --------------------------------------------------------------------------
# Allowlist
# --------------------------------------------------------------------------


def parse_span_repos(specs: list[str] | None) -> dict[str, str]:
    """``NAME=PATH`` strings to ``{name: absolute path}``. Raises ValueError
    on a malformed spec, a duplicate name or a path that is not a directory."""
    repos: dict[str, str] = {}
    for spec in specs or []:
        name, sep, path = spec.partition("=")
        if not sep or not name or not path:
            raise ValueError("--span-repo expects NAME=PATH, got %r" % spec)
        if name != name.strip() or any(ord(c) < 32 for c in name):
            raise ValueError("--span-repo name %r has surrounding spaces or control characters" % name)
        if name in repos:
            raise ValueError("--span-repo name %r given twice" % name)
        root = os.path.abspath(os.path.expanduser(path))
        if not os.path.isdir(root):
            raise ValueError("--span-repo %s: not a directory: %s" % (name, root))
        repos[name] = root
    return repos


# --------------------------------------------------------------------------
# Argument validation (no Git)
# --------------------------------------------------------------------------


def _line_arg(raw: Any, name: str) -> int:
    if isinstance(raw, bool) or raw is None:
        raise SpanError("invalid_argument", "%s must be an integer" % name)
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, float) and raw.is_integer():
        value = int(raw)
    elif isinstance(raw, str) and re.fullmatch(r"\s*[+-]?\d{1,10}\s*", raw):
        value = int(raw)
    else:
        raise SpanError("invalid_argument", "%s must be an integer" % name)
    return value


def _check_path(path: str) -> bytes:
    if not path or len(path) > MAX_PATH_LEN:
        raise SpanError("invalid_path", "path must be 1-%d characters" % MAX_PATH_LEN)
    if any(ord(c) < 32 or ord(c) == 127 for c in path):
        # Git allows these in file names, but a newline would break (or forge)
        # the one-line header of the text output.
        raise SpanError("invalid_path", "path must not contain control characters")
    if path.startswith("/") or any(part in ("", ".", "..") for part in path.split("/")):
        raise SpanError(
            "invalid_path",
            "path must be relative to the repository root, with no empty, '.' or '..' component",
        )
    try:
        return path.encode("utf-8")
    except UnicodeEncodeError:
        raise SpanError("invalid_path", "path is not valid Unicode text") from None


def excluded_path_reason(path: str) -> str | None:
    """``"denied_name"`` or ``"denied_dir"`` when the secret filter's path
    rules refuse ``path``, else ``None``."""
    parts = path.split("/")
    if is_denied_name(parts[-1]):
        return "denied_name"
    if any(part in SECRET_DIRS for part in parts[:-1]):
        return "denied_dir"
    return None


def validate_span_args(raw: Any) -> tuple[str, str, str, int, int]:
    if not isinstance(raw, Mapping):
        raise SpanError("invalid_argument", "arguments must be an object")
    unknown = sorted(str(k) for k in raw if k not in SPAN_ARGUMENTS)
    if unknown:
        raise SpanError("invalid_argument", "unknown argument(s): %s" % ", ".join(unknown))
    for key in ("repo", "commit", "path"):
        if not isinstance(raw.get(key), str):
            raise SpanError("invalid_argument", "%s is required and must be a string" % key)
    return (
        raw["repo"],
        raw["commit"],
        raw["path"],
        _line_arg(raw.get("start_line"), "start_line"),
        _line_arg(raw.get("end_line"), "end_line"),
    )


# --------------------------------------------------------------------------
# Git
# --------------------------------------------------------------------------


# One read-only query answering "is this path the repository itself, and
# where is its alternates file?" (see SpanReader._check_repo).
CHECK_REPO_ARGS = [
    "rev-parse", "--is-bare-repository", "--is-inside-git-dir", "--show-prefix",
    "--absolute-git-dir", "--git-path", "objects/info/alternates",
]


def git_env() -> dict:
    """The caller's environment minus every ``GIT_*`` variable, plus the
    variables that pin Git to plain, offline object reads."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_LITERAL_PATHSPECS="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_TERMINAL_PROMPT="0",
        LC_ALL="C",
    )
    return env


# Git administrative files read before any Git process runs (``.git`` in a
# linked worktree, ``commondir``) are small; anything else is refused.
_ADMIN_FILE_MAX = 4096


def _read_admin_file(path: str) -> str | None:
    """The text of a small regular file with its trailing line ending
    removed, exactly as Git reads ``.git`` and ``commondir`` (other spaces
    and tabs are part of the path). Read without following a final symlink
    or opening anything else; None if that is not possible."""
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _ADMIN_FILE_MAX:
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            # Check the file actually opened, in case it was swapped after lstat.
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            data = os.read(fd, _ADMIN_FILE_MAX + 1)
        finally:
            os.close(fd)
        if len(data) > _ADMIN_FILE_MAX:
            return None
        return data.decode("utf-8").rstrip("\r\n")
    except (OSError, UnicodeDecodeError):
        return None


def _alternates_path(root: str) -> str | None:
    """Where Git would look for ``objects/info/alternates`` for the
    repository at ``root``, worked out from its layout without running Git:
    a work tree whose ``.git`` is a directory, a linked worktree whose
    ``.git`` file names its git directory (whose ``commondir`` names the
    shared one), or a bare repository. None for anything else."""
    dot_git = os.path.join(root, ".git")
    try:
        info = os.lstat(dot_git)
    except FileNotFoundError:
        info = None
    except OSError:
        return None
    if info is not None and stat.S_ISDIR(info.st_mode):
        git_dir = dot_git
    elif info is not None and stat.S_ISREG(info.st_mode):
        text = _read_admin_file(dot_git)
        if not text or not text.startswith("gitdir: ") or len(text) == len("gitdir: "):
            return None
        git_dir = os.path.join(root, text[len("gitdir: "):])
    elif info is None and _looks_bare(root):
        git_dir = root  # a bare repository
    else:
        return None
    if not os.path.isdir(git_dir):
        return None  # refused before Git runs, rather than let Git decide
    common_dir = git_dir
    if os.path.lexists(os.path.join(git_dir, "commondir")):
        text = _read_admin_file(os.path.join(git_dir, "commondir"))
        if not text:
            return None
        common_dir = os.path.join(git_dir, text)
        if not os.path.isdir(common_dir):
            return None
    return os.path.join(common_dir, "objects", "info", "alternates")


def _looks_bare(path: str) -> bool:
    return os.path.isfile(os.path.join(path, "HEAD")) and os.path.isdir(os.path.join(path, "objects"))


def _has_git_entry(path: str) -> bool:
    """Whether ``path`` has a ``.git`` that is evidence of a repository: a
    directory laid out like a git directory, or a ``gitdir:`` file. An empty
    ``.git`` directory is not."""
    dot_git = os.path.join(path, ".git")
    if os.path.isdir(dot_git) and not os.path.islink(dot_git):
        return _looks_bare(dot_git)
    text = _read_admin_file(dot_git)
    return bool(text and text.startswith("gitdir: "))


def _inside_repository(root: str) -> bool:
    """Whether an enclosing directory is a repository (a work tree with a
    real ``.git``, or a bare repository), i.e. ``root`` is a directory inside
    one rather than outside any."""
    path = os.path.realpath(root)
    while True:
        parent = os.path.dirname(path)
        if parent == path:
            return False
        path = parent
        if _has_git_entry(path) or _looks_bare(path):
            return True


class SpanReader:
    """Reads spans from the allowlisted repositories ``{name: path}``."""

    def __init__(self, repos: Mapping[str, str], timeout: float = GIT_TIMEOUT_SECONDS) -> None:
        self.repos = dict(repos)
        self.timeout = timeout

    @property
    def names(self) -> list[str]:
        return sorted(self.repos)

    def _git(self, root: str, args: list[str], stdin: bytes | None = None) -> bytes:
        command = ["git", "-c", "protocol.allow=never", "-C", root, *args]
        try:
            proc = subprocess.run(
                command,
                input=stdin if stdin is not None else b"",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=git_env(),
                timeout=self.timeout,
                shell=False,
                check=False,
            )
        except FileNotFoundError:
            raise SpanError("git_error", "git executable not found") from None
        except OSError as exc:
            raise SpanError("git_error", "cannot run git: %s" % (exc.strerror or type(exc).__name__)) from None
        except subprocess.TimeoutExpired:
            raise SpanError("git_error", "git %s timed out after %gs" % (args[0], self.timeout)) from None
        if proc.returncode != 0:
            # Git's message can name the repository path, which the caller
            # never sees; it goes to the operator's stderr instead.
            sys.stderr.write(
                "citegrep: git %s failed (exit %d): %s\n"
                % (args[0], proc.returncode, proc.stderr.decode("utf-8", "replace").strip())
            )
            raise SpanError("git_error", "git %s failed (exit %d)" % (args[0], proc.returncode))
        return proc.stdout

    def _check_repo(self, repo: str, root: str) -> None:
        """Refuse a repository whose reads could reach beyond it.

        * Its object store must not borrow from another one through
          ``objects/info/alternates``: Git reads such objects transparently
          and has no switch to turn the file off, so a commit known only to
          another repository could be read through this one. Any alternates
          entry that is not an empty regular file is refused. This is
          decided from the directory layout and ``lstat`` alone, *before*
          any Git process runs: Git opens the file itself (2.56 does so
          during ``rev-parse``), so a named pipe there would otherwise block
          until the Git timeout.
        * The allowlisted path must be the repository itself: the top level
          of a work tree (main or linked), or the directory of a bare
          repository. A subdirectory would otherwise let Git discover, and
          serve, the whole enclosing repository.

        Checked on every request, so a change after start-up is caught."""
        alternates = _alternates_path(root)
        if alternates is None:
            if os.path.lexists(os.path.join(root, ".git")) or _inside_repository(root):
                # A .git entry we cannot interpret, or a path inside a repository.
                raise SpanError("unsafe_repo", "repo %r is not allowlisted at a repository's top level, or "
                                "its .git entry is not a directory or gitdir file" % repo)
            raise SpanError("git_error", "repo %r is not a Git repository" % repo)
        try:
            info = os.lstat(alternates)
        except FileNotFoundError:
            info = None
        except OSError:
            raise SpanError("unsafe_repo", "cannot check repo %r for alternates" % repo) from None
        if info is not None and (not stat.S_ISREG(info.st_mode) or info.st_size > 0):
            raise SpanError("unsafe_repo", "repo %r has an objects/info/alternates entry; it may borrow "
                            "objects from another repository" % repo)
        lines = self._git(root, CHECK_REPO_ARGS).decode("utf-8", "surrogateescape").split("\n")
        if len(lines) < 5:
            raise SpanError("git_error", "git rev-parse gave unexpected output")
        bare, in_git_dir, prefix, git_dir, git_alternates = lines[:5]
        if bare == "true":
            at_top = os.path.realpath(git_dir) == os.path.realpath(root)
        else:
            at_top = in_git_dir == "false" and prefix == ""
        if not at_top:
            raise SpanError("unsafe_repo", "repo %r is not allowlisted at its repository's top level "
                            "(a work tree's top, or a bare repository's directory)" % repo)
        # Git must agree about which file it consults; otherwise the check
        # above examined the wrong one.
        if os.path.realpath(os.path.join(root, git_alternates)) != os.path.realpath(alternates):
            raise SpanError("unsafe_repo", "cannot verify where repo %r keeps its objects" % repo)

    def _check_commit(self, repo: str, root: str, commit: str) -> None:
        out = self._git(root, ["cat-file", "--batch-check"], stdin=commit.encode("ascii") + b"\n")
        fields = out.split()
        if len(fields) == 3 and fields[0] == commit.encode("ascii") and fields[1] == b"commit":
            return
        if len(fields) >= 2 and fields[0] == commit.encode("ascii"):
            if fields[1] == b"missing":
                raise SpanError("unknown_commit", "commit %s is not in repository %r" % (commit, repo))
            raise SpanError(
                "unknown_commit",
                "object %s in repository %r is a %s, not a commit"
                % (commit, repo, fields[1].decode("ascii", "replace")),
            )
        raise SpanError("git_error", "unexpected git cat-file --batch-check output")

    def _resolve_blob(self, root: str, commit: str, path: str, raw_path: bytes) -> tuple[str, int]:
        out = self._git(root, ["ls-tree", "--full-tree", "-z", "--long", commit, "--", path])
        for entry in out.split(b"\x00"):
            meta, tab, name = entry.partition(b"\t")
            if not tab or name != raw_path:
                continue
            fields = meta.split()
            if len(fields) != 4:
                raise SpanError("git_error", "unexpected git ls-tree output")
            mode, otype, oid, size = fields
            if otype != b"blob" or mode not in _REGULAR_MODES:
                kind = {b"tree": "a directory", b"commit": "a submodule"}.get(otype, "a symlink")
                raise SpanError("not_a_file", "%s is %s at commit %s" % (path, kind, commit))
            if not _OID_RE.match(oid) or not size.isdigit():
                raise SpanError("git_error", "unexpected git ls-tree output")
            return oid.decode("ascii"), int(size)
        raise SpanError("path_not_found", "%s does not exist at commit %s" % (path, commit))

    def read(self, raw_args: Any) -> dict:
        """The span for ``raw_args`` (see :data:`SPAN_ARGUMENTS`), or a
        :class:`SpanError`. Same arguments, same repository: same result."""
        if not self.repos:
            raise SpanError("span_disabled", ERROR_CODES["span_disabled"])
        repo, commit, path, start, end = validate_span_args(raw_args)
        root = self.repos.get(repo)
        if root is None:
            raise SpanError(
                "unknown_repo",
                "repo %r is not allowlisted for span retrieval (allowlisted: %s)"
                % (repo, ", ".join(self.names)),
            )
        if not COMMIT_RE.match(commit):
            raise SpanError(
                "invalid_commit",
                "commit must be a full lowercase hex commit ID (40 characters, or 64 for SHA-256 "
                "repositories)",
            )
        raw_path = _check_path(path)
        if start < 1 or start > end:
            raise SpanError(
                "invalid_range", "need 1 <= start_line <= end_line (got %d-%d)" % (start, end)
            )
        if end - start + 1 > SPAN_MAX_LINES:
            raise SpanError(
                "span_too_large",
                "%d lines requested; the limit is %d" % (end - start + 1, SPAN_MAX_LINES),
                max_lines=SPAN_MAX_LINES,
                max_bytes=SPAN_MAX_BYTES,
            )
        if excluded_path_reason(path) is not None:
            raise SpanError("excluded_path", "%s is excluded by the secret filter" % path)

        self._check_repo(repo, root)
        self._check_commit(repo, root, commit)
        blob, size = self._resolve_blob(root, commit, path, raw_path)
        if size > SPAN_MAX_FILE_BYTES:
            raise SpanError("file_too_large", "%s is %d bytes; the limit is %d" % (path, size, SPAN_MAX_FILE_BYTES))
        data = self._git(root, ["cat-file", "blob", blob])
        if len(data) != size:
            raise SpanError("git_error", "git cat-file returned %d bytes, expected %d" % (len(data), size))
        if b"\x00" in data:
            raise SpanError("binary_file", "%s is a binary file at commit %s" % (path, commit))
        if find_secret(decode_text(data)) is not None:
            raise SpanError("secret_detected", "%s is excluded by the secret filter at commit %s" % (path, commit))

        # Locate the span by scanning for newlines rather than splitting the
        # whole blob: a dense file near the size cap has over a million
        # lines, and splitting it cost tens of MiB for a one-line request.
        total = data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
        if end > total:
            raise SpanError(
                "line_out_of_range",
                "%s has %d line(s) at commit %s; end_line %d is past the end" % (path, total, commit, end),
                total_lines=total,
            )
        begin = _line_offset(data, start)
        finish = _line_offset(data, end + 1, begin, start)
        # The span's bytes in the blob, line endings included.
        span_bytes = finish - begin
        if span_bytes > SPAN_MAX_BYTES:
            raise SpanError(
                "span_too_large",
                "the span is %d bytes; the limit is %d" % (span_bytes, SPAN_MAX_BYTES),
                max_lines=SPAN_MAX_LINES,
                max_bytes=SPAN_MAX_BYTES,
            )
        selected = data[begin:finish].split(b"\n")
        if data[begin:finish].endswith(b"\n"):
            selected.pop()  # the final newline ends the last line; it does not start one
        lines = []
        for number, line in enumerate(selected, start):
            try:
                lines.append({"line": number, "text": line.decode("utf-8")})
            except UnicodeDecodeError:
                raise SpanError("not_utf8", "line %d of %s is not valid UTF-8" % (number, path)) from None
        return {
            "repo": repo,
            "commit": commit,
            "path": path,
            "blob": blob,
            "total_lines": total,
            "final_newline": data.endswith(b"\n"),
            "start_line": start,
            "end_line": end,
            "shown": [start, end],
            "complete": True,
            "bytes": span_bytes,
            "lines": lines,
        }


def _line_offset(data: bytes, line: int, offset: int = 0, at_line: int = 1) -> int:
    """Byte offset where 1-based ``line`` starts (``len(data)`` past the end),
    searching from ``offset``, the start of ``at_line``. Newlines are counted
    a block at a time, so the cost is in C and no per-line objects exist."""
    block = 1 << 16
    remaining = line - at_line  # newlines still to pass
    while remaining > 0:
        chunk_end = min(offset + block, len(data))
        found = data.count(b"\n", offset, chunk_end)
        if found < remaining and chunk_end < len(data):
            remaining -= found
            offset = chunk_end
            continue
        for _ in range(remaining):
            newline = data.find(b"\n", offset)
            if newline < 0:
                return len(data)
            offset = newline + 1
        return offset
    return offset


def run_span(reader: SpanReader | None, raw_args: Any) -> tuple[bool, dict]:
    """``(ok, payload)``: the span, or a typed error payload."""
    try:
        if reader is None:
            raise SpanError("span_disabled", ERROR_CODES["span_disabled"])
        return True, reader.read(raw_args)
    except SpanError as exc:
        return False, exc.payload()


# --------------------------------------------------------------------------
# Text formatting (CLI and MCP)
# --------------------------------------------------------------------------


def span_header(payload: Mapping[str, Any]) -> str:
    return "== %s@%s:%s:%d-%d | blob %s | %d line(s)%s | complete ==" % (
        header_safe(payload["repo"]),
        payload["commit"],
        header_safe(payload["path"]),
        payload["start_line"],
        payload["end_line"],
        payload["blob"],
        payload["total_lines"],
        "" if payload["final_newline"] else ", no final newline",
    )


def format_span(payload: Mapping[str, Any]) -> str:
    """The header, then each line as ``%5d| text`` (the snippet line format
    of ``repo_search``). A span is never partial, so it never contains the
    ``…`` omission marker."""
    return "\n".join([span_header(payload)] + [numbered_line(x["line"], x["text"]) for x in payload["lines"]])


def format_span_error(payload: Mapping[str, Any]) -> str:
    return "source_span error [%s]: %s" % (payload.get("error"), payload.get("message"))

