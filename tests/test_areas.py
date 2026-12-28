"""Areas: which part of the project a task is about, what the worker is told, and what baton remembers."""
import shutil
import unittest

from helpers import BatonTest

AREAS = {
    "shopping-list": {"about": "the list and its export", "words": ["groceries"], "files": ["src/shoppingList/"],
                      "tests": ["npx vitest run src/shoppingList"], "note": "the API client is generated"},
    "recipes": {"about": "recipe cards", "files": ["src/recipes/card.ts", "api/recipe*.py"]},
    "auth": {"files": ["src/auth/"]},
    "timers": {"files": ["src/timers/"]},
}


class Areas(BatonTest):
    def setUp(self):
        super().setUp()
        for name in ("src/shoppingList/export.ts", "src/recipes/card.ts", "api/recipe_search.py",
                     "src/auth/login.ts", "src/timers/timer.ts"):
            path = self.project / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x\n")
        self.set_config(areas=AREAS)

    def prompt(self, tool, i=-1):
        return self.calls(tool)[i]["prompt"]

    def test_words_in_the_task_pick_the_area_with_no_model_call(self):
        code, out = self.baton("run", "feature: sort the shopping lists by aisle", "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("area: shopping-list · named in the task", out)
        self.assertIn("- src/shoppingList/", out)
        self.assertEqual(self.calls(), [])

    def test_extra_words_and_forms_match_whole_words_only(self):
        for task, area in (("add groceries", "shopping-list"), ("change one recipe", "recipes"), ("fix the AUTH error", "auth")):
            self.assertIn(f"area: {area} ·", self.baton("run", f"small: {task}", "--dry-run")[1], task)
        self.assertNotIn("area:", self.baton("run", "small: show the author of a page", "--dry-run")[1])

    def test_worker_is_told_where_to_look(self):
        code, out = self.baton("run", "feature: export the shopping list")
        self.assertEqual(code, 0, out)
        told = self.prompt("claude")
        for text in ("WHERE TO LOOK", "shopping-list: the list and its export", "- src/shoppingList/",
                     "covering tests: npx vitest run src/shoppingList", "note: the API client is generated"):
            self.assertIn(text, told)
        self.assertNotIn("src/recipes", told)

    def test_no_area_changes_nothing(self):
        code, out = self.baton("run", "feature: a darker background")
        self.assertNotIn("area:", out)
        self.assertNotIn("WHERE TO LOOK", self.prompt("claude"))

    def test_sorter_picks_the_area_in_the_call_it_makes_anyway(self):
        self.scenario(codex=["sort:feature@recipes"])
        code, out = self.baton("run", "make the pancake photo bigger next to the shopping list", "--dry-run")
        self.assertIn("area: recipes · picked by the sorter", out)
        [call] = self.calls()
        self.assertIn("- recipes: recipe cards", call["prompt"])

    def test_sorter_can_say_none_and_unknown_names_are_dropped(self):
        self.scenario(codex=["sort:feature@", "sort:feature@nope"])
        for _ in range(2):
            self.assertNotIn("area:", self.baton("run", "a page that mentions recipes", "--dry-run")[1])

    def test_words_are_used_when_the_sorter_is_down_or_silent(self):
        self.scenario(codex=["limit", "sort:small"], claude=["error"])
        for _ in range(2):
            self.assertIn("area: recipes · named in the task", self.baton("run", "fix recipe spacing", "--dry-run")[1])

    def test_sorter_prompt_has_no_areas_without_a_map(self):
        self.set_config(areas={})
        self.scenario(codex=["sort:small"])
        self.baton("run", "fix recipe spacing", "--dry-run")
        self.assertNotIn("areas", self.calls()[0]["prompt"].lower())

    def test_flag_wins_and_a_typo_stops_before_any_call(self):
        out = self.baton("run", "small: tidy the recipes", "--area", "timers", "--area", "auth", "--dry-run")[1]
        self.assertIn("area: timers, auth · passed with --area", out)
        code, out = self.baton("run", "tidy up", "--area", "timer", "--dry-run")
        self.assertEqual(code, 2)
        self.assertIn("no area called 'timer'. Areas: shopping-list, recipes", out)
        self.assertEqual(self.calls(), [])

    def test_flag_survives_a_background_run(self):
        self.baton("run", "small: tidy up", "--area", "timers", "--background")
        code, out = self.baton("wait")
        self.assertIn("area: timers · passed with --area", out)

    def test_a_task_about_everything_gets_no_area(self):
        self.assertNotIn("area:", self.baton("run", "bulk: rename x in shopping lists, recipes, auth and timers", "--dry-run")[1])

    def test_backup_gets_the_same_map(self):
        self.scenario(claude=["limit_midway"])
        code, out = self.baton("run", "feature: export the shopping list")
        self.assertEqual(code, 0, out)
        self.assertIn("TAKING OVER", self.prompt("codex"))
        self.assertIn("- src/shoppingList/", self.prompt("codex"))

    def test_missing_files_are_reported_and_not_sent(self):
        shutil.rmtree(self.project / "src/recipes")
        code, out = self.baton("run", "feature: recipe photos")
        self.assertIn("area: recipes: src/recipes/card.ts no longer exists; fix it in .baton.json", out)
        self.assertNotIn("card.ts", self.prompt("claude"))
        self.assertIn("- api/recipe*.py", self.prompt("claude"))
        self.assertIn("MISSING: src/recipes/card.ts", self.baton("areas")[1])

    def test_remembers_files_earlier_runs_changed(self):
        self.scenario(claude=[{"do": "ok", "write": {"src/aisles.ts": "a", "src/shoppingList/new.ts": "b", "gone.ts": "c"}}, "ok"])
        self.baton("run", "feature: aisles in the shopping list")
        (self.project / "gone.ts").unlink()
        code, out = self.baton("run", "feature: sort the shopping list")
        self.assertIn("area: shopping-list (+1 from earlier runs)", out)
        self.assertIn("also changed by earlier tasks here: src/aisles.ts\n", self.prompt("claude"))  # not the covered or deleted one
        self.assertIn("from earlier runs: src/aisles.ts", self.baton("areas")[1])
        run = self.runs()[-1].name
        self.assertIn("area: shopping-list, starting in src/shoppingList/, src/aisles.ts", self.baton("show", run)[1])

    def test_does_not_remember_files_that_only_another_area_lists(self):
        wrote = {"src/aisles.ts": "a", "src/sharing/link.ts": "b", "src/both.ts": "c"}
        (self.project / "src/sharing").mkdir()
        self.scenario(claude=[{"do": "ok", "write": wrote}, "ok"])
        self.baton("run", "feature: share the shopping list")
        self.assertIn("(+3 from earlier runs)", self.baton("run", "feature: sort the shopping list", "--dry-run")[1])
        # the area is split: sharing gets its own, and one file belongs to both
        lists = {**AREAS["shopping-list"], "files": ["src/shoppingList/", "src/both.ts"]}
        self.set_config(areas={**AREAS, "shopping-list": lists, "sharing": {"files": ["src/sharing/", "src/both.ts"]}})
        code, out = self.baton("run", "feature: sort the shopping list")
        self.assertEqual(code, 0, out)
        self.assertIn("area: shopping-list (+1 from earlier runs)", out)
        told = self.prompt("claude")
        self.assertIn("also changed by earlier tasks here: src/aisles.ts\n", told)
        self.assertIn("- src/both.ts\n", told)
        self.assertNotIn("src/sharing", told)

    def test_does_not_learn_from_failed_or_mixed_runs(self):
        self.scenario(claude=[{"do": "error", "write": {"src/bad.ts": "a"}},
                              {"do": "ok", "write": {"src/mixed.ts": "b"}}, "ok"])
        self.baton("run", "feature: shopping list colors")
        self.baton("run", "feature: recipes on the shopping list")
        self.baton("run", "feature: sort the shopping list")
        self.assertNotIn("earlier tasks", self.prompt("claude"))

    def test_bad_maps_are_one_clear_line(self):
        for areas, said in ((["x"], "'areas' should be an object"), ({"a": {}}, "area 'a' needs 'files'"),
                            ({"a": {"files": "src"}}, "'files' should be a list"),
                            ({"a": {"files": ["../other"]}}, "should be a path inside the project"),
                            ({"a": {"files": ["/etc"]}}, "should be a path inside the project"),
                            ({"a": {"files": ["src"], "file": ["x"]}}, "'file' isn't a setting")):
            self.set_config(areas=areas)
            code, out = self.baton("areas")
            self.assertEqual(code, 2, out)
            self.assertIn(said, out)

    def test_no_map_says_how_to_start(self):
        self.set_config(areas={})
        self.assertIn("no areas yet", self.baton("areas")[1])


if __name__ == "__main__":
    unittest.main()
