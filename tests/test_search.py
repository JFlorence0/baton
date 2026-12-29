"""What `baton app` gives the sidebar: the search in saved chats, and the jobs behind "Show done"."""
import json
import re
import sys
import unittest

from app_helpers import AppTest
from helpers import ROOT
from sidebar_helpers import HOUR, Made

sys.path.insert(0, str(ROOT))
from baton import search  # noqa: E402


def plain(parts):
    return "".join(text for text, _ in parts)


def hits(parts):
    return [text for text, hit in parts if hit]


class Words(unittest.TestCase):
    def words(self, *some):
        return [re.compile(re.escape(w), re.I) for w in some]

    def test_the_matching_words_are_marked_and_the_text_stays_whole(self):
        for text, some, want in (("Add a Timer to the timer", ["timer"], ["Timer", "timer"]), ("xabcabc", ["abc", "bca"], ["abcabc"]), ("a.b axb", ["a.b"], ["a.b"]),
                                 ("<b>bold</b>", ["<b>"], ["<b>"]), ("nothing", ["zz"], [])):
            parts = search.pieces(text, self.words(*some))
            self.assertEqual((plain(parts), hits(parts)), (text, want))

    def test_a_long_text_is_cut_around_the_first_match(self):
        text = "word " * 100 + "needle\n\n  in the hay " + "more " * 100
        cut = search.cut(text, self.words("needle"))
        self.assertIn("needle in the hay", cut)
        self.assertEqual((cut[0], cut[-1]), ("\u2026", "\u2026"))
        self.assertLess(len(cut), search.SHOWN + 3)
        self.assertEqual(search.cut("needle", self.words("needle")), "needle")
        self.assertIn("needle", search.cut("x" * 500 + "needle", self.words("needle")))


class Searching(Made, AppTest):
    def setUp(self):
        super().setUp()
        self.make_run("r1", "feature: warm the oven first", title="Preheat reminder", ago=HOUR)
        self.make_chat("c1", "Bread timer", ago=3 * HOUR, says=[("you", "Can the dough rest overnight?"), ("chat", "Yes, the DOUGH can rest in the fridge."), ("note", "You stopped the answer.")])
        self.make_chat("c2", "Shopping list", ago=2 * HOUR, says=[("you", "Sort it by aisle"), ("report", {"text": "models: sonnet medium", "task": "x", "job": "gone", "status": "done"})])
        self.make_chat("c3", "Oven", ago=HOUR, says=[("you", "Remind me"), ("decisions", {"items": [{"id": "d1", "question": "Which color for the banner?", "options": ["Teal"], "answer": "Teal please"}]})], jobs=["r1"])
        planner = self.other_project()
        self.make_chat("c4", "Dough in the other project", project=planner.resolve())
        self.open_app()

    def find(self, q):
        return self.get("search?q=" + q)["chats"]

    def test_titles_messages_and_job_titles_are_found_in_this_project_only(self):
        [hit] = self.find("dough")
        self.assertEqual((hit["id"], hit["name"], hit["what"], hit["message"], hit["matches"]), ("c1", "Bread timer", "chat", "m2", 2))  # the newest of them
        self.assertEqual(hits(hit["text"]), ["DOUGH"])
        [title] = self.find("bread")
        self.assertEqual((hits(title["title"]), title["text"], title["message"]), (["Bread"], [], None))
        for q, says in (("preheat", "Preheat reminder"), ("warm%20first", "feature: warm the oven first")):  # as its card says it, and as the list does
            [job] = self.find(q)
            self.assertEqual((job["id"], job["what"], job["job"], plain(job["text"])), ("c3", "job", "r1", says))
        self.assertEqual([h["id"] for h in self.find("teal")], ["c3"])
        self.assertEqual([h["id"] for h in self.find("rest")], ["c1"])
        self.assertEqual([h["id"] for h in self.find("e")], ["c3", "c2", "c1"])  # newest first
        self.assertEqual((self.find("dough%20aisle"), self.find(""), self.find("%20"), self.find("(")), ([], [], [], []))
        self.assertEqual(self.calls(), [])  # no model was asked

    def test_what_the_page_never_shows_is_neither_found_nor_given(self):
        for q in ("secret-flag", "secret-session", "secret-tell", "secret"):
            self.assertEqual(self.find(q), [], q)
        for q in ("dough", "oven", "answer"):
            self.assertNotIn("secret", json.dumps(self.find(q)))

    def test_only_the_signed_in_page_may_search(self):
        for path in ("/api/search?q=dough", "/api/done?n=5"):
            self.assertEqual(self.ask("GET", path)[0], 200)
            self.assertEqual(self.ask("GET", path, secret=False)[0], 403)
            for wrong in ({"Host": "evil.test"}, {"Origin": "http://evil.test"}, {"Sec-Fetch-Site": "cross-site"}):
                self.assertEqual(self.ask("GET", path, headers=wrong)[0], 403, wrong)


class DoneJobs(Made, AppTest):
    def test_every_one_is_counted_and_can_be_reached(self):
        for n in range(45):
            self.make_run(f"old-{n:02}", f"feature: thing {n}", ago=HOUR * (50 - n))
        self.make_run("failed", "feature: broke", "error", ago=100 * HOUR)
        self.make_run("let-go", "feature: broke before", "error", ago=101 * HOUR, dismissed=True)
        self.make_run("stopped", "feature: stopped", "stopped", ago=102 * HOUR)
        self.make_run("asked", "feature: asked once", "needs_decision", ago=103 * HOUR, dismissed=True)
        self.make_run("waits", "feature: asks", "needs_decision", ago=200 * HOUR)
        self.make_run("runs", "feature: runs", "running", ago=0)
        self.make_run("in-chat", "feature: of a chat")
        self.make_chat("c1", "A chat", jobs=["in-chat"])
        self.make_run("elsewhere", "feature: not here", project=self.other_project().resolve())
        self.open_app()
        s = self.get("state")
        self.assertEqual(([j["id"] for j in s["other"]], s["done"]["count"], s["done"]["failed"], s["done"]["dot"]["kind"]), (["runs", "waits"], 49, 1, "asks"))
        some, every = self.get("done?n=40"), self.get("done?n=80")
        self.assertEqual((len(some["jobs"]), some["count"], len(every["jobs"])), (40, 49, 49))
        self.assertEqual([j["id"] for j in every["jobs"]][-4:], ["failed", "let-go", "stopped", "asked"])
        self.assertEqual(every["jobs"][0]["id"], "old-44")
        for n in ("0", "-1", "x", "", "9999999"):
            self.get("done?n=" + n, 400)


if __name__ == "__main__":
    unittest.main()
