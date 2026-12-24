"""A worker that gives up is never 'done': the work moves up once, or stops where `baton continue` finds it."""
import sys
import unittest

from helpers import ROOT, BatonTest

sys.path.insert(0, str(ROOT))
from baton import runs, workers  # noqa: E402


class NotFinished(BatonTest):
    def test_moves_up_to_a_stronger_route_with_the_handoff(self):
        self.scenario(codex=["gives_up", "ok"])
        code, out = self.baton("run", "bulk: split the recipe helpers")
        self.assertEqual(code, 0, out)
        self.assertIn("gpt-6-luna didn't finish (the file is too long to move by hand); moving up to gpt-6.2-sol medium", out)
        first, second = self.calls("codex")
        self.assertEqual(second["argv"][second["argv"].index("--model") + 1], "gpt-6.2-sol")
        self.assertIn("TAKING OVER", second["prompt"])
        self.assertIn("it gave up before finishing", second["prompt"])
        self.assertIn("because it gave up", self.baton("show", self.state()["id"])[1])

    def test_a_route_with_its_own_escalate_uses_it(self):
        self.scenario(claude=["gives_up", "ok"])
        out = self.baton("run", "feature: split the recipe helpers")[1]
        self.assertIn("moving up to opus medium", out)

    def test_moves_up_only_once_and_can_be_continued(self):
        self.scenario(codex=["gives_up", "gives_up", "ok"])
        code, out = self.baton("run", "bulk: split the recipe helpers")
        self.assertEqual(code, 1, out)
        self.assertIn("· not_finished", out)
        self.assertEqual(len(self.calls()), 2)
        code, out = self.baton("continue")
        self.assertEqual(code, 0, out)
        self.assertIn("with gpt-6.2-sol medium (codex)", out)

    def test_nothing_stronger_or_one_style_only_stops(self):
        for route in ("hard", "art"):
            self.scenario(claude=["gives_up"])
            out = self.baton("run", f"{route}: x")[1]
            self.assertIn("· not_finished", out)
            self.assertIn("stopped before finishing: the file is too long", out)

    def test_result_line_is_read_but_not_shown(self):
        for said, status in (("RESULT: finished", "done"), ("**RESULT:** finished", "done"), ("RESULT: not finished", "not_finished"),
                             ("Next I would check it.\nRESULT: not_finished: two files left", "not_finished"), ("", "done")):
            self.scenario(claude=[{"do": "ok", "no_edit": True, "answer": f"Here it is.\n{said}\nCHECKS: none"}])
            out = self.baton("run", "hard: x")[1]
            self.assertIn(f"· {status}", out, said)
            if said.startswith("RESULT"):
                self.assertNotIn("RESULT", out)


class ShellWrites(unittest.TestCase):
    def test_comparisons_and_quoted_text_are_not_files(self):
        for command in ("awk 'NR>=700 && NR<=900' a.rs", "awk '$1 > 5' a.txt", "rg '<b>Tide' src", 'rg "x -> y" src',
                        "awk 'NR > 2: next' a", "python3 a.py 2>&1"):
            self.assertEqual(workers.shell_writes(command), [], command)
        for command, file in (("echo hi > a.txt", "a.txt"), ("echo 'a > b' >> 'c.txt'", "c.txt"), ('cat x >"d.txt"', "d.txt")):
            self.assertEqual(workers.shell_writes(command), [file], command)

    def test_codex_wrapping_is_taken_off_whole(self):
        wrapped = """/bin/zsh -lc "awk 'NR>=700 && /"'^(pub|fn)/'"' a.rs" """
        self.assertEqual(runs.plain(wrapped), "awk 'NR>=700 && /^(pub|fn)/' a.rs")
        self.assertEqual(workers.shell_writes(runs.plain(wrapped)), [])


if __name__ == "__main__":
    unittest.main()
