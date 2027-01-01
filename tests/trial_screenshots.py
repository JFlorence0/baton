"""Pictures of the Qwen scorecard with invented work, saved in trial-screenshots/. Not part of the tests: run it with
python3 -m unittest discover -s tests -p "trial_screenshots.py"
Everything is made in a throwaway folder, so none of it is your own history."""
import json
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from browser import Browser
from helpers import LOCAL_MODEL, ROOT
from test_dashboard import CHROME
from test_trial import GOOD, SETTINGS
from test_trial_reporting import Records, tokens

from baton import app, config, runs, trial

OUT = ROOT / "trial-screenshots"
BEGAN = datetime(2026, 12, 10, tzinfo=timezone.utc)
TODAY = datetime(2026, 12, 30, 9, tzinfo=timezone.utc)
ON = dict(SETTINGS, starts_at="2026-12-10T00:00:00Z")

# (task, a file for the hosted work it's compared with, how many of the attempts pass, [what was asked])
WORK = {
    "docs": ("Update the introduction in docs/intro.md", "docs/intro.md", 17,
             ["Explain the import steps in the guide", "Add a table of units to the README", "Reword the install section", "Fix typos in the pantry guide"], 19),
    "frontend_small": ("Adjust the spacing in frontend/src/styles/card.css", "frontend/src/styles/card.css", 8,
                       ["Tighten the recipe card spacing", "Make the search label bold", "Center the empty pantry text"], 13),
    "blog": ("Write a blog post in blog/bread.md", "blog/bread.md", 3, ["Draft the sourdough post", "Shorten the holiday baking post"], 4),
}
ASKED = ["Where is the shopping list saved?", "Which file sets the oven units?", "How are recipes sorted?", "Where do the photo sizes come from?"]
GRADES = {True: [("Accurate, and the change stays within the file it was given.", {}), ("Clear wording that matches the rest of the guide.", dict(correctness=4, completeness=2)),
                 ("Does what was asked, with one clumsy sentence.", dict(correctness=3))],
          False: [("Leaves out the metric units the task asked for.", dict(problem="completeness", correctness=3, completeness=0)),
                  ("Names a folder that isn't in the project.", dict(problem="correctness", correctness=1, evidence=1)),
                  ("Answers without pointing to a file that shows it.", dict(problem="evidence", correctness=2.5, evidence=0)),
                  ("Skips the last of the three steps.", dict(problem="completeness", completeness=.5))]}


