"""The benchmark scores what a reader actually sees (v0.2.3 audit, B1)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "benchmarks"))

from compare_grep import visible_hit, window_hit  # noqa: E402


class VisibleHitTest(unittest.TestCase):
    def result(self, start, end, shown):
        return {"path": "long.py", "start_line": start, "end_line": end, "shown": shown}

    def test_marker_only_snippet_is_a_window_hit_but_not_visible(self):
        # The audit's LongProof case: the definition line did not fit the
        # snippet budget, so the snippet was only the omission marker.
        results = [self.result(1, 1, None)]
        self.assertTrue(window_hit(results, "long.py", 1))
        self.assertFalse(visible_hit(results, "long.py", 1))

    def test_target_outside_the_shown_lines(self):
        results = [self.result(1, 40, [1, 34])]
        self.assertTrue(window_hit(results, "long.py", 40))
        self.assertFalse(visible_hit(results, "long.py", 40))
        self.assertTrue(visible_hit(results, "long.py", 34))

    def test_only_the_top_five_count(self):
        results = [{"path": "x", "start_line": 1, "end_line": 1, "shown": [1, 1]}] * 5 + [self.result(1, 2, [1, 2])]
        self.assertFalse(visible_hit(results, "long.py", 1))



class ExpectedLineTest(unittest.TestCase):
    """Benchmark labels use Git's line model (Pass B, B05)."""

    def test_bare_cr_does_not_shift_the_target(self):
        import shutil
        import tempfile
        from _support import git, git_available
        from compare_grep import expected_lines
        if not git_available():
            self.skipTest("git not available")
        root = tempfile.mkdtemp(prefix="citegrep-label-")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        git(root, "init", "-q")
        with open(os.path.join(root, "demo.txt"), "wb") as fh:
            fh.write(b"one\rtwo\nProbe\nthird\nProbe again\n")
        git(root, "add", "-A")
        git(root, "commit", "-qm", "demo")
        # The working tree may differ from the pinned commit; the label must not.
        with open(os.path.join(root, "demo.txt"), "wb") as fh:
            fh.write(b"edited\nedited\nedited\nProbe\n")
        self.assertEqual(expected_lines(root, {"path": "demo.txt", "contains": "Probe"}), [2, 4])
        # In a Git repository only the committed tree counts: an untracked
        # file is not part of what citegrep indexed (round 2, R2-3).
        with open(os.path.join(root, "scratch.txt"), "w") as fh:
            fh.write("Probe\n")
        self.assertEqual(expected_lines(root, {"path": "scratch.txt", "contains": "Probe"}), [])

    def test_unusual_committed_names_are_taken_literally(self):
        """Names Git would read as pathspec magic or that are all spaces
        (round 3, R3-1)."""
        import shutil
        import tempfile
        from _support import git, git_available
        from compare_grep import expected_lines
        if not git_available():
            self.skipTest("git not available")
        root = tempfile.mkdtemp(prefix="citegrep-label-")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        git(root, "init", "-q")
        names = (":note", "   ", "-dash", "*star", "a b")
        for name in names:
            with open(os.path.join(root, name), "w") as fh:
                fh.write("Probe\n")
        git(root, "add", "-A")
        git(root, "commit", "-qm", "names")
        for name in names:
            with self.subTest(name=repr(name)):
                self.assertEqual(expected_lines(root, {"path": name, "contains": "Probe"}), [1])
        # A directory is not a label target.
        os.makedirs(os.path.join(root, "dir"))
        with open(os.path.join(root, "dir", "f"), "w") as fh:
            fh.write("Probe\n")
        git(root, "add", "-A")
        git(root, "commit", "-qm", "dir")
        self.assertEqual(expected_lines(root, {"path": "dir", "contains": "Probe"}), [])


if __name__ == "__main__":
    unittest.main()
