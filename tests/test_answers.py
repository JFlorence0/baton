"""When the result is text, you see all of it; when files changed, the summary shows the useful lines."""
from helpers import ROOT, BatonTest

TITLES = """Here are three name ideas for the meal planner:

1. **Plan the Plate**
2. **Week on a Fork**
3. **Sunday Sorted**

The first is plain, the second playful, the third aimed at busy weekends.

CHECKS: none
ALREADY_FAILING: none
RUN_YOURSELF: npm run copy:check"""


class TextAnswers(BatonTest):
    def answer_run(self, text):
        self.scenario(claude=[{"do": "ok", "no_edit": True, "answer": text}])
        code, out = self.baton("run", "feature: suggest three names for the meal planner")
        self.assertEqual(code, 0, out)
        return out

    def test_a_text_answer_is_printed_in_full(self):
        out = self.answer_run(TITLES)
        for line in ("Here are three name ideas for the meal planner:", "1. **Plan the Plate**",
                     "2. **Week on a Fork**", "3. **Sunday Sorted**",
                     "The first is plain, the second playful, the third aimed at busy weekends."):
            self.assertIn(line, out)
        self.assertLess(out.index("1. **Plan the Plate**"), out.index("3. **Sunday Sorted**"))

    def test_bookkeeping_lines_are_left_out_of_the_answer(self):
        out = self.answer_run(TITLES)
        answer = out.split("answer:\n", 1)[1]
        for word in ("CHECKS:", "ALREADY_FAILING:", "RUN_YOURSELF:"):
            self.assertNotIn(word, answer)
        self.assertIn("run yourself: npm run copy:check", out)  # still reported, on its own line

    def test_a_long_answer_shows_60_lines_and_saves_the_rest(self):
        text = "\n".join(f"{i}. Recipe idea number {i}" for i in range(1, 81)) + "\nCHECKS: none"
        out = self.answer_run(text)
        self.assertIn("60. Recipe idea number 60", out)
        self.assertNotIn("61. Recipe idea number 61", out)
        saved = self.runs()[-1] / "answer.md"
        self.assertIn(f"20 more lines in {saved}", out)
        self.assertEqual(saved.read_text().splitlines()[-1], "80. Recipe idea number 80")
        self.assertNotIn("CHECKS", saved.read_text())

    def test_a_short_answer_saves_no_file(self):
        self.answer_run(TITLES)
        self.assertFalse((self.runs()[-1] / "answer.md").exists())


class SummaryOfFileChanges(BatonTest):
    def report(self, out):
        """The report's own lines, after the route and balance lines that are printed before the run."""
        lines = out.strip().splitlines()
        return lines[next(i for i, l in enumerate(lines) if l.startswith("baton 2")):]

    def test_the_summary_never_stops_at_a_line_that_introduces_a_list(self):
        text = ("I changed the servings label:\n\n- it now reads \"serves 4\"\n- it hides when servings are unknown\n\n"
                "CHECKS: pass")
        self.scenario(claude=[{"do": "ok", "answer": text}])
        code, out = self.baton("run", "feature: fix the servings label")
        self.assertLessEqual(len(self.report(out)), 10, out)
        self.assertIn("summary: I changed the servings label:", out)
        self.assertIn("- it now reads \"serves 4\"", out)
        self.assertNotIn("CHECKS: pass", out.split("summary:", 1)[1])

    def test_when_space_runs_out_the_list_items_win_over_the_intro(self):
        items = "\n".join(f"- changed recipe card part {i}" for i in range(1, 15))
        self.scenario(claude=[{"do": "ok", "answer": f"Done. Here is what changed:\n{items}\nCHECKS: pass"}])
        code, out = self.baton("run", "feature: tidy the recipe card")
        lines = self.report(out)
        self.assertLessEqual(len(lines), 10, out)
        report = lines[lines.index(next(l for l in lines if l.startswith("summary:"))):-1]
        self.assertFalse(report[-1].rstrip().endswith(":"), report)
        self.assertIn("- changed recipe card part 1", out)
        self.assertIn(f"full answer: baton show {self.state()['id']}", lines[-1])

    def test_an_answer_that_is_only_an_intro_line_and_a_list_shows_list_items(self):
        self.set_config(expected_claude_models={"sonnet": "claude-sonnet-9"})  # a warning line uses up space
        self.scenario(claude=[{"do": "permission", "answer": "These files changed:\n- a.ts\n- b.ts\nCHECKS: pass\n"
                                                             "RUN_YOURSELF: npm run lint:fix\nNOT_RUN: npm run e2e"}])
        code, out = self.baton("run", "feature: rename the timer field")  # room for one summary line
        self.assertLessEqual(len(self.report(out)), 10, out)
        self.assertIn("summary: - a.ts", out)
        self.assertNotIn("summary: These files changed:", out)


class ShowAndSkills(BatonTest):
    def test_show_prints_the_full_answer_without_bookkeeping(self):
        self.scenario(claude=[{"do": "ok", "no_edit": True, "answer": TITLES}])
        self.baton("run", "feature: suggest three names for the meal planner")
        code, out = self.baton("show", self.state()["id"])
        answer = out.split("final answer:\n", 1)[1]
        self.assertIn("  3. **Sunday Sorted**", answer)
        self.assertIn("  The first is plain, the second playful, the third aimed at busy weekends.", answer)
        self.assertNotIn("CHECKS:", answer)

    def test_skills_pass_the_answer_on_in_full(self):
        for tool in ("claude", "codex"):
            text = (ROOT / "skills" / tool / "baton" / "SKILL.md").read_text()
            self.assertIn("word for word", text, tool)
            self.assertIn("answer.md", text, tool)
            self.assertNotIn("under 10 lines", text, tool)
