"""Old reading is dropped and notes stay, over the real runner, reader and worker tools. Offline."""
import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fakes import ollama as transport
from test_ollama_protocol import MODEL, SHOW, end, frame, read, stream
from test_trial_workers import TARGET, TrialWorkers

from baton import config, ollama, proof, qwen_failures, qwen_memory, runs, trial

RULES, TASK = "Rules that stay", "The task that stays"
FINISHED = "RESULT: finished"
CONTEXT = 32768


def tokens(value):
    return len(json.dumps(value, ensure_ascii=False).encode()) // 4


def dropped(message):
    return "earlier." in message["content"]


class Conversation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.project, self.job = self.tmp / "project", self.tmp / "job"
        self.project.mkdir()
        self.job.mkdir()

    def file(self, name, lines=2000, heading=0):
        rows = [f"## Part {n}" if heading and n % heading == 1 else f"{name} line {n} " + "words " * 9 for n in range(1, lines + 1)]
        (self.project / name).write_text("\n".join(rows) + "\n")
        return rows

    def talk(self, *steps, targets=("README.md",), worker=True, count=tokens, fails=None):
        """Each step is a list of calls, a final text, or a function of the messages that gives one of those."""
        rules = dict(edits=dict(paths=list(targets), targets=list(targets)), allow=[], deny=[])
        args = (False, (str(self.job), json.dumps(rules))) if worker else (True,)
        schemas, dispatch = ollama.reader_tools(self.project, self.tmp / "home", *args)
        trace = self.tmp / "trace"
        trace.write_text("")
        self.events = []

        def replies():
            yield SHOW
            for step in steps:
                body = json.loads(trace.read_text().splitlines()[-1])[1]
                step = step(body["messages"]) if callable(step) else step
                said = (frame(step) if isinstance(step, str) else
                        frame(tool_calls=[read(a, i, name) for i, (name, a) in enumerate(step)], thinking="Thought. " * 20))
                counts = dict(prompt_eval_count=count(body), eval_count=tokens(said["message"])) if count else {}
                yield stream(said, end(**counts))

        with mock.patch.object(socket, "create_connection", transport.Socket), \
                mock.patch.object(transport, "trace", trace), \
                mock.patch.object(transport, "replies", replies(), create=True):
            try:
                ollama.run(ollama.Settings(CONTEXT, "low", 60), MODEL, TASK, instructions=RULES, schemas=schemas,
                           dispatch=dispatch, send=self.events.append, evidence=not worker)
                self.assertIsNone(fails)
            except ollama.Error as e:
                self.assertEqual(e.code, fails, e)
        self.sent = [json.loads(line)[1]["messages"] for line in trace.read_text().splitlines()[1:]]
        self.context = [e for e in self.events if e["type"] == "ollama.context"][-1]
        for messages in self.sent:
            self.check(messages)

    def check(self, messages):
        """What holds for every request: the rules and the task come first, and each call has its result."""
        self.assertEqual(messages[:2], [dict(role="system", content=RULES), dict(role="user", content=TASK)])
        self.assertLessEqual(tokens(messages), CONTEXT - ollama.OUTPUT)
        at = 2
        while at < len(messages):
            names = [c["function"]["name"] for c in messages[at].get("tool_calls", [])]
            results = messages[at + 1:at + 1 + len(names)]
            self.assertEqual([(m["role"], m.get("tool_name")) for m in results], [("tool", name) for name in names])
            self.assertIn(messages[at]["role"], ("assistant", "user"))
            at += 1 + len(names)

    def results(self, turn=-1):
        return [m for m in self.sent[turn] if m["role"] == "tool"]


def reading(path, *starts):
    return [[("read_file", dict(path=path, start=start))] for start in starts]


def save(text, file="note.md"):
    return [("save_progress", dict(file=file, content=text))]


