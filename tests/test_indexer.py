"""Indexer scenarios: parameterized SQL safety, deletion/rename cleanup,
atomic swap with partial-failure refusal, fingerprint skip / --force, and
Git vs. plain-directory provenance."""

import glob
import json
import os
import re
import sqlite3
import subprocess
import unittest
from unittest import mock

from _support import TempDirTestCase, build, git, git_available, run_cli, write

from citegrep import chunker, indexer
from citegrep.search import run_search

WEIRD = (
    "QUOTES = 'it''s' + \"double \\\"quoted\\\"\"\n"
    "SQL = \"x'); BEGIN; DROP TABLE fts; --\"\n"
    "UNICODE = 'naïve café — 日本語 😀 ‮evil‬ zero​width'\n"
    "SEP = 'line separator'\n"
    "MULTI = '''first line\n"
    "second 'line' with ; semicolons -- and comments\n"
    "third line'''\n"
)


def chunk_paths(db):
    conn = sqlite3.connect(db)
    try:
        return {row[0] for row in conn.execute("SELECT DISTINCT path FROM chunks")}
    finally:
        conn.close()


class ParameterizedSqlSafetyTest(TempDirTestCase):
    """Scenario 8: hostile content is stored verbatim and retrievable."""

    def test_s08_weird_content_round_trips(self):
        repo = self.path("repo")
        write(repo, "weird.py", WEIRD)
        nul_tail = "x" * 9000 + "\x00tail_after_nul\n"  # NUL beyond the binary sniff window
        write(repo, "late_nul.txt", nul_tail)
        db = self.path("index.db")
        code, summary = build(repo, db)
        self.assertEqual(code, 0, summary)

        conn = sqlite3.connect(db)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        self.assertTrue({"fts", "fts_symbols", "chunks", "meta"} <= tables)
        content = conn.execute(
            "SELECT content FROM fts WHERE path = 'weird.py' ORDER BY rowid"
        ).fetchall()
        late = conn.execute("SELECT content FROM fts WHERE path = 'late_nul.txt'").fetchone()[0]
        conn.close()
        self.assertEqual("\n".join(r[0] for r in content), WEIRD.rstrip("\n"))
        self.assertNotIn("\x00", late)
        self.assertIn("�tail_after_nul", late)

        for query in ("DROP", "日本語", "semicolons", '"it\'\'s"', "tail_after_nul"):
            with self.subTest(query=query):
                code, payload = run_search(db, {"query": query})
                self.assertEqual(code, 200, payload)
                self.assertGreaterEqual(payload["total"], 1, query)

    def test_s08_no_sql_text_assembly(self):
        # The indexer writes rows only through bound parameters.
        with open(indexer.__file__, encoding="utf-8") as fh:
            source = fh.read()
        self.assertNotRegex(source, r"INSERT INTO [^\"]*%s")
        self.assertIn("executemany", source)


class DeletionRenameTest(TempDirTestCase):
    """Scenario 9: removed or renamed files disappear after a rebuild."""

    def test_s09_deleted_and_renamed_files(self):
        repo = self.path("repo")
        write(repo, "a.py", "def alpha_func():\n    return 'a'\n")
        write(repo, "b.py", "def beta_func():\n    return 'b'\n")
        db = self.path("index.db")
        self.assertEqual(build(repo, db)[0], 0)
        self.assertEqual(run_search(db, {"query": "alpha_func"})[1]["total"], 1)

        os.remove(os.path.join(repo, "a.py"))
        os.rename(os.path.join(repo, "b.py"), os.path.join(repo, "c.py"))
        code, summary = build(repo, db)
        self.assertEqual((code, summary["status"]), (0, "built"))

        self.assertEqual(run_search(db, {"query": "alpha_func"})[1]["total"], 0)
        results = run_search(db, {"query": "beta_func"})[1]["results"]
        self.assertEqual([r["path"] for r in results], ["c.py"])
        self.assertEqual(chunk_paths(db), {"c.py"})


