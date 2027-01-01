"""Worker selection stays separate from this offline eligibility check."""
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import ROOT

sys.path.insert(0, str(ROOT))
from baton import trial

CARD = "ui/components/Card.tsx"


class Scope(unittest.TestCase):
    def setUp(self):
        self.settings = {"writing_paths": ["README.md", "docs/", "blog/", "copy/"],
                         "frontend_paths": ["ui/components/", "ui/styles/", "ui/index.html"],
                         "bulk_paths": ["docs/", "ui/", "app/"], "code_paths": ["app/"]}
        self.cfg = {"qwen_trial": self.settings, "sensitive_route": "hard", "sensitive_words": ["vault"]}

    def eligible(self, kind, task, targets, **state):
        with self.subTest(task=task, state=state):
            state.setdefault("sorter_sensitive", False)
            policy, why = trial.worker_scope(self.cfg, dict(task=task, **state))
            self.assertIsNone(why, task)
            self.assertEqual(policy, {"task_type": kind, "targets": targets})

    def excluded(self, reason, task, extra="", **state):
        with self.subTest(task=task, extra=extra, state=state):
            state.setdefault("sorter_sensitive", False)
            policy, why = trial.worker_scope(self.cfg, dict(task=task, **state), extra=extra)
            self.assertIsNone(policy)
            self.assertEqual(why, reason)
            self.assertIn(why, trial.EXCLUSION_REASONS)

    def test_declared_and_named_documents(self):
        self.eligible("docs", "Update README.md.", ["README.md"])
        self.eligible("docs", "Rewrite `docs/First steps.md`.", ["docs/First steps.md"], route="small")
        self.eligible("blog", "Draft a blog post", ["blog/news.md"], touches=["blog/news.md"])
        self.eligible("writing", "Polish the introduction", ["copy/start.txt"], route="writing", touches=["copy/start.txt"])
        self.eligible("writing", "Polish the introduction", ["copy/start.txt"], touches=["copy/start.txt"])
        self.eligible("docs", "Correct docs/a.md and docs/b.md", ["docs/a.md", "docs/b.md"])
        many = [f"docs/{i}.md" for i in range(12)]
        self.eligible("docs", "Tighten the wording", many, touches=many)

    def test_no_word_gates_on_the_work(self):
        card = [CARD]
        for task in ("Improve the component", "Make it nicer", "Add a click handler and change padding", "Fix text validation",
                     "Redesign the whole layout", "Implement the API response state", "Refactor every hook", "Fix the crash"):
            self.eligible("frontend_small", task, card, touches=card)
        self.eligible("docs", "Do this", ["docs/x.md"], touches=["docs/x.md"])
        for more in (dict(unsure={"took": "docs"}), dict(route="backend"), dict(sorter_sensitive=False, sensitive=True),
                     dict(route="hard", sorter_sensitive=False), dict(repair="The API failed in src/a.py")):
            self.eligible("docs", "Edit README.md", ["README.md"], **more)

    def test_types_in_order_and_their_limits(self):
        def files(n, name="app/{}.py"):
            return [name.format(i) for i in range(n)]

        for task in ("Rename Card to Tile", "Replace SoCal with SoKal", "Replace every tab with two spaces", "Find and replace the old name",
                     "Swap 'Save it' for 'Keep it'", "Change \"Save the whole draft now\" to \"Keep it\"", "replace the word colour"):
            self.eligible("bulk", task, files(10), touches=files(10))
            self.excluded("too_many_files", task, touches=files(11))
        self.eligible("bulk", "Tidy these", files(10), touches=files(10), route="bulk")
        self.eligible("bulk", "Rename the heading in docs/a.md", ["docs/a.md"])
        for task in ("Replace the parser with a faster one", "Don't rename anything, only tidy", "Change the text colour to blue"):
            self.excluded("too_many_files", task, touches=files(9))
            self.eligible("small_code", task, files(8), touches=files(8))
        cards = files(9, "ui/components/Card{}.jsx")
        self.eligible("frontend_small", "Tweak layout", cards[:8], touches=cards[:8])
        self.excluded("too_many_files", "Tweak layout", touches=cards)
        self.excluded("too_many_files", "Tweak layout in " + ", ".join(cards))
        self.eligible("small_code", "Fix the total", ["app/a.css", "app/b.md"], touches=["app/a.css", "app/b.md"])

    def test_a_type_needs_its_own_approved_paths(self):
        self.eligible("docs", "Rename the heading in README.md", ["README.md"])  # not a bulk path
        for key in ("bulk_paths", "code_paths"):
            del self.settings[key]
        self.eligible("docs", "Rename the heading in docs/a.md", ["docs/a.md"])
        self.excluded("outside_paths", "Rename total to sum in app/a.py")
        self.excluded("outside_paths", "Fix app/a.py")
        self.settings.update(writing_paths=[], frontend_paths=[])
        self.excluded("outside_paths", "Edit README.md")
        self.excluded("outside_paths", "Change wording in ui/index.html")

    def test_hosted_only_jobs(self):
        for reason, flags in (("planning", dict(plan_only=True)), ("pictures", dict(pictures=["preview.png"])),
                              ("sensitive", dict(sorter_sensitive=None, sensitive=True)), ("sensitive", dict(sorter_sensitive=True, sensitive=True)),
                              ("sensitive", dict(route="hard", sorter_sensitive=None))):
            self.excluded(reason, "Edit README.md", **flags)
        self.cfg["qwen_trial"] = None
        self.excluded("disabled", "Edit README.md")

    def test_block_list(self):
        task = "Change the button wording"
        for work in ("update login", "modify authentication", "fix the OAuth flow", "enable sign-in", "keep people logged in",
                     "reset passwords", "rotate the access token", "change auth_check", "fix the AuthPanel",
                     "charge payments", "change the billing page", "let people pay", "call Stripe", "refund it", "open the checkout",
                     "change permissions", "alter who can see it", "make it private", "update the privacy text",
                     "save stored data", "add a migration", "change the database", "use localStorage", "delete old user data",
                     "drop the second column", "change the schema", "fix sync/auth/payments"):
            self.excluded("blocked_work", f"{task} and {work}", route="docs", touches=[CARD])
        for work in ("add an API endpoint", "edit server config", "read the vault", "write a plan", "tune the design tokens",
                     "name the blog author", "pay attention to spacing", "check it after git checkout", "add a table",
                     "drop the private method", "sync the colours", "cache it"):
            self.eligible("frontend_small", f"{task} and {work}", [CARD], touches=[CARD])

    def test_block_list_skips_what_is_not_asked_and_paths(self):
        for task in ("Tidy it. Don't apply migrations.", "Tidy it, and never touch payments or sign-in", "Tidy it without changing the database",
                     "Tidy it like app/auth/login.py", "Tidy it, see https://example.com/billing/privacy", "Tidy `docs/payments.md`"):
            self.eligible("frontend_small", task, [CARD], touches=[CARD])
        self.eligible("docs", "Shorten docs/billing.md", ["docs/billing.md"])
        self.excluded("blocked_work", "Don't touch the header. Change the login", touches=[CARD])
        self.eligible("frontend_small", 'Use the quote "change the login in app/a.py"', [CARD], touches=[CARD])

    def test_change_vs_context(self):
        self.assertEqual(trial.worker_scope(self.cfg, dict(task="Edit README.md"))[1], "sensitive")
        for task in ('Fix CSS. Previous test failed due to localhost bind permissions.',
                     'Fix CSS mentioning "localhost bind permissions".',
                     'Fix CSS. Background: login failed. Acceptance checks: verify permissions.'):
            self.eligible("frontend_small", task, [CARD], touches=[CARD], route="hard")
        self.eligible("blog", "Write a blog post describing another app’s privacy", ["blog/x.md"], touches=["blog/x.md"])
        self.excluded("blocked_work", "Change who can see events", touches=[CARD])

    def test_a_path_at_the_end_of_a_sentence_still_ends_it(self):
        for end in ("docs/a.md.", "docs/a.md!", "`docs/a.md`.", "https://example.com/a.", "\"docs/a.md.\""):
            self.excluded("blocked_work", f"Don't shorten {end} Change the login.", touches=["docs/a.md"])
            self.eligible("docs", f"Don't follow {end} Tidy the rest.", ["docs/a.md"], touches=["docs/a.md"])
        self.eligible("docs", "Don't let docs/a.md change the login", ["docs/a.md"], touches=["docs/a.md"])

    def test_swapped_text_that_looks_like_a_file_or_address(self):
        files = [f"app/{i}.py" for i in range(9)]
        for task in ("Replace example.com with example.org", "Replace https://a.example.com/x with https://b.example.com/x.",
                     "Change 'example.com' to 'example.org'", "Swap old.js for new.js", "Change `old.js` to `new.js`"):
            self.eligible("bulk", task, files, touches=files)
        for task in ("Replace app/0.py with something faster", "Change `app/0.py` to be faster", "Don't replace example.com with example.org",
                     "Read app/rename.py first"):
            self.excluded("too_many_files", task, touches=files)

    def test_names_without_an_ending_that_exist(self):
        with tempfile.TemporaryDirectory() as project:
            for folder in ("docs", "auth"):
                (Path(project) / folder).mkdir()
            for name in ("Makefile", "check"):
                (Path(project) / name).touch()
            self.settings["code_paths"] = ["Makefile", "check"]
            self.eligible("docs", "Update docs/a.md and check it", ["docs/a.md"], project=project)
            self.eligible("small_code", "Update `check`", ["check"], project=project)
            for task in ("Fix Makefile.", "Fix `Makefile` and docs"):
                self.eligible("small_code", task, ["Makefile"], project=project)
            self.excluded("folder_only", "Update docs", project=project)
            self.excluded("no_files", "Update Docs and makefile", project=project)
            self.excluded("blocked_work", "Change auth in docs/a.md", project=project)
        self.excluded("no_files", "Fix Makefile", project=project)  # gone now

    def test_block_list_reads_answers_and_a_whole_plan(self):
        state = dict(touches=[CARD])
        long = "x " * 3000 + "\nChange the payment form."
        self.excluded("blocked_work", "Tidy it", plan_text=long, **state)
        self.excluded("blocked_work", "Tidy it", extra="The login fails", **state)
        self.excluded("blocked_work", "Tidy it", answers=[dict(asked="Anything else?", answer="Add billing")], **state)
        self.eligible("frontend_small", "Tidy it", [CARD], plan_text=long, part_of_plan="run", **state)
        self.eligible("frontend_small", "Tidy it", [CARD], answers=[dict(asked="Billing too?", answer="No")], **state)
        self.eligible("frontend_small", "Tidy it", [CARD], plan_text="Also see ui/components/Other.tsx", **state)

    def test_targets_are_never_widened_or_silently_dropped(self):
        self.eligible("docs", "Update docs/x.md like docs/other.md and /etc/hosts.txt", ["docs/x.md"], touches=["docs/x.md"])
        self.excluded("no_files", "Update the guide", route="docs")
        self.excluded("unknown_scope", " ", touches=["docs/x.md"])
        for bad in (None, ["docs/*"], ["../docs/x.md"], ["docs/x.md", "/etc/hosts"], "docs/x.md"):
            self.excluded("unknown_scope", "Update docs/x.md", touches=bad)
        for paths in (["docs/x.md", "src/a.py"], ["docs/x.md", "other.md"], ["docs-old/x.md"]):
            self.excluded("outside_paths", "Update docs/x.md", touches=paths)
        for path in ("/docs/x.md", "../docs/x.md", "docs//x.md", "docs/.x.md", "docs/../docs/x.md",
                     "docs/*.md", "docs/x?.md", "docs/[ab].md", "docs\\x.md", "~/docs/x.md", "*.md"):
            self.excluded("unknown_scope", f"Change wording in {path}")
            self.excluded("unknown_scope", f"Change wording in docs/a.md and {path}")
        for path in ("docs-old/a.md", "README.md/x.md", "ui/styles/x.md", "ui/index.html/x.css"):
            self.excluded("outside_paths", f"Tidy {path}")
        self.excluded("outside_paths", "Tidy docs/x.md and ui/index.html")

    def test_folders_are_not_targets(self):
        for paths in (["docs/"], ["docs/x.md", "docs/"]):
            self.excluded("folder_only", "Update docs/x.md", touches=paths)
        self.excluded("folder_only", "Update docs/")
        self.eligible("docs", "Update docs/x.md, not app/", ["docs/x.md"])
        with tempfile.TemporaryDirectory() as project:
            (Path(project) / "docs" / "old").mkdir(parents=True)
            (Path(project) / "app").mkdir()
            (Path(project) / "app" / "Makefile").touch()
            self.excluded("folder_only", "Update these", touches=["docs/old"], project=project)
            self.excluded("folder_only", "Update docs/old", project=project)
            self.eligible("small_code", "Update app/Makefile and/or say why", ["app/Makefile"], project=project)

    def test_text_that_only_looks_like_a_file(self):
        for words in ("e.g. shorter", "i.e. shorter", "for v2.1 and 3.14.0", "for gpt-6.2-sol", "see https://example.com/a/b.html",
                      "see www.example.com/b.md", "see example.com/b.md", "ask a.b@example.com", "and/or shorter", "for the /settings page",
                      "at 9 a.m.", "like engine.start does", "at 1.5x"):
            self.eligible("docs", f"Make docs/a.md better, {words}", ["docs/a.md"])
            self.excluded("no_files", f"Make it better, {words}")
        for words in ("red / blue", "on the page /e/"):
            self.eligible("docs", f"Make docs/a.md better, {words}", ["docs/a.md"], project="/")
        self.excluded("unknown_scope", "Make docs/a.md better, and /etc/", project="/")
        for named in ("docs/a.md:", "docs/a.md:12", "docs/a.md:12-14", "docs/a.md#L4", "docs/a.md?", "(docs/a.md)", "“docs/a.md”", "docs/a.md's",
                      "\"Fix the typo in docs/a.md today\""):
            self.eligible("docs", f"Look at {named} please", ["docs/a.md"])
