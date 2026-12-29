"""Which dot a job, a chat and a project have, and what baton remembers of what you've opened. No page and no tool."""
import json
import time
import unittest

from app_helpers import AppTest
from sidebar_helpers import HOUR, Made

from baton import dots


class Which(unittest.TestCase):
    def job(self, status, opened=False, **more):
        return dots.of(dict({"status": status, "dismissed": False, "ended": 5}, **more), opened)["kind"]

    def test_a_jobs(self):
        for status in ("needs_decision", "error", "not_finished", "checks_failed", "out_of_plans", "limit_stopped", "interrupted"):
            self.assertEqual((self.job(status), self.job(status, dismissed=True), self.job(status, handled=True)), ("asks", "off", "off"), status)
        for status in ("running", "starting"):
            self.assertEqual(self.job(status, ended=None), "live")
        self.assertEqual((self.job("done"), self.job("done", True), self.job("stopped")), ("new", "seen", "off"))
        self.assertEqual((self.job("done", unproven="check"), self.job("done", True, unproven="check")), ("new", "seen"))
        self.assertEqual((self.job("done", unproven="unfinished"), self.job("done", True, unproven="unfinished")), ("asks", "off"))

    def test_the_most_urgent_of_several(self):
        made = [dots.dot(k, at) for k, at in (("off", 9), ("seen", 8), ("new", 1), ("new", 3), ("live", None), ("asks", 2))]
        for left, want in ((6, "asks"), (5, "live"), (4, "new"), (2, None), (0, None)):
            for order in (made[:left], made[:left][::-1]):
                self.assertEqual((dots.first(order) or {"kind": None})["kind"], want)
        self.assertEqual(dots.first(made[:4]), {"kind": "new", "at": 3})  # it pulses for the last one

    def test_a_damaged_note_of_what_you_opened_starts_over(self):
        for bad in (None, [], {}, {"since": "x", "jobs": {}}, {"since": 1, "jobs": []}):
            fresh = dots.saved(bad)
            self.assertAlmostEqual(fresh["since"], time.time(), delta=5)
            self.assertEqual(fresh["jobs"], {})
        self.assertEqual(dots.saved({"since": 1, "jobs": {"a": 2}}), {"since": 1, "jobs": {"a": 2}})


class Remembered(Made, AppTest):
    def begun(self, ago=24 * HOUR):
        """As if baton has kept what you open since then."""
        self.settings = self.home / "app" / "settings.json"
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        self.settings.write_text(json.dumps({"added": [str(self.project.resolve())], "seen": {"since": time.time() - ago, "jobs": {}}}))

    def chat_dots(self):
        return {c["id"]: c["dot"] and c["dot"]["kind"] for c in self.get("state")["chats"]}

    def test_jobs_from_before_this_update_are_not_new(self):
        self.make_run("old", "feature: old", ago=5)
        self.make_chat("c1", "Old", jobs=["old"])
        self.open_app()
        s = self.get("state")
        self.assertEqual((s["chats"][0]["dot"], s["chats"][0]["jobs"][0]["dot"]["kind"], s["projects"][0]["dot"]), (None, "seen", None))
        self.close_app()
        self.open_app()
        self.make_run("later", "feature: later", ago=-2)
        self.assertEqual(self.get("state")["done"]["dot"]["kind"], "new")  # but one that finishes from here on is

    def test_opened_stays_opened_over_a_restart_until_it_finishes_again(self):
        self.begun()
        self.make_run("a", "feature: a")
        self.make_run("b", "feature: b", ago=2 * HOUR)
        self.make_run("broke", "feature: broke", "error")
        self.make_chat("c1", "One", jobs=["a", "b"])
        self.make_chat("c2", "Two", jobs=["broke"])
        self.open_app()
        self.assertEqual(self.chat_dots(), {"c1": "new", "c2": "asks"})
        self.post("seen", jobs=["a", "broke", "not-a-job"])
        self.assertEqual(self.chat_dots(), {"c1": "new", "c2": "asks"})  # b is still new, and a failure stays until it's dealt with
        self.assertEqual(list(json.loads(self.settings.read_text())["seen"]["jobs"]), ["a"])
        self.post("seen", jobs=["b"])
        self.assertEqual(self.chat_dots(), {"c1": None, "c2": "asks"})
        self.close_app()
        self.open_app()
        self.assertEqual(self.chat_dots(), {"c1": None, "c2": "asks"})
        self.assertEqual(self.get("job?id=a")["dot"]["kind"], "seen")
        path = self.home / "runs" / "a" / "state.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()), updated=time.strftime("%Y-%m-%dT%H:%M:%S"))))
        self.assertEqual(self.chat_dots(), {"c1": "new", "c2": "asks"})

    def test_every_project_has_its_own(self):
        self.begun()
        planner = self.other_project()
        there = str(planner.resolve())
        self.make_run("theirs", "feature: theirs", project=there)
        self.make_run("mine", "feature: mine", "running", ago=0)
        self.open_app()
        self.post("project", path=str(self.project.resolve()))
        shown = lambda: {p["name"]: p["dot"] and p["dot"]["kind"] for p in self.get("state")["projects"]}
        self.assertEqual(shown(), {"project": "live", "planner": "new"})
        self.post("seen", jobs=["theirs"])  # it isn't this project's
        self.assertEqual(shown()["planner"], "new")
        self.make_run("theirs-2", "feature: theirs too", "running", ago=0, project=there)
        self.assertEqual(shown()["planner"], "live")
        self.make_run("theirs-3", "feature: broke", "checks_failed", project=there)
        self.assertEqual(shown(), {"project": "live", "planner": "asks"})

    def test_only_a_list_of_jobs_is_taken(self):
        self.make_run("a", "feature: a")
        self.open_app()
        for bad in (None, "a", [1], {"a": 1}):
            self.assertIn("isn't a list", self.post("seen", 400, jobs=bad)["error"])
        self.assertIn("another tab", self.post("seen", 400, project="/elsewhere", jobs=["a"])["error"])


if __name__ == "__main__":
    unittest.main()