class AtomicSwapTest(TempDirTestCase):
    """Scenario 10: a failed rebuild never touches the live index."""

    def setUp(self):
        super().setUp()
        self.repo_a = self.path("repo-a")
        self.repo_b = self.path("repo-b")
        write(self.repo_a, "a.py", "def alpha():\n    pass\n")
        write(self.repo_b, "b.py", "def beta():\n    pass\n")
        self.db = self.path("out", "index.db")
        code, summary = build([self.repo_a, self.repo_b], self.db)
        self.assertEqual(code, 0, summary)
        with open(self.db, "rb") as fh:
            self.original = fh.read()

    def assert_untouched(self):
        with open(self.db, "rb") as fh:
            self.assertEqual(fh.read(), self.original)
        self.assertEqual(glob.glob(self.db + ".tmp.*"), [])
        self.assertEqual(run_search(self.db, {"query": "beta"})[1]["total"], 1)

    def test_s10_missing_repo_refuses_to_publish(self):
        missing = self.path("does-not-exist")
        code, summary = build([self.repo_a, missing], self.db, names=["repo-a", "repo-b"], force=True)
        self.assertEqual(code, 1)
        self.assertEqual(summary["status"], "failed")
        self.assertEqual(summary["fail_count"], 1)
        self.assert_untouched()

    def test_s10_cli_exit_code_with_config(self):
        config = self.path("repos.json")
        with open(config, "w", encoding="utf-8") as fh:
            json.dump({"repos": [{"path": "repo-a"}, {"path": "nowhere", "name": "repo-b"}]}, fh)
        proc = run_cli("index", "--config", config, "--db", self.db, "--force")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"FAILED", proc.stderr)
        self.assert_untouched()

    def test_s10_failure_mid_build_removes_temp_file(self):
        real = chunker.chunk_file

        def explode(path, text):
            if path == "b.py":
                raise RuntimeError("simulated chunker crash")
            return real(path, text)

        with mock.patch.object(indexer, "chunk_file", side_effect=explode):
            code, summary = build([self.repo_a, self.repo_b], self.db, force=True)
        self.assertEqual(code, 1)
        self.assertIn("simulated chunker crash", " ".join(summary["errors"]))
        self.assert_untouched()

    def test_s10_success_replaces_atomically(self):
        write(self.repo_b, "b2.py", "def gamma():\n    pass\n")
        code, summary = build([self.repo_a, self.repo_b], self.db)
        self.assertEqual((code, summary["status"]), (0, "built"))
        self.assertEqual(glob.glob(self.db + ".tmp.*"), [])
        self.assertEqual(run_search(self.db, {"query": "gamma"})[1]["total"], 1)


class FingerprintTest(TempDirTestCase):
    """Scenario 11: unchanged inputs skip the rebuild; edits and --force do not."""

    def test_s11_skip_edit_force(self):
        repo = self.path("repo")
        target = write(repo, "a.py", "def one():\n    pass\n")
        db = self.path("index.db")
        status = self.path("status.json")

        proc = run_cli("index", repo, "--db", db, "--status", status)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["status"], "built")
        inode = os.stat(db).st_ino

        proc = run_cli("index", repo, "--db", db, "--status", status)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["status"], "skipped")
        self.assertEqual(os.stat(db).st_ino, inode)
        with open(status, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["status"], "skipped")

        with open(target, "a", encoding="utf-8") as fh:
            fh.write("\n\ndef two():\n    pass\n")
        st = os.stat(target)
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        proc = run_cli("index", repo, "--db", db)
        self.assertEqual(json.loads(proc.stdout)["status"], "built")
        self.assertNotEqual(os.stat(db).st_ino, inode)
        inode = os.stat(db).st_ino

        proc = run_cli("index", repo, "--db", db, "--force")
        self.assertEqual(json.loads(proc.stdout)["status"], "built")
        self.assertNotEqual(os.stat(db).st_ino, inode)

    def test_s11_settings_change_rebuilds(self):
        repo = self.path("repo")
        write(repo, "a.py", "def one():\n    pass\n")
        db = self.path("index.db")
        self.assertEqual(build(repo, db)[1]["status"], "built")
        self.assertEqual(build(repo, db)[1]["status"], "skipped")
        self.assertEqual(build(repo, db, fts_max_bytes=4096)[1]["status"], "built")


