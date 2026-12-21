"""Run one trusted tool command in a disposable Linux filesystem view."""
import argparse
import contextlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

from fixtures import create

REVISIONS = {
    "indexed": "58d243ad4a25eed5ee7c75576f5cd084e9494744",
    "supplement": "ac6d1ae599efc334c8d9c9158fe8a0c4d67dee34",
}


def verify(directory):
    for name, revision in REVISIONS.items():
        argv = ["git", "-C", str(directory / name)]
        observed = subprocess.check_output([*argv, "rev-parse", "HEAD"], text=True).strip()
        if observed != revision:
            raise ValueError("fixture revision mismatch")
        if subprocess.check_output([*argv, "status", "--porcelain", "--untracked-files=all", "--ignored"]):
            raise ValueError("fixture is dirty")


def verify_database(database):
    with contextlib.closing(sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        repos = conn.execute("SELECT value FROM meta WHERE key = 'repos'").fetchone()
        entries = json.loads(repos[0]) if repos else []
        if [(r["name"], r["commit"]) for r in entries] != [("indexed", REVISIONS["indexed"])]:
            raise ValueError("database must contain only the frozen indexed fixture")


def command(runtime, fixtures, database, argv):
    # runtime is a dedicated, operator-built minimal root, not the host root.
    flags = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
             "--ro-bind", str(runtime), "/", "--proc", "/proc", "--dev", "/dev",
             "--tmpfs", "/tmp", "--ro-bind", str(fixtures), "/fixtures",
             "--setenv", "HOME", "/tmp", "--setenv", "PATH", "/usr/bin:/bin",
             "--setenv", "GIT_CONFIG_NOSYSTEM", "1", "--setenv", "GIT_CONFIG_GLOBAL", "/dev/null",
             "--chdir", "/fixtures/indexed"]
    if database:
        flags += ["--ro-bind", str(database), "/index.db"]
    return flags + ["--", *argv]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", required=True, type=Path)
    parser.add_argument("--database", type=Path)
    parser.add_argument("argv", nargs="+")
    args = parser.parse_args()
    runtime = args.runtime.resolve(strict=True)
    # Require a dedicated, explicitly provisioned sandbox image.
    if runtime == Path("/") or not (runtime / ".evidence-runtime").is_file():
        parser.error("expected a dedicated runtime root with .evidence-runtime marker")
    with tempfile.TemporaryDirectory(prefix="evidence-fixture-") as scratch:
        fixtures = Path(scratch) / "fixtures"
        # Fixture creation output stays off stdio used for tool protocols.
        with contextlib.redirect_stdout(sys.stderr):
            create(fixtures)
        verify(fixtures)
        database = args.database.resolve(strict=True) if args.database else None
        if database:
            verify_database(database)
        raise SystemExit(subprocess.run(command(runtime, fixtures, database, args.argv), close_fds=True).returncode)


if __name__ == "__main__":
    main()