class Shortening(Conversation):
    def test_a_file_bigger_than_the_context_is_edited_from_start_to_finish(self):
        rows = self.file("README.md", 2200, heading=100)
        size = (self.project / "README.md").stat().st_size
        self.assertGreater(size // 4, CONTEXT)

        seen = []

        def step(messages):
            latest = next(m for m in reversed(messages) if m["role"] == "tool")
            if latest["tool_name"] == "edit_file":
                return FINISHED
            seen.extend(qwen_memory.numbered(latest["content"]))
            if messages[-1] == qwen_memory.NOTE:
                return save(f"README.md: nothing up to line {len(seen)}")
            if len(seen) == len(rows):
                return [("edit_file", dict(path="README.md", old=rows[-1], new="Changed."))]
            return reading("README.md", len(seen) + 1)[0]

        self.talk([("read_file", dict(path="README.md"))], *[step] * ollama.MAX_ROUNDS)
        self.assertEqual(seen, list(range(1, len(rows) + 1)))
        rows[-1] = "Changed."
        self.assertEqual((self.project / "README.md").read_text(), "\n".join(rows) + "\n")
        self.assertTrue((self.job / "note.md").is_file())
        self.assertEqual(sum(m == qwen_memory.NOTE for m in self.sent[-1]), 1)
        self.assertGreater(self.context["shortened"], 0)
        self.assertLess(self.context["shortened"], 6)  # a pass now and then, not one each round
        self.assertEqual(self.context["rounds"], len(self.sent))
        self.assertLessEqual(self.context["peak"], CONTEXT)
        self.assertEqual(self.events[-1]["type"], "turn.completed")

    def test_what_stays_in_view(self):
        rows = self.file("README.md")
        self.file("other.md")
        self.talk(save("First note: nothing found in README.md up to line 300"), save("Second note: README.md line 501"), *reading("README.md", 301, 501),
                  *reading("other.md", *range(1, 1200, 100)), FINISHED)
        self.assertGreater(self.context["shortened"], 0)
        last = json.dumps(self.sent[-1])
        self.assertTrue("Second note: README.md line 501" in last)
        self.assertFalse("First note" in last)
        results = self.results()
        self.assertEqual(results[2]["content"].split(", ")[1], "read earlier. Read again if needed.")
        self.assertRegex(results[2]["content"], r"^README\.md lines 301-\d+, read earlier\. Read again if needed\.$")
        self.assertIn(f"501\t{rows[500]}", results[3]["content"])
        self.assertRegex(results[4]["content"], r"^other\.md lines 1-\d+, read earlier")
        for result in results[-2:]:
            self.assertFalse(dropped(result))
        # The one approved read goes once the file is edited.
        edit = [("edit_file", dict(path="README.md", old=rows[500], new="Changed."))]
        self.talk(save("Note"), *reading("README.md", 501), edit, *reading("other.md", *range(1, 1200, 100)), FINISHED)
        self.assertTrue(dropped(self.results()[1]))

    def test_newest_reads_go_oldest_first_when_the_rest_is_not_enough(self):
        names = [f"doc{n}.md" for n in range(14)]
        for name in names:
            self.file(name, 300)
        self.talk(save("Note"), *(reading(name, 1)[0] for name in names), FINISHED, targets=names)
        gone = [dropped(result) for result in self.results()[1:]]
        self.assertTrue(gone[0])
        self.assertFalse(gone[-1] or gone[-2])
        self.assertEqual(gone, sorted(gone, reverse=True))

    def test_many_protected_reads_are_shortened_at_the_usual_threshold(self):
        names = [f"doc{n}.md" for n in range(6)]
        for name in names:
            self.file(name, 300)
        # The sixth read takes us above 70%, still well below 85%. There
        # are no older, unprotected reads that could get us back under.
        counts = iter([1000, 3000, 6000, 9000, 12000, 14000, 17000, 10000])
        self.talk(save("Note"), *(reading(name, 1)[0] for name in names), FINISHED,
                  targets=names, count=lambda body: next(counts))
        self.assertEqual(self.context["shortened"], 1)
        self.assertTrue(dropped(self.results()[1]))
        self.assertFalse(any(dropped(r) for r in self.results()[-2:]))

    def test_a_long_note_is_kept_up_to_its_limit(self):
        self.file("other.md")
        note = "Start of the note\n" + "README.md line 12: words to change\n" * 200
        self.talk(save(note), *reading("other.md", *range(1, 1200, 100)), FINISHED)
        kept = self.sent[-1][2]["tool_calls"][0]["function"]["arguments"]["content"]
        self.assertTrue(kept.startswith("Start of the note\n"))
        self.assertTrue(kept.endswith(qwen_memory.CUT))
        self.assertLessEqual(ollama.estimate(kept), qwen_memory.NOTE_TOKENS)
        self.assertGreater(ollama.estimate(kept), qwen_memory.NOTE_TOKENS * .9)
        self.assertEqual((self.job / "note.md").read_text(), note)

    def test_when_even_old_calls_do_not_fit_keep_the_note_pair_and_last_round(self):
        rows = self.file("README.md", 5)
        counts = iter([1000, 30500, 1500, 2000])
        batch = save("large checklist\n" * 450, "tasks.md") + save("README.md line 3")
        self.talk(batch, *reading("README.md", 1), save("Updated note"), FINISHED, count=lambda body: next(counts))
        retained = self.sent[2]
        self.assertNotIn("large checklist", json.dumps(retained))
        self.assertEqual(retained[2]["tool_calls"][0]["function"]["arguments"]["content"], "README.md line 3")
        self.assertEqual(retained[3]["content"], "Saved.")
        self.assertIn(rows[2], retained[-1]["content"])
        self.assertEqual((self.job / "note.md").read_text(), "Updated note")

    def test_a_smaller_count_is_accepted_after_shortening(self):
        self.file("other.md")
        counts = iter([1000, 6000, 12000, 20000, 9000, 9500])
        self.talk(save("Note"), *reading("other.md", 1, 201, 401, 601), FINISHED, count=lambda body: next(counts))
        self.assertEqual(self.context["shortened"], 1)
        self.assertLess(self.context["peak"], 22000)
        *_, before, after = [m["content"] for m in self.results()]
        self.assertEqual(len(after.split("\n")), len(before.split("\n")))  # the room is really back, so nothing is cut
        self.assertFalse(dropped(self.results()[-1]))

    def test_without_counts_the_estimate_shortens_too(self):
        self.file("other.md")
        self.talk(save("Note"), *reading("other.md", *range(1, 2000, 100)), FINISHED, count=None)
        self.assertGreater(self.context["shortened"], 0)

    def test_the_note_is_asked_for_once_and_a_text_reply_does_not_end_the_task(self):
        self.file("other.md")

        def step(start):
            return lambda messages: ("I found nothing yet." if messages[-1] == qwen_memory.NOTE
                                     else reading("other.md", start)[0])

        self.talk(*map(step, range(1, 1700, 100)), FINISHED)
        asked = [i for i, messages in enumerate(self.sent) if messages[-1] == qwen_memory.NOTE]
        self.assertEqual(len(asked), 1)
        self.assertEqual(self.sent[asked[0] + 1][-1], qwen_memory.CARRY_ON)
        self.assertFalse(any(dropped(m) for m in self.results(asked[0])))  # asked before anything went
        self.assertGreater(self.context["shortened"], 0)

    def test_ask_while_recent_reads_are_still_protected(self):
        self.file("README.md", 100)
        self.talk(*reading("README.md", 1), save("README.md lines 1-100"), FINISHED, count=lambda body: 20000)
        self.assertEqual(self.sent[1][-1], qwen_memory.NOTE)
        self.assertFalse(dropped(self.results(1)[0]))

    def test_a_read_can_leave_just_one_line_and_the_request_for_a_note(self):
        self.file("README.md")
        self.talk(*reading("README.md", 1), FINISHED, count=lambda body: 27340)
        self.assertEqual(self.sent[1][-1], qwen_memory.NOTE)
        self.assertTrue(self.results()[0]["content"].startswith("1\tREADME.md line 1 "))
        self.assertIn("ask again with start=", self.results()[0]["content"])

    def test_dropped_lines_can_still_be_cited_but_outlined_ones_cannot(self):
        rows = self.file("guide.md", 2000, heading=150)
        self.talk([("read_file", dict(path="guide.md"))], *reading("guide.md", *range(2, 1300, 100)), FINISHED, worker=False)
        self.assertNotIn(qwen_memory.NOTE, self.sent[-1])
        self.assertGreater(self.context["shortened"], 0)
        self.assertNotIn(rows[4], json.dumps(self.sent[-1]))
        items = [e["item"] for e in self.events if e["type"] == "item.completed" and "tool" in e["item"]]
        self.assertNotIn("evidence", items[0])

        def cited(line):
            return trial.project_answer(json.dumps(dict(answer="Yes", reason="Read", evidence=[
                dict(path="guide.md", start=line, end=line)])), items)

        self.assertEqual(cited(5), ("Yes\n\nSources: guide.md:5", None))
        self.assertIn(" 1951: ## Part 1951", self.results(1)[0]["content"])
        self.assertEqual(cited(1951), (None, "Qwen cited lines it could not verify"))


class Circles(Conversation):
    def test_the_same_lines_again_and_again(self):
        self.file("README.md", 300)
        same = reading("README.md", 1)[0]
        self.talk(*[same] * 4, FINISHED, fails="going_in_circles")
        told = [("You have read these same lines 3 times" in r["content"]) for r in self.results()]
        self.assertEqual(told, [False, False, True])
        self.assertEqual(len(self.sent), 4)

    def test_an_edit_or_other_lines_start_the_count_again(self):
        rows = self.file("README.md", 300)
        same = reading("README.md", 1)[0]
        edit = [("edit_file", dict(path="README.md", old=rows[200], new="Changed."))]
        self.talk(same, same, edit, same, *reading("README.md", 50, 90), same, FINISHED)
        self.assertNotIn("You have read these same lines", json.dumps(self.sent[-1]))

    def test_a_change_outside_the_read_section_resets_repetitions(self):
        rows = self.file("README.md", 300)
        same = reading("README.md", 1)[0]

        def changed(messages):
            rows[-1] = "New ending"
            (self.project / "README.md").write_text("\n".join(rows) + "\n")
            return same

        self.talk(same, same, changed, same, FINISHED)
        self.assertNotIn("You have read these same lines", json.dumps(self.sent[-1]))

    def test_a_batch_cannot_ignore_a_warning_it_has_not_seen(self):
        self.file("README.md", 10)
        same = reading("README.md", 1)[0]
        self.talk(same * 4, same, fails="going_in_circles")
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(json.dumps(self.sent[-1]).count("You have read these same lines"), 1)


class Outlines(Conversation):
    def test_first_read_of_a_long_file(self):
        rows = self.file("README.md", 900, heading=300)
        rows[10:13] = ["```", "# not a heading", "```"]
        (self.project / "README.md").write_text("\n".join(rows))
        whole = [("read_file", dict(path="README.md"))]
        self.talk(whole, whole, *reading("README.md", 301), FINISHED)
        outline, first, section = [r["content"] for r in self.results()]
        head, *parts = outline.split("\n")
        self.assertIn("900 lines in all", head)
        self.assertIn("start=601", head)
        self.assertEqual(parts, ["  1: ## Part 1", "  301: ## Part 301", "  601: ## Part 601"])
        self.assertTrue(first.startswith("1\t## Part 1\n"))
        self.assertTrue(section.startswith("301\t## Part 301\n"))

    def test_short_files_and_files_without_sections_are_read_as_before(self):
        for lines, heading in ((400, 100), (900, 0)):
            self.file("README.md", lines, heading)
            self.talk([("read_file", dict(path="README.md"))], FINISHED)
            self.assertRegex(self.results()[0]["content"], r"^1\t")

    def test_a_single_heading_near_the_end_is_useful_too(self):
        (self.project / "README.md").write_text("text\n" * 500 + "## Only section\n")
        self.talk([("read_file", dict(path="README.md"))], FINISHED)
        self.assertIn("501: ## Only section", self.results()[0]["content"])

    def test_code_and_pages(self):
        code = ["import os", "", "LIMITS = {", "}", "class Shop:", "    def sell(self):", "        pass", "async def main():", "x = 1"]
        page = ["<body>", "<style>", "/* Top */", "</style>", "<script>", "  function draw(a) {", "  const add = (a) => a;",
                "  export default class Cart {", "  call(function () {});"]
        for name, rows, want in (("shop.py", code, [3, 5, 6, 8]), ("app.html", page, [1, 2, 3, 5, 6, 7, 8]), ("notes.txt", code, [])):
            self.assertEqual([n for n, _, _ in qwen_memory.entries(name, rows)], want, name)
        self.assertIsNone(qwen_memory.outline("notes.txt", code))

    def test_a_crowded_outline_is_thinned_over_the_whole_file(self):
        rows = ["<script>"] + ["  function f() {}", ""] * 1000 + ["</script>"]
        text = qwen_memory.outline("app.html", rows)
        listed = [int(row.split(":")[0]) for row in text.split("\n")[1:]]
        self.assertLessEqual(len(listed), qwen_memory.ENTRIES)
        self.assertEqual(listed[0], 1)
        self.assertGreater(listed[-1], 1900)
        self.assertIn(f"Only {len(listed)} of its 1001 sections", text)
        self.assertEqual(qwen_memory.numbered(text), [])


class Records(TrialWorkers):
    """Borrows the trial job fixture; its own tests are not run again here."""

    def test_circles_hand_over_as_usual_and_the_numbers_are_shown(self):
        (self.project / TARGET).write_text("A draft.\n")
        same = stream(frame(tool_calls=[read(dict(path=TARGET))]), end(prompt_eval_count=1234, eval_count=66))
        self.local.append([SHOW, *[same] * 4])
        self.scenario(codex=["ok"], review=[self.score(usable_as_is=False)])
        self.assertEqual(self.job(), 0)
        state = self.state()
        local, hosted = state["attempts"]
        self.assertEqual((local["stopped"], local["trial"]["stopped"], hosted["tool"]),
                         ("going_in_circles", "going_in_circles", "codex"))
        record = local["local_run"]
        self.assertEqual((record["rounds"], record["peak_context"], record["shortened"]), (4, 1300, 0))
        said = proof.show(runs.Run(self.runs()[0]), config.load(self.project))
        self.assertIn("4 rounds · peak context 1,300 tokens · reading never shortened", said)
        observation, = qwen_failures.observe([state], [])
        self.assertEqual(observation["stop"], "going_in_circles")


for name in [n for n in vars(TrialWorkers) if n.startswith("test_")]:
    setattr(Records, name, None)
del TrialWorkers


if __name__ == "__main__":
    unittest.main()