@unittest.skipUnless(git_available(), "git is not installed")
class ProvenanceTest(TempDirTestCase):
    """Scenario 12: Git repos record branch + 40-hex HEAD; plain dirs record
    branch='local', commit='untracked'."""

    def test_s12_git_and_plain_directory(self):
        gitrepo = self.path("gitrepo")
        write(gitrepo, "lib.py", "def committed_symbol():\n    return 1\n")
        git(gitrepo, "init", "-q", "-b", "trunk")
        git(gitrepo, "add", "-A")
        git(gitrepo, "commit", "-q", "-m", "initial")
        head = git(gitrepo, "rev-parse", "HEAD")
        self.assertRegex(head, r"^[0-9a-f]{40}$")
        # Uncommitted edits are not indexed: provenance must match the commit.
        write(gitrepo, "lib.py", "def uncommitted_symbol():\n    return 2\n")
        write(gitrepo, "untracked.py", "def untracked_symbol():\n    pass\n")

        plain = self.path("plain")
        write(plain, "tool.py", "def plain_symbol():\n    return 3\n")

        db = self.path("index.db")
        code, summary = build([gitrepo, plain], db)
        self.assertEqual(code, 0, summary)

        git_hit = run_search(db, {"query": "committed_symbol"})[1]["results"][0]
        self.assertEqual(git_hit["repo"], "gitrepo")
        self.assertEqual(git_hit["branch"], "trunk")
        self.assertEqual(git_hit["commit"], head)
        self.assertTrue(re.fullmatch(r"[0-9a-f]{40}", git_hit["commit"]))
        self.assertEqual(run_search(db, {"query": "uncommitted_symbol"})[1]["total"], 0)
        self.assertEqual(run_search(db, {"query": "untracked_symbol"})[1]["total"], 0)

        plain_hit = run_search(db, {"query": "plain_symbol"})[1]["results"][0]
        self.assertEqual((plain_hit["branch"], plain_hit["commit"]), ("local", "untracked"))

        repos = {r["name"]: r for r in summary["repos"]}
        self.assertEqual(repos["gitrepo"]["commit"], head)
        self.assertEqual(repos["plain"]["commit"], "untracked")

    def test_s12_new_commit_changes_fingerprint(self):
        gitrepo = self.path("gitrepo")
        write(gitrepo, "a.py", "X = 1\n")
        git(gitrepo, "init", "-q", "-b", "main")
        git(gitrepo, "add", "-A")
        git(gitrepo, "commit", "-q", "-m", "one")
        db = self.path("index.db")
        self.assertEqual(build(gitrepo, db)[1]["status"], "built")
        self.assertEqual(build(gitrepo, db)[1]["status"], "skipped")
        write(gitrepo, "a.py", "X = 2\n")
        self.assertEqual(build(gitrepo, db)[1]["status"], "skipped")  # not committed yet
        git(gitrepo, "commit", "-q", "-am", "two")
        self.assertEqual(build(gitrepo, db)[1]["status"], "built")


class BuildSummaryTest(TempDirTestCase):
    """total_bytes is accumulated and matches the stored chunk sizes."""

    def test_total_bytes_matches_database(self):
        repo = self.path("repo")
        write(repo, "a.py", "def a():\n    return 'é'\n")
        write(repo, "b.sh", "echo hi\n" * 70)
        db = self.path("index.db")
        code, summary = build(repo, db)
        self.assertEqual(code, 0)
        conn = sqlite3.connect(db)
        stored = conn.execute("SELECT sum(bytes), count(*) FROM chunks").fetchone()
        conn.close()
        self.assertGreater(summary["total_bytes"], 0)
        self.assertEqual(summary["total_bytes"], stored[0])
        self.assertEqual(summary["chunks"], stored[1])


if __name__ == "__main__":
    unittest.main()


