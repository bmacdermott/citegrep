"""Opt-in, local retrieval measurements.

No request or response text is stored. Requests are described by numbers and
SHA-256 digests only: the query's digest, length and word count, the limit
and snippet budget, and digests of any filters (the repo digest uses the same
function as ``indexed_revisions`` keys, so the two can be joined).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import threading
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

from citegrep import __version__

_COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", re.IGNORECASE)
_CLIENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._+-]{0,63}")
_CLIENT_VERSION = re.compile(r"v?[0-9]+(?:\.[0-9]+)*(?:[-+][A-Za-z0-9.\-]+)?")


def commit_id(value: object) -> str | None:
    return value.lower() if isinstance(value, str) and _COMMIT.fullmatch(value) else None


def digest(value: object) -> str | None:
    """SHA-256 of a string, as used for repo aliases; ``None`` otherwise."""
    if not isinstance(value, str):
        return None
    return hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()


def _source_provenance() -> tuple[str | None, bool | None]:
    """``(commit, dirty)`` for the loaded code, read once when metrics are
    enabled. This is the only subprocess the server ever starts, and only at
    start-up: answering requests never runs one. Never uses the caller's
    working tree.

    For a Git checkout (an editable install) the code that runs is the
    working tree, so ``dirty`` reports whether it differs from HEAD,
    untracked files included. Installed VCS provenance has no such notion
    and reports ``None``."""
    root = Path(__file__).resolve().parent.parent.parent
    if (root / ".git").exists():
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}

        def git(*args: str) -> str:
            proc = subprocess.run(
                ["git", "-C", str(root), *args],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, timeout=1, check=True,
            )
            return proc.stdout.decode("utf-8", errors="replace")

        try:
            revision = commit_id(git("rev-parse", "--verify", "HEAD").strip())
        except (OSError, subprocess.SubprocessError):
            return None, None
        try:
            dirty: bool | None = bool(git("status", "--porcelain", "--untracked-files=normal").strip())
        except (OSError, subprocess.SubprocessError):
            dirty = None
        return revision, dirty
    try:
        direct_url = distribution("citegrep").read_text("direct_url.json")
        if direct_url:
            return commit_id(json.loads(direct_url)["vcs_info"]["commit_id"]), None
    except (PackageNotFoundError, OSError, ValueError, KeyError, TypeError):
        pass
    return None, None


def request_fields(raw_params: object, params: object = None) -> dict:
    """Describe a search request without storing its text. ``params`` is the
    validated :class:`citegrep.search.SearchParams` when validation succeeded;
    otherwise the raw values are used where they have the expected type."""

    def pick(name: str, kind: type):
        if params is not None:
            return getattr(params, name)
        value = raw_params.get(name) if isinstance(raw_params, dict) else None
        return value if isinstance(value, kind) and not isinstance(value, bool) else None

    query = pick("query", str)
    return {
        "query_sha256": digest(query),
        "query_chars": len(query) if query is not None else None,
        "query_terms": len(query.split()) if query is not None else None,
        "limit": pick("limit", int),
        "max_snippet_tokens": pick("max_snippet_tokens", int),
        "repo_filter_sha256": digest(pick("repo", str) or None),
        "extension_filter_sha256": digest(pick("extension", str) or None),
        "path_glob_filter_sha256": digest(pick("path_glob", str) or None),
    }


def indexed_revisions(repos: object) -> dict[str, str | None] | None:
    if not isinstance(repos, list):
        return None
    revisions = {}
    for repo in repos:
        if isinstance(repo, dict) and isinstance(repo.get("name"), str):
            key = digest(repo["name"])
            revision = repo.get("commit")
            revisions[key] = "untracked" if revision == "untracked" else commit_id(revision)
    return revisions


def client_identity(info: object) -> tuple[str | None, str | None]:
    if not isinstance(info, dict):
        return None, None
    name, version = info.get("name"), info.get("version")
    return (
        name if isinstance(name, str) and _CLIENT_NAME.fullmatch(name) else None,
        version if isinstance(version, str) and len(version) <= 64 and _CLIENT_VERSION.fullmatch(version) else None,
    )


class SearchMetrics:
    def __init__(self, path: str, source_revision: str | None = None) -> None:
        self.path = os.path.abspath(os.path.expanduser(path))
        if source_revision is not None:
            # An explicit commit says nothing about local edits.
            self.source_revision, self.source_dirty = commit_id(source_revision), None
        else:
            self.source_revision, self.source_dirty = _source_provenance()
        self._lock = threading.Lock()
        self._warned = False
        # Searches seen per session (None: HTTP/CLI, counted per process).
        self._seq: dict[str | None, int] = {}

    def write(self, db_path: str, event: dict, repos: object, client_info: object) -> None:
        client_name, client_version = client_identity(client_info)
        session = event.get("session_id")
        with self._lock:
            if session not in self._seq and len(self._seq) >= 4096:
                self._seq.clear()
            seq = self._seq.get(session, 0) + 1
            self._seq[session] = seq
        line = (json.dumps({
            "schema_version": 2,
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "citegrep_version": __version__,
            "citegrep_source_revision": self.source_revision,
            "citegrep_source_dirty": self.source_dirty,
            "request_seq": seq,
            "indexed_revisions": indexed_revisions(repos),
            "client_name": client_name,
            "client_version": client_version,
            **event,
        }, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            if os.path.realpath(self.path) == os.path.realpath(db_path):
                raise OSError("metrics destination is the index")
            flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open(self.path, flags, 0o600)
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_mode & 0o077 or info.st_nlink != 1):
                    raise OSError("metrics destination must be a private regular file")
                # Use a single append so separate stdio processes can share a log.
                if os.write(fd, line) != len(line):
                    raise OSError("incomplete metrics write")
            finally:
                os.close(fd)
        except (OSError, ValueError):
            with self._lock:
                should_warn = not self._warned
                self._warned = True
            if should_warn:
                try:
                    sys.stderr.write("citegrep: could not append retrieval metrics\n")
                except (OSError, ValueError):
                    pass
