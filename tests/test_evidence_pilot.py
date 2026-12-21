"""Offline pilot checks. No agent or model sessions."""
import contextlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

from _support import git_available

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "benchmarks/evidence"))
import fixtures
import isolate
import pilot


class PilotTest(unittest.TestCase):
    def test_manifests_split_and_randomized(self):
        with tempfile.TemporaryDirectory() as temporary:
            first = Path(temporary) / "first"
            second = Path(temporary) / "second"
            pilot.prepare(first)
            pilot.prepare(second)
            execution = pilot.read(first / "execution.json")
            review = pilot.read(first / "review.json")
            other = pilot.read(second / "execution.json")
            self.assertEqual(len(execution), 54)
            self.assertEqual(len(review), 54)
            self.assertTrue(all(set(row) == {"id", "task"} for row in review))
            self.assertTrue(all(re.fullmatch("[a-f0-9]{32}", row["id"]) for row in execution))
            ids = {row["id"] for row in execution}
            self.assertEqual(ids, {row["id"] for row in review})
            self.assertFalse(ids & {row["id"] for row in other})
            self.assertEqual((first / "execution.json").stat().st_mode & 0o777, 0o600)

    def test_usage_levels_are_exclusive(self):
        requests = [{"id": "one", "input": 100, "output": 3}]
        self.assertEqual(pilot.model_tokens({"requests": requests}), 103)
        self.assertEqual(pilot.model_tokens({"session_total": 103}), 103)
        self.assertIsNone(pilot.model_tokens(None))
        for bad in ({"requests": requests, "session_total": 103}, {"requests": requests * 2}):
            with self.assertRaises(ValueError):
                pilot.model_tokens(bad)

    def test_native_blob_perfect_score_and_per_proposition_evidence(self):
        marks = dict.fromkeys(pilot.WEIGHTS, True)
        report = dict(propositions=[dict(marks, evidence=[0]), dict(marks, evidence=[0])],
                      citations=[{"kind": "blob", "valid": True}], unsupported_claims=0)
        self.assertEqual(pilot.grade(report)["score"], 100)
        with self.assertRaises(ValueError):
            pilot.grade(dict(report, unsupported_claims=1))
        report["propositions"][1]["evidence"] = []
        with self.assertRaises(ValueError):
            pilot.grade(report)
        report["propositions"][1] = dict.fromkeys(pilot.WEIGHTS, False)
        report["propositions"][1]["evidence"] = []
        self.assertEqual(pilot.grade(report)["score"], 49)

    @unittest.skipUnless(git_available(), "git required")
    def test_frozen_fixture_and_dirty_rejection(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "fixtures"
            with contextlib.redirect_stdout(io.StringIO()):
                fixtures.create(root)
            isolate.verify(root)
            def blob(path):
                return subprocess.check_output(["git", "-C", str(root / "indexed"),
                                                "rev-parse", f"HEAD:{path}"])
            self.assertEqual(blob("version-a.txt"), blob("version-b.txt"))
            (root / "indexed" / "worker.py").write_text("changed")
            with self.assertRaises(ValueError):
                isolate.verify(root)

    def test_command_read_only_mounts_and_unshared_network(self):
        argv = isolate.command(Path("/runtime"), Path("/case"), Path("/case.db"), ["git", "status"])
        self.assertIn("--unshare-all", argv)
        self.assertIn("--clearenv", argv)
        self.assertEqual([argv[i+1:i+3] for i, token in enumerate(argv) if token == "--ro-bind"],
                         [["/runtime", "/"], ["/case", "/fixtures"], ["/case.db", "/index.db"]])
        self.assertNotIn("--bind", argv)