class GitIsolationTest(TempDirTestCase):
    """The indexer reads only the local object store (v0.2.0 audit, 8A/8B)."""

    def setUp(self) -> None:
        super().setUp()
        if not git_available():
            self.skipTest("git not available")
        self.origin = self.path("origin")
        os.makedirs(self.origin)
        git(self.origin, "init", "-q")
        write(self.origin, "app.py", "def original():\n    return 'committed'\n")
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "-qm", "one")

    def test_partial_clone_blobs_are_not_fetched(self):
        git(self.origin, "config", "uploadpack.allowFilter", "true")
        clone = self.path("clone")
        git(self.tmp, "-c", "protocol.file.allow=always", "clone", "-q", "--no-checkout",
            "--filter=blob:none", "file://" + self.origin, clone)
        oid = git(self.origin, "rev-parse", "HEAD:app.py")
        db = self.path("index.db")
        code, summary = build(clone, db)
        self.assertNotEqual(code, 0)
        self.assertIn("does not fetch", json.dumps(summary))
        self.assertFalse(os.path.exists(db))
        # Still absent: nothing was fetched on the indexer's behalf.
        probe = subprocess.run(["git", "-C", clone, "cat-file", "-e", oid],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               env=dict(os.environ, GIT_NO_LAZY_FETCH="1"))
        self.assertNotEqual(probe.returncode, 0)

    def test_replace_refs_do_not_change_indexed_content(self):
        write(self.origin, "app.py", "def replaced():\n    return 'not what was committed'\n")
        fake_blob = git(self.origin, "hash-object", "-w", "app.py")
        real_blob = git(self.origin, "rev-parse", "HEAD:app.py")
        git(self.origin, "replace", real_blob, fake_blob)
        git(self.origin, "checkout", "-q", "--", "app.py")
        db = self.path("index.db")
        code, summary = build(self.origin, db)
        self.assertEqual(code, 0, summary)
        conn = sqlite3.connect(db)
        text = "\n".join(row[0] for row in conn.execute("SELECT content FROM fts"))
        conn.close()
        self.assertIn("original", text)
        self.assertNotIn("not what was committed", text)


class TempFileSafetyTest(TempDirTestCase):
    """Temporary files are never opened at a predictable name (v0.2.0 audit, 4)."""

    def test_planted_symlinks_are_not_followed(self):
        repo = self.path("repo")
        write(repo, "app.py", "def f():\n    return 1\n")
        victim = self.path("victim.txt")
        with open(victim, "w") as fh:
            fh.write("do not touch\n")
        db, status = self.path("out/index.db"), self.path("out/status.json")
        os.makedirs(self.path("out"))
        pid = os.getpid()
        for planted in ("%s.tmp.%d" % (status, pid), "%s.tmp.%d" % (db, pid),
                        "%s.tmp.%d-journal" % (db, pid)):
            os.symlink(victim, planted)
        code, summary = build(repo, db, status_path=status)
        self.assertEqual(code, 0, summary)
        with open(victim) as fh:
            self.assertEqual(fh.read(), "do not touch\n")
        with open(status) as fh:
            self.assertEqual(json.load(fh)["status"], "built")
        self.assertFalse(os.path.islink(status) or os.path.islink(db))
        leftovers = [p for p in glob.glob(db + ".tmp.*") + glob.glob(status + ".tmp.*")
                     if not os.path.islink(p)]
        self.assertEqual(leftovers, [])

    def test_status_file_mode_follows_umask(self):
        path = self.path("status.json")
        old = os.umask(0o022)
        try:
            indexer.write_json_atomic(path, {"ok": True})
        finally:
            os.umask(old)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o644)


class UndecodableFilenameTest(TempDirTestCase):
    """A file name that is not UTF-8 is skipped and counted, not a crash
    (v0.2.0 audit, 6)."""

    def make_repo(self, name, use_git):
        repo = self.path(name)
        write(repo, "app.py", "def keep():\n    return 1\n")
        with open(os.path.join(os.fsencode(repo), b"caf\xe9.py"), "wb") as fh:
            fh.write(b"def latin1_name():\n    return 2\n")
        os.makedirs(os.path.join(os.fsencode(repo), b"d\xff"))
        with open(os.path.join(os.fsencode(repo), b"d\xff", b"inner.py"), "wb") as fh:
            fh.write(b"def in_bad_dir():\n    return 3\n")
        if use_git:
            git(repo, "init", "-q")
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "names")
        return repo

    def test_skipped_and_counted(self):
        for use_git in (False, True):
            with self.subTest(git=use_git):
                repo = self.make_repo("repo-git" if use_git else "repo-dir", use_git)
                db = self.path("index-%s.db" % use_git)
                code, summary = build(repo, db)
                self.assertEqual(code, 0, summary)
                self.assertEqual(summary["filters"]["filtered_encoding"], 2)
                self.assertEqual(chunk_paths(db), {"app.py"})
                json.dumps(summary, ensure_ascii=False).encode("utf-8")
