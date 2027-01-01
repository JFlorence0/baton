"""Keep going: how a chat works through everything it was asked for, without waiting for you between jobs.

The chat model writes every job up front, with what each comes after. Each is kept here as a step, saved in the chat's file, and
once a second the app looks which can start. No model is asked for that. A step waits only for what it needs: the parts before
it, your answer to a major decision, a migration you have to run, the files another job is changing, or a used-up plan.

chat["keep"]     whether this chat keeps going (on unless it says otherwise)
chat["steps"]    the jobs asked for, in order: {"id", "name", "task", "touches", "flags", "attached", "part", "after": [part keys],
                 "needs": ["m5/d1": a decision in a message, "m6/upload": a picture, see uploads.py], "only_upload": it's done once
                 its pictures are live, and never has a job, "free": can be built before a migration was run, "state", "job": the
                 latest, "jobs": all of them, "repairs", "why": what it waits for, in words, "told": what the last summary said it was}
chat["paused"]   None, or {"why": "you", "stopped" or "failures", "at", "restored" when the chat was deleted and brought back}
chat["streak"]   parts that failed in a row
chat["nudges"], chat["holding"]  results the chat model still has to look at, and the steps that wait for that
chat["again"]    a message the chat model couldn't answer yet: {"at" or "wait", "tries"}

What a step is: waiting, starting (its job was sent off), going, resuming (being picked up again), asking (waits for your answer),
out (its plans are used up), cut (its baton died: a restart, a crash), held (Stop all stopped it), and in the end done, failed,
refused, stopped (you stopped it), or replaced and removed, which don't count any more.

Nothing starts twice. A step's job gets its number, and that is saved, before the job is sent off. After a crash in between,
what the job left behind says whether it began, and it's only sent off again, under the same number, when it didn't.
"""
import json
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from . import card, chats, chatsize, checklist, config, deleting, jobs, measurements, planning, posttests, preferences, reader, resets, reviewed, runs, shortcuts, uploads, watch

IN_A_ROW = 3      # failed parts that stop everything
CUTS = 3          # times a job whose baton died is picked up again before it counts as failed
SURE = 3          # seconds a job has to look dead before it's picked up again: it may only be saving its end
PICKED_UP = 60    # seconds a job gets to be picked up
LOST = 600        # seconds before a job that was sent off and left no trace is given up
TRIES = 3         # times baton asks the chat model to look at a result
FILE_SHOWN = 20000
UPLOADS_TOLD = 10 # the latest uploads the chat model hears about with every message
GONE = ("replaced", "removed")
SETTLED = ("done", "failed", "refused", "stopped") + GONE
KEPT = ("steps", "nudges", "holding", "again", "paused", "streak")
PAUSES = ("out", "cut", "held")  # an ended job that is picked up again by itself
ASK = re.compile(r"^[ \t]*```[ \t]*baton-ask[ \t]*\n(.*?)^[ \t]*```[ \t]*$\n?", re.M | re.S)
CHANGE = re.compile(r"^[ \t]*```[ \t]*baton-change[ \t]*\n(.*?)^[ \t]*```[ \t]*$\n?", re.M | re.S)
RUNS_IT = re.compile(r"run it yourself: (.+)")
CHANGES = {"task": str, "touches": list, "after": list, "needs": list, "needs_migration": bool}
OF_PLAN = "\n\n(This is the part {} of the plan.)"


def on(chat):
    return chat.get("keep", True)


def steps(chat):
    """The ones that count."""
    return [s for s in chat.get("steps", []) if s["state"] not in GONE]


def step_of(chat, job):
    return next((s for s in chat.get("steps", []) if job in s["jobs"]), None)


def finishing_tested(chat, run):
    """A stop requested by the page whose writer exit has yet to be confirmed."""
    pending = run and chat.get("finishing_tested", {}).get(run.id)
    if pending and run.state["status"] in card.TESTED_FINISH and pending["revision"][:2] == posttests.finish_revision(run)[:2]:
        return pending


def planned_run(flags):
    """The run that wrote the plan a part is given, or None."""
    if "--plan" not in flags:
        return None
    return Path(flags[flags.index("--plan") + 1]).parent.name


def active(chat):
    """Whether anything here is running, waiting or still to come."""
    return on(chat) and any(s["state"] not in SETTLED and not s.get("left") for s in steps(chat))


def asked(chat):
    """The message the chat model answers, or answered last: yours, or baton's own."""
    return next((m for m in reversed(chat["messages"]) if m["kind"] == "nudge" or (m["kind"] == "you" and not m["direct"])), None)


def quote(text):
    return f"“{text}”"


def listed(names):
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def clock(at, now):
    """A moment in words: the time, with the day when it isn't today."""
    at, now = datetime.fromtimestamp(at), datetime.fromtimestamp(now)
    return at.strftime("%H:%M" if at.date() == now.date() else "%a %d %b %H:%M")


