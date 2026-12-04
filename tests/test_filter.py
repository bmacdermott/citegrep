"""Filter scenarios: secret sniffing (including the letter-s regression) and
binary / symlink / size / denied-dir / denied-name exclusions."""

import json
import os
import sqlite3
import unittest

from _support import TempDirTestCase, build, git, git_available, write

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


# DSN fixtures, assembled at runtime like the ones above.
DSN_SECRETS = [
    "postgresql" + "://app:hunter2@db.internal/app",
    "postgresql+psycopg2" + "://app:hunter2@db/app",
    "mysql" + "://root:toor@127.0.0.1:3306/x",
    "redis" + "://:s3cretpw@cache:6379/0",
    "mongodb+srv" + "://svc:pw123@cluster0.example.net/db",
    "mssql" + "://sa:Passw0rd@sql:1433",
    "amqp" + "://guest:guest@rabbit:5672/",
    "amqps" + "://svc:pw@mq.example.com/vhost",
]

# http(s) example URLs with user:password, as found in URL-handling code and
# HTTP client docs/tests (httpx/_urls.py, docs/advanced/proxies.md).
HTTP_EXAMPLE_FILES = {
    "httpx/_urls.py": (
        "class URL:\n"
        '    """\n'
        '    url = httpx.URL("HTTPS://jo%40email.com' + ':a%20secret@müller.de:1234/pa%20th")\n'
        '    """\n'
        "    def copy_with(self, **kwargs):\n"
        "        return self\n"
    ),
    "docs/proxies.md": "proxy = 'http://username" + ":password@localhost:8030'\n",
    "tests/test_url.py": "assert url == 'https://user" + ":pass@example.com'\n",
}


class DsnSecretFilterTest(TempDirTestCase):
    """url_credentials is limited to DB/broker DSNs; http(s) examples pass,
    dedicated token/key patterns still block, and dropped files are named."""

    def test_dsn_schemes_blocked(self):
        for dsn in DSN_SECRETS:
            with self.subTest(dsn=dsn):
                self.assertEqual(find_secret("DATABASE_URL = '%s'" % dsn), "url_credentials")

    def test_http_example_urls_not_flagged(self):
        for rel, text in HTTP_EXAMPLE_FILES.items():
            with self.subTest(rel=rel):
                self.assertIsNone(find_secret(text))
        for text in ("ftp://u" + ":p@host/file", "xpostgres://u" + ":p@h",
                     "redis://localhost:6379", "postgres://localhost:5432/app"):
            with self.subTest(text=text):
                self.assertIsNone(find_secret(text))

    def test_token_patterns_still_blocked_in_http_context(self):
        # An http(s) URL no longer trips url_credentials, but a real token in
        # it is still caught by its own pattern and drops the file.
        self.assertEqual(find_secret("https://x" + ":%s@github.com/o/r" % GITHUB_TOKEN), "github_token")
        self.assertEqual(find_secret("Authorization: Bearer " + SK_KEY), "sk_api_key")

    def test_http_examples_indexed_and_secret_files_listed(self):
        repo = self.path("repo")
        for rel, text in {**HTTP_EXAMPLE_FILES, **SECRET_FILES}.items():
            write(repo, rel, text)
        db = self.path("index.db")
        code, summary = build(repo, db)
        self.assertEqual(code, 0, summary)
        conn = sqlite3.connect(db)
        indexed = {row[0] for row in conn.execute("SELECT DISTINCT path FROM chunks")}
        conn.close()
        self.assertEqual(indexed, set(HTTP_EXAMPLE_FILES))

        expected = sorted(SECRET_FILES)
        self.assertEqual(summary["filters"]["filtered_secret_files"], expected)
        self.assertEqual(summary["repos"][0]["filters"]["filtered_secret_files"], expected)
        self.assertEqual(summary["filters"]["filtered_secret"], len(expected))
        # Paths only: no matched secret text anywhere in the summary.
        dumped = json.dumps(summary)
        for secret in (POSTGRES_URL, REDIS_URL, AWS_KEY, GITHUB_TOKEN, SK_KEY, "PRIVATE KEY"):
            self.assertNotIn(secret, dumped)

    def test_multi_repo_totals_name_the_repo(self):
        a, b = self.path("a"), self.path("b")
        write(a, "ok.py", "x = 1\n")
        write(a, "conf/db.py", "URL = '%s'\n" % DSN_SECRETS[0])
        write(b, "ci/token.txt", "token: %s\n" % GITHUB_TOKEN)
        code, summary = build([a, b], self.path("index.db"), names=["svc-a", "svc-b"])
        self.assertEqual(code, 0, summary)
        self.assertEqual(summary["filters"]["filtered_secret_files"],
                         ["svc-a:conf/db.py", "svc-b:ci/token.txt"])
        by_name = {r["name"]: r["filters"]["filtered_secret_files"] for r in summary["repos"]}
        self.assertEqual(by_name, {"svc-a": ["conf/db.py"], "svc-b": ["ci/token.txt"]})

    def test_git_source_lists_secret_files(self):
        if not git_available():
            self.skipTest("git not installed")
        repo = self.path("gitrepo")
        write(repo, "app.py", "def main():\n    pass\n")
        write(repo, "settings/prod.py", "DB = '%s'\n" % DSN_SECRETS[2])
        git(repo, "init", "-q")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "init")
        code, summary = build(repo, self.path("index.db"))
        self.assertEqual(code, 0, summary)
        self.assertEqual(summary["repos"][0]["source"], "git")
        self.assertEqual(summary["filters"]["filtered_secret_files"], ["settings/prod.py"])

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
