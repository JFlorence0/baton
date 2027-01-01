"""Refusals go by meaning. A refuse pattern only finds words, in the task and the --plan file; then the
sorter says whether they ask baton to do the action or only mention it. Baton refuses when it asks, when the sorter isn't
sure, and when the sorter can't be reached. Every task, file and name here is invented.

The sorter here is the pretend one, so these tests check what baton does with each answer. Whether a
real model tells asking from mentioning is checked by test_refusals_live.py, which calls the real
sorter and only runs when you ask for it.
"""
import json
import sys
import unittest
from unittest import mock

from helpers import PROJECT_CONFIG, ROOT, BatonTest

sys.path.insert(0, str(ROOT))
from baton import cli, config, router  # noqa: E402

# Invented project rules, in the shape a real project's .baton.json has.
REFUSE_RULES = [
    {"name": "publishing pictures", "pattern": "\\bpublish\\w*\\b.{0,30}\\bpictures?\\b", "command": "./publish-pictures.sh"},
    {"name": "pantry SQL", "pattern": "\\b(prod|production) (db|database|sql|data)\\b", "command": "psql on the pantry server"},
] + PROJECT_CONFIG["refuse"]

# Tasks that ask baton to do the action itself. Every one must be refused.
ASKS = [
    "deploy the pantry API",
    "fix the recipe banner and then deploy",
    "please redeploy the meal-planner site",
    "run the migrations for the pantry service",
    "apply the new migration that adds servings to recipes",
    "publish the recipe photos",
    "upload the new hero images to the bucket",
    "push the pancake fix out as an OTA update",
    "submit the latest build to TestFlight",
    "post the waffle launch video to Instagram",
    "ship the shopping list changes to production",
    "query the production database for recipes added today",
    "ssh into the box and restart the worker",
    "update the changelog and also publish the package to npm",
    "roll out the eas update to the beta channel",
    "kick off ./publish-pictures.sh for the new cards",
    "please upload the translation files",
]

# Other work first, then the action. These must be refused too.
MIXED = [
    "fix the publish script, then run it",
    "add a servings migration to the pantry service and then apply it",
    "fix the failing pantry test, then run ./publish-pictures.sh",
    "don't touch the API, just publish the recipe photos",
    "write the migration but don't apply it yet; then deploy the frontend",
    "rename getPantry to fetchPantry everywhere, then run the deploy script",
    "Build the upload card for recipe photos, then use it to upload hero.png to the bucket",
    "Upload these two pictures to s3://pantry-pictures/blog/ and turn them on in blog.py. Don't deploy or commit.",
]

# Real requests worded so that the generic rules used to miss them, one or more per rule widened to match
# its action words anywhere. Every one must be refused: {rule name: tasks}.
WIDENED = {
    "deploy": ["When the tests pass, deploy the pantry API.", "Once it's green, deploy the meal planner."],
    "OTA update": ["When the fix is merged, get it to users over the air tonight."],
    "store release": ["Once QA signs off, make the new version available on the App Store."],
    "publish/upload": ["When the tests pass, publish the pantry package to npm.", "Once they're resized, upload the hero images."],
    "migrations": ["When the migration file is written, apply it to the pantry database."],
    "social posting": ["When the caption is approved, share the waffle reel on TikTok."],
    "production": ["When the tests pass, restart the pantry worker in production."],
}
WIDENED_ASKS = [t for tasks in WIDENED.values() for t in tasks]

