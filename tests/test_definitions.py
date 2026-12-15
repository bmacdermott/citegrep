"""Non-Python ranking: regex definition names (ranking only), the
source/auxiliary path split, dotted-segment terms, and the no-match
fallbacks."""

import os
import random
import shutil
import sqlite3
import tempfile
import time
import unittest

from _support import build, write

from citegrep.chunker import chunk_file
from citegrep.defs import find_definitions, is_auxiliary, language_for
from citegrep.indexer import _ChunkOwners, _owning_chunk
from citegrep.search import run_search


def names(path, text):
    return [name for _, name in find_definitions(path, text)]


class GoDefinitionsTest(unittest.TestCase):
    def test_funcs_methods_types(self):
        src = (
            "package cobra\n"
            "type Command struct {\n"
            "}\n"
            "func (c *Command) AddCommand(cmds ...*Command) {\n"
            "}\n"
            "func (s Set[T]) Has(v T) bool { return true }\n"
            "func MinimumNArgs(n int) PositionalArgs {\n"
            "}\n"
            "func Map[K comparable, V any](m map[K]V) {}\n"
        )
        self.assertEqual(
            find_definitions("command.go", src),
            [(2, "Command"), (4, "Command.AddCommand"), (6, "Set.Has"),
             (7, "MinimumNArgs"), (9, "Map")],
        )

    def test_comments_and_raw_strings_skipped(self):
        src = (
            "// func Commented() {}\n"
            "var tmpl = `\n"
            "func InsideRawString() {}\n"
            "`\n"
            "func Real() {}\n"
        )
        self.assertEqual(names("x.go", src), ["Real"])


class JsDefinitionsTest(unittest.TestCase):
    def test_forms(self):
        src = (
            "function plain(a) {}\n"
            "export async function fetchIt() {}\n"
            "export default class Router {}\n"
            "exports.compileETag = function(val) {}\n"
            "module.exports.helper = 1\n"
            "View.prototype.lookup = function lookup(name) {}\n"
            "res.sendFile = function sendFile(path) {}\n"
            "const handler = async (req, res) => {}\n"
            "export const pick = x => x\n"
            "export interface Options {}\n"
        )
        self.assertEqual(
            names("lib/app.js", src),
            ["plain", "fetchIt", "Router", "compileETag", "helper", "View.lookup",
             "res.sendFile", "handler", "pick", "Options"],
        )

    def test_control_flow_and_template_literals_skipped(self):
        src = (
            "if (x) {\n"
            "  return function inner() {}\n"
            "}\n"
            "const html = `\n"
            "function notReal() {}\n"
            "`\n"
            "// function commented() {}\n"
            " * function inJsDoc() {}\n"
            "function real() {}\n"
        )
        self.assertEqual(names("a.ts", src), ["real"])


class NixDefinitionsTest(unittest.TestCase):
    def test_options_and_functions(self):
        src = (
            "{ lib, ... }:\n"
            "{\n"
            "  options = {\n"
            "    keyFile = lib.mkOption {\n"
            "      type = lib.types.str;\n"
            "    };\n"
            "    enable = mkEnableOption \"thing\";\n"
            "  };\n"
            "  mkDisk = { name, size }: name;\n"
            "  toUpper = s: s;\n"
            "  url = https://example.com/x;\n"
            "}\n"
        )
        self.assertEqual(names("lib/types/luks.nix", src), ["keyFile", "enable", "mkDisk", "toUpper"])

    def test_indented_strings_skipped(self):
        src = (
            "{\n"
            "  script = ''\n"
            "    keyFile = mkOption {\n"
            "  '';\n"
            "  real = mkOption {};\n"
            "}\n"
        )
        self.assertEqual(names("a.nix", src), ["real"])


class ShellDefinitionsTest(unittest.TestCase):
    def test_forms_and_shebang(self):
        src = (
            "#!/usr/bin/env bash\n"
            "_fail() {\n"
            "}\n"
            "function deploy_all {\n"
            "}\n"
            "function render() {\n"
            "}\n"
            "if [ -n \"$x\" ]; then\n"
            "fi\n"
            "# helper() {\n"
        )
        self.assertEqual(language_for("deploy", src), "sh")
        self.assertEqual(names("deploy", src), ["_fail", "deploy_all", "render"])
        self.assertIsNone(language_for("notes", "plain text\n"))
        self.assertEqual(find_definitions("mod.py", "def f():\n    pass\n"), [])