class Onward:
    def __init__(self, mine, clock=time.time):
        self.chats, self.watch, self.clock = mine, mine.watch, clock
        self.outcome = jobs.outcome
        self.found = {}              # run id -> its run, as of the last look

    def spawn(self, argv, job, cwd=None):
        """Use the saved dispatch even if the app restarted before spawning."""
        chat = self.chats.of_job(job)
        timing = None
        if chat and argv[0] == "run":
            timing = next((m.get("timing") for m in chat["messages"] if m.get("job") == job and m["kind"] == "job"), None)
        elif chat:
            timing = (step_of(chat, job) or {}).get("resumption")
        return jobs.spawn(argv, job, cwd=cwd, timing=timing)

    # What the chat model or a plan asks for
    def said(self, chat, text, name, session):
        """Take in one answer whole: its words, checklist, decisions, jobs and changes. Saved at once, so a crash never leaves
        half of it. Returns what you should hear, or None."""
        cfg = self.watch.config(chat["project"])
        text, lists, unlisted = checklist.wanted(text)
        text, questions, wrong = blocks(ASK, text)
        text, changes, more = blocks(CHANGE, text)
        text, files, worst = uploads.wanted(text)
        words, asks, worse = chats.requests(text, cfg["routes"], chats.known(chat), cfg["savings"]["plan_big_chat_work"], True)
        wrong += more + worst + worse
        with self.chats.together(chat):
            this, before = asked(chat), len(chat["messages"])
            own = this["kind"] == "nudge"
            chat["took"] = this["id"]
            to_plan = next((a for a in asks if a.get("plan_first")), None)
            if words:
                self.chats.add(chat, "chat", text=words, model=name, by=session)
            if to_plan:
                if len(asks) > 1 or lists or questions:
                    self.chats.add(chat, "note", text="The chat asked for a plan and already for some of the work. Only the plan was started: the rest comes from it.")
                asks, lists, questions = [dict(to_plan, flags=planning.flags(cfg) + self.chats.carried_policy(chat))], [], []
            unlisted += [why for why in (checklist.change(chat, ask, self.watch) for ask in lists) if why]
            for why in unlisted:
                self.chats.add(chat, "note", text=f"The chat changed its checklist in a way baton doesn't accept ({why}), so that was left out.")
            refs, bad = self.ask(chat, questions)
            on_s3, worst = self.chats.uploads.take(chat, files, refs)
            refs.update(on_s3)
            wrong += bad + worst + [why for why in (self.change(chat, c, refs, own) for c in changes) if why]
            wrong += self.add(chat, asks, refs, name)
            for why in wrong if own else []:
                self.chats.add(chat, "note", text=f"The chat asked for something in a way baton doesn't accept ({why}), so that was left out.")
            if wrong and own:
                self.chats.heard(chat, "not_started")
            elif wrong:  # it can put that right itself, once, and you needn't
                self.nudge(chat, "Baton couldn't take these over from your last answer: " + "; ".join(wrong) + ". Write only what is missing again, in the right form.", [],
                           f"The chat asked for something in a way baton doesn't accept ({'; '.join(wrong)}), so it's asked to put that right.",
                           this.get("routing_policy"))
            if own and len(chat["messages"]) == before:
                self.chats.add(chat, "note", text="The chat looked, and nothing has to change.")
        return None if own or asks or refs or wrong else "reply"

    def ask(self, chat, questions):
        """Put major decisions to you, all in one box. Returns ({its id: where it's kept}, [what's wrong])."""
        items, wrong = [], []
        for q in questions:
            options = q.get("options", []) if isinstance(q, dict) else None
            if not isinstance(q, dict) or not isinstance(q.get("question"), str) or not q["question"].strip() or not isinstance(options, list) or not all(isinstance(o, str) for o in options):
                wrong.append("a decision needs a question, and its options as a list")
                continue
            name = str(q.get("id") or f"d{len(items) + 1}")
            items.append({"id": name if name not in [i["id"] for i in items] else f"{name}-{len(items) + 1}", "question": q["question"].strip()[:2000], "options": [o.strip()[:300] for o in options if o.strip()][:8], "answer": None})
        if not items:
            return {}, wrong
        m = self.chats.add(chat, "decisions", items=items)
        self.chats.heard(chat, "decisions")
        return {i["id"]: f"{m['id']}/{i['id']}" for i in items}, wrong

    def add(self, chat, asks, refs, prepared=None, *, plan=None):
        """Queue jobs. Returns what couldn't be taken over, in words."""
        fresh, wrong = [], []
        new = [ask["part"] for ask in asks if ask.get("part") and not checklist.named(chat, ask["part"]) and not re.fullmatch(r"p\d+", ask["part"])]
        if new and (len(asks) > 1 or chat.get("parts")):  # it named its parts and left the list out
            checklist.change(chat, {"title": "", "parts": [{"id": "", "name": checklist.plain(n)} for n in dict.fromkeys(new)]}, self.watch)
        for ask in asks:
            step, why = self.step(chat, ask, refs)
            if why:
                wrong.append(why)
            elif step:
                if prepared:
                    step["prepared"] = prepared
                if (prepared or plan) and not any(f.startswith(preferences.FLAG) for f in step["flags"]):
                    # A plan's parts keep the choice its planning job was made with.
                    step["flags"] += (preferences.flags(runs.Run(runs.home() / "runs" / plan).state.get("routing_policy")) if plan else
                                      self.chats.carried_policy(chat, planned_run(step["flags"])))
                fresh.append(step)
        needed = {ref for s in fresh for ref in s["needs"]}
        for ref in refs.values():  # a decision or an upload nobody named: then everything asked for with it waits
            for s in fresh if ref not in needed else []:
                s["needs"].append(ref)
        had = chat.setdefault("steps", [])
        for s in fresh:
            for old in had:
                if s["part"] and old["part"] == s["part"] and (old["state"] in ("failed", "refused", "stopped") or (old["state"] == "waiting" and not old["jobs"])):
                    old["state"] = "replaced"  # another try at that part, or new words for one that hadn't begun
        for s in fresh:
            chat["queued"] = chat.get("queued", 0) + 1
            preparation = ("single" if len(fresh) == 1 else "shared") if prepared else None
            timing = s["timing"] = (measurements.submission(s["made"], chat=chat["id"], plan=plan)
                                    if plan else self.chats.job_timing(chat, preparation))
            timing.update(queued=s["made"], step=f"s{chat['queued']}")
            measurements.waiting(timing, "scheduler", s["made"])
            had.append(dict(s, id=f"s{chat['queued']}"))
        for s in [x for x in had if x["part"] and x["state"] == "waiting" and round_in_circles(chat, x)]:
            s["state"] = "removed"
            wrong.append(f"{quote(s['name'])} would come after itself")
        self.chats.save(chat)
        return wrong

    def step(self, chat, ask, refs):
        """(a job request as a step, None), or (None, what's wrong with it). Both are None when it only asks for an upload: that is a card
        now, and there's no part to show it on."""
        key = checklist.named(chat, ask["part"]) if ask.get("part") else None
        name = ask.get("part") or chats.short(ask["task"], 80)
        if ask.get("part") and not key and chat.get("parts"):
            return None, f"the part {quote(chats.short(ask['part'], 80))} isn't on the checklist"
        after, needs, why = self.links(chat, ask, refs)
        if why:
            return None, why
        part = checklist.of(chat, key)
        flags = ask.get("flags") or planning.part_flags(part and (chat["plan"]["run"] if planning.unused(chat) else part.get("plan")))
        on_s3, only, why = self.pictures(chat, ask["task"], flags, name)
        if why or (only and not key):
            return None, why
        return {"name": part["name"] if part else name, "task": ask["task"], "touches": list(ask.get("touches", [])), "flags": list(flags), "attached": list(ask.get("attached", ())),
                "part": key, "after": [k for k in after if k != key], "needs": list(dict.fromkeys(needs + on_s3)), "free": ask.get("needs_migration") is False, "state": "waiting", "job": None, "jobs": [],
                "repairs": 0, "why": "", "made": self.clock(), **chats.with_some(only_upload=only)}, None

    def pictures(self, chat, task, flags, name=""):
        """What a step's task says about pictures on S3, as uploads.asked() has it. Work that is only planned, and the text of an exact
        replacement, asks for nothing itself."""
        if planning.FLAG in flags or shortcuts.is_exact({"flags": flags}):
            return [], False, None
        return self.chats.uploads.asked(chat, task.removesuffix(OF_PLAN.format(quote(name))))

    def again(self, chat, m):
        """A job from before this chat kept going, held or refused then, that you start now."""
        chat["queued"] = chat.get("queued", 0) + 1
        part = checklist.of(chat, m.get("part"))
        return {"id": f"s{chat['queued']}", "timing": m.get("timing") or measurements.submission(self.clock()),
                "name": part["name"] if part else chats.short(m["task"], 80), "task": m["task"], "touches": m["touches"], "flags": [f for f in m["flags"] if f != "--keep-going"],
                "attached": list(m.get("attached", ())), "prepared": m.get("prepared"), "part": m.get("part") if part else None, "after": [], "needs": list(m.get("uploads", ())), "free": True, "state": "waiting", "job": None, "jobs": [], "repairs": 0, "why": "", "made": self.clock()}

    def links(self, chat, ask, refs):
        """(the parts it comes after, the decisions and uploads it needs, None), or what's wrong."""
        after = [(name, checklist.named(chat, name)) for name in ask.get("after") or []]
        lost = [name for name, key in after if not key]
        if lost:
            return [], [], f"{quote(chats.short(ask.get('part') or ask.get('task') or '', 80))} comes after {quote(chats.short(lost[0], 80))}, which isn't on the checklist"
        known = {}
        for m in chat["messages"]:  # the latest with an id is the one that's meant
            known.update({i["id"]: f"{m['id']}/{i['id']}" for i in m["items"]} if m["kind"] == "decisions" else {m["upload"]: uploads.ref(m)} if m["kind"] == "upload" else {})
        known.update(refs)
        lost = [d for d in ask.get("needs") or [] if d not in known]
        if lost:
            return [], [], f"there's no decision or upload {quote(str(lost[0])[:80])}"
        return list(dict.fromkeys(key for _, key in after)), list(dict.fromkeys(known[d] for d in ask.get("needs") or [])), None

    def change(self, chat, c, refs, own):
        """The chat changes, removes or answers something that is still waiting. Returns what's wrong, or None."""
        if "decision" in c:
            if own:
                return "only the person can answer a decision"
            m, item = next(((m, i) for m in reversed(chat["messages"]) if m["kind"] == "decisions" for i in m["items"] if i["id"] == c["decision"] and i["answer"] is None), (None, None))
            if not item or not isinstance(c.get("answer"), str) or not c["answer"].strip():
                return "there's no open decision with that id, or no answer to it"
            item["answer"] = c["answer"].strip()[:2000]
            self.answered_waits(chat)
            self.chats.add(chat, "note", text=f"Your answer to {quote(item['question'])}: {item['answer']}")
            return None
        key = checklist.named(chat, c["part"]) if isinstance(c.get("part"), str) else None
        if not key:
            return "a change has to name a part of the checklist"
        name, mine = checklist.of(chat, key)["name"], [s for s in steps(chat) if s["part"] == key]
        if any(s["state"] != "waiting" for s in mine):
            return f"{quote(name)} has already started, so it can't be changed"
        if c.get("remove") is True:
            self.unlist(chat, key)
            checklist.press(chat, key, "remove")
            self.chats.add(chat, "note", text=f"The chat took {quote(name)} off the list.")
            if own:
                chat.setdefault("own", []).append(f"{quote(name)} was taken off the list, because of what an earlier part found.")
            return None
        fresh = {k: v for k, v in c.items() if k != "part"}
        if not mine or not fresh or any(k not in CHANGES or not isinstance(v, CHANGES[k]) or (CHANGES[k] is list and not all(isinstance(x, str) for x in v)) for k, v in fresh.items()) or not fresh.get("task", "x").strip():
            return f"what should change about {quote(name)} isn't clear" if mine else f"{quote(name)} has no job yet to change"
        after, needs, why = self.links(chat, dict(fresh, part=name), refs)
        on_s3, only, why = self.pictures(chat, fresh["task"], mine[0]["flags"]) if "task" in fresh and not why else ([], False, why)
        if why:
            return why
        for s in mine:
            before = s["after"]
            s.update({k: fresh[k] for k in ("task", "touches") if k in fresh}, **({"after": [k for k in after if k != key]} if "after" in fresh else {}),
                     **({"needs": needs} if "needs" in fresh else {}), **({"free": not fresh["needs_migration"]} if "needs_migration" in fresh else {}))
            if "task" in fresh:
                s["only_upload"] = only
            elif "needs" in fresh:  # its task still talks about the same pictures
                on_s3 = [uploads.ref(m) for m in uploads.mentioned(chat, s["task"]).values()]
            s["needs"] = list(dict.fromkeys(s["needs"] + on_s3))
            if round_in_circles(chat, s):
                s["after"] = before
                return f"{quote(name)} would come after itself"
        self.chats.add(chat, "note", text=f"The chat changed what {quote(name)} will do.")
        return None

    def unlist(self, chat, key):
        """A part goes off the list, so what was still to be done for it isn't. What runs, runs on."""
        for s in chat.get("steps", []):
            if s["part"] == key and s["state"] == "waiting":
                s["state"] = "removed"

    def take_plan(self, chat, run):
        """Make the checklist and the jobs of a finished plan. Returns why that can't be done from what it wrote, or None."""
        plan = planning.for_baton(run)
        if not plan:
            return "it didn't end with its parts in a form baton can read"
        asks, names = [], [checklist.plain(p["name"]) for p in plan["parts"]]
        for p, name in zip(plan["parts"], names):
            ask, why = chats.vetted({"task": p.get("task") or name, "touches": p.get("touches", []), "part": name, "after": [checklist.plain(a) if isinstance(a, str) else a for a in p.get("after") or []],
                                     "needs": p.get("needs") or [], "needs_migration": p.get("needs_migration", True)}, self.watch.config(chat["project"])["routes"], on=True)
            if why or not name:
                return f"{quote(name)}: {why or 'it has no name'}"
            asks.append(dict(ask, task=ask["task"] + OF_PLAN.format(quote(name))))
        gone = [a for ask in asks for a in ask.get("after", []) if not any(checklist.same(a, n) for n in names)]
        ids = [str(d.get("id")) for d in plan["decisions"] if isinstance(d, dict)]
        gone += [d for ask in asks for d in ask.get("needs", []) if d not in ids]
        if gone or len(set(n.casefold() for n in names)) < len(names):
            return f"a part names {quote(gone[0])}, which isn't in it" if gone else "two of its parts have the same name"
        why = checklist.change(chat, {"title": checklist.plain(plan["title"], checklist.TITLE), "parts": [{"id": "", "name": n} for n in names]}, self.watch)
        if why:
            self.chats.add(chat, "note", text=f"Not every part of the plan is on the checklist: {why}.")
        refs, wrong = self.ask(chat, plan["decisions"])
        for why in wrong + self.add(chat, asks, refs, plan=run.id):
            self.chats.add(chat, "note", text=f"A piece of the plan was left out: {why}.")
        return None

    # Once a second
    def tick(self, chat, found):
        """Take in what ended, start what can start, and say when it's all finished. Called with the chats' lock held."""
        if not on(chat):
            return self.pictures_done(chat)
        if not (chat.get("steps") or chat.get("again") or chat.get("nudges")):
            return
        before, self.found = json.dumps([chat.get(k) for k in KEPT]), found
        with self.chats.together(chat):  # what a job led to is saved whole, or not at all
            for s in steps(chat):
                if s["state"] not in ("waiting", "done") or s.get("finished_by_person"):
                    self.follow(chat, s, found)
        self.move(chat, found)
        if not (chat.get("leaving") or deleting.in_undo(chat)):  # one on its way out asks and says nothing more
            self.answer_again(chat)
            self.finish(chat, found)
        if json.dumps([chat.get(k) for k in KEPT]) != before:
            self.chats.save(chat)

    def follow(self, chat, s, found):
        """What became of a step's job."""
        if s["job"] in self.chats.moving or finishing_tested(chat, found.get(s["job"])):
            return  # the page is stopping it or picking it up
        live = next((j for j in reversed(s["jobs"]) if j in found and watch.status_of(found[j]) == "running"), None)
        if live:
            s.pop("finished_by_person", None)
            if s["state"] != "going" or s["job"] != live:  # also one you picked up yourself
                for m in chat["messages"] if s["state"] == "asking" else []:
                    if m["kind"] == "migration" and m["step"] == s["id"] and m["asks"] and not m.get("done"):
                        m["done"] = self.clock()  # you answered on the job itself
                s.update(state="going", job=live, why="repairing it" if s["repairs"] else "")
                for k in ("cut_at", "wait", "ended", "resumption"):
                    s.pop(k, None)
            return
        run = found.get(s["job"])
        if s["state"] in SETTLED or s["state"] == "asking" or s["state"] in PAUSES:
            if run and mark(run) != s.get("mark"):  # you picked it up yourself, and it ended before this look
                self.ended(chat, s, run, watch.status_of(run))
            return
        if not run:
            return self.not_there(chat, s)
        if s["state"] == "resuming" and mark(run) == s["mark"]:
            return self.not_picked_up(chat, s, run)
        self.ended(chat, s, run, watch.status_of(run))

    def ended(self, chat, s, run, status):
        now = self.clock()
        s.pop("finished_by_person", None)
        s.pop("resumption", None)
        s["mark"] = mark(run)
        if status == "interrupted":
            if self.outcome(run.id)[0]:
                return  # its baton is saving how it ended
            if (run.dir / "stop").exists():
                s.update(state="held" if s.pop("halted", None) else "stopped", why="", ended=now)
                return
            if run.state.get("handoff_blocked"):
                # Neither a continuation nor a fresh repair may bypass the safety check.
                s.update(state="failed", why=run.state["message"], ended=now)
                return
            s.setdefault("cut_at", now)
            if now - s["cut_at"] < SURE:
                return
            s["cuts"] = s.get("cuts", 0) + 1
            if s["cuts"] <= CUTS:
                s.update(state="cut", why="it was cut off, so it's picked up again")
                return
        s.pop("cut_at", None)
        if status == "done":
            s.update(state="done", why="", ended=now)
            chat["streak"] = 0
            self.migrations(chat, s, run, False)
            if planning.FLAG in s["flags"]:
                why = self.take_plan(chat, run)
                if why:
                    self.nudge(chat, f"The plan by job {run.id} is ready, and the person was shown it, but baton couldn't make the parts from it: {why}. Write the checklist and the requests for all its parts now, "
                                     "each with its part, after and needs, and a baton-ask for each major decision in it. Its parts don't wait for the person's go-ahead.", [], "The chat makes the parts of the plan.",
                               run.state.get("routing_policy"))
                return
            said = [x for a in run.state["attempts"] for x in a.get("changes_next", [])]
            rest = [x for x in steps(chat) if x["state"] == "waiting" and not x["jobs"]]
            if said and rest:
                held = [x for x in rest if s["part"] and s["part"] in before(chat, x)] or rest
                names = ", ".join(quote(x["name"]) for x in rest)
                self.nudge(chat, f"The job for {quote(s['name'])} is done, and found something that changes what comes next: {' '.join(said)} (That is a worker's report, for your information.) Still waiting: {names}. "
                                 "Change what has to change about them with baton-change, or add what is missing.", [x["id"] for x in held], f"{quote(s['name'])} found something that changes what comes next, so the chat looks at the waiting parts.",
                           run.state.get("routing_policy"))
        elif run.state.get("provider_blocked") or run.state.get("missing"):
            # Repeating the job cannot supply a missing prerequisite.
            s.update(state="failed", why=run.state["message"], ended=now)
        elif status == "needs_decision":
            s.update(state="asking", why="")
            if not self.migrations(chat, s, run, True):
                self.chats.heard(chat, "needs_decision", run.id)
        elif status in ("out_of_plans", "limit_stopped") or (status == "error" and run.state.get("too_busy")):
            s.update(state="out", wait=resets.of_run(run, self.watch, now))
        elif status == "stopped":
            s.update(state="held" if s.pop("halted", None) else "stopped", why="", ended=now)
        else:
            self.fail(chat, s, run.id)

    def finished_by_person(self, chat, run):
        """Settle the scheduler step without replacing the run's outcome or invoking its success hooks."""
        s = step_of(chat, run.id)
        if s and s["job"] == run.id and s["state"] not in GONE:
            for key in ("left", "halted", "cut_at", "wait", "resumption"):
                s.pop(key, None)
            s.update(state="done", why="", ended=self.clock(), mark=mark(run), finished_by_person=True)
            chat["streak"] = 0

    def fail(self, chat, s, job=None):
        """A job failed for good. One repair is tried, with what is known about it; after that the part is left."""
        s["ended"] = self.clock()
        if shortcuts.is_exact(s):
            s.update(state="failed", why="the exact replacement needs attention")
            return
        if not s["repairs"]:
            if job:
                s["timing"] = measurements.submission(s["ended"], chat=chat["id"], step=s["id"])
            s.update(state="waiting", repairs=1, repair=job, why="it failed, so baton tries one repair")
            return
        s.update(state="failed", why="failed, also after a repair")
        chat["streak"] = chat.get("streak", 0) + 1
        if chat["streak"] >= IN_A_ROW and not chat.get("paused"):
            self.halt(chat, "failures")
            self.chats.add(chat, "halted", text=f"{IN_A_ROW} parts in a row failed, so everything was stopped. Look at what went wrong first. “Carry on” starts the rest again.")
            self.chats.heard(chat, "halted")

    def not_there(self, chat, s):
        """A job that was sent off and has no run yet: still choosing its route, turned away, or never really started."""
        m = next((m for m in chat["messages"] if m.get("job") == s["job"] and m["kind"] == "job"), None)
        if not m or not m["starting"]:
            s.update(state="stopped", why="its folder is gone", ended=self.clock())
            return
        going, code, text = self.outcome(s["job"])
        if not going and code is None:
            going, code, text = self.outcome(s["job"])  # it may have ended in between
        if going or ((runs.home() / "runs" / s["job"]).exists() and self.clock() - m["at"] < PICKED_UP):
            return
        if code is None:
            began = (jobs.folder() / f"{s['job']}.log").exists()
            if began and not jobs.who(s["job"]) and self.clock() - m["at"] < LOST:
                return  # it was sent off in the very moment the app died, so it may be alive: its run or its end will show
            if self.chats.deleting.holds(chat, s):
                return
            s["sent"] = s.get("sent", 0) + 1
            if s["sent"] <= CUTS and not (runs.home() / "runs" / s["job"]).exists():
                self.chats.send_off(chat, m)  # the same number, so it can't become two
                return
            text = "Baton ended before the job started, and didn't say why."
        if code == 5:  # its route asks first when a plan runs high; a chat that keeps going doesn't stop for that
            if s.get("timing"):
                s["timing"].setdefault("prior_dispatches", []).append(m["job"])
            chat["messages"].remove(m)
            deleting.spent(chat, m["job"])
            s.update(state="waiting", job=None, jobs=s["jobs"][:-1], flags=s["flags"] + ["--no-balance"])
            s.setdefault("decided", []).append("Started although a plan was running high, instead of asking you first.")
        elif code == 130:
            if s.get("timing"):
                s["timing"].setdefault("prior_dispatches", []).append(m["job"])
            chat["messages"].remove(m)
            deleting.spent(chat, m["job"])
            halted = s.pop("halted", None)
            s.update(state="waiting" if halted else "stopped", job=None, jobs=s["jobs"][:-1], why="", ended=self.clock())
        else:
            kind = self.chats.turned_away(chat, m, code, text)
            if kind == "refused":
                s.update(state="refused", why="", ended=self.clock(), said=RUNS_IT.findall(text))
            else:
                if s.get("timing"):
                    s["timing"].setdefault("prior_dispatches", []).append(m["job"])
                self.fail(chat, s)

    def not_picked_up(self, chat, s, run):
        """`baton continue` was sent off, and the run is still as it was."""
        going, code, text = self.outcome(run.id)
        if going:
            return
        if not s["sent_off"] and jobs.who(run.id) == s["was"]:
            return None if self.chats.deleting.holds(chat, s) else self.send_again(chat, s)  # the app died before it was
        if code is None and self.clock() - s["at"] < PICKED_UP:
            return
        s["why"] = "it couldn't be picked up again"
        self.fail(chat, s, run.id)

    # Starting
    def busy(self, project, found):
        """What runs in this project now, or is about to: [{'job', 'task', 'touches'}]."""
        out = {m["job"]: m for m in self.chats.going(project)}
        for chat in self.chats.all.values():
            if chat["project"] == project:
                for m in chat["messages"]:
                    if m["kind"] == "job" and finishing_tested(chat, found.get(m["job"])):
                        out[m["job"]] = m
            for s in steps(chat) if chat["project"] == project and on(chat) else []:
                if s["state"] == "resuming" and planning.FLAG not in s["flags"]:
                    out[s["job"]] = {"job": s["job"], "task": s["task"], "touches": s["touches"], "name": s["name"]}
        return list(out.values())

    def pictures_done(self, chat):
        """A part that is only an upload never has a job: it's done once its pictures are live. With Keep going off nothing else moves here."""
        for s in steps(chat):
            if s["state"] != "waiting" or not s.get("only_upload"):
                continue
            kind, why = uploads.stands(chat, s["needs"])
            if not kind:
                s.pop("left", None)
                measurements.waiting(s["timing"], None, self.clock())
                s.update(state="done", why="", ended=self.clock())
                self.chats.save(chat)
            elif not on(chat) and s["why"] != why:
                s["why"] = why
                self.chats.save(chat)

    def move(self, chat, found):
        """Start every step that can, in the order they were asked for. Each of the others says what it waits for."""
        self.pictures_done(chat)
        busy = self.busy(chat["project"], found)
        for s in steps(chat):
            s.pop("left", None)
        for s in steps(chat):
            again = s["state"] in PAUSES or (s["state"] == "asking" and s.get("answer"))
            if s["state"] != "waiting" and not again:
                continue
            kind, why = (None, "") if again else self.needs(chat, s, found)
            holds = kind != "left" and self.chats.deleting.holds(chat, s)
            if holds:
                kind, why = "held", holds
            if not kind:
                kind, why = self.room(chat, s, busy, again)
            key = "resumption" if again else "timing"
            if key not in s:
                s[key] = measurements.submission(self.clock() if again else s.get("made", self.clock()))
            human = kind in ("you", "migration") or (kind == "paused" and chat["paused"]["why"] == "you")
            measurements.waiting(s[key], kind, self.clock(), human=human)
            if kind:
                s["why"] = why
                if kind == "left":
                    s["left"] = True
                continue
            if again:
                self.resume(chat, s, found[s["job"]])
            elif not self.launch(chat, s, found):
                continue
            if planning.FLAG not in s["flags"]:
                busy.append({"job": s["job"], "task": s["task"], "touches": s["touches"], "name": s["name"]})

    def needs(self, chat, s, found):
        """(what kind of thing it waits for, in words) before it may begin, or (None, "")."""
        part = checklist.of(chat, s["part"])
        if part and part["set"] == "done":
            return "left", "you ticked it, so it isn't started"
        picture, picture_why = uploads.stands(chat, s["needs"])
        if picture == "left":
            return picture, picture_why
        stand =[self.part_stands(chat, key, found) for key in s["after"]]
        left = [why for how, why in stand if how == "left"]
        if left:
            return "left", f"skipped: {left[0]}"
        waits = [why for how, why in stand if how == "wait"]
        if waits:
            return "after", f"comes after {listed(waits)}"
        answers = {f"{m['id']}/{i['id']}": i["answer"] for m in chat["messages"] if m["kind"] == "decisions" for i in m["items"]}
        on_s3 = [uploads.ref(m) for m in uploads.cards(chat)]
        if any(answers.get(ref) is None for ref in s["needs"] if ref not in on_s3):
            return "you", "waits for your answer"
        if picture:
            return picture, picture_why
        written = [m for m in chat["messages"] if m["kind"] == "migration" and not m.get("done") and m["part"] in before(chat, s)]
        if written and not s["free"]:
            return "migration", f"waits until you've run the migration of {quote(written[0]['name'])}"
        if s["id"] in chat.get("holding", []):
            return "look", "the chat is looking at what changed"
        return None, ""

    def part_stands(self, chat, key, found):
        """How a part before it stands: ('done', ''), ('wait', its name) or ('left', why it won't be done by itself)."""
        part = checklist.of(chat, key)
        if part and any(p["part"] == key and finishing_tested(chat, found.get(j)) for j, p in chat.get("finishing_tested", {}).items()):
            return "wait", quote(part["name"])
        if not part or part["set"] == "done":
            return "done", ""  # taken off the list, or ticked: that's yours to say
        name, mine = quote(part["name"]), [s for s in steps(chat) if s["part"] == key]
        if part["set"] == "open":
            return "left", f"you unticked {name}"
        if not mine:
            state = checklist.one(part, chat, found, self.watch)["state"] if part["jobs"] else "none"  # from before this chat kept going
            return ("done", "") if state == "done" else ("wait", name) if state in ("working", "waiting") else ("left", f"{name} has no job" if state == "none" else f"{name} isn't done")
        for s in mine:
            if s["state"] in ("failed", "refused", "stopped"):
                return "left", {"failed": f"{name} failed", "refused": f"{name} was refused", "stopped": f"{name} was stopped"}[s["state"]]
        for s in mine:
            if s["state"] == "waiting":
                if uploads.stands(chat, s["needs"])[0] == "left" or any(self.part_stands(chat, k, found)[0] == "left" for k in s["after"]):
                    return "left", f"{name} was skipped"
        return ("done", "") if all(s["state"] == "done" for s in mine) else ("wait", name)

    def room(self, chat, s, busy, again):
        """The same, for what every job needs: not paused, a plan that isn't out, files nobody else is changing, and a free place."""
        now = self.clock()
        if chat.get("paused"):
            return "paused", "paused" if chat["paused"]["why"] == "you" else "stopped for now"
        if s["state"] == "out":
            s["tool"] = resets.back(s["wait"], self.watch, now)
            if not s["tool"]:
                return "plans", self.plans_say(s["wait"], now)
        elif not again:
            shut = self.shut(chat, now)
            if shut:
                return "plans", self.plans_say(shut, now)
        if planning.FLAG in s["flags"]:
            return None, ""  # it changes nothing, so it's in nobody's way
        clash = next((b for b in busy if b["job"] != s["job"] and chats.overlap(b["touches"], s["touches"])), None)
        if clash:
            return "files", f"may change the same files as {quote(chats.short(clash.get('name') or clash['task'], 60))}, so it comes after it"
        if len(busy) >= chats.AT_ONCE:
            return "room", f"{chats.AT_ONCE} jobs are running, the most at once"
        return None, ""

    def shut(self, chat, now):
        """What a new job would wait for while every plan this project can use is out, or None."""
        out = {}
        for other in self.chats.all.values():
            for s in steps(other) if on(other) else []:
                for tool, t in s["wait"]["tools"].items() if s["state"] == "out" else []:
                    if not t["until"] or now < t["until"] + resets.MARGIN:
                        out[tool] = (t["hit"], t["until"])
        if not out or resets.usable(self.watch.config(chat["project"])) - set(out):
            return None
        looks = [s["wait"]["look"] for other in self.chats.all.values() if on(other) for s in steps(other) if s["state"] == "out"]
        return dict(resets.wait(out, now), look=min(looks))

    @staticmethod
    def plans_say(wait, now):
        at, known = resets.soonest(wait)
        return f"every plan is out, until {clock(at, now)}" if known else f"every plan is out, and baton looks again at {clock(at, now)}"

    def launch(self, chat, s, found):
        """A new job for a step. Its number is saved before it's sent off."""
        flags = s["flags"] + ["--keep-going"] + (["--repair", s["repair"]] if s.get("repair") in found else [])
        said = [(i["question"], i["answer"]) for m in chat["messages"] if m["kind"] == "decisions" for i in m["items"] if f"{m['id']}/{i['id']}" in s["needs"]]
        task = s["task"] + ("\n\nThe person decided:\n" + "\n".join(f"- {q} {a}" for q, a in said) if said else "") + uploads.confirmed(chat, s["needs"])
        job = runs.new_id()
        s.update(state="starting", job=job, jobs=s["jobs"] + [job], why="repairing it" if s["repairs"] else "", sent=0)
        s.pop("ended", None)
        try:
            self.chats.launch(chat, task, s["touches"], flags, s["attached"], s["part"], job,
                              prepared=s.get("prepared"), timing=s.get("timing"))
        except chats.No as e:
            s.update(state="failed", why=str(e).rstrip("."), jobs=s["jobs"][:-1], job=s["jobs"][-2] if len(s["jobs"]) > 1 else None, ended=self.clock())
            self.chats.add(chat, "note", text=f"{quote(s['name'])} couldn't start: {e}")
            return False
        return True

    def resume(self, chat, s, run):
        """Pick a step's job up again: its plan is back, it was cut off, or you answered it."""
        flags, answer, state = [], s.pop("answer", None), s["state"]
        if state == "out":
            key = resets.choice(self.watch.config(chat["project"]), run, s.pop("tool", None))
            flags = ["--on", key] if key else []
            s.pop("wait", None)
        if answer:
            flags = [x for name in answer.get("pictures", []) for x in ("--picture", str(self.chats.files(chat, [name])[0]))]
        text = answer and (" -" if answer["text"] == "-" else answer["text"])  # a bare - would mean stdin
        s.update(state="resuming", why="", argv=["continue", *flags, "--", run.id] + ([text] if text else []), mark=mark(run), was=jobs.who(run.id), at=self.clock(), sent_off=False)
        checklist.picked_up(chat, run.id)
        self.chats.save(chat)
        self.send_again(chat, s)

    def send_again(self, chat, s):
        child = self.spawn(s["argv"], s["job"], cwd=chat["project"])
        s["sent_off"], s["at"] = True, self.clock()
        self.chats.save(chat)
        threading.Thread(target=child.wait, daemon=True).start()

    # What needs you
    def migrations(self, chat, s, run, asks):
        """Show the migrations a job wrote, with the button that says you ran them. Returns whether there are any."""
        had = {(i["file"], i["command"]) for m in chat["messages"] if m["kind"] == "migration" and m["step"] == s["id"] for i in m["items"]}
        wrote = {i["file"]: i for j in s["jobs"] if j in self.found for i in card.migrations(self.found[j])}  # a repaired job's too
        items = [dict(i, text=self.look_in(chat["project"], i["file"])) for i in wrote.values() if (i["file"], i["command"]) not in had]
        if not items:
            return False
        m = self.chats.add(chat, "migration", job=run.id, step=s["id"], part=s["part"], name=s["name"], items=items, asks=asks)
        if asks or any(m["part"] and m["part"] in before(chat, x) and not x["free"] and x["state"] == "waiting" for x in steps(chat)):
            self.chats.heard(chat, "migration")
        return True

    @staticmethod
    def look_in(project, name):
        """A migration's text, to show with it. Only from inside the project, and never a hidden file."""
        try:
            root = Path(project).resolve()
            path = (root / name).resolve()
            inside = str(path.relative_to(root))
            if name and reader.shown(inside) and path.is_file():
                with open(path, errors="replace") as f:
                    return f.read(FILE_SHOWN)
        except (OSError, ValueError):
            pass
        return ""

    def migrated(self, chat, message_id):
        """You ran it."""
        m = next((m for m in chat["messages"] if m["id"] == message_id and m["kind"] == "migration"), None)
        if not m or m.get("done"):
            raise chats.No("You already said so." if m else "There's no such migration.")
        chat["updated"] = m["done"] = self.clock()
        self.answered_waits(chat)
        s = next((s for s in chat.get("steps", []) if s["id"] == m["step"]), None)
        if s and m["asks"] and s["state"] == "asking":
            s["resumption"] = measurements.submission(m["done"])
            s["answer"] = {"text": "I've run the migration: " + "; ".join(i["command"] or i["file"] for i in m["items"])}
        self.chats.save(chat)

    def decide(self, chat, message_id, given):
        """Your answers to the decisions in one box. Those you leave open stay open."""
        m = next((m for m in chat["messages"] if m["id"] == message_id and m["kind"] == "decisions"), None)
        given = {k: v.strip()[:2000] for k, v in given.items() if isinstance(v, str) and v.strip()} if isinstance(given, dict) else {}
        items = [i for i in m["items"] if i["id"] in given and i["answer"] is None] if m else []
        if not items:
            raise chats.No("There's no open decision there, or no answer to it.")
        for i in items:
            i["answer"] = given[i["id"]]
        chat["updated"] = self.clock()
        self.answered_waits(chat)
        self.chats.save(chat)

    def answered_waits(self, chat):
        """Stop the person's clock on receipt, even if the next tick is much later."""
        for s in steps(chat):
            waits = (s.get("timing") or {}).get("waits")
            if (s["state"] == "waiting" and waits and waits[-1]["reason"] in ("you", "migration")
                    and "ended" not in waits[-1]):
                kind, _ = self.needs(chat, s, self.found)
                measurements.waiting(s["timing"], kind or "scheduler", self.clock(), human=kind in ("you", "migration"))

    def hold_answer(self, chat, run, text, names):
        """Keep your answer to a job until it may go on, when it can't right now. Returns whether that was needed."""
        s = step_of(chat, run.id)
        if not on(chat) or not s or s["state"] != "asking" or s["job"] != run.id or not (self.chats.deleting.holds(chat, s) or self.room(chat, s, self.busy(chat["project"], {}), True)[0]):
            return False
        s["answer"] = {"text": text, "pictures": list(names)}
        s["resumption"] = measurements.submission(self.clock())
        self.chats.save(chat)
        return True

    # Your switches
    def switch(self, chat, to):
        """Keep going, on or off. Off hands you back what hasn't started, each with its button, as it was before."""
        if to == on(chat):
            return
        chat["keep"] = to
        for s in steps(chat) if not to else []:
            on_s3 = [uploads.ref(m) for m in uploads.of(chat, s["needs"])]
            picture, _ = uploads.stands(chat, on_s3)
            if s["state"] == "waiting" and not s.get("only_upload") and (not s.get("left") or picture == "left"):
                timing = s.get("timing") or measurements.submission(self.clock())
                measurements.waiting(timing, "held", self.clock(), human=True)
                # It starts by itself only when its pictures are all it waits for
                alone = bool(picture) and not self.needs(chat, dict(s, needs=[ref for ref in s["needs"] if ref not in on_s3]), self.found)[0]
                self.chats.add(chat, "held", task=s["task"], touches=s["touches"], flags=s["flags"], timing=timing,
                               text="You turned Keep going off before this one started. " + (uploads.until(chat, on_s3) if alone else "Start it when you want."),
                               **chats.with_some(attached=s["attached"], part=s["part"], uploads=on_s3, waits=alone))
        kept = [s for s in steps(chat) if s.get("only_upload") and s["state"] in ("waiting", "done")]  # they never have a job to hand back
        for s in kept:
            if s["state"] == "done":
                s["told"] = stands(s)
        chat.update(steps=kept, nudges=[], holding=[], again=None, paused=None, streak=0)
        self.chats.save(chat)

    def pause(self, chat, why="you"):
        chat["paused"] = {"why": why, "at": self.clock()}
        self.chats.save(chat)

    def carry_on(self, chat):
        chat["paused"], chat["streak"] = None, 0
        self.chats.save(chat)

    def restored(self, chat):
        """A deleted chat is back. Whatever could go on in it by itself waits for Carry on."""
        if on(chat) and (chat.get("again") or chat.get("nudges") or any(s["state"] not in SETTLED for s in steps(chat))):
            chat["paused"] = dict(chat.get("paused") or {"why": "you", "at": self.clock()}, restored=True)

    def halt(self, chat, why="stopped"):
        """Stop all: nothing new starts, and what runs is stopped with its worker. Each can be picked up again."""
        self.pause(chat, why)
        for s in steps(chat):
            if s["state"] in ("starting", "going", "resuming"):
                s["halted"] = True
                threading.Thread(target=self.stop_job, args=(s["job"],), daemon=True).start()
        self.chats.save(chat)

    def stop_job(self, job):
        self.chats.moving.add(job)
        try:
            try:
                run = runs.Run(runs.home() / "runs" / job)
            except (OSError, ValueError):
                if jobs.stop_starting(job):
                    return
                run = runs.Run(runs.home() / "runs" / job)  # it began in that very moment
            jobs.stop(run)
        except (OSError, ValueError):
            pass  # it never began, or is gone
        finally:
            self.chats.moving.discard(job)

    # Asking the chat model, only when a result changes what comes next
    def nudge(self, chat, text, holds, say, policy=None):
        """Something the chat model has to look at. The steps in holds wait for it. policy is the routing choice of the
        request that led to this, which isn't always your latest one."""
        chat.setdefault("nudges", []).append({"text": text, "say": say, "policy": preferences.validate(policy)})
        chat["holding"] = list(dict.fromkeys(chat.get("holding", []) + holds))

    def answer_again(self, chat):
        """Ask the chat model what's left to ask: a message its plans were out for, or what a result changed."""
        if chat["busy"] or (chat.get("paused") or {}).get("restored"):
            return
        again, now = chat.get("again"), self.clock()
        if again:
            if not (resets.back(again["wait"], self.watch, now) if again.get("wait") else now >= again["at"]):
                return
            if again.get("wait"):
                chat["first_back"] = min(chat["first_back"], now) if self.first_is_back(chat, again["wait"], now) else chat["first_back"]
            again.update(wait=None, at=float(now) + PICKED_UP)
            self.chats.start_reply(chat)
        elif chat.get("nudges") and not chat.get("paused"):
            policy = chat["nudges"][0].get("policy") or preferences.validate(None)
            asks, later = [], []  # one question carries one routing choice, so any other choice is asked about next
            for n in chat["nudges"]:
                (asks if (n.get("policy") or preferences.validate(None)) == policy else later).append(n)
            chat["nudges"] = later
            self.chats.add(chat, "nudge", text=" ".join(dict.fromkeys(n["say"] for n in asks)), tell="\n\n".join(n["text"] for n in asks),
                           routing_policy=policy)
            self.chats.start_reply(chat)

    def first_is_back(self, chat, wait, now):
        cfg = self.watch.config(chat["project"])
        t = wait["tools"].get(config.plan(cfg["chat"]["first"], cfg)["tool"])
        return not t or (now >= t["until"] + resets.MARGIN if t["until"] else now >= t["hit"] + resets.LONGEST or resets.room(config.plan(cfg["chat"]["first"], cfg)["tool"], t["hit"], self.watch, now))

    def cant_answer(self, chat, out):
        """Both chat models are out. Baton asks again by itself; returns when, in words."""
        now = self.clock()
        wait = resets.wait(out, now)
        chat["again"] = {"wait": wait, "at": 0, "tries": 0}
        at, known = resets.soonest(wait)
        return f"Baton asks again at {clock(at, now)}" if known else f"Nothing says when they're back, so baton looks every {resets.LOOK // 60} minutes and asks again then"

    def answered(self, chat, this, ended):
        """The chat model's answer ended. Returns what you should hear of that: nothing, as long as baton is still at work."""
        again = chat.get("again")
        if again and again.get("wait"):
            return None
        own = this and this["kind"] == "nudge"
        if ended == "no_reply" and own:
            tries = (again or {}).get("tries", 0) + 1
            if tries < TRIES:
                chat["again"] = {"wait": None, "at": self.clock() + PICKED_UP, "tries": tries}
                return None
            self.chats.add(chat, "note", text="The chat couldn't look at it, so the parts carry on as they were asked for.")
        chat["again"] = None
        if not chat.get("nudges"):
            chat["holding"] = []
        if own:
            return None
        last = next((m for m in reversed(chat["messages"]) if m["kind"] == "chat"), None)
        if ended == "reply" and active(chat) and not (last and chatsize.asks(last["text"])):
            return None
        return ended

    def cut_short(self, chat):
        """The app ended while the chat was answering. Baton asks again, unless the answer was in already."""
        this = asked(chat)
        if this and this.get("stop_requested"):
            chat["again"] = None
            return
        if not this or chat.get("took") == this["id"]:
            return
        tries = (chat.get("again") or {}).get("tries", 0) + 1
        if tries < TRIES:
            chat["again"] = {"wait": None, "at": 0, "tries": tries}
        else:
            chat["again"], chat["holding"] = None, []
            self.chats.add(chat, "note", text="The chat was cut off while it answered, more than once. Send a message to try again.")

    # The end
    def finish(self, chat, found):
        """One summary, once nothing is left that can go on by itself or waits for you."""
        mine = steps(chat)
        if chat["busy"] or chat.get("paused") or chat.get("nudges") or chat.get("again") or not mine or any(s["state"] not in SETTLED and not s.get("left") for s in mine):
            return
        fresh = [s for s in mine if s.get("told") != stands(s)]
        if not fresh:
            return
        for s in fresh:
            s["told"] = stands(s)
        rows = sorted(fresh, key=lambda s: s.get("ended") or self.clock())
        cards = {s["id"]: self.watch.card(found[s["job"]]) for s in rows if s["job"] in found}
        done, failed, decided, todo = [], [], [{"text": x} for x in chat.pop("own", [])], []
        for s in rows:
            c = cards.get(s["id"])
            m = {"name": c["title"] if c and not s["part"] else s["name"], "job": s["job"] if s["id"] in cards else None}
            alone = {} if len(rows) == 1 else {"name": m["name"]}  # with one job, there's no need to say whose
            how = stands(s)
            review = c and c.get("review")
            if review and how != "refused":
                check = reviewed.check_this(review)
                m["review"] = [review["line"]] + [f"Check this: {x}" for x in check]
            if how == "done":
                text = c["summary"] if c else ""
                if s.get("only_upload"):
                    text = "Live at " + listed([x["public"] for x in uploads.of(chat, s["needs"])]) + "."
                if s.get("finished_by_person"):
                    text = "You finished this job and reported that the tests passed."
                done.append(dict(m, text=text + (" A test needs checking: " + ", ".join(t["name"] for t in c["tests"]["claimed"]) + "." if c and c["state"] == "check" else "")))
            elif how == "refused":
                todo.append(dict(m, text=f"{quote(s['name'])} is something baton doesn't do", command="; ".join(s.get("said", []))))
            else:
                failed.append(dict(m, text={"left": s["why"], "stopped": s["why"] or "you stopped it"}.get(how) or (c and (c["summary"] or c["reason"])) or s["why"], skipped=how == "left"))
            decided += [dict(alone, text=x) for x in s.get("decided", []) + [x for j in s["jobs"] if j in found for x in card.decided(found[j])]]
            todo += [dict(alone, text=f"Run the migration {i['file']}".strip(), command=i["command"]) for x in chat["messages"] if x["kind"] == "migration" and x["step"] == s["id"] and not x.get("done") for i in x["items"]]
            todo += [dict(alone, text=x) for x in (c["for_you"] if c else [])]
        self.chats.add(chat, "summary", done=done, failed=failed, decided=decided, todo=todo, text=summary(done, failed, decided, todo))
        self.chats.heard(chat, "leftover" if failed else "finished")

    # What the page and the chat model see
    def shown(self, chat):
        """What the page needs besides the checklist."""
        waiting = [s for s in steps(chat) if s["state"] not in SETTLED + ("going",)] if on(chat) else []
        return {"on": on(chat), "paused": chat.get("paused"), "active": active(chat), "asks": self.asks(chat),
                "running": sum(s["state"] in ("starting", "going", "resuming") for s in steps(chat)), "queued": sum(s["state"] in ("waiting", *PAUSES) and not s.get("left") for s in steps(chat)),
                "waiting": [{"id": s["id"], "name": s["name"], "why": s["why"] or ("starting" if s["state"] in ("starting", "resuming") else "waiting for you")} for s in waiting if not s["part"] and s["state"] in ("waiting", *PAUSES)]}

    def asks(self, chat):
        """How many things here wait for you that aren't a job's own question."""
        undo = deleting.asks(chat) + len(uploads.opened(chat))
        if not on(chat):
            return undo
        open_ = sum(m["kind"] == "decisions" and any(i["answer"] is None for i in m["items"]) or (m["kind"] == "migration" and not m.get("done") and any(s["why"].startswith("waits until you") for s in steps(chat)))
                    for m in chat["messages"])
        return open_ + undo + bool(chat.get("paused") and chat["paused"]["why"] == "failures")

    def handled(self):
        """Jobs that ended badly and that baton sees to itself, so they don't need you."""
        with self.chats.lock:
            return {j for chat in self.chats.all.values() if on(chat) for s in chat.get("steps", []) for j in s["jobs"] if j != s["job"] or s["state"] not in ("failed", "asking", "stopped")}

    def told(self, chat, fresh):
        """How the queue and the uploads stand, for the chat model. fresh: it hasn't seen the tasks yet."""
        on_s3 = [uploads.told(m) for m in uploads.cards(chat)[-UPLOADS_TOLD:]]
        if not on(chat):
            return "\n".join(on_s3)
        lines =[f"- {s['name']}: {s['why'] or 'can start'}" + (f". Its task: {s['task'][:600]}" if fresh else "") for s in steps(chat) if s["state"] == "waiting"]
        out = on_s3 + (["Not started yet:"] + lines if lines else [])
        for m in chat["messages"]:
            out += [f"Open decision {i['id']}: {i['question']} ({' / '.join(i['options'])})" for i in m["items"] if i["answer"] is None] if m["kind"] == "decisions" else []
            out += [f"The person still has to run the migration {i['file']}: {i['command']}. They press “I've run it” on the page." for i in m["items"]] if m["kind"] == "migration" and not m.get("done") else []
        if chat.get("paused"):
            out.append("The person paused this chat, so nothing new starts until they press Carry on." if chat["paused"]["why"] == "you" else "Everything here was stopped" + (f", because {IN_A_ROW} parts in a row failed" if chat["paused"]["why"] == "failures" else "") + ". Nothing starts until the person presses Carry on.")
        return "\n".join(out)


