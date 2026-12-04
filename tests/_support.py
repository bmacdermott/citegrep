"""Shared helpers for the citegrep test suite (stdlib only, fully offline)."""

from __future__ import annotations

import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from citegrep.indexer import build_index, make_specs  # noqa: E402


def quiet(_message: str) -> None:
    """Logger that swallows indexer progress output."""


def write(root: str, rel: str, content: str | bytes) -> str:
    path = os.path.join(root, *rel.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    mode = "wb" if isinstance(content, bytes) else "w"
    kwargs = {} if isinstance(content, bytes) else {"encoding": "utf-8", "newline": ""}
    with open(path, mode, **kwargs) as fh:
        fh.write(content)
    return path


def build(paths, db, names=None, **kwargs):
    """Index ``paths`` (optionally with explicit repo names) into ``db``."""
    if isinstance(paths, str):
        paths = [paths]
    from citegrep.indexer import RepoSpec

    if names:
        specs = [RepoSpec(path=p, name=n) for p, n in zip(paths, names)]
    else:
        specs = make_specs(list(paths))
    kwargs.setdefault("log", quiet)
    return build_index(specs, db, **kwargs)


def git_available() -> bool:
    return shutil.which("git") is not None


def git_env() -> dict:
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("GIT_"):
            env.pop(key)
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_NAME="citegrep-test",
        GIT_AUTHOR_EMAIL="test@example.invalid",
        GIT_COMMITTER_NAME="citegrep-test",
        GIT_COMMITTER_EMAIL="test@example.invalid",
    )
    return env


def git(cwd: str, *args: str) -> str:
    out = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main", *args],
        cwd=cwd,
        env=git_env(),
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return out.stdout.decode("utf-8").strip()


def cli_env() -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = SRC + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PYTHONUNBUFFERED"] = "1"
    return env


def run_cli(*args: str, input: bytes | None = None, timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "citegrep", *args],
        input=input,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=cli_env(),
        timeout=timeout,
    )


class TempDirTestCase(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.tmp = tempfile.mkdtemp(prefix="citegrep-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def path(self, *parts: str) -> str:
        return os.path.join(self.tmp, *parts)


# --------------------------------------------------------------------------
# Fixture repository used by search and protocol tests
# --------------------------------------------------------------------------

UTILS_PY = '''"""Fixture helpers."""
import os

DEFAULT_BRANCH = "main"


def deploy_trees_sync_ff(repo, branch):
    """Fast-forward-only sync helper."""
    return repo + "/" + branch


class RepoIndex:
    """A tiny index."""

    def query(self, q):
        return [q]

    async def async_pre_call_hook(self, x):
        return x * 2
'''

DEPLOY_SH = """#!/usr/bin/env bash
# deploy helper script
deploy_trees_sync_ff() {
  echo "ff-only"
}
"""

RESTART_SH = """#!/usr/bin/env bash
set -eu
systemctl restart repo-index-server
"""

NOTES_MD = """# Notes

The repo index server answers queries. A server for the repo index
keeps an index of each repo.
"""

EXAMPLE_NIX = """{ lib, pkgs, ... }:
{
  services.fixture.enable = true;
}
"""

OTHER_PY = '''def deploy_everything():
    """Deploy all the things."""
    return "deploy"
'''


def make_fixture(root: str) -> tuple[str, str]:
    """Create two small repositories; return their paths."""
    repo_a = os.path.join(root, "fixture-repo")
    write(repo_a, "modules/lib/utils.py", UTILS_PY)
    write(repo_a, "modules/scripts/deploy-trees-sync.sh", DEPLOY_SH)
    write(repo_a, "scripts/restart.sh", RESTART_SH)
    write(repo_a, "docs/notes.md", NOTES_MD)
    write(repo_a, "modules/example.nix", EXAMPLE_NIX)
    repo_b = os.path.join(root, "other-repo")
    write(repo_b, "tools/deploy.py", OTHER_PY)
    return repo_a, repo_b


class FixtureIndexCase(unittest.TestCase):
    """Builds the fixture index once per test class."""

    db: str
    tmp: str

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.tmp = tempfile.mkdtemp(prefix="citegrep-fixture-")
        repo_a, repo_b = make_fixture(cls.tmp)
        cls.db = os.path.join(cls.tmp, "index", "index.db")
        code, summary = build([repo_a, repo_b], cls.db)
        if code != 0:
            raise RuntimeError("fixture build failed: %r" % summary)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)
        super().tearDownClass()


# --------------------------------------------------------------------------
# In-process HTTP server
# --------------------------------------------------------------------------


class HttpServerCase(FixtureIndexCase):
    """Runs the HTTP server in a background thread on an ephemeral port."""

    legacy_sse = False
    allowed_origins: tuple[str, ...] = ()

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        from citegrep.http_server import ServerConfig, make_server

        config = ServerConfig(
            db_path=cls.db,
            allowed_origins=cls.allowed_origins,
            legacy_sse=cls.legacy_sse,
            sse_max_seconds=5,
        )
        cls.server = make_server("127.0.0.1", 0, config)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        super().tearDownClass()

    def request(
        self,
        method: str,
        path: str,
        body: bytes | str | dict | None = None,
        headers: dict | None = None,
    ) -> tuple[int, dict, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            hdrs = dict(headers or {})
            if isinstance(body, dict):
                body = json.dumps(body)
                hdrs.setdefault("Content-Type", "application/json")
            if isinstance(body, str):
                body = body.encode("utf-8")
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
        finally:
            conn.close()

    def raw_headers_only(self, method: str, path: str, headers: dict) -> tuple[int, bytes]:
        """Send request headers without any body and read the response."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest(method, path)
            for key, value in headers.items():
                conn.putheader(key, value)
            conn.endheaders()
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()
