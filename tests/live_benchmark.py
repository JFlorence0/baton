"""Optional loopback-only smoke check. Use qwen-benchmark --live for a project report."""
import tempfile
import unittest
from pathlib import Path

from baton import benchmark, config


class LocalBenchmark(unittest.TestCase):
    def test_local_runner(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = config.load(Path(folder).resolve())
            report = benchmark.compare(cfg, [["edit", 3], ["cited", 2]], repeats=1, live=True)
        self.assertEqual(report["source"], "local")
        self.assertEqual(len(report["observations"]), 6)
        self.assertTrue(any(row["completed"] for row in report["observations"]),
                        "No verified completion. Check local model availability and tool support.")
        self.assertTrue(all(row["modeled"]["net"] is None for row in report["observations"]))
