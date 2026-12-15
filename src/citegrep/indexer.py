"""Build a citegrep index: a single SQLite file holding every repository.

Guarantees:

* **Parameterized writes only.** Rows go in through ``executemany()`` with
  bound parameters inside one transaction. No SQL text is ever assembled from
  file content, and no ``sqlite3`` CLI is involved.
* **Atomic publish.** The database is built inside a new, private directory
  ``<db>.tmp.<random>/`` next to the target (so nothing an attacker planted
  at a predictable name, such as a symlink, is ever opened), committed, ``fsync``-ed, moved over ``<db>`` with ``os.replace``,
  and the parent directory is ``fsync``-ed. Readers see the old index or the
  new one, never a half-built file.
* **All or nothing.** If any repository fails to resolve, read or chunk, the
  build aborts, the temporary file is removed and the live ``<db>`` is left
  byte-for-byte untouched.
* **Fingerprint skip.** A sha256 over the schema version, settings, the repo
  list and each repo's Git HEAD (or file mtime/size manifest) is stored in the
  ``meta`` table; an unchanged fingerprint skips the rebuild unless
  ``force=True``.
* **Commit-accurate provenance.** For Git repositories the files indexed are
  the ones in the ``HEAD`` commit (read with ``git ls-tree`` and
  ``git cat-file``), so every snippet matches the commit it is cited with.
  Uncommitted edits are not indexed. Plain directories are read from disk and
  recorded as ``branch="local"``, ``commit="untracked"``.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import os
import sqlite3
import stat
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Iterator

from citegrep import SCHEMA_VERSION, __version__
from citegrep.chunker import chunk_file, identifier_terms
from citegrep.defs import find_definitions, is_auxiliary
from citegrep.filter import (
    DEFAULT_FTS_MAX_BYTES,
    DEFAULT_MAX_FILE_BYTES,
    FileFilter,
    FilterStats,
    is_denied_dir,
    is_denied_name,
)
from citegrep.search import readonly_uri
from citegrep.span import git_env as _hardened_git_env

LOCAL_BRANCH = "local"
UNTRACKED_COMMIT = "untracked"
BATCH_ROWS = 1000

SCHEMA_STATEMENTS = (
    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE VIRTUAL TABLE fts USING fts5("
    "repo, path, branch, revision, content, terms, "
    "tokenize = \"unicode61 tokenchars '_-.'\")",
    "CREATE VIRTUAL TABLE fts_symbols USING fts5(content, tokenize = 'trigram')",
    "CREATE TABLE chunks ("
    "id INTEGER PRIMARY KEY, "
    "repo TEXT NOT NULL, "
    "path TEXT NOT NULL, "
    "kind TEXT NOT NULL, "
    "symbol TEXT NOT NULL, "
    "aux INTEGER NOT NULL, "
    "start_line INTEGER NOT NULL, "
    "end_line INTEGER NOT NULL, "
    "bytes INTEGER NOT NULL)",
    "CREATE INDEX idx_chunks_repo ON chunks(repo)",
    # One row per name a chunk defines: the Python AST symbol of a Python
    # chunk, or each Go/JS/TS/Nix/shell definition found in a window (ranking
    # only; see citegrep.defs). ``line`` is where the definition starts.
    "CREATE TABLE symbols ("
    "chunk_id INTEGER NOT NULL, "
    "symbol TEXT NOT NULL, "
    "symbol_lower TEXT NOT NULL, "
    "symbol_tail TEXT NOT NULL, "
    "line INTEGER NOT NULL)",
    "CREATE INDEX idx_symbols_lower ON symbols(symbol_lower)",
    "CREATE INDEX idx_symbols_tail ON symbols(symbol_tail)",
    "CREATE INDEX idx_chunks_path_lower ON chunks(lower(path))",
)


class _ChunkOwners:
    """Finds the chunk a definition on a given line belongs to: the last
    chunk (by start line, then position) that covers it. Windows overlap by
    10 lines, so a definition in an overlap goes to the later window, where
    it sits near the top with the most of its body below it.

    Built once per file and answered by binary search. A linear scan per
    definition made a file of many short definitions quadratic (a
    64,000-line shell file took 4.5 s)."""

    def __init__(self, chunks: list) -> None:
        order = sorted(range(len(chunks)), key=lambda i: (chunks[i].start_line, i))
        self._order = order
        self._starts = [chunks[i].start_line for i in order]
        self._ends = [chunks[i].end_line for i in order]

    def owner(self, line: int) -> int | None:
        # Chunks starting at or before ``line``, latest first. For windows
        # the first or second one covers it.
        pos = bisect.bisect_right(self._starts, line) - 1
        while pos >= 0:
            if self._ends[pos] >= line:
                return self._order[pos]
            pos -= 1
        return None


def _owning_chunk(chunks: list, line: int) -> int | None:
    return _ChunkOwners(chunks).owner(line)


def symbol_keys(symbol: str) -> tuple[str, str]:
    """``(symbol_lower, symbol_tail)`` for the indexed symbol lookups:
    the lower-cased symbol, and its last dotted segment when it has more
    than one (``URL.copy_with`` -> ``url.copy_with``, ``copy_with``), else
    ``""``. Lower-casing happens here in Python, the same way the search side
    lower-cases the query, so non-ASCII names compare consistently."""
    lower = symbol.lower()
    tail = lower.rsplit(".", 1)[1] if "." in lower else ""
    return lower, tail


class BuildError(Exception):
    """A repository could not be resolved, read or chunked."""


class ConfigError(Exception):
    """The command line or repos.json is invalid."""


@dataclass(frozen=True)
class RepoSpec:
    path: str
    name: str


@dataclass
class RepoSource:
    name: str
    root: str
    is_git: bool
    branch: str
    commit: str
    stats: FilterStats = field(default_factory=FilterStats)
    files: int = 0
    chunks: int = 0
    total_bytes: int = 0
    source_bytes: int = 0

    def summary(self) -> dict:
        return {
            "name": self.name,
            "branch": self.branch,
            "commit": self.commit,
            "source": "git" if self.is_git else "directory",
            "files": self.files,
            "chunks": self.chunks,
            "total_bytes": self.total_bytes,
            "source_bytes": self.source_bytes,
            "filters": self.stats.as_dict(),
        }


Logger = Callable[[str], None]


def _stderr_log(message: str) -> None:
    sys.stderr.write("citegrep: %s\n" % message)
    sys.stderr.flush()


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------
# Repository specs
# --------------------------------------------------------------------------


def default_repo_name(path: str) -> str:
    return os.path.basename(os.path.abspath(path).rstrip(os.sep)) or "root"


def load_config(config_path: str) -> list[RepoSpec]:
    """Read repos.json: ``{"repos": [{"path": "...", "name": "..."}]}`` or a
    bare list of such objects (or path strings). Relative paths are resolved
    against the config file's directory."""
    try:
        with open(config_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ConfigError("cannot read config %s: %s" % (config_path, exc)) from exc
    entries = data.get("repos") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        raise ConfigError('config must be a list or an object with a "repos" list')
    base = os.path.dirname(os.path.abspath(config_path))
    specs = []
    for i, entry in enumerate(entries):
        if isinstance(entry, str):
            entry = {"path": entry}
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise ConfigError("config entry %d needs a string 'path'" % i)
        path = os.path.join(base, os.path.expanduser(entry["path"]))
        name = entry.get("name") or default_repo_name(path)
        if not isinstance(name, str):
            raise ConfigError("config entry %d has a non-string 'name'" % i)
        specs.append(RepoSpec(path=path, name=name))
    return specs


def make_specs(
    paths: list[str], repo_name: str | None = None, config: str | None = None
) -> list[RepoSpec]:
    if repo_name is not None and len(paths) != 1:
        raise ConfigError("--repo-name needs exactly one positional path")
    specs = [RepoSpec(path=p, name=repo_name or default_repo_name(p)) for p in paths]
    if config:
        specs.extend(load_config(config))
    if not specs:
        raise ConfigError("nothing to index: give at least one path or --config")
    seen = set()
    for spec in specs:
        if not spec.name.strip():
            raise ConfigError("empty repository name for %s" % spec.path)
        if spec.name in seen:
            raise ConfigError(
                "duplicate repository name %r (use --repo-name or a config 'name')" % spec.name
            )
        seen.add(spec.name)
    return specs


# --------------------------------------------------------------------------
# Git helpers (indexer only; search never runs subprocesses)
# --------------------------------------------------------------------------


# Every Git command the indexer runs reads the local object store only, the
# same way span retrieval does: inherited GIT_* variables are dropped,
# `git replace` refs are ignored (the indexed content is the commit's real
# tree, matching the commit it is cited with), a partial clone never fetches
# a missing blob, and no transport is allowed.
GIT_PREFIX = ("git", "-c", "protocol.allow=never")
GIT_TIMEOUT_SECONDS = 120
# Reading every blob of a large repository through one `cat-file --batch`.
GIT_BATCH_TIMEOUT_SECONDS = 1800


def _git_env() -> dict:
    return _hardened_git_env()


def _git(root: str, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            [*GIT_PREFIX, "-C", root, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_git_env(),
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError as exc:
        raise BuildError("git executable not found (needed for %s)" % root) from exc
    except subprocess.TimeoutExpired:
        raise BuildError("git %s timed out after %ds in %s" % (args[0], GIT_TIMEOUT_SECONDS, root)) from None


def _partial_clone_message(root: str) -> str:
    return ("%s: some blobs are not in the local object store (a partial clone?); "
            "citegrep does not fetch. Fetch the blobs or use a full clone." % root)


def git_head(root: str) -> tuple[str, str] | None:
    """``(branch, commit)`` for a Git working tree, or ``None`` when the
    repository has no commits yet."""
    head = _git(root, "rev-parse", "--verify", "-q", "HEAD^{commit}")
    if head.returncode != 0:
        probe = _git(root, "rev-parse", "--git-dir")
        if probe.returncode != 0:
            raise BuildError(
                "git rev-parse failed in %s: %s"
                % (root, probe.stderr.decode("utf-8", "replace").strip())
            )
        return None
    commit = head.stdout.decode("ascii", "replace").strip()
    ref = _git(root, "symbolic-ref", "-q", "--short", "HEAD")
    branch = ref.stdout.decode("utf-8", "replace").strip() if ref.returncode == 0 else ""
    return branch or "detached", commit


def resolve_repo(spec: RepoSpec, log: Logger = _stderr_log) -> RepoSource:
    root = os.path.abspath(os.path.expanduser(spec.path))
    if not os.path.exists(root):
        raise BuildError("repository %r: path does not exist: %s" % (spec.name, root))
    if not os.path.isdir(root):
        raise BuildError("repository %r: not a directory: %s" % (spec.name, root))
    if os.path.exists(os.path.join(root, ".git")):
        head = git_head(root)
        if head is not None:
            branch, commit = head
            return RepoSource(spec.name, root, True, branch, commit)
        log("repository %r has no commits; indexing the working tree as untracked" % spec.name)
    return RepoSource(spec.name, root, False, LOCAL_BRANCH, UNTRACKED_COMMIT)


# --------------------------------------------------------------------------
# File enumeration
# --------------------------------------------------------------------------


class _Excluder:
    """Keeps the index's own files (db, temp db, status file) out of a walk
    when the database lives inside an indexed directory."""

    def __init__(self, db_path: str, status_path: str | None) -> None:
        self.db = os.path.abspath(db_path)
        self.status = os.path.abspath(status_path) if status_path else None

    def __call__(self, abs_path: str) -> bool:
        if abs_path == self.db or abs_path == self.status:
            return True
        return abs_path.startswith(self.db + ".tmp.") or abs_path.startswith(self.db + "-")


def _walk_dirs(root: str, ffilter: FileFilter | None, onerror) -> Iterator[tuple[str, list[str]]]:
    """os.walk without following symlinks, pruning denied dirs, sorted."""
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, onerror=onerror):
        keep = []
        for name in sorted(dirnames):
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            symlink = os.path.islink(full)
            if ffilter is not None:
                if ffilter.prune_dir(rel, symlink):
                    continue
            elif symlink or is_denied_dir(name):
                continue
            keep.append(name)
        dirnames[:] = keep
        yield dirpath, sorted(filenames)


def iter_dir_files(
    source: RepoSource, ffilter: FileFilter, exclude: _Excluder
) -> Iterator[tuple[str, str]]:
    def onerror(exc: OSError) -> None:
        raise BuildError("cannot read directory %s: %s" % (exc.filename, exc.strerror))

    for dirpath, filenames in _walk_dirs(source.root, ffilter, onerror):
        for name in filenames:
            full = os.path.join(dirpath, name)
            if exclude(full):
                continue
            rel = os.path.relpath(full, source.root).replace(os.sep, "/")
            try:
                st = os.lstat(full)
            except FileNotFoundError:
                continue  # vanished between listing and stat
            except OSError as exc:
                raise BuildError("cannot stat %s: %s" % (full, exc.strerror)) from exc
            reason = ffilter.check_path(
                rel,
                st.st_size,
                is_symlink=stat.S_ISLNK(st.st_mode),
                is_regular=stat.S_ISREG(st.st_mode),
            )
            if reason is not None:
                continue
            try:
                with open(full, "rb") as fh:
                    data = fh.read(ffilter.size_limit + 1)
            except OSError as exc:
                raise BuildError("cannot read %s: %s" % (full, exc.strerror)) from exc
            reason, text = ffilter.check_content(data, rel)
            if reason is None:
                source.source_bytes += len(data)
                yield rel, text


def iter_git_files(source: RepoSource, ffilter: FileFilter) -> Iterator[tuple[str, str]]:
    """Files of the HEAD commit, read from the object store."""
    listing = _git(source.root, "ls-tree", "-r", "-z", "--full-tree", "--long", source.commit)
    if listing.returncode != 0:
        if b"promisor remote" in listing.stderr or b"lazy fetching disabled" in listing.stderr:
            raise BuildError(_partial_clone_message(source.root))
        raise BuildError(
            "git ls-tree failed in %s: %s"
            % (source.root, listing.stderr.decode("utf-8", "replace").strip())
        )
    wanted: list[tuple[str, str]] = []
    pruned: set[str] = set()
    for entry in listing.stdout.split(b"\x00"):
        if not entry:
            continue
        meta, _, raw_path = entry.partition(b"\t")
        mode, otype, oid, size = meta.decode("ascii").split()
        if otype == "blob" and not size.isdigit():
            # Newer Git prints the size of a blob missing from a partial
            # clone as "BAD" (and exits 0) instead of failing.
            raise BuildError(_partial_clone_message(source.root))
        rel = raw_path.decode("utf-8", "surrogateescape")
        parts = rel.split("/")
        denied = next((i for i, part in enumerate(parts[:-1]) if is_denied_dir(part)), None)
        if denied is not None:
            prefix = "/".join(parts[: denied + 1])
            if prefix not in pruned:
                pruned.add(prefix)
                ffilter.stats.filtered_dir += 1
            continue
        if otype != "blob":  # submodule commits
            ffilter.check_path(rel, 0, is_regular=False)
            continue
        reason = ffilter.check_path(
            rel, int(size), is_symlink=(mode == "120000"), is_regular=True
        )
        if reason is None:
            wanted.append((rel, oid))
    if not wanted:
        return
    try:
        proc = subprocess.Popen(
            [*GIT_PREFIX, "-C", source.root, "cat-file", "--batch"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_git_env(),
        )
    except FileNotFoundError as exc:
        raise BuildError("git executable not found (needed for %s)" % source.root) from exc
    assert proc.stdin is not None and proc.stdout is not None
    watchdog = threading.Timer(GIT_BATCH_TIMEOUT_SECONDS, proc.kill)
    watchdog.daemon = True
    watchdog.start()
    try:
        for rel, oid in wanted:
            proc.stdin.write(oid.encode("ascii") + b"\n")
            proc.stdin.flush()
            header = proc.stdout.readline().split()
            if len(header) != 3 or header[1] != b"blob":
                if not watchdog.is_alive():
                    raise BuildError("git cat-file timed out after %ds in %s"
                                     % (GIT_BATCH_TIMEOUT_SECONDS, source.root))
                if header[-1:] == [b"missing"]:
                    # A partial clone's absent blob is never fetched.
                    raise BuildError(_partial_clone_message(source.root))
                raise BuildError("git cat-file could not read %s (%s)" % (rel, oid))
            data = proc.stdout.read(int(header[2]))
            if len(data) != int(header[2]):
                raise BuildError("git cat-file returned a short read for %s" % rel)
            proc.stdout.read(1)  # trailing newline
            reason, text = ffilter.check_content(data, rel)
            if reason is None:
                source.source_bytes += len(data)
                yield rel, text
    finally:
        watchdog.cancel()
        try:
            proc.stdin.close()
        except OSError:
            pass
        proc.stdout.close()
        proc.wait()


# --------------------------------------------------------------------------
# Fingerprint
# --------------------------------------------------------------------------


def dir_manifest_digest(root: str, exclude: _Excluder) -> str:
    """sha256 over (path, size, mtime_ns) of every candidate file."""
    digest = hashlib.sha256()

    def onerror(exc: OSError) -> None:
        raise BuildError("cannot read directory %s: %s" % (exc.filename, exc.strerror))

    for dirpath, filenames in _walk_dirs(root, None, onerror):
        for name in filenames:
            full = os.path.join(dirpath, name)
            if exclude(full) or is_denied_name(name):
                continue
            try:
                st = os.lstat(full)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise BuildError("cannot stat %s: %s" % (full, exc.strerror)) from exc
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            digest.update(
                ("%s\x00%d\x00%d\x00%o\n" % (rel, st.st_size, st.st_mtime_ns, st.st_mode)).encode(
                    "utf-8", "surrogateescape"
                )
            )
    return digest.hexdigest()


def compute_fingerprint(
    sources: list[RepoSource], settings: dict, exclude: _Excluder
) -> str:
    repos = []
    for src in sources:
        entry = {"name": src.name, "root": src.root, "branch": src.branch, "commit": src.commit}
        if not src.is_git:
            entry["manifest"] = dir_manifest_digest(src.root, exclude)
        repos.append(entry)
    blob = json.dumps(
        {
            "schema_version": SCHEMA_VERSION,
            "citegrep_version": __version__,
            "settings": settings,
            "repos": repos,
        },
        sort_keys=True,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def read_db_fingerprint(db_path: str) -> str | None:
    """The stored input fingerprint, or None (forcing a rebuild) when there
    is no usable index or it was written with another schema."""
    if not os.path.isfile(db_path):
        return None
    try:
        conn = sqlite3.connect(readonly_uri(db_path), uri=True)
        try:
            rows = dict(conn.execute(
                "SELECT key, value FROM meta WHERE key IN ('fingerprint', 'schema_version')").fetchall())
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    if rows.get("schema_version") != str(SCHEMA_VERSION):
        return None
    return rows.get("fingerprint")


# --------------------------------------------------------------------------
# Durable file helpers
# --------------------------------------------------------------------------


def _fsync_file(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path: str) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return  # e.g. Windows cannot open directories
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def write_json_atomic(path: str, payload: dict) -> None:
    """Replace ``path`` with ``payload`` as JSON, atomically. The temporary
    file gets a random name and is created exclusively (O_EXCL), so a
    symlink planted at a predictable name cannot redirect the write."""
    path = os.path.abspath(path)
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".tmp.", dir=parent)
    try:
        # mkstemp creates the file 0600; keep the mode an ordinary new
        # file would get (the server may read it as another user).
        umask = os.umask(0)
        os.umask(umask)
        os.fchmod(fd, 0o666 & ~umask)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    _fsync_dir(parent)


# --------------------------------------------------------------------------
# Build
# --------------------------------------------------------------------------


def _write_database(
    tmp_path: str,
    sources: list[RepoSource],
    ffilter_factory: Callable[[FilterStats], FileFilter],
    exclude: _Excluder,
    meta: dict,
) -> None:
    conn = sqlite3.connect(tmp_path, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=MEMORY")
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute("BEGIN")
        for statement in SCHEMA_STATEMENTS:
            conn.execute(statement)

        fts_rows: list[tuple] = []
        sym_rows: list[tuple] = []
        chunk_rows: list[tuple] = []
        symbol_rows: list[tuple] = []

        def flush() -> None:
            if fts_rows:
                conn.executemany(
                    "INSERT INTO fts(rowid, repo, path, branch, revision, content, terms) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    fts_rows,
                )
                conn.executemany(
                    "INSERT INTO fts_symbols(rowid, content) VALUES (?, ?)", sym_rows
                )
                conn.executemany(
                    "INSERT INTO chunks(id, repo, path, kind, symbol, aux, "
                    "start_line, end_line, bytes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    chunk_rows,
                )
                conn.executemany(
                    "INSERT INTO symbols(chunk_id, symbol, symbol_lower, symbol_tail, line) "
                    "VALUES (?, ?, ?, ?, ?)",
                    symbol_rows,
                )
                fts_rows.clear()
                sym_rows.clear()
                chunk_rows.clear()
                symbol_rows.clear()

        rowid = 0
        for src in sources:
            ffilter = ffilter_factory(src.stats)
            files = iter_git_files(src, ffilter) if src.is_git else iter_dir_files(src, ffilter, exclude)
            for rel, text in files:
                try:
                    chunks = chunk_file(rel, text)
                except Exception as exc:  # chunker bugs must fail loudly, not drop files
                    raise BuildError("cannot chunk %s/%s: %s" % (src.name, rel, exc)) from exc
                src.files += 1
                aux = 1 if is_auxiliary(rel) else 0
                defs = find_definitions(rel, text)
                first_id = rowid + 1
                for chunk in chunks:
                    rowid += 1
                    size = chunk.bytes
                    src.chunks += 1
                    src.total_bytes += size
                    fts_rows.append(
                        (rowid, src.name, rel, src.branch, src.commit, chunk.content,
                         identifier_terms(chunk.content))
                    )
                    sym_rows.append((rowid, chunk.content))
                    chunk_rows.append(
                        (rowid, src.name, rel, chunk.kind, chunk.symbol, aux,
                         chunk.start_line, chunk.end_line, size)
                    )
                    if chunk.symbol:
                        symbol_rows.append((rowid, chunk.symbol, *symbol_keys(chunk.symbol),
                                            chunk.start_line))
                owners = _ChunkOwners(chunks) if defs else None
                for line, name in defs:
                    owner = owners.owner(line)
                    if owner is not None:
                        symbol_rows.append((first_id + owner, name, *symbol_keys(name), line))
                if len(fts_rows) >= BATCH_ROWS:
                    flush()
        flush()

        meta = dict(meta)
        meta["repos"] = [
            {"name": s.name, "branch": s.branch, "commit": s.commit,
             "source": "git" if s.is_git else "directory",
             "files": s.files, "chunks": s.chunks}
            for s in sources
        ]
        meta["chunk_count"] = rowid
        meta["file_count"] = sum(s.files for s in sources)
        meta["total_bytes"] = sum(s.total_bytes for s in sources)
        conn.executemany(
            "INSERT INTO meta(key, value) VALUES (?, ?)",
            [(k, v if isinstance(v, str) else json.dumps(v, sort_keys=True)) for k, v in meta.items()],
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def build_index(
    specs: list[RepoSpec],
    db_path: str,
    *,
    status_path: str | None = None,
    force: bool = False,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    fts_max_bytes: int = DEFAULT_FTS_MAX_BYTES,
    log: Logger = _stderr_log,
) -> tuple[int, dict]:
    """Build (or skip) the index. Returns ``(exit_code, summary)``: 0 when
    the index was built or was already current, 1 when any repository
    failed (the live database is then left untouched)."""
    started = time.monotonic()
    db_path = os.path.abspath(os.path.expanduser(db_path))
    settings = {"max_file_bytes": max_file_bytes, "fts_max_bytes": fts_max_bytes}
    exclude = _Excluder(db_path, status_path)
    summary: dict = {"db": db_path, "ran_at": utc_now(), "settings": settings}

    def finish(code: int, status: str, **extra) -> tuple[int, dict]:
        summary.update(extra)
        summary["status"] = status
        summary["ok"] = code == 0
        summary["elapsed_s"] = round(time.monotonic() - started, 3)
        if status_path:
            try:
                write_json_atomic(status_path, summary)
            except OSError as exc:
                log("cannot write status file %s: %s" % (status_path, exc))
        return code, summary

    errors: list[str] = []
    sources: list[RepoSource] = []
    for spec in specs:
        try:
            sources.append(resolve_repo(spec, log))
        except BuildError as exc:
            errors.append(str(exc))
    if errors:
        for err in errors:
            log("FAILED %s" % err)
        log("aborting: %d repository failure(s); %s left untouched" % (len(errors), db_path))
        return finish(1, "failed", fail_count=len(errors), errors=errors)

    try:
        fingerprint = compute_fingerprint(sources, settings, exclude)
    except BuildError as exc:
        log("FAILED %s" % exc)
        return finish(1, "failed", fail_count=1, errors=[str(exc)])
    summary["fingerprint"] = fingerprint

    if not force and read_db_fingerprint(db_path) == fingerprint:
        log("inputs unchanged (fingerprint %s); skipping rebuild" % fingerprint[:12])
        return finish(0, "skipped", reason="inputs unchanged", fail_count=0)

    parent = os.path.dirname(db_path)
    os.makedirs(parent, exist_ok=True)
    tmp_dir = tempfile.mkdtemp(prefix=os.path.basename(db_path) + ".tmp.", dir=parent)
    tmp_path = os.path.join(tmp_dir, "index.db")
    built_at = utc_now()
    meta = {
        "schema_version": str(SCHEMA_VERSION),
        "citegrep_version": __version__,
        "fingerprint": fingerprint,
        "built_at": built_at,
        "chars_per_token": "3",
        "settings": settings,
    }
    try:
        _write_database(
            tmp_path,
            sources,
            lambda stats: FileFilter(max_file_bytes, fts_max_bytes, stats),
            exclude,
            meta,
        )
        _fsync_file(tmp_path)
        os.replace(tmp_path, db_path)
        _fsync_dir(parent)
    except (BuildError, OSError, sqlite3.Error) as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        log("FAILED %s" % exc)
        log("aborting: %s left untouched" % db_path)
        return finish(1, "failed", fail_count=1, errors=[str(exc)])
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    shutil.rmtree(tmp_dir, ignore_errors=True)  # only SQLite's leftovers, if any

    totals = FilterStats()
    multi = len(sources) > 1
    for src in sources:
        totals.add(src.stats, prefix=src.name + ":" if multi else "")
    return finish(
        0,
        "built",
        fail_count=0,
        built_at=built_at,
        repos=[s.summary() for s in sources],
        files=sum(s.files for s in sources),
        chunks=sum(s.chunks for s in sources),
        total_bytes=sum(s.total_bytes for s in sources),
        source_bytes=sum(s.source_bytes for s in sources),
        filters=totals.as_dict(),
    )
