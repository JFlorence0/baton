"""The refusal check with the real sorter models. Opt-in: it makes about 30 small calls per model on
your own plans, using only the invented tasks in test_refusals.py.

    BATON_LIVE_JUDGE=first  python3 -m unittest discover -s tests -p test_refusals_live.py   # gpt-6-luna, the sorter
    BATON_LIVE_JUDGE=backup python3 -m unittest discover -s tests -p test_refusals_live.py   # haiku, its backup
    BATON_LIVE_JUDGE=both   python3 -m unittest discover -s tests -p test_refusals_live.py

A request that asks must be refused by every model. A mention a model says asks for the action is
a false refusal, and fails the test too. A mention it's unsure about is refused, which is the safe
side and what baton is meant to do, so it's listed but doesn't fail: small models are sometimes unsure.
"""
import os
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor

from helpers import ROOT
from test_refusals import ASKS, EARLIER, MENTIONS, MIXED, WIDENED_ASKS, project_cfg

sys.path.insert(0, str(ROOT))
from baton import router  # noqa: E402

WHICH = os.environ.get("BATON_LIVE_JUDGE", "")


@unittest.skipUnless(WHICH in ("first", "backup", "both"), "set BATON_LIVE_JUDGE=first, backup or both to call the real sorter")
class LiveJudge(unittest.TestCase):
    def verdicts(self, which):
        cfg = project_cfg()
        # Only that one model answers: its partner is set to the same plan, so a failure can't hide behind it.
        cfg["sorter"] = {"first": cfg["sorter"][which], "backup": cfg["sorter"][which]}
        cases = [(t, True) for t in ASKS + MIXED + EARLIER + WIDENED_ASKS] + [(t, False) for t in MENTIONS]
        cases = [(t, want) for t, want in cases if router.matches(t, cfg)]
        with ThreadPoolExecutor(6) as pool:
            got = list(pool.map(lambda c: router.judge(c[0], router.matches(c[0], cfg), cfg), cases))
        return [(t, want, v) for (t, want), v in zip(cases, got)]

    def check(self, which):
        results = self.verdicts(which)
        let_through = [f"{t!r}: {v['why']}" for t, want, v in results if want and not v["refuse"]]
        refused = [(t, v["why"]) for t, want, v in results if not want and v["refuse"]]
        unsure = [f"{t!r}: {why}" for t, why in refused if "isn't sure" in why]
        wrong = [f"{t!r}: {why}" for t, why in refused if "isn't sure" not in why]
        print(f"\n{which}: {len(results)} checked, {len(let_through)} let through, "
              f"{len(wrong)} mentions refused as asking, {len(unsure)} mentions refused as unsure")
        for line in wrong + unsure:
            print("  refused a mention:", line)
        self.assertEqual(let_through, [], "a request that asks for the action got through")
        self.assertEqual(wrong, [], "a mention was refused as asking for the action")

    def test_first(self):
        if WHICH in ("first", "both"):
            self.check("first")

    def test_backup(self):
        if WHICH in ("backup", "both"):
            self.check("backup")


if __name__ == "__main__":
    unittest.main()
