"""Plans you approve first: shown whole, kept through a handoff. And how much a run looks around."""
import json
import sys
import unittest
from types import SimpleNamespace

from helpers import ROOT, BatonTest

sys.path.insert(0, str(ROOT))
from baton import finding  # noqa: E402

PLAN = "The plan:\n" + "\n".join(f"- step {i}: move recipe helper {i} into its own file, keeping its name" for i in range(1, 91)) \
    + "\nNEEDS_DECISION: go ahead?\n- A: yes\n- B: change it"
ASK = {"do": "ok", "no_edit": True, "answer": PLAN}


class PlanFirst(BatonTest):
    def test_the_whole_plan_is_shown_once(self):
        self.scenario(claude=[ASK])
        code, out = self.baton("run", "feature: split the recipe helpers, show me the plan first")
        self.assertEqual(code, 10, out)
        for text in ("- step 1:", "- step 90:", "NEEDS_DECISION: go ahead?", "- B: change it"):
            self.assertEqual(out.count(text), 1, text)
        code, out = self.baton("continue")
        self.assertIn("- step 90:", out)

    def test_worker_is_told_to_stop_with_the_plan(self):
        self.baton("run", "feature: x")
        self.assertIn("change\n  nothing, and end with NEEDS_DECISION: followed by the whole plan", self.calls("claude")[0]["prompt"])

    def test_approval_resumes_and_the_backup_gets_plan_and_answer(self):
        self.scenario(claude=[ASK, "limit_midway"], codex=["ok"])
        self.baton("run", "feature: split the recipe helpers, show me the plan first")
        code, out = self.baton("continue", "A, but keep step 7 where it is")
        self.assertEqual(code, 0, out)
        self.assertIn("--resume", self.calls("claude")[1]["argv"])
        told = self.calls("codex")[0]["prompt"]
        self.assertIn("- step 90:", told)
        self.assertIn("The user answered: A, but keep step 7 where it is", told)

    def test_every_already_failing_file_is_reported(self):
        lines = "\n".join(f"ALREADY_FAILING: web/src/recipes/part{i}.test.ts (does not load)" for i in range(5))
        self.scenario(claude=[{"do": "ok", "answer": f"Done.\nCHECKS: pass\n{lines}"}])
        out = self.baton("run", "feature: x")[1]
        self.assertIn("part0.test.ts", out)
        self.assertIn("part4.test.ts", out)

    def test_skills_leave_planning_to_the_worker(self):
        for tool in ("claude", "codex"):
            text = " ".join((ROOT / "skills" / tool / "baton" / "SKILL.md").read_text().split())
            self.assertIn("Don't read the code, investigate or plan first", text)
            self.assertIn("everything under `decision:` word for word", text)


class LookingAround(BatonTest):
    def count(self, *events):
        folder = self.tmp / "run"
        folder.mkdir(exist_ok=True)
        (folder / "events.jsonl").write_text("".join(json.dumps({"attempt": 1, "event": json.dumps(e)}) + "\n" for e in events))
        return finding.before_first_edit(SimpleNamespace(dir=folder, state={"project": "/app"}))

    def claude(self, name, **args):
        return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "1", "name": name, "input": args}]}}

    def codex(self, command):
        return {"type": "item.completed", "item": {"type": "command_execution", "command": command}}

    def test_claude_counts_until_the_first_project_edit(self):
        got = self.count(self.claude("Grep", pattern="x"), self.claude("Read", file_path="/app/a.ts"),
                         self.claude("Read", file_path="/app/a.ts"), self.claude("Bash", command="ls src && cat b.ts | head -5"),
                         self.claude("Write", file_path=str(self.tmp / "run" / "note.md")), self.claude("Glob", pattern="*"),
                         self.claude("Edit", file_path="/app/a.ts"), self.claude("Grep", pattern="late"))
        self.assertEqual(got, {"searches": 3, "files": 2, "edited": True})

    def test_codex_commands_are_read_through_their_shell(self):
        got = self.count(self.codex("/bin/zsh -lc \"rg -n invite src | head; sed -n '1,80p' src/a.rs\""),
                         self.codex("/bin/zsh -lc 'cat src/a.rs src/b.rs'"), self.codex("npm test"),
                         {"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "/app/src/a.rs"}]}},
                         self.codex("rg late"))
        self.assertEqual(got, {"searches": 1, "files": 2, "edited": True})

    def test_no_edit_and_no_log(self):
        self.assertEqual(self.count(self.claude("Grep", pattern="x")), {"searches": 1, "files": 0, "edited": False})
        self.assertIsNone(self.count())

    def test_show_and_stats(self):
        self.set_config(areas={"recipes": {"files": ["."]}})
        self.baton("run", "feature: recipes")
        self.baton("run", "feature: a darker background")
        self.assertIn("looking around: 0 searches, 0 files read before its first edit", self.baton("show", self.state()["id"])[1])
        out = self.baton("stats")[1]
        self.assertRegex(out, r"with an area +1 +0\.0 +0\.0")
        self.assertRegex(out, r"without +1 +0\.0 +0\.0")


if __name__ == "__main__":
    unittest.main()