def stands(s):
    return "left" if s.get("left") else s["state"]


def mark(run):
    return f"{run.state['status']} {run.state['updated']} {len(run.state['attempts'])}"


def before(chat, s):
    """Every part this one comes after, near or far."""
    found, look = set(), list(s["after"])
    while look:
        key = look.pop()
        if key not in found:
            found.add(key)
            look += [k for x in steps(chat) if x["part"] == key for k in x["after"]]
    return found


def round_in_circles(chat, s):
    return bool(s["part"]) and s["part"] in before(chat, s)


def blocks(pattern, text):
    """(the text without these blocks, what they hold, what's wrong with the others)."""
    good, wrong = [], []
    for block in pattern.findall(text):
        try:
            got = json.loads(block, strict=False)
        except ValueError:
            got = None
        if isinstance(got, dict):
            good.append(got)
        else:
            wrong.append("it isn't valid JSON")
    return pattern.sub("", text), good, wrong


def summary(done, failed, decided, todo):
    """The end of it all, as Markdown: what the copy icon copies and the chat model reads."""
    def row(x):
        return (f"**{x['name']}**" + (": " if x["text"] else "") if x.get("name") and quote(x["name"]) not in x["text"] else "") + x["text"] + (f": `{x['command']}`" if x.get("command") else "") + \
            "".join(f"\n   - {line}" for line in x.get("review", []))
    parts = [("Done", done, "- "), ("Not done", failed, "- "), ("Decided for you", decided, "- "), ("For you to run, in this order", todo, "")]
    return "\n\n".join(f"## {title}\n\n" + "\n".join((sign or f"{n}. ") + row(x) for n, x in enumerate(rows, 1)) for title, rows, sign in parts if rows)