@unittest.skipUnless(CHROME, "needs Chrome or Chromium")
class Screenshots(Records):
    def setUp(self):
        super().setUp()
        self.clock.return_value = TODAY
        self.settings = json.loads((self.project / ".baton.json").read_text())
        self.minute, self.made = 0, 0
        self.other = self.folder("garden", ON)
        self.project = self.folder("recipes", None)
        self.make_usage()
        OUT.mkdir(exist_ok=True)

    def folder(self, name, settings):
        path = (self.tmp / name).resolve()
        path.mkdir(exist_ok=True)
        (path / ".baton.json").write_text(json.dumps(dict(self.settings, qwen_trial=settings)))
        return path

    def start_trial(self):
        self.folder("recipes", ON)
        self.cfg = config.load(self.project)

    def graded(self, source, kind, passed, attempt=None, to=None):
        self.minute += 211
        reason, scores = GRADES[passed][self.minute % len(GRADES[passed])]
        judgment = trial.score(dict(GOOD, reason=reason, usable_as_is=passed, handoff_appropriate=None if passed else True) | scores)
        event = self.event(source, kind, attempt, at=(BEGAN + timedelta(minutes=self.minute)).isoformat().replace("+00:00", "Z"), judgment=judgment,
                           **(dict(outcome="handoff", handoff_to=to) if to else {}))
        event["reviewer"]["tokens"] = tokens(900, 2600, 160)
        return event

    def name(self):
        self.made += 1
        return f"made-{self.made}"

    def job(self, kind, task, passed, project=None, shadow=False):
        name, to = self.name(), None if passed else ("gpt-6.2-sol medium (codex)" if self.made % 3 else "sonnet medium (claude)")
        base = dict(plan="first", effort="medium", started="2026-12-20T10:00:00", ended="2026-12-20T10:04:00", files=[], tests=[], messages=["Done."], outcome="done",
                    counted=True, blocked=[], actions=[], errors=[], not_run=[], detail="")
        attempts = [dict(base, n=1, tool="ollama", model=LOCAL_MODEL, effort="default", tokens=tokens(9000, 0, 1200), trial=self.graded(name, kind, passed, 1, to))]
        if to:
            attempts.append(dict(base, n=2, tool="codex" if "codex" in to else "claude", model=to.split()[0], tokens=tokens(5200, 14000, 1500)))
        more = {}
        if shadow:
            more["trial_shadow"] = dict(trial.begin(self.cfg, "shadow", "shadow_route", name), outcome="route", agreement=self.made % 4 != 0,
                                        tokens=tokens(800, 0, 90), counted=True)  # compared with the real route, never graded
        self.make_run(name, task, attempts=attempts, counted=runs.COUNTED, project=project, ago=self.made * 3600, **more)

    def question(self, title, passed, ungraded=False, project=None):
        name = self.name()
        event = self.graded(name, "project_qa", passed, to=None if passed else "gpt-6.2-sol medium")
        if ungraded:
            event["judgment"] = None
            event["reviewer"]["status"] = "invalid"
        self.chat(name, event, title=title, project=project)

    def earlier_hosted_work(self):
        """What the savings are worked out from: the same types of work, done by hosted models before the trial."""
        before = BEGAN.timestamp() - 86400
        for kind, (task, path, *_) in WORK.items():
            for amount in (21000, 26000):
                attempt = dict(n=1, plan="first", tool="claude", model="sonnet", effort="medium", tokens=tokens(amount, amount, 2100), started="2026-12-09T10:00:00",
                               files=[], tests=[], messages=["Done."], outcome="done", counted=True, blocked=[], actions=[], errors=[], not_run=[], detail="")
                self.make_run(self.name(), task, attempts=[attempt], touches=[path], counted=runs.COUNTED, created=before, ago=40 * 86400)
        self.earlier_chat(4200, 9000)

    def earlier_chat(self, new, cached):
        before = BEGAN.timestamp() - 86400
        with mock.patch("time.time", return_value=before):
            self.make_chat(self.name(), "Where is the project guide?", says=[("you", "Where is the project guide?"), ("chat", "In docs.")], ago=0,
                           replies=[dict(at=before + .0015, model="sonnet medium", **tokens(new, cached, 400))])

    def full(self):
        self.earlier_hosted_work()
        for i in range(19):  # the types of work mixed, as they'd come in
            for kind, (_, _, good, asked, count) in WORK.items():
                if i >= 19 - count:
                    n = i - 19 + count
                    self.job(kind, asked[n % len(asked)], n * good // count != (n + 1) * good // count, shadow=n % 2 == 0)
            if i >= 5:
                self.question(ASKED[i % len(ASKED)], i % 3 == 1, ungraded=i in (7, 14))

    # The page
    def open(self, theme="light", width=1200, height=1500):
        self.page and self.page.chats.close()
        self.page = None
        state = self.state_of_page()
        html = self.tmp / "app.html"
        html.write_text(app.page())
        answers = {"api/state": state, "api/scorecard": self.page.scorecard({}), **{f"api/chat?id={c['id']}": self.page.chat({"id": c["id"]}) for c in state["chats"]}}
        before = f"window.answers = {json.dumps(answers)};"
        before += "window.fetch = async path => ({ok: true, json: async () => structuredClone(answers[path] || {})});"
        page = Browser(CHROME, self.tmp / f"chrome-{time.time()}", html.as_uri(), before)
        self.addCleanup(page.close)
        page.do("Emulation.setEmulatedMedia", features=[dict(name="prefers-color-scheme", value=theme), dict(name="prefers-reduced-motion", value="reduce")])
        page.do("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=2 if width < 700 else 1, mobile=False)
        page.wait("!!document.querySelector('#usage .qwen')")
        page.js("document.getElementById('usage').click()")
        page.wait("!!document.querySelector('#usage-more.open .trial-panel')")
        self.assertTrue(page.js("(b => b.scrollWidth <= b.clientWidth)(document.getElementById('usage-more'))"))
        return page

    def shot(self, name, **how):
        page = self.open(**how)
        page.shot(OUT / f"{name}.png")
        return page

    def test_empty(self):
        self.shot("1-empty-no-trial", height=900)
        self.start_trial()
        self.shot("1-empty-trial-on", height=900)

    def test_a_few_grades(self):
        self.start_trial()
        self.job("docs", "Explain the import steps in the guide", True, shadow=True)
        self.job("docs", "Add a table of units to the README", False)
        self.question(ASKED[0], True)
        self.question(ASKED[1], True, ungraded=True)
        self.shot("2-a-few-grades", height=1800)
        self.shot("2-a-few-grades-dark", height=1800, theme="dark")

    def test_a_loss(self):
        self.start_trial()
        self.earlier_chat(1100, 0)
        for i in range(3):
            self.question(ASKED[i], False)
        page = self.shot("5-a-loss", height=1500)
        self.assertIn("lost", page.js("document.querySelector('.trial-top').innerText"))

    def test_full(self):
        self.start_trial()
        self.full()
        self.cfg = config.load(self.other)
        for i, task in enumerate(["Rewrite the planting guide", "Fix typos in the seed list", "Add a watering section"]):
            self.job("docs", task, i != 1, project=str(self.other))
        self.cfg = config.load(self.project)
        page = self.shot("3-full", height=2700)
        page.js("""document.querySelector('[data-k="scorecard-all"]').click()""")
        page.wait("document.querySelector('.trial-panel').innerText.includes('garden')")
        page.shot(OUT / "4-all-projects.png")
        self.shot("3-full-dark", height=2700, theme="dark")
        self.shot("3-full-narrow", width=390, height=4800)
        self.shot("3-full-narrow-dark", width=390, height=4800, theme="dark")


if __name__ == "__main__":
    unittest.main()
