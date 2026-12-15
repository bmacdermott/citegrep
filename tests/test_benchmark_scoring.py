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


if __name__ == "__main__":
    unittest.main()
