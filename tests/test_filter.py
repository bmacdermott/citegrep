"""Filter scenarios: secret sniffing (including the letter-s regression) and
binary / symlink / size / denied-dir / denied-name exclusions."""

import os
import sqlite3
import unittest

from _support import TempDirTestCase, build, write

from citegrep.filter import FileFilter, find_secret, is_binary, is_denied_name

# Secret-looking fixtures are assembled at runtime so this file itself never
# contains a literal credential (and is not flagged by secret scanners).
POSTGRES_URL = "postgres://postgres" + ":secret@db:5432/app"
REDIS_URL = "redis://user" + ":pass@host:6379"
AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"
GITHUB_TOKEN = "ghp" + "_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
SK_KEY = "sk" + "-" + "proj1234567890abcdefABCDEF"
PEM_BLOCK = "-----BEGIN " + "PRIVATE KEY-----\nMIIEvQIBADANBg\n-----END " + "PRIVATE KEY-----\n"

SECRET_FILES = {
    "config/db.py": 'DATABASE_URL = "%s"\n' % POSTGRES_URL,
    "config/cache.yaml": "cache:\n  url: %s\n" % REDIS_URL,
    "deploy/aws.sh": "export AWS_ACCESS_KEY_ID=%s\n" % AWS_KEY,
    "ci/token.txt": "token: %s\n" % GITHUB_TOKEN,
    "app/llm.py": 'API_KEY = "%s"\n' % SK_KEY,
    "certs/server.txt": PEM_BLOCK,
}

BENIGN_FILES = {
    "docs/postgres.md": "We use postgres for storage. Connect with postgres://localhost:5432/app.\n",
    "app/db.py": "def connect_postgres(host, port=5432):\n    return 'postgres'\n",
    "app/tasks.py": "risk-assessment-and-task-scheduling-module = True\n",
}


class SecretFilterTest(TempDirTestCase):
    """Scenario 6: secret-bearing files are excluded and counted."""

    def test_s06_letter_s_regression(self):
        # The old POSIX pattern [^:/\s] excluded the letter "s", so a user name
        # containing "s" ("postgres") let this credential through.
        self.assertEqual(find_secret(POSTGRES_URL), "url_credentials")
        self.assertEqual(find_secret("x = 'mysql://sam:s3cret@h/db'"), "url_credentials")

    def test_s06_each_pattern_detected(self):
        for rel, text in SECRET_FILES.items():
            with self.subTest(rel=rel):
                self.assertIsNotNone(find_secret(text))
        for rel, text in BENIGN_FILES.items():
            with self.subTest(rel=rel):
                self.assertIsNone(find_secret(text))

    def test_s06_secret_files_excluded_and_counted(self):
        repo = self.path("repo")
        for rel, text in {**SECRET_FILES, **BENIGN_FILES}.items():
            write(repo, rel, text)
        db = self.path("index.db")
        code, summary = build(repo, db)
        self.assertEqual(code, 0, summary)
        self.assertEqual(summary["filters"]["filtered_secret"], len(SECRET_FILES))
        conn = sqlite3.connect(db)
        indexed = {row[0] for row in conn.execute("SELECT DISTINCT path FROM chunks")}
        stored = "\n".join(row[0] for row in conn.execute("SELECT content FROM fts"))
        conn.close()
        self.assertEqual(indexed, set(BENIGN_FILES))
        for secret in (POSTGRES_URL, REDIS_URL, AWS_KEY, GITHUB_TOKEN, SK_KEY):
            self.assertNotIn(secret, stored)


class ExclusionTest(TempDirTestCase):
    """Scenario 7: symlinks, NUL-byte files, .env.local, .git/, node_modules/,
    and files over --fts-max-bytes are skipped."""

    def test_s07_exclusions(self):
        repo = self.path("repo")
        write(repo, "src/keep.py", "def keep_me():\n    return 1\n")
        write(repo, "src/binary.dat", b"abc\x00def" + b"x" * 100)
        write(repo, ".env.local", "PASSWORD=hunter2\n")
        write(repo, "third_party/lib/.git/config", "[core]\n\tbare = false\n")
        write(repo, "node_modules/lib/index.js", "module.exports = 1;\n")
        write(repo, "build/out.txt", "generated\n")
        write(repo, "keys/id_rsa", "not really a key\n")
        write(repo, "assets/logo.png", "not really a png\n")
        write(repo, "src/large.txt", "y" * 5000 + "\n")
        write(repo, "src/empty.txt", "")
        outside = self.path("outside")
        write(outside, "linked.py", "def linked_target():\n    pass\n")
        try:
            os.symlink(os.path.join(outside, "linked.py"), os.path.join(repo, "src", "link.py"))
            os.symlink(outside, os.path.join(repo, "linkdir"))
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not supported on this platform")

        db = self.path("index.db")
        code, summary = build(repo, db, fts_max_bytes=1000)
        self.assertEqual(code, 0, summary)
        conn = sqlite3.connect(db)
        indexed = {row[0] for row in conn.execute("SELECT DISTINCT path FROM chunks")}
        conn.close()
        self.assertEqual(indexed, {"src/keep.py"})

        f = summary["filters"]
        self.assertEqual(f["filtered_symlink"], 2)
        self.assertEqual(f["filtered_binary"], 1)
        self.assertEqual(f["filtered_size"], 1)
        self.assertEqual(f["filtered_empty"], 1)
        self.assertEqual(f["filtered_name"], 3)  # .env.local, id_rsa, logo.png
        self.assertEqual(f["filtered_dir"], 3)  # .git, node_modules, build
        self.assertEqual(f["files_indexed"], 1)

    def test_s07_unit_rules(self):
        self.assertTrue(is_binary(b"\x7fELF\x00\x00"))
        self.assertFalse(is_binary(b"x" * 9000 + b"\x00"))  # NUL past the 8 KiB sniff window
        for name in (".env", ".env.local", ".envrc", "prod.env", "server.pem", "tls.key",
                     "data.sqlite3", "app.db", "id_ed25519", "bundle.tar", "font.woff2"):
            with self.subTest(name=name):
                self.assertTrue(is_denied_name(name))
        for name in ("main.py", "environment.md", "keyboard.c", "README"):
            with self.subTest(name=name):
                self.assertFalse(is_denied_name(name))
        ff = FileFilter(max_file_bytes=100, fts_max_bytes=1000)
        self.assertEqual(ff.check_path("a/big.txt", 101), "size")
        self.assertEqual(ff.check_path("a/node_modules/x.js", 10), "denied_dir")
        self.assertIsNone(ff.check_path("a/ok.txt", 10))


if __name__ == "__main__":
    unittest.main()