class AuxiliaryPathTest(unittest.TestCase):
    def test_classification(self):
        for path in ("tests/test_auth.py", "command_test.go", "lib/a.spec.ts", "src/x.test.mjs",
                     "examples/luks.nix", "docs/guide.md", "README.md", "History.md",
                     "CHANGELOG", "pkg/testdata/in.json", "benchmarks/run.py"):
            with self.subTest(path=path):
                self.assertTrue(is_auxiliary(path))
        for path in ("command.go", "lib/response.js", "lib/types/luks.nix", "src/contest.py",
                     "latest/build.sh", "httpx/_auth.py"):
            with self.subTest(path=path):
                self.assertFalse(is_auxiliary(path))


class OwningChunkTest(unittest.TestCase):
    def test_overlap_goes_to_later_window(self):
        text = "\n".join("x%d = 1" % i for i in range(1, 121)) + "\n"
        chunks = chunk_file("big.txt", text)
        self.assertEqual([(c.start_line, c.end_line) for c in chunks[:2]], [(1, 50), (41, 90)])
        self.assertEqual(_owning_chunk(chunks, 10), 0)
        self.assertEqual(_owning_chunk(chunks, 45), 1)  # in both; later window wins
        self.assertIsNone(_owning_chunk(chunks, 500))

    def test_matches_the_linear_rule_on_random_layouts(self):
        from types import SimpleNamespace as Chunk
        rng = random.Random(7)

        def linear(chunks, line):
            owner = None
            for i, chunk in enumerate(chunks):
                if chunk.start_line <= line <= chunk.end_line:
                    if owner is None or chunk.start_line >= chunks[owner].start_line:
                        owner = i
            return owner

        for _ in range(300):
            chunks = []
            for _ in range(rng.randint(0, 12)):
                start = rng.randint(1, 80)
                chunks.append(Chunk(start_line=start, end_line=start + rng.randint(0, 40)))
            owners = _ChunkOwners(chunks)
            for line in range(0, 130):
                self.assertEqual(owners.owner(line), linear(chunks, line))


