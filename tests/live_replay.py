"""Opt in with python3 -m unittest discover -s tests -p live_replay.py.

Counts this Mac's own saved jobs, the way `baton trial-replay --list` does. It only reads ~/.baton, and starts nothing."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from baton import replay, runs


class LiveReplay(unittest.TestCase):
    def test_count(self):
        if not (runs.home() / "runs").is_dir():
            self.skipTest(f"no saved jobs in {runs.home()}")
        found = replay.count()
        print("\n" + replay.view(found, listed=True))
        self.assertEqual(len(found["allowed"]) + sum(found["reasons"].values()), found["total"])
        self.assertEqual(sum(r["total"] for r in found["routes"].values()), found["total"])