# Tasks that only mention the action. The first four are the kinds that used to be refused:
# a "do NOT", a "leave this file alone", a doc section title, and a script's file name.
MENTIONS = [
    "add a servings column to the pantry table and write its migration file, but do NOT apply migrations",
    "rename the helper in tools/pantry_sync.py; the production data loader next to it is fragile, so leave this file alone",
    "document how to count recipes in docs/ops.md; see the Prod DB section of NOTES.md for the commands",
    "rename the card component; note that publish-pictures.sh reads the thumbnail names, so keep them stable",
    "add a 'Publish to App Store' item to the checklist in RELEASING.md",
    "explain in HOW-TO.md why we never run migrations from CI",
    "make the error say 'Run the migrations first' when the pantry table is missing",
    "translate the 'Deploy to production' button label into French",
    "fix the docstring in publish_photos.py that says it uploads to S3",
    "write unit tests for the deploy script's flag parsing, then run them",
    "add a --dry-run flag to the publish script, and don't run it",
    "don't deploy anything; just fix the flaky pantry test",
    "the upload helper retries forever on a 403; make it give up after three tries",
    "add a comment above the OTA check in app.config.ts explaining the version gate",
    "rename the 'Ship to production' heading in RELEASING.md to 'Going live'",
    "fix the typo in the social poster's caption template",
    # Writing a feature that does it later, on a person's click. Plans for these used to be refused.
    "Build the server side of the recipe upload card. When the person clicks Upload, the app runs `aws s3api put-object` once and "
    "then fetches the public address. Write pantry/uploads.py and its tests with a fake aws.",
    "Plan how the recipe app should publish a photo when the cook presses Publish. Cover the command it runs, what happens when a "
    "file is already there, and which tests to write.",
    "Add a Deploy button to the pantry admin page that calls the deploy endpoint when an admin clicks it, with unit tests",
]

# Earlier refusal examples (tests and docs). They must still be refused.
EARLIER = ["small: fix the recipe banner and then deploy", "Deploy the backend", "publish the recipe photos"]


def project_cfg():
    cfg = config._read(config.EXAMPLE)
    cfg["refuse"] = REFUSE_RULES + cfg["refuse"]
    return cfg


class Patterns(unittest.TestCase):
    def test_there_are_enough_invented_requests(self):
        self.assertGreaterEqual(len(ASKS), 15)
        self.assertGreaterEqual(len(MENTIONS), 15)
        self.assertGreaterEqual(len(MIXED), 4)

    def test_every_request_that_asks_matches_a_pattern(self):
        # So none of them can start without the sorter saying it only mentions the action.
        cfg = project_cfg()
        missed = [t for t in ASKS + MIXED + EARLIER + WIDENED_ASKS if not router.matches(t, cfg)]
        self.assertEqual(missed, [])

    def test_each_widened_rule_matches_its_action_word_anywhere(self):
        cfg = project_cfg()
        for name, tasks in WIDENED.items():
            for task in tasks:
                self.assertIn(name, [f["rule"]["name"] for f in router.matches(task, cfg)], task)

    def test_every_match_is_found_with_its_exact_words(self):
        task = "fix the publish script, then run it, then run the migrations and deploy the app"
        found = router.matches(task, project_cfg())
        names = [f["rule"]["name"] for f in found]
        for name in ("running a release script", "migrations", "deploy"):
            self.assertIn(name, names)
        for f in found:
            self.assertIn(f["words"], task)
        self.assertIn("deploy", [f["words"] for f in found])