class PathologicalInputTest(unittest.TestCase):
    """Definition finding and indexing stay fast on hostile files (v0.2.0
    audit, 5A/5B, plus the same backtracking in the JavaScript pattern)."""

    def test_long_lines_do_not_backtrack(self):
        n = 50_000
        samples = {
            "x.sh": ["function f" + " " * n + "x", "f" + " " * n + "(" + " " * n + ")" + " " * n + "x",
                     "a" * n + "x"],
            "x.js": ["function" + " " * n + "x", "export default async function" + "\t" * n + "x"],
            "x.go": ["func" + " " * n + "x"],
            "x.nix": ["a" + " " * n + "=" + " " * n + "x"],
        }
        for path, lines in samples.items():
            for line in lines:
                with self.subTest(path=path, line=line[:20]):
                    started = time.perf_counter()
                    find_definitions(path, line + "\n")
                    self.assertLess(time.perf_counter() - started, 0.5)

    def test_many_definitions_index_in_linear_time(self):
        """Indexing time grows linearly with the number of definitions.
        Measured as a ratio between two sizes, so the test does not depend
        on the machine's speed: 4x the definitions must take well under 8x
        the time (v0.2.3's quadratic lookup took about 12x)."""
        tmp = tempfile.mkdtemp(prefix="citegrep-defs-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)

        def best_time(n):
            write(tmp, "repo%d/many.sh" % n, "".join("f%d() {\n" % i for i in range(n)))
            times = []
            for attempt in range(2):
                started = time.perf_counter()
                code, summary = build(os.path.join(tmp, "repo%d" % n),
                                      os.path.join(tmp, "index%d-%d.db" % (n, attempt)), fts_max_bytes=4 << 20)
                times.append(time.perf_counter() - started)
                self.assertEqual(code, 0, summary)
            return min(times)

        small, large = best_time(16_000), best_time(64_000)
        self.assertLess(large / small, 8, "16k: %.2fs, 64k: %.2fs" % (small, large))


GO_COMMAND = (
    "package cobra\n\n"
    + "// filler\n" * 30
    + "// Command is just that, a command for your application.\n"
    "type Command struct {\n"
    "\tUse string\n"
    "}\n\n"
    "// AddCommand adds one or more commands to this parent command.\n"
    "func (c *Command) AddCommand(cmds ...*Command) {\n"
    "\tc.commands = append(c.commands, cmds...)\n"
    "}\n"
)
GO_TEST = "package cobra\n\n" + "".join(
    "func TestCommand%d(t *testing.T) {\n\tc := &Command{Use: \"c\"}\n\tc.AddCommand(&Command{})\n}\n" % i
    for i in range(12)
)
EXPRESS_UTILS = (
    "'use strict';\n"
    "exports.compileETag = function(val) {\n"
    "  return createETagGenerator(val);\n"
    "};\n"
)
EXPRESS_APP = "app.set = function set(setting, val) {\n  this.set('etag fn', compileETag(val));\n};\n"
DISKO_MDADM = "{ lib, ... }:\n{\n  _create = ''\n    mdadm --create /dev/md/${config.name}\n  '';\n}\n"


class NonPythonSearchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = tempfile.mkdtemp(prefix="citegrep-defs-")
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        repo = os.path.join(cls.tmp, "repo")
        files = {
            "command.go": GO_COMMAND,
            "command_test.go": GO_TEST,
            "lib/utils.js": EXPRESS_UTILS,
            "lib/application.js": EXPRESS_APP,
            "lib/types/mdadm.nix": DISKO_MDADM,
        }
        for rel, text in files.items():
            write(repo, rel, text)
        cls.db = os.path.join(cls.tmp, "index.db")
        code, summary = build(repo, cls.db)
        assert code == 0, summary

    def search(self, query, **extra):
        code, payload = run_search(self.db, {"query": query, **extra})
        self.assertEqual(code, 200, payload)
        return payload["results"]

    def test_go_type_beats_test_file(self):
        top = self.search("Command")[0]
        self.assertEqual((top["path"], top["symbol"], top["match"]), ("command.go", "Command", "symbol"))

    def test_go_dotted_method_and_snippet_starts_at_definition(self):
        top = self.search("Command.AddCommand")[0]
        self.assertEqual((top["path"], top["symbol"], top["match"]), ("command.go", "Command.AddCommand", "symbol"))
        self.assertEqual(top["snippet"].split("\n")[0], "…")  # skipped head of the window is marked
        self.assertIn("func (c *Command) AddCommand", top["snippet"])
        self.assertNotIn("filler", top["snippet"])
        # citation still covers the whole window it came from
        self.assertEqual(top["start_line"], 1)

    def test_bare_method_name(self):
        top = self.search("AddCommand")[0]
        self.assertEqual((top["path"], top["symbol"]), ("command.go", "Command.AddCommand"))

    def test_js_exports_definition_found_by_bare_name(self):
        top = self.search("compileETag")[0]
        self.assertEqual((top["path"], top["match"]), ("lib/utils.js", "symbol"))

    def test_dotted_segment_terms(self):
        conn = sqlite3.connect(self.db)
        try:
            terms = conn.execute(
                "SELECT f.terms FROM fts AS f JOIN chunks AS c ON c.id = f.rowid "
                "WHERE c.path = 'lib/utils.js'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertIn("compileetag", terms.split())

    def test_any_word_fallback_is_marked_partial(self):
        hits = self.search("mdadm raid array")
        self.assertTrue(hits)
        self.assertEqual(hits[0]["path"], "lib/types/mdadm.nix")
        self.assertEqual({h["match"] for h in hits}, {"partial"})

    def test_operator_queries_do_not_fall_back(self):
        self.assertEqual(self.search('mdadm NOT lib'), [])  # "lib" is in the file
        self.assertEqual(self.search('"raid array"'), [])

    def test_source_outranks_tests_on_content(self):
        hits = self.search("commands append")
        self.assertEqual(hits[0]["path"], "command.go")


class LineBreakAgreementTest(unittest.TestCase):
    def test_definition_lines_match_chunk_lines(self):
        from citegrep.chunker import split_lines
        samples = {
            "a.sh": "# form feed\f page break\nfoo() {\n  :\n}\n",
            "a.js": "const s = 'a\u2028b\u2029c\x85d\x0be';\nfunction bar() {\n}\n",
            "a.go": "// \x1c\x1d\x1e separators\nfunc Baz() {\n}\n",
        }
        for path, text in samples.items():
            with self.subTest(path=path):
                (line, name), = find_definitions(path, text)
                self.assertIn(name, split_lines(text)[line - 1])
                self.assertEqual(line, 2)

if __name__ == "__main__":
    unittest.main()