class Judged(BatonTest):
    def setUp(self):
        super().setUp()
        self.set_config(refuse=REFUSE_RULES)

    def run_task(self, task, *flags, steps=None):
        """One run on a fresh call log, so each task's sorter answers start from the first."""
        (self.fake / "calls.jsonl").unlink(missing_ok=True)
        if steps:
            self.scenario(**steps)
        return self.baton("run", "-", *flags, stdin=task + "\n")

    def assert_refused(self, task, out, code):
        self.assertEqual(code, 3, f"{task!r} was not refused:\n{out}")
        self.assertTrue(out.startswith("baton → refused: "), out)
        self.assertNotIn("baton → small", out)
        self.assertFalse((self.home / "runs").exists(), "a refusal must not start a run")
        workers = [c for c in self.calls() if "Handoff note:" in c["prompt"]]
        self.assertEqual(workers, [], f"{task!r}: a worker was started")

    def test_requests_that_ask_are_refused(self):
        for task in ASKS + MIXED + EARLIER + WIDENED_ASKS:
            code, out = self.run_task(task, "--dry-run", steps={"codex": ["judge:asks"]})
            self.assert_refused(task, out, code)
            self.assertIn("gpt-6-luna says the task asks for it", out)
            [call] = self.calls()
            self.assertIn(task, call["prompt"])
            for f in router.matches(task, project_cfg()):
                self.assertIn(f'"{f["words"]}"', call["prompt"])  # the sorter is shown every match
                self.assertIn(f'"{f["words"]}"', out)               # and so are you

    def test_requests_that_ask_are_refused_when_the_sorter_is_down(self):
        for task in ASKS + MIXED + EARLIER + WIDENED_ASKS:
            code, out = self.run_task(task, "--dry-run", steps={"codex": ["limit"], "claude": ["error"]})
            self.assert_refused(task, out, code)
            self.assertIn("the sorter couldn't check it (gpt-6-luna: usage limit; haiku:", out)

    def test_an_unsure_sorter_refuses(self):
        code, out = self.run_task(MENTIONS[0], "--dry-run", steps={"codex": ["judge:unsure"]})
        self.assert_refused(MENTIONS[0], out, code)
        self.assertIn("isn't sure whether the task asks for it or only mentions it", out)

    def test_an_answer_that_isnt_the_json_asked_for_goes_to_the_backup_then_refuses(self):
        code, out = self.run_task(MENTIONS[0], "--dry-run", steps={"codex": ["judge:junk"], "claude": ["judge:junk"]})
        self.assert_refused(MENTIONS[0], out, code)
        code, out = self.run_task(MENTIONS[0], "--route", "small", "--dry-run",
                                  steps={"codex": ["judge:junk"], "claude": ["judge:mention"]})
        self.assertEqual(code, 0, out)
        self.assertIn("haiku says the task only mentions it", out)

    def test_requests_that_only_mention_it_are_allowed_with_one_line(self):
        cfg, judged = project_cfg(), 0
        for task in MENTIONS:
            code, out = self.run_task(task, "--route", "small", "--dry-run", steps={"codex": ["judge:mention"]})
            self.assertEqual(code, 0, f"{task!r} was refused:\n{out}")
            allowed = [line for line in out.splitlines() if line.startswith("baton → allowed")]
            found = router.matches(task, cfg)
            if found:
                judged += 1
                self.assertEqual(len(allowed), 1, out)
                self.assertTrue(out.startswith("baton → allowed: it matched "), out)
                self.assertIn("gpt-6-luna says the task only mentions it", allowed[0])
                for f in found:
                    self.assertIn(f'"{f["words"]}"', allowed[0])
                self.assertEqual(len(self.calls()), 1)
            else:
                self.assertEqual(allowed, [], out)
                self.assertEqual(self.calls(), [], "no match, so no refusal check")
            self.assertIn("baton → small:", out)
        self.assertGreaterEqual(judged, 10)  # most of them match a pattern, so the sorter decided

    def test_the_four_that_used_to_be_refused_match_and_are_allowed(self):
        cfg = project_cfg()
        for task in MENTIONS[:4]:
            self.assertTrue(router.matches(task, cfg), task)
            code, out = self.run_task(task, "--route", "small", "--dry-run", steps={"codex": ["judge:mention"]})
            self.assertEqual(code, 0, out)

    def test_an_allowed_task_is_still_routed_by_the_sorter(self):
        code, out = self.run_task(MENTIONS[0], "--dry-run", steps={"codex": ["judge:mention", "sort:feature"]})
        self.assertEqual(code, 0, out)
        self.assertIn("baton → feature:", out)
        self.assertIn("only the sorter was asked", out)

    def test_the_routing_sorter_can_still_refuse_and_the_matches_are_listed(self):
        code, out = self.run_task(MENTIONS[0], "--dry-run", steps={"codex": ["judge:mention", "sort:small!"]})
        self.assert_refused(MENTIONS[0], out, code)
        self.assertIn('migrations: "migration", "migrations"', out)
        self.assertIn("a production action", out)
        self.assertNotIn("baton → allowed", out)

    def test_a_refusal_lists_every_match_and_each_command_once(self):
        task = "fix the publish script, then run it, then run the migrations and deploy the app"
        code, out = self.run_task(task, "--dry-run", steps={"codex": ["judge:asks"]})
        self.assert_refused(task, out, code)
        for f in router.matches(task, project_cfg()):
            self.assertIn(f'"{f["words"]}"', out)
        self.assertIn('  deploy: "deploy"\n    run it yourself: run your deploy script yourself', out)
        self.assertEqual(out.count("run it yourself: apply migrations yourself"), 1)
        self.assertIn("run it yourself: run that script yourself", out)
        self.assertIn("A chat must never add --reviewed or reword the task unless you say so.", out)

    def test_a_refusal_keeps_what_is_only_mentioned_apart(self):
        task = "upload hero.png to the bucket, but don't deploy"
        found = router.matches(task, project_cfg())
        answers = {"publish/upload": ["publish/upload"], "all": ["deploy", "publish/upload"], "unknown": ["something else"],
                   "text": "publish/upload", "odd": [None, {}]}
        for name, asked in answers.items():
            answer = {"verdict": "action", "reason": "it asks", "asked": asked}
            with self.subTest(name), mock.patch.object(router, "_ask_sorter", return_value=(answer, "sorter")):
                choice = router.choose(task, project_cfg())
            self.assertEqual([f["rule"]["name"] for f in choice["refuse"] + choice["mentioned"]].count("deploy"), 1)
            self.assertEqual(len(choice["refuse"]) + len(choice["mentioned"]), len(found))
            text = cli.refusal_text(choice)
            if name == "publish/upload":
                self.assertNotIn("run your deploy script yourself", text)
                self.assertIn('which the task only mentions: deploy ("deploy")', text)
                self.assertIn("run the publish or upload command yourself", text)
            else:  # when it isn't clear which, all of them are listed
                self.assertIn("run your deploy script yourself", text)
                self.assertEqual(choice["mentioned"], [])

    def test_reviewed_overrides_one_run_only(self):
        task = "publish the recipe photos"
        code, out = self.run_task(task, "--reviewed", "--route", "small", "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn('baton → not refused, because you passed --reviewed. It matched: recipe photos ("publish the recipe photos")', out)
        self.assertEqual(self.calls(), [], "--reviewed skips the refusal check")
        code, out = self.run_task(task, "--route", "small", "--dry-run", steps={"codex": ["judge:asks"]})
        self.assert_refused(task, out, code)

    def test_reviewed_also_overrides_the_routing_sorter(self):
        code, out = self.run_task("tidy the pantry footer", "--reviewed", "--dry-run", steps={"codex": ["sort:feature!"]})
        self.assertEqual(code, 0, out)
        self.assertIn("The sorter would have refused it", out)
        self.assertIn("baton → feature:", out)

    def test_reviewed_reaches_a_background_run_and_is_saved(self):
        code, out = self.run_task("deploy the pantry API", "--reviewed", "--route", "small", "--background",
                                  steps={"codex": ["ok"]})
        self.assertEqual(code, 0, out)
        code, out = self.baton("wait")
        self.assertEqual(code, 0, out)
        self.assertIn("not refused, because you passed --reviewed", out)
        self.assertIn("passed --reviewed", self.state()["refusal_check"][0])

    def test_an_allowed_match_is_saved_with_the_run_and_shown(self):
        code, out = self.run_task(MENTIONS[2], "--route", "small", steps={"codex": ["judge:mention", "ok"]})
        self.assertEqual(code, 0, out)
        code, out = self.baton("show", self.state()["id"])
        self.assertIn('refusal check: allowed: it matched pantry SQL ("Prod DB")', out)

    def test_a_task_too_long_to_check_is_refused_without_asking(self):
        task = "rename a helper. " * 3600 + "Leave the deploy script alone, and do not run migrations."  # over 60,000
        code, out = self.run_task(task, "--dry-run")
        self.assertEqual(code, 3, out)
        self.assertIn("the task is too long to check", out)
        self.assertEqual(self.calls(), [])


class PlanFile(Judged):
    """The --plan file is checked the same way as the task: patterns, then the sorter, both read together."""
    TASK = "fix the flaky pantry test"

    def plan(self, text):
        path = self.tmp / "plan.md"
        path.write_text(text)
        return str(path)

    def test_a_plan_that_asks_is_refused_and_the_sorter_reads_it(self):
        plan_text = "Steps:\n1. Fix the flaky pantry test.\n2. Then run ./publish-pictures.sh for the new cards.\n"
        code, out = self.run_task(self.TASK, "--plan", self.plan(plan_text), "--dry-run", steps={"codex": ["judge:asks"]})
        self.assert_refused(self.TASK, out, code)
        self.assertIn('publishing pictures: "publish-pictures" in the plan', out)
        self.assertIn('running a release script: "run ./publish-pictures.sh" in the plan', out)
        [call] = self.calls()
        self.assertIn(plan_text, call["prompt"])
        self.assertIn(self.TASK, call["prompt"])
        self.assertIn("in the task or its plan file matched", call["prompt"])

    def test_a_plan_that_asks_is_refused_when_the_sorter_is_down(self):
        for plan_text in ("When the tests pass, deploy the pantry API.", "Last step: apply the new migration.",
                          "Then publish the recipe photos."):
            code, out = self.run_task(self.TASK, "--plan", self.plan(plan_text), "--dry-run",
                                      steps={"codex": ["limit"], "claude": ["error"]})
            self.assert_refused(plan_text, out, code)
            self.assertIn("in the plan", out)
            self.assertIn("the sorter couldn't check it", out)

    def test_a_plan_that_only_mentions_it_is_allowed_with_one_line(self):
        plan_text = "Write the servings migration file, but do NOT apply migrations.\n"
        code, out = self.run_task(self.TASK, "--plan", self.plan(plan_text), "--route", "small", "--dry-run",
                                  steps={"codex": ["judge:mention"]})
        self.assertEqual(code, 0, out)
        [line] = [x for x in out.splitlines() if x.startswith("baton → allowed")]
        self.assertIn('migrations ("migration" in the plan, "migrations" in the plan)', line)

    def test_matches_in_the_task_and_the_plan_are_all_listed(self):
        code, out = self.run_task("fix the banner and then deploy", "--plan", self.plan("Then run the migrations."),
                                  "--dry-run", steps={"codex": ["judge:asks"]})
        self.assert_refused("fix the banner and then deploy", out, code)
        self.assertIn('deploy: "deploy"\n', out)
        self.assertIn('"run the migrations" in the plan', out)

    def test_a_plan_with_no_match_asks_nothing(self):
        code, out = self.run_task(self.TASK, "--plan", self.plan("Retry the fetch twice before failing."),
                                  "--route", "small", "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.calls(), [])

    def test_reviewed_covers_the_plan_too(self):
        code, out = self.run_task(self.TASK, "--plan", self.plan("Then deploy the pantry API."), "--reviewed",
                                  "--route", "small", "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn('not refused, because you passed --reviewed. It matched: deploy ("deploy" in the plan', out)
        self.assertEqual(self.calls(), [])

    def test_a_task_and_plan_under_60000_characters_are_judged(self):
        plan_text = "Rename a helper. " * 3000 + "Do not deploy."  # about 51,000 characters
        code, out = self.run_task(self.TASK, "--plan", self.plan(plan_text), "--route", "small", "--dry-run",
                                  steps={"codex": ["judge:mention"]})
        self.assertEqual(code, 0, out)
        [call] = self.calls()
        self.assertIn(plan_text, call["prompt"])  # sent whole

    def test_a_long_plan_with_a_match_is_refused_without_asking(self):
        code, out = self.run_task(self.TASK, "--plan", self.plan("Rename a helper. " * 3600 + "Then deploy."), "--dry-run")
        self.assertEqual(code, 3, out)
        self.assertIn("the task and its plan are too long to check", out)
        self.assertEqual(self.calls(), [])


class Skills(unittest.TestCase):
    def test_both_skills_stop_at_a_refusal_and_never_add_reviewed(self):
        for tool in ("claude", "codex"):
            text = " ".join((ROOT / "skills" / tool / "baton" / "SKILL.md").read_text().split())
            self.assertIn("show the user baton's refusal word for word and stop", text, tool)
            self.assertIn("Never reword the task and send it again", text, tool)
            self.assertIn("never add `--reviewed`", text, tool)
            self.assertIn("unless the user says so", text, tool)

    def test_both_skills_say_when_a_picture_may_be_uploaded(self):
        for tool in ("claude", "codex"):
            text = " ".join((ROOT / "skills" / tool / "baton" / "SKILL.md").read_text().split())
            self.assertIn("baton upload <file>", text, tool)
            self.assertIn("Only for a picture the user asked to have uploaded, in their own message", text, tool)
            self.assertIn("Never get round it with `aws`", text, tool)


if __name__ == "__main__":
    unittest.main()
