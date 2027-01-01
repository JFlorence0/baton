"""Deleting chats in `baton app`: what a delete has to ask first, putting a chat away, bringing it back, and clearing it away for good.

A deleted chat has "deleted" in its own file: {"at", "stayed": the uncommitted files its jobs left, as you were shown them, "stayed_count"}.
Only that counts, so one save deletes or restores a chat. Its runs get `binned` in state.json a moment later, which hides them from
`baton status` and a plain `baton continue`. After 14 days, or when you delete it for good, cleared.py turns the chat and its runs into numbers.

What is being cleared is noted in ~/.baton/app/clearing.json first ({chat id: [job ids]}), so what a crash left half done is finished
later, and such a chat can't be restored any more.

A delete is never held up by what git says, only asked about: when a finished job left something uncommitted, or baton can't be sure that
it didn't. Git is only read, and never with the chats' lock held. `work` is taken before that lock, never after it.

A chat with a job that isn't finished can go in two ways. Both are kept in its file, so closing the page or the app loses nothing:

chat["leaving"]  "Delete when it finishes": {"at", "targets": the jobs it waits for, each {"job", "step", "name", "repairs"}}. Nothing else starts
                 here meanwhile. When they're done the chat goes. Any other end calls it off, and says so in the chat.
chat["undo"]     "Stop, undo and delete": {"state", "way": undo or redo, "at", "began", "jobs", "marks", "list", "results", "why", "next", "redo", "leave"}
                   stopping  the jobs are being stopped
                   asking    they have stopped, and "list" says what would be put back. Nothing is until you say so
                   undoing   files are being put back (undo.py), job by job. "results" has the ones that are done
                   redoing   the jobs' changes are being put back again
                   stuck     it couldn't go on, for the reason in "why". "next" is what is tried when you ask again, or the app starts
                   done      "results" is what came of it. With "leave" the chat is deleted right after
                 While files are put back, nothing starts in that project, in any chat. That is read from these states, so it holds from the
                 first moment after a restart too.
"""
import hashlib
import json
import os
import re
import shutil
import threading
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path

from . import changes, chats, chatsize, checklist, cleared, footprint, jobs, onward, planning, qwen_log, reader, runs, undo, uploads, watch

IDLE = 72 * 3600
KEPT = 14 * 86400   # seconds a deleted chat can be restored
EVERY = 3600        # seconds between looks at what is due
AT_ONCE = 500       # chats in one request
SHOWN, STAYED, IGNORED = 200, 50, 20  # files in a finding, files noted with a deleted chat, and names of ignored files
TRIES = 3           # looks at chats that change while they're looked at
ENDING = 10         # seconds an answer that was stopped gets to end
NESTED = "in a repository of its own"  # as footprint.py says it
WAITS = {"waiting": "lined up", "starting": "starting", "going": "running", "resuming": "being picked up again", "asking": "waiting for your answer",
         "out": "waiting for a plan to reset", "cut": "cut off", "held": "stopped for now"}
AGAIN = 60          # seconds before a chat that couldn't be deleted when its job was done is tried again
AT_WORK = {"stopping": "the job has stopped", "undoing": "the files have been put back", "redoing": "the files have been put back"}  # what a restart waits for
HOW = {"stopped": "was stopped", "stopped for now": "was stopped", "failed": "failed", "refused": "was refused", "interrupted": "was cut off", "cut off": "was cut off", "needs_decision": "waits for your answer",
       "waiting for your answer": "waits for your answer", "out_of_plans": "ran out of plans", "limit_stopped": "stopped at a limit"}
JOB_ID = re.compile(r"\w[\w-]*")
GROK_NOTES = re.compile(r"/tmp/baton-note-[0-9a-f]{16}")


def midnight(at, *, after=False):
    """First host-local midnight at or after an instant. Advance the calendar date, even on a 23- or 25-hour day."""
    start = datetime.fromtimestamp(at).replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    if after or start.timestamp() < at:
        start += timedelta(days=1)
    return start.timestamp()


def rollout(path, now):
    """One warning day for already overdue chats, even across a restart. Leave them safe if the marker is lost."""
    try:
        started = json.loads(path.read_text())["started"]
        if type(started) in (float, int) and 0 <= started <= now:
            return started
    except (OSError, KeyError, ValueError, TypeError):
        pass
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    runs.save_private(path, {"started": now})
    return now


# What belongs to a chat

def owned(chat):
    """The numbers of every job this chat asked for, also of those that never became a run."""
    out = {m["job"] for m in chat["messages"] if m.get("job")} | set(chat.get("spent", []))
    for s in chat.get("steps", []):
        out.update(s["jobs"], [s["job"]] if s["job"] else [])
    for part in (chat.get("parts") or {"parts": []})["parts"]:
        out.update(j["id"] for j in part["jobs"])
    return out


def spent(chat, job):
    """A job never became a run and nothing in the chat names it any more. What it printed is still the chat's."""
    chat.setdefault("spent", []).append(job)


def uses_plan(chat, run_id):
    """Whether something in this chat still goes by the plan that this run wrote."""
    path = str(planning.path(run_id))
    return ((chat.get("plan") or {}).get("run") == run_id or any(p.get("plan") == run_id for p in (chat.get("parts") or {"parts": []})["parts"])
            or any(path in x.get("flags", ()) for x in chat["messages"] + chat.get("steps", [])))


def going_on(run):
    """Why a run isn't finished, in words, or None when it is. One that failed, that you stopped or dismissed is finished."""
    status, atts = watch.status_of(run), run.state["attempts"]
    if status == "running":
        return "running"
    if run.state["status"] == "running":  # its baton is gone. Its worker may not be
        worker = atts[-1] if atts else {}
        if not run.state.get("dismissed") or jobs.alive({"pid": worker.get("pid"), "started": worker.get("pid_started")}):
            return "cut off"
    return "waiting for your answer" if status == "needs_decision" and not run.state.get("dismissed") else None


def no_end(chat, s, job, why):
    """Why there's no waiting for a job that isn't finished, because it won't finish by itself. None when it will. s is its step, if it has one."""
    if why == "waiting for your answer" and not (s and s.get("answer")):
        return "It waits for your answer, so it can't finish by itself."
    if why in ("running", "starting", "being picked up again"):
        return None
    if s and s["job"] == job and chat.get("paused"):
        return "It goes on only when you press Carry on."
    return None if s and s["job"] == job and s["state"] not in onward.SETTLED else "It was cut off, and doesn't go on by itself."


def step_with(chat, step_id):
    return next((s for s in chat.get("steps", []) if s["id"] == step_id), None) if step_id and onward.on(chat) else None


def run_of(job):
    try:
        return runs.Run(runs.home() / "runs" / job)
    except (OSError, ValueError):
        return None


# An undo, as the chat has it

def undo_state(chat):
    return (chat.get("undo") or {}).get("state")


def in_undo(chat):
    """Whether an undo here isn't over: it's being done, or waits for you."""
    return undo_state(chat) not in (None, "done") or bool((chat.get("undo") or {}).get("leave"))


def asks(chat):
    """Whether an undo here waits for you."""
    return undo_state(chat) in ("asking", "stuck")


def due(chat):
    """Whether this chat is to be deleted as soon as nothing is in the way."""
    return bool(chat.get("leaving")) or (undo_state(chat) == "done" and chat["undo"]["leave"])


def can(u):
    """What you can do about an undo now."""
    if u["state"] == "stuck":
        return ["undo", "keep"] if u["next"] == "stop" else [u["next"]]  # one that's half done has to be finished
    return {"asking": ["undo", "keep"], "done": ["delete"] + ["redo"] * u["redo"]}.get(u["state"], [])


def brief_undo(chat):
    u = chat.get("undo")
    return u and {**{k: u[k] for k in ("state", "way", "at", "why")}, "can": can(u)}


def leaving(chat):
    return chat.get("leaving") and {"at": chat["leaving"]["at"], "jobs": [t["name"] for t in chat["leaving"]["targets"]]}


def row_of(run, got, **more):
    """One job's part of a list or a result, short enough to keep in the chat. got is from undo.py."""
    return dict({"job": run.id, "task": chats.short(run.state["task"], 80), "why": got["why"], "back": got["back"][:SHOWN], "back_count": len(got["back"]), "stays": got["stays"][:SHOWN],
                 "stays_count": len(got["stays"]), "staged": got["staged"][:SHOWN], "ignored": got["ignored"][:IGNORED]}, **more)


def as_listed(planned, came):
    """Whether everything went back that the list you said yes to had."""
    if not planned or came["why"]:
        return bool(planned) and not planned["back_count"]
    stays = {f["path"] for f in came["stays"]}
    return came["stays_count"] <= planned["stays_count"] and not any(f["path"] in stays for f in planned["back"])


def files(n):
    return "1 file" if n == 1 else f"{n} files"


def in_words(row, way):
    """What came of one job's undo, for the message in the chat."""
    name = onward.quote(row["task"])
    if row["why"]:
        out = [f"{name}: nothing was put back, because {row['why']}."]
    elif way == "redo":
        out = [f"Baton put the changes of {name} back in {files(row['back_count'])}."]
    else:
        out = [f"Baton put back {files(row['back_count'])} that {name} had changed." if row["back_count"] else f"{name}: there was nothing to put back."]
    if row["stays"] and not row["why"]:
        some, more = [f"{f['path']} ({f['why']})" for f in row["stays"][:5]], row["stays_count"] - 5
        out.append(f"Left as {'it is' if row['stays_count'] == 1 else 'they are'}: {'; '.join(some)}" + (f"; and {more} more" if more > 0 else "") + ".")
    if row["staged"]:
        out.append(f"Still staged in git: {', '.join(row['staged'][:5])}" + (f" and {len(row['staged']) - 5} more" if len(row["staged"]) > 5 else "") + ".")
    if row["ignored"] and way == "undo":
        out.append(f"What git ignores, such as {row['ignored'][0]}, may have changed too.")
    return " ".join(out)


# What finished jobs left

def uncommitted(project):
    """(what is uncommitted now, as a set of paths, or None when any file may be, what went wrong or None)."""
    try:
        repo = reader.Git.of(Path(project).resolve())
        if not repo:
            return None, changes.NO_GIT
        _, entries, cut = repo.status()
    except (reader.No, OSError, ValueError):
        return None, "git couldn't say what is uncommitted now"
    if cut:  # too many to list
        return None, None
    return {footprint.fold(p.rstrip("/")) for e in entries for p in (e["path"], e["old"]) if p}, None


def left_by(run, now, every):
    """What one finished job left in the project: {"files": [{"path", "how", "why"}], "why", "ignored": [names]}. A file's why is None when
    it is surely the job's, and the other why says what keeps baton from being sure of the rest. now is from uncommitted()."""
    paths, why = now
    run = runs.Run(run.dir)  # a copy of its own: the record it reads is big, and shouldn't stay
    out = {"files": [], "why": None, "ignored": []}
    if run.state.get("plan_only") or not run.state["attempts"]:
        return out  # it can't have changed anything

    def stays(path):
        return paths is None or any(footprint.fold(p) in paths for p in footprint.upward(path))
    try:
        got = footprint.compare(run, every)
    except Exception:
        traceback.print_exc()
        got = {"why": "its record can't be read", "known": [], "unsure": [], "ignored": []}
    out["ignored"], back = got["ignored"], put_back(run)
    for f in got["known"] + got["unsure"]:
        if f["path"] in back:
            continue
        if not clean(run, f["path"]) if f.get("why") == NESTED else stays(f["path"]):  # what is in there isn't in the project's own list
            out["files"].append({"path": f["path"], "how": f["how"], "why": f.get("why")})
    dirty = paths != set()  # with nothing uncommitted at all, it left nothing
    out["why"] = why or (got["why"] if dirty else None)
    if got["why"] and dirty:  # what it's known to have edited, at least
        had = {f["path"] for f in out["files"]}
        root = os.path.realpath(run.state["project"])
        edited = dict.fromkeys(footprint.within(root, os.path.normpath(os.path.join(root, p))) for p in run.files_touched())
        out["files"] += [{"path": p, "how": "changed", "why": got["why"]} for p in edited if p and p not in had and stays(p)]
    return out


def put_back(run):
    """The files an undo put back, unless the job went on since. They can be uncommitted still, with your changes from before the job."""
    j = undo.journal(run)
    return {f["path"] for f in j["files"] if f["at"] == "start"} if j and j["ended"] == undo.ended_at(run) else set()


def clean(run, folder):
    """Whether a repository inside the project has nothing uncommitted."""
    return uncommitted(Path(run.state["project"], folder)) == (set(), None)


# The page's requests

def ids_in(asked):
    if not isinstance(asked, list) or not 1 <= len(asked) <= AT_ONCE or not all(isinstance(i, str) for i in asked) or len(set(asked)) < len(asked):
        raise chats.No("That isn't a list of chats.")
    return asked


def answers_in(asked):
    """{chat id: {"how", "seen"}} from the page's list."""
    if not isinstance(asked, list) or not all(isinstance(a, dict) for a in asked):
        raise chats.No("That isn't a list of chats.")
    ids_in([a.get("id") for a in asked])
    for a in asked:
        if a.get("how") not in (None, "now", "after", "undo") or not isinstance(a.get("seen"), (str, type(None))):
            raise chats.No("That isn't a way to delete a chat.")
    return {a["id"]: {"how": a.get("how"), "seen": a.get("seen")} for a in asked}


class Deleting:
    def __init__(self, mine, clock=time.time):
        self.chats, self.watch, self.clock = mine, mine.watch, clock
        self.work = threading.RLock()  # one delete, restore or clearing at a time
        self.cleared = set()  # chats turned into numbers since the app started. Nothing may save one of them again
        self.going, self.later = set(), {}  # chats whose job is done and that are being deleted right now, and until when one that couldn't be is left alone
        self.journal = runs.home() / "app" / "clearing.json"
        self.rollout = rollout(self.journal.with_name("expiry.json"), clock())
        self.preview = {}  # project -> (checked at, candidate jobs, safe ids), never used for deletion
        try:
            noted = json.loads(self.journal.read_text())
            self.clearing = {k: [j for j in v if isinstance(j, str)] for k, v in noted.items()}
        except (OSError, ValueError, AttributeError, TypeError):
            self.clearing = {}

    def deadline(self, chat, found):
        """When inactivity makes this chat due, or None while protected. File checks follow outside the chats' lock."""
        i = chat["id"]
        if (chat.get("deleted") or chat.get("leaving") or in_undo(chat) or i in self.going or i in self.clearing or i in self.cleared
                or chat.get("busy") or i in self.chats.talking or i in self.chats.whole
                or any(chat.get(k) for k in ("again", "nudges", "holding", "paused")) or planning.unused(chat)):
            return None
        last = max(chat["created"], chat["updated"])
        for m in chat["messages"]:
            if (m.get("starting") or (m["kind"] == "job" and m["job"] not in found)
                    or (m["kind"] in ("held", "refused", "migration") and not m.get("done"))
                    or (m["kind"] == "upload" and m["state"] not in ("live", "declined"))
                    or (m["kind"] == "decisions" and any(item.get("answer") is None for item in m["items"]))):
                return None
            last = max(last, m.get("at", 0))
        talk = next((m for m in reversed(chat["messages"]) if m["kind"] in ("you", "chat")), None)
        if talk and talk["kind"] == "chat" and chatsize.asks(talk["text"]):
            return None
        for reply in chat.get("replies", ()):
            last = max(last, reply["at"])
        for step in onward.steps(chat):
            if step["state"] != "done":
                return None
            last = max(last, step.get("ended") or 0)
        for j in owned(chat):
            if j in self.chats.moving or (j not in found and j not in chat.get("spent", ())):
                return None
            if j in found:
                state = found[j].state
                # Even a stopped, failed or dismissed job can still be picked up.
                updated = watch.seconds(state["updated"])
                if state["status"] != "done" or not updated or state["project"] != chat["project"]:
                    return None
                if any(t["is"] != "done" for t in (state.get("tasks") or {}).get("list", ())):
                    return None
                # Older runs could end as done with failing tests that still count as unfinished.
                if any(a.get("tests") for a in state["attempts"]):
                    pattern = self.watch.config_or_example(chat["project"])["test_command_pattern"]
                    if self.watch.doubt(found[j], pattern) == "unfinished":
                        return None
                last = max(last, updated)
        for part in (chat.get("parts") or {}).get("parts", ()):
            if checklist.row(part, chat, found, self.watch, self.chats.moving)["state"] != "done":
                return None
        due_at = midnight(last + IDLE)
        if due_at <= self.rollout:
            return midnight(midnight(self.rollout), after=True)
        return due_at

    def candidates(self, every, by, project=None):
        """Chats due by this midnight, grouped for one Git check per project."""
        found, projects = {r.id: r for r in every}, {}
        with self.chats.lock:
            for i, chat in self.chats.all.items():
                if project is not None and chat["project"] != project:
                    continue
                try:
                    if chat["updated"] + IDLE > by:
                        continue  # no need to inspect jobs or checklists on each poll for recent chats
                    when = self.deadline(chat, found)
                    if when is not None and when <= by:
                        projects.setdefault(chat["project"], {})[i] = owned(chat)
                except (KeyError, TypeError, ValueError, OverflowError, OSError):
                    continue  # incomplete records are not safe to expire
        return projects

    def tonight(self, project, every):
        """A missed deadline with a safeguard since lifted gets another chance tonight."""
        if not project:
            return {}
        now = self.clock()
        tonight = midnight(now, after=True)
        due = self.candidates(every, tonight, project).get(project, {})
        jobs = {i: ids for i, ids in due.items() if ids}
        if jobs:
            # Avoid reading Git and comparing whole project records every time the page polls.
            at, previous, safe = self.preview.get(project, (0, None, set()))
            if jobs != previous or not 0 <= now - at < AGAIN:
                try:
                    _, findings = self.look_into(project, jobs)
                except (chats.No, OSError, ValueError, KeyError, TypeError):
                    return {i: tonight for i in due if i not in jobs}
                safe = {i for i, f in findings.items() if f["clear"]}
                self.preview[project] = (now, jobs, safe)
            for i in jobs.keys() - safe:
                del due[i]
        return {i: tonight for i in due}

    # What the page shows
    def has(self, job):
        """Whether a job belongs to a deleted chat."""
        with self.chats.lock:
            return bool(job) and any(job in owned(c) for c in self.chats.bin.values())

    def listed(self, project):
        """This project's deleted chats that can be restored, the latest first."""
        with self.chats.lock:
            mine = [c for c in self.chats.bin.values() if c["project"] == project and c["id"] not in self.clearing]
            return [self.brief(c) for c in sorted(mine, key=lambda c: -self.at(c))]

    def brief(self, chat):
        gone = chat["deleted"] if isinstance(chat["deleted"], dict) else {}
        return {"id": chat["id"], "title": chat["title"], "at": self.at(chat), "until": self.at(chat) + KEPT, "stayed": gone.get("stayed", []), "stayed_count": gone.get("stayed_count", 0)}

    def at(self, chat):
        """When it was deleted. A damaged note counts as just now, so it never makes a chat go sooner."""
        at = chat["deleted"].get("at") if isinstance(chat["deleted"], dict) else None
        return at if isinstance(at, (int, float)) and not isinstance(at, bool) else self.clock()

    # Deleting
    def delete(self, project, asked):
        """Delete these chats, or have them go once their job allows it: all of them or none. Returns {"deleted": [...], "leaving": [ids],
        "undo": [ids]}, or {"ask": one finding per chat} when a job left something or isn't finished and you haven't answered that, or it changed
        since you did."""
        asked = answers_in(asked)
        for _ in range(TRIES):
            before, found = self.look_into(project, asked)
            ways = {i: "now" if f["clear"] else asked[i]["how"] if asked[i]["seen"] == f["seen"] else None for i, f in found.items()}
            if not all(ways.values()):
                return {"ask": list(found.values())}
            for i, f in found.items():
                if not f["clear"] and ways[i] not in f["ways"]:
                    raise chats.No(self.not_that_way(f, ways[i]))
            done = []
            with self.work, self.chats.lock:
                if self.stand(project, asked, self.watch.runs()) != before:
                    continue  # a job began or ended meanwhile, so what was found may be wrong
                for i in asked:
                    chat, still = self.chats.all[i], [r for r in before[i]["open"] if r["started"]]
                    if ways[i] == "now":
                        done.append(self.put_away(chat, found[i]))
                    elif ways[i] == "after":
                        self.wait_for(chat, still)
                    else:
                        self.begin_undo(chat, still)
            self.mark_runs()
            stopping = [i for i in asked if ways[i] == "undo"]
            for i in stopping:
                self.go(self.stop_and_list, i)
            return {"deleted": done, "leaving": [i for i in asked if ways[i] == "after"], "undo": stopping}
        raise chats.No("The jobs keep changing. Try again in a moment.")

    @staticmethod
    def not_that_way(f, how):
        title = chats.short(f["title"], 60)
        if how == "now":
            first, more = f["open"][0], f", and {len(f['open']) - 1} more like it" if len(f["open"]) > 1 else ""
            return f"“{title}” has a job that isn't finished: “{chats.short(first['name'], 60)}” ({first['why']}){more}. Let it finish or stop it, then delete the chat."
        return f["after_why"] if how == "after" and f["after_why"] else f"“{title}” has no job that is going, so there's nothing to {'wait for' if how == 'after' else 'stop'}."

    def look_into(self, project, ids):
        """(how these chats stand, {chat id: what a delete of it has to ask}). Reads git, so not with the chats' lock held."""
        every = self.watch.runs()
        with self.chats.lock:
            before = self.stand(project, ids, every)
            titles = {i: self.chats.all[i]["title"] for i in ids}
            gone = {i: self.lost(self.chats.all[i], every) for i in ids}
        runs_here = {r.id: r for r in every if any(b["runs"].get(r.id) for b in before.values())}  # the finished ones
        now = uncommitted(project) if runs_here or any(gone.values()) else (set(), None)
        return before, {i: self.finding(i, titles[i], [runs_here[j] for j, mark in before[i]["runs"].items() if mark], before[i], gone[i], now, every) for i in ids}

    def stand(self, project, ids, every):
        """{chat id: {"runs": {run id: how it ended, or None}, "open": the jobs that aren't finished}}. Raises No when a chat isn't there, or
        when this isn't the moment."""
        found, out = {r.id: r for r in every}, {}
        for i in ids:
            chat = self.chats.get(project, i)
            if undo_state(chat) in AT_WORK:
                raise chats.No(f"“{chats.short(chat['title'], 60)}” is being worked on: Baton waits until {AT_WORK[undo_state(chat)]}.")
            if owned(chat) & self.chats.moving:
                raise chats.No(f"“{chats.short(chat['title'], 60)}” has a job that is being stopped or picked up right now. Try again in a moment.")
            if uploads.moving(chat):
                raise chats.No(f"“{chats.short(chat['title'], 60)}” is uploading a picture right now. Try again once that has ended.")
            still = self.unfinished(chat, found)
            going = {r["job"] for r in still if r["started"]}
            out[i] = {"runs": {j: None if j in going else onward.mark(found[j]) for j in sorted(owned(chat)) if j in found}, "open": still}
        return out

    def unfinished(self, chat, found):
        """Every job here that runs, waits or would still go on: [{"job", "step", "name", "why": how it stands, "started", "no_end"}]. "started" is
        False for one that is only lined up. "no_end" says why there's no waiting for it to finish, or is None."""
        out, mine = {}, onward.steps(chat) if onward.on(chat) else []
        for m in chat["messages"]:
            if m["kind"] == "job":
                run = found.get(m["job"])
                why = going_on(run) if run else "starting" if m["starting"] else None
                if why:
                    s = next((s for s in mine if s["job"] == m["job"]), None)
                    out[m["job"]] = {"job": m["job"], "step": s and s["id"], "name": s["name"] if s else chats.short(m["task"], 80), "why": why, "started": True, "no_end": no_end(chat, s, m["job"], why)}
        for s in mine:
            if s["state"] in onward.SETTLED or s.get("left") or (s["job"] in found and found[s["job"]].state.get("dismissed") and s["state"] != "waiting"):
                continue
            why, lined = WAITS.get(s["state"], s["state"]), s["state"] == "waiting"
            out.setdefault(s["id"] if lined else s["job"], {"job": None if lined else s["job"], "step": s["id"], "name": s["name"], "why": why, "started": not lined, "no_end": None if lined else no_end(chat, s, s["job"], why)})
        return list(out.values())

    @staticmethod
    def lost(chat, every):
        """The jobs that ran, and whose folder is gone. Nobody knows what they left, unless they only planned."""
        there = {r.id for r in every}
        return {m["job"]: m["task"] for m in chat["messages"] if m["kind"] == "job" and not m["starting"] and not planning.is_planning(m) and m["job"] not in there}

    @staticmethod
    def finding(chat_id, title, mine, stands, lost, now, every):
        """What a delete of this chat has to ask. "clear" is whether there's nothing to ask, and "seen" the mark to send back with the answer.
        "open" has the jobs that aren't finished, "ways" what can be answered, and "after_why" why waiting for them isn't one of those."""
        files, unknown, ignored = {}, [], set()
        for run in mine:
            left = left_by(run, now, every)
            ignored.update(left["ignored"])
            for f in left["files"]:
                if f["path"] not in files or f["why"]:  # not being sure of one job's part goes before being sure of another's
                    files[f["path"]] = dict(f, job=run.id)
            if left["why"]:
                unknown.append({"job": run.id, "task": chats.short(run.state["task"], 80), "why": left["why"]})
        if now != (set(), None):
            unknown += [{"job": job, "task": chats.short(task, 80), "why": "its folder is gone"} for job, task in lost.items()]
        rows = [files[p] for p in sorted(files)]
        still, started = stands["open"], [r for r in stands["open"] if r["started"]]
        after_why = next((r["no_end"] for r in started if r["no_end"]), None)
        ways = ["now"] if not started else ["undo"] if after_why else ["after", "undo"]  # what never started has nothing to finish or undo
        seen = hashlib.sha256(json.dumps([rows, unknown, sorted(stands["runs"].items()), still]).encode("utf-8", "surrogatepass")).hexdigest()[:16]
        return {"id": chat_id, "title": title, "clear": not rows and not unknown and not still, "seen": seen, "files": rows[:SHOWN], "count": len(rows), "unknown": unknown, "ignored": sorted(ignored)[:IGNORED],
                "open": [{k: r[k] for k in ("job", "name", "why", "started")} for r in still], "ways": ways, "after_why": after_why}

    def put_away(self, chat, found):
        """The one save that deletes a chat. An answer it was writing is stopped. Called with the chats' lock held."""
        gone = {"at": self.clock(), "stayed": [f["path"] for f in found["files"]][:STAYED], "stayed_count": found["count"]}
        fresh = {k: v for k, v in chat.items() if k != "leaving"}  # so a restored chat doesn't go again by itself
        if fresh.get("undo"):
            fresh["undo"] = dict(fresh["undo"], leave=False)
        fresh["deleted"] = gone
        self.chats.save(fresh)
        chat.pop("leaving", None)
        chat.update(fresh)
        self.chats.bin[chat["id"]] = self.chats.all.pop(chat["id"])
        self.hush(chat)
        qwen_log.refresh(chat["project"])
        return dict(self.brief(chat), ignored=found["ignored"])

    def hush(self, chat):
        """Stop the answer this chat is writing."""
        talk = self.chats.talking.get(chat["id"])
        if talk:
            talk["stopped"] = True
            chats.end(talk["proc"])

    # What may not start meanwhile
    def putting(self, project):
        """Whether files are being put back in this project, or in one inside it or around it."""
        here = os.path.realpath(project)
        with self.chats.lock:
            busy = [os.path.realpath(c["project"]) for c in self.chats.all.values() if undo_state(c) in ("undoing", "redoing")]
        return any(os.path.commonpath([here, there]) in (here, there) for there in busy)

    def holds(self, chat, s=None):
        """Why nothing may start in this chat now, in words, or None. s is the step that would: a job that a delete waits for may go on."""
        if in_undo(chat):
            return "waits, because this chat is being deleted"
        if chat.get("leaving") and not (s and any(t["step"] == s["id"] and s["repairs"] <= t["repairs"] for t in chat["leaving"]["targets"])):
            return "isn't started, because this chat is deleted once its job finishes"
        return "waits until files have been put back in this project" if self.putting(chat["project"]) else None

    def free(self, chat):
        """Raises No when this chat is on its way out, so nothing you ask for in it would happen."""
        if in_undo(chat):
            raise chats.No("This chat is being deleted. Finish that first, or keep the changes." if asks(chat) else f"This chat is being worked on: Baton waits until {AT_WORK.get(undo_state(chat), 'it is deleted')}.")
        if chat.get("leaving"):
            raise chats.No("This chat is deleted once its job finishes. Press “Keep it” first.")

    def ready(self, project):
        """Raises No while files are being put back in this project, so no job may start in it."""
        if self.putting(project):
            raise chats.No("Baton is putting files back in this project. Try again in a moment.")

    def at_work(self):
        """What a restart has to wait for, or None."""
        with self.chats.lock:
            return next((AT_WORK[undo_state(c)] for c in self.chats.all.values() if undo_state(c) in AT_WORK), None)

    def go(self, work, chat_id):
        """Do this away from the page's request. What goes wrong is said in the chat."""
        def run():
            try:
                work(chat_id)
            except Exception as e:
                traceback.print_exc()
                self.give_up(chat_id, e)
        threading.Thread(target=run, daemon=True).start()

    # Delete when it finishes
    def wait_for(self, chat, still):
        """The chat goes once these jobs are done. Called with the chats' lock held."""
        fresh = {"at": self.clock(), "targets": [self.target(chat, r) for r in still]}
        self.chats.save(dict(chat, leaving=fresh))
        chat["leaving"] = fresh

    @staticmethod
    def target(chat, r):
        s = step_with(chat, r["step"])
        return {"job": r["job"], "step": r["step"], "name": r["name"], "repairs": s["repairs"] if s else 0}

    def keep(self, project, chat_id, on):
        """"Keep it": the chat stays, and what is lined up in it goes on."""
        with self.chats.lock:
            chat = self.chats.get(project, chat_id)
            if on is not False or not chat.get("leaving"):
                raise chats.No("This chat isn't waiting to be deleted.")
            del chat["leaving"]
            chat["updated"] = self.clock()
            self.chats.save(chat)

    def look(self, chat, found):
        """Once a second, with the chats' lock held: whether the jobs this chat waits for are over. When all are done it goes, and any other end
        calls that off."""
        waits = chat.get("leaving")
        if not waits or chat["id"] in self.going or self.later.get(chat["id"], 0) > self.clock() or owned(chat) & self.chats.moving:
            return
        still = [r for r in self.unfinished(chat, found) if r["started"]]
        wrong = [(t, how) for t, how in ((t, self.went_wrong(chat, t, found, still)) for t in waits["targets"]) if how]
        endless = next((r for r in still if r["no_end"]), None)
        if endless and not wrong:
            if endless["why"] == "cut off" and self.clock() - waits.setdefault("cut_at", self.clock()) < onward.SURE:
                return  # it may only be saving its end
            wrong = [(endless, HOW.get(endless["why"], "doesn't go on by itself"))]
        if wrong:
            return self.call_off(chat, *wrong[0], found)
        waits.pop("cut_at", None)
        fresh = [r for r in still if not any(r["job"] == t["job"] or (r["step"] and r["step"] == t["step"]) for t in waits["targets"])]
        if fresh:  # one you picked up in a terminal meanwhile
            waits["targets"] += [self.target(chat, r) for r in fresh]
            self.chats.save(chat)
        if not still and not any(self.lined_up_again(chat, t) for t in waits["targets"]):
            self.going.add(chat["id"])
            self.go(self.leave, chat["id"])

    @staticmethod
    def lined_up_again(chat, t):
        """Whether this job was sent back before it began, because a plan runs high. Then it's sent off again."""
        s = step_with(chat, t["step"])
        return bool(s) and s["state"] == "waiting" and s["repairs"] <= t["repairs"] and not chat.get("paused")

    def went_wrong(self, chat, t, found, still):
        """How a job that a delete waits for ended, in words, when that isn't as done."""
        if any(r["job"] == t["job"] or (t["step"] and r["step"] == t["step"]) for r in still) or self.lined_up_again(chat, t):
            return None
        s, run = step_with(chat, t["step"]), found.get(t["job"])
        if s:
            if s["state"] == "waiting":  # for its repair, or it was sent back before it began
                return "failed" if s["repairs"] > t["repairs"] else "didn't start"
            return None if s["state"] == "done" or s["state"] in onward.GONE else HOW.get(s["state"], "didn't finish")
        status = watch.status_of(run) if run else None
        return None if status == "done" else HOW.get(status, "didn't finish") if run else "didn't start"

    def call_off(self, chat, t, how, found):
        """The chat stays, and you're told. What is lined up here waits for you: you wanted this chat gone, so nothing starts by itself."""
        del chat["leaving"]
        if t["job"] in found:
            chat["hushed"] = {t["job"]: onward.mark(found[t["job"]])}  # one sound is enough
        waits = onward.on(chat) and (chat.get("again") or chat.get("nudges") or any(s["state"] in ("waiting", *onward.PAUSES) and not s.get("left") for s in onward.steps(chat)))
        if waits:
            self.chats.onward.restored(chat)
        self.chats.add(chat, "note", text=f"{onward.quote(t['name'])} {how}, so this chat wasn't deleted." + (" What was lined up goes on when you press Carry on." if waits else ""))
        self.chats.heard(chat, "kept", t["job"])

    def leave(self, chat_id):
        """Its jobs are done, so the chat goes. When that isn't possible now, it's tried again in a while."""
        try:
            self.depart(chat_id)
        except Exception as e:
            if not isinstance(e, chats.No):
                traceback.print_exc()
            self.later[chat_id] = self.clock() + AGAIN
        finally:
            self.going.discard(chat_id)

    def depart(self, chat_id):
        """Delete a chat that you've said should go, whatever its jobs left. Returns it, or None when it stays because a job goes again or you kept it."""
        for _ in range(TRIES):
            with self.chats.lock:
                chat = self.chats.all.get(chat_id)
                if not chat or not due(chat):
                    return None
                project = chat["project"]
            before, found = self.look_into(project, [chat_id])
            with self.work, self.chats.lock:
                chat = self.chats.all.get(chat_id)
                if not chat or not due(chat):
                    return None
                if any(r["started"] for r in before[chat_id]["open"]):
                    self.stay(chat)
                    return None
                if self.stand(project, [chat_id], self.watch.runs()) != before:
                    continue
                gone = self.put_away(chat, found[chat_id])
            self.mark_runs()
            return gone
        raise chats.No("The jobs keep changing. Try again in a moment.")

    def stay(self, chat):
        """After an undo the chat isn't deleted after all."""
        if chat.get("undo"):
            chat["undo"]["leave"] = False
            self.chats.save(chat)

    # Stop, undo and delete
    def begin_undo(self, chat, still):
        """Its jobs are stopped first. Only then is it sure what they changed. Called with the chats' lock held."""
        fresh = {"state": "stopping", "way": "undo", "at": self.clock(), "began": 0, "jobs": sorted(r["job"] for r in still), "marks": {}, "list": {}, "results": {}, "why": None, "next": None, "redo": False, "leave": False}
        self.chats.save(dict({k: v for k, v in chat.items() if k != "leaving"}, undo=fresh))
        chat.pop("leaving", None)
        chat["undo"] = fresh
        self.hush(chat)

    def working(self, chat_id, *states):
        """This chat, when its undo is in one of these states, else None. Called with the chats' lock held."""
        chat = self.chats.all.get(chat_id)
        return chat if chat and undo_state(chat) in states else None

    def stop_and_list(self, chat_id):
        """Stop the jobs with everything they started, then work out what can be put back. Nothing in the project is touched."""
        with self.chats.lock:
            chat = self.working(chat_id, "stopping")
            if not chat:
                return
            mine = chat["undo"]["jobs"]
            self.chats.moving.update(mine)
        alive = None
        try:
            for job in mine:
                ok, said = self.stop_one(job)
                alive = alive or (None if ok else said)
        finally:
            self.chats.moving.difference_update(mine)
        stopped = [run for run in map(run_of, mine) if run]
        if alive:
            return self.wait_with(chat_id, alive, "stop")
        rows = {run.id: self.planned(run, mine) for run in stopped}
        with self.chats.lock:
            chat = self.working(chat_id, "stopping")
            if not chat:
                return
            self.over(chat, mine, {run.id: run for run in stopped})
            chat["undo"].update(state="asking", next=None, why=None, jobs=[run.id for run in stopped], marks={run.id: onward.mark(run) for run in stopped}, list=rows)
            self.chats.save(chat)

    @staticmethod
    def stop_one(job):
        """(whether nothing of this job is going any more, what to say)."""
        if not run_of(job):
            jobs.stop_starting(job)  # it's still choosing a route
        run = run_of(job)  # it may have begun in that very moment
        if run:
            return jobs.stop_fully(run)
        return not jobs.alive(jobs.who(job)), f"job {job} is still starting, and couldn't be stopped."

    def planned(self, run, mine):
        """What an undo of this job would do, and which other jobs began with its changes in place."""
        got = undo.survey(run)
        built = undo.built_on(run, [f["path"] for f in got["back"]]) if got["back"] else []
        names = {r.id: chats.short(runs.task_of(r.state), 80) for r in self.watch.runs()} if built else {}
        return row_of(run, got, built_on=[{"job": b["run"], "task": names.get(b["run"], ""), "status": b["status"], "files": b["files"][:SHOWN]} for b in built if b["run"] not in mine])

    def over(self, chat, mine, found):
        """These jobs were stopped for good, so nothing in the chat goes on with them, and what is lined up waits for you."""
        for m in [m for m in chat["messages"] if m["kind"] == "job" and m["job"] in mine]:
            if m["job"] not in found:  # it never began
                chat["messages"].remove(m)
                spent(chat, m["job"])
            m["starting"] = False
        for s in onward.steps(chat):
            if s["job"] not in mine or s["state"] in onward.SETTLED:
                continue
            for k in ("halted", "cut_at", "wait", "answer"):
                s.pop(k, None)
            s.update(state="stopped", why="", ended=self.clock())
            if s["job"] in found:
                s["mark"] = onward.mark(found[s["job"]])
            else:
                s.update(jobs=[j for j in s["jobs"] if j != s["job"]], job=None)
        self.chats.onward.restored(chat)

    def do(self, project, chat_id, what):
        """Your answer to the list, or what you want after an undo: undo, keep, delete or redo."""
        with self.chats.lock:
            chat = self.chats.get(project, chat_id)
            u = chat.get("undo")
            if not u or what not in can(u):
                raise chats.No("That can't be done now: things changed since the page showed it." if u else "There's no undo in this chat.")
            if set(u["jobs"]) & self.chats.moving:
                raise chats.No("Its job is being stopped or picked up right now. Try again in a moment.")
            if what == "keep":
                chat["undo"] = None
                self.chats.onward.restored(chat)  # what is lined up waits for you, also when a job couldn't be stopped
                self.chats.add(chat, "note", text="You kept the changes. Nothing was put back, and this chat stays.")
                return {}
            found = {r.id: r for r in self.watch.runs()}
            if what == "delete":
                u["leave"] = True
            elif what == "undo" and (u["next"] == "stop" or any(j not in found or onward.mark(found[j]) != mark for j, mark in u["marks"].items())) and u["next"] not in ("undo", "redo"):
                u.update(state="stopping", next=None, why=None)  # a job went on in a terminal, so the list isn't right any more
            elif u["state"] == "stuck":
                u.update(state="undoing" if u["next"] == "undo" else "redoing", next=None, why=None)
            else:
                u.update(state="undoing" if what == "undo" else "redoing", way=what, began=time.time(), at=self.clock(), results={}, next=None, why=None)
            self.chats.save(chat)
            state = u["state"]
        if what != "delete":
            self.go(self.stop_and_list if state == "stopping" else self.put_back, chat_id)
            return {}
        try:
            gone = self.depart(chat_id)
        except Exception:
            with self.chats.lock:
                self.stay(chat)
            raise
        if not gone:
            raise chats.No("A job in this chat is going again, so it wasn't deleted.")
        return {"deleted": [gone]}

    def put_back(self, chat_id):
        """Put the files back, or the jobs' changes again, job by job. Each result is saved, so a later try goes on where this one stopped."""
        with self.chats.lock:
            chat = self.working(chat_id, "undoing", "redoing")
            if not chat:
                return
            u = chat["undo"]
            way, began, mine = u["way"], u["began"], [j for j in u["jobs"] if j not in u["results"]]  # the oldest first: that is how the list was made
        for job in mine:
            run = run_of(job)
            if not run:
                continue
            got = self.one(run, way, began)
            if got["why"] and (got["state"] == "going" or got["why"] in (undo.RUNNING, undo.ALIVE)):
                return self.wait_with(chat_id, got["why"], way if got["state"] == "going" or way == "redo" else "stop")
            if way == "undo":
                self.dismiss(run)
            with self.chats.lock:
                u["results"][job] = row_of(run, got, patches=got["patches"], redo=got["redo"])
                self.chats.save(chat)
        with self.chats.lock:
            rows = [u["results"][j] for j in u["jobs"] if j in u["results"]]
            whole = len(rows) == len(u["jobs"]) and all(as_listed(u["list"].get(r["job"]), r) for r in rows)
            u.update(state="done", redo=any(r["redo"] for r in rows), leave=way == "undo" and whole)
            self.chats.add(chat, "undo", way=way, jobs=rows, text="\n".join(in_words(r, way) for r in rows) or "No job had started, so there was nothing to put back.")
        if way == "undo":
            self.go_or_tell(chat_id, whole)

    def go_or_tell(self, chat_id, whole=True):
        """After an undo: delete the chat when all went back as listed. Otherwise it stays with the result, and you're told."""
        if whole and self.depart(chat_id):
            return
        with self.chats.lock:
            chat = self.chats.all.get(chat_id)
        if chat:
            self.chats.heard(chat, "undo_left")

    @staticmethod
    def one(run, way, began):
        """One job's files. An earlier try may have been cut off, or have finished right before that was saved in the chat."""
        got = undo.finish(run)
        if got and (got["why"] or got["way"] == way):
            return got
        j = undo.journal(run)
        return undo.last(run) if j and j["way"] == way and j["at"] >= began else undo.undo(run) if way == "undo" else undo.redo(run)

    @staticmethod
    def dismiss(run):
        """A job that asked you something can't go on from files that were put back, so it doesn't ask any more."""
        fresh = runs.Run(run.dir)
        if going_on(fresh) == "waiting for your answer":
            fresh.state["dismissed"] = runs.now()
            fresh.write_state()

    def wait_with(self, chat_id, why, then):
        """An undo can't go on now. It's kept as it is, and you're told."""
        with self.chats.lock:
            chat = self.working(chat_id, *AT_WORK)
            if not chat:
                return
            chat["undo"].update(state="stuck", why=why[0].upper() + why[1:], next=then)
            self.chats.save(chat)
        self.chats.heard(chat, "undo_left")

    def give_up(self, chat_id, e):
        """Something went wrong that nobody thought of."""
        with self.chats.lock:
            chat = self.chats.all.get(chat_id)
            if not chat or not in_undo(chat):
                return
            if chat["undo"]["state"] == "done":
                self.stay(chat)
        if chat["undo"]["state"] in AT_WORK:
            self.wait_with(chat_id, f"Baton hit a mistake of its own ({type(e).__name__})", "stop" if chat["undo"]["state"] == "stopping" else chat["undo"]["way"])
        else:
            self.chats.heard(chat, "undo_left")

    def go_on(self):
        """Take up what was cut off when the app ended: a job being stopped, files being put back, or the delete after that."""
        with self.chats.lock:
            todo = []
            for chat in self.chats.all.values():
                u = chat.get("undo") or {}
                if u.get("state") == "stuck" and u["next"] in ("undo", "redo"):  # half done, and what was in the way may be gone
                    u.update(state="undoing" if u["next"] == "undo" else "redoing", next=None, why=None)
                    self.chats.save(chat)
                if in_undo(chat) and not asks(chat):
                    todo.append(({"stopping": self.stop_and_list, "done": self.go_or_tell}.get(u["state"], self.put_back), chat["id"]))
        for work, chat_id in todo:
            self.go(work, chat_id)

    def undo_of(self, project, chat_id):
        """All there is about this chat's undo, for the page: {"state", "way", "at", "why", "can", "jobs": a list or a result for each job}, or None."""
        with self.chats.lock:
            chat = self.chats.get(project, chat_id)
            u = chat.get("undo")
            return u and dict(brief_undo(chat), jobs=[u["results"].get(j) or u["list"][j] for j in u["jobs"] if j in u["results"] or j in u["list"]])

    def mark_runs(self):
        """Make `binned` in every run say what its chat's file says. A run that is going is its own baton's to write, so that one comes later."""
        with self.work:
            with self.chats.lock:
                here, away = ({j for c in some.values() for j in owned(c)} for some in (self.chats.all, self.chats.bin))
            for run in self.watch.runs():
                gone = run.id in away
                if run.state.get("cleared") or bool(run.state.get("binned")) == gone or not (gone or run.id in here):
                    continue
                try:
                    fresh = runs.Run(run.dir)
                    if watch.status_of(fresh) == "running":
                        continue
                    if gone:
                        fresh.state["binned"] = True
                    else:
                        fresh.state.pop("binned", None)
                    fresh.write_state()
                except (OSError, ValueError):
                    traceback.print_exc()  # the app hides it by its chat anyway, and the next look tries again

    # Bringing back
    def restore(self, project, ids):
        """Bring these chats back, as they were. Nothing starts by itself in them: what could go on is paused."""
        with self.work:
            with self.chats.lock:
                for chat in [self.away(project, i) for i in ids_in(ids)]:
                    back = {k: v for k, v in chat.items() if k != "deleted"}
                    if back["updated"] + IDLE <= self.clock():
                        back["updated"] = self.clock()  # bringing an idle chat back mustn't immediately put it away again
                    self.chats.onward.restored(back)
                    self.chats.save(back)
                    del chat["deleted"]
                    chat.update(back)
                    self.chats.all[chat["id"]] = self.chats.bin.pop(chat["id"])
            self.mark_runs()
            qwen_log.refresh(project)
        return {"restored": ids}

    def away(self, project, chat_id):
        chat = self.chats.bin.get(chat_id)
        if not chat or chat["project"] != project or chat_id in self.clearing:
            raise chats.No("That chat isn't in Recently deleted any more.")
        return chat

    # Clearing away
    def forget(self, project, ids):
        """Delete these for good, now."""
        with self.work:
            with self.chats.lock:
                for i in ids_in(ids):
                    self.away(project, i)
            kept = self.clear(ids)
        if kept:
            raise chats.No("Not everything could be removed yet, because something still uses it. Baton tries again within the hour.")
        return {"forgotten": ids}

    def expire(self):
        """Only delete what would need no confirmation. Never stop, undo, or answer for the person."""
        for project, due in self.candidates(self.watch.runs(), self.clock()).items():
            try:
                before, findings = self.look_into(project, due)  # Git outside the chats' lock, never the preview cache
            except chats.No:
                continue  # a chat moved or a job was picked up
            except Exception:
                traceback.print_exc()
                continue
            with self.work, self.chats.lock:
                self.preview.pop(project, None)
                found = {r.id: r for r in self.watch.runs()}
                for i, finding in findings.items():
                    chat = self.chats.all.get(i)
                    if not finding["clear"] or not chat or chat["project"] != project:
                        continue
                    try:
                        when = self.deadline(chat, found)
                        if when is None or when > self.clock():
                            continue
                        mine = [found[j] for j in owned(chat) if j in found]
                        if self.stand(project, [i], mine)[i] == before[i]:
                            self.put_away(chat, finding)
                    except chats.No:
                        continue
                    except Exception:
                        traceback.print_exc()

    def sweep(self, expire=True):
        """Move inactive chats on startup and at midnight. Keep the hourly retention and crash recovery sweep."""
        if expire:
            self.expire()
        with self.work:
            with self.chats.lock:
                due = [i for i, c in self.chats.bin.items() if self.at(c) + KEPT <= self.clock()]
            self.clear(dict.fromkeys([*self.clearing, *due]))
            self.mark_runs()
            # A crash can land between the authoritative chat save and either
            # mark_runs or regeneration of the private Markdown.
            with self.chats.lock:
                projects = {c["project"] for group in (self.chats.all, self.chats.bin) for c in group.values()}
            for project in projects:
                qwen_log.refresh(project)

    def clear(self, ids):
        """Turn these chats into numbers. Returns those that have to wait: they are noted, so the next sweep takes them."""
        with self.work:
            for i in ids:
                with self.chats.lock:
                    chat = self.chats.bin.get(i)
                    self.clearing[i] = sorted({*self.clearing.get(i, []), *(owned(chat) if chat else [])})
            self.note()
            kept = []
            for i in ids:
                try:
                    done = self.clear_one(i, self.clearing[i])
                except (OSError, ValueError, KeyError, TypeError):
                    traceback.print_exc()
                    done = False
                if done:
                    del self.clearing[i]
                    self.note()
                else:
                    kept.append(i)
            self.let_go_of_plans()
            return kept

    def note(self):
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        if self.clearing:
            runs.save_private(self.journal, self.clearing)
        else:
            self.journal.unlink(missing_ok=True)

    def clear_one(self, chat_id, mine):
        """Its runs first, then the chat, then what else is about it. Returns False when a job is going, or an answer hasn't ended yet. Safe to repeat."""
        until = time.time() + ENDING
        while chat_id in self.chats.talking and time.time() < until:
            time.sleep(0.05)
        every = self.watch.runs()
        if chat_id in self.chats.talking or any(r.id in mine and watch.status_of(r) == "running" for r in every):
            return False
        for job in mine:
            if JOB_ID.fullmatch(job):  # it becomes a path
                self.clear_job(chat_id, job, every)
        path = self.chats.folder / f"{chat_id}.json"
        with self.chats.lock:
            self.cleared.add(chat_id)
        if path.exists():
            cleared.clear_chat(path)
        with self.chats.lock:
            self.chats.bin.pop(chat_id, None)
        waiting = self.chats.waiting
        with waiting.lock:
            waiting.drop([t for t, w in waiting.all.items() if w["for"][2] == chat_id or w["for"][2] in mine])
        return True

    def clear_job(self, chat_id, job, every):
        folder = runs.home() / "runs" / job
        try:
            run = runs.Run(folder)
        except (OSError, ValueError):  # it never became a run, or baton can't count it: there are no numbers to keep
            if folder.is_dir():
                shutil.rmtree(folder)
            for kind in ("log", "pid", "who", "exit"):
                (runs.home() / "jobs" / f"{job}.{kind}").unlink(missing_ok=True)
            return
        if not run.state.get("cleared"):
            try:
                footprint.hand_over(run, every)
            except (ValueError, KeyError, TypeError):
                traceback.print_exc()  # a damaged record is no reason to keep the text
            note = str(run.state.get("grok_note_dir") or "")
            if GROK_NOTES.fullmatch(note):
                shutil.rmtree(note, ignore_errors=True)
        cleared.clear_run(folder, keep_plan=self.plan_used(job, chat_id))

    def plan_used(self, run_id, besides=None):
        with self.chats.lock:
            return any(uses_plan(c, run_id) for some in (self.chats.all, self.chats.bin) for i, c in some.items() if i != besides)

    def let_go_of_plans(self):
        """Remove the plans that stayed for a newer chat, once that one is cleared too."""
        for run in self.watch.runs():
            if run.state.get("cleared") and run.plan_path.exists() and not self.plan_used(run.id):
                try:
                    cleared.clear_run(run.dir)
                except OSError:
                    traceback.print_exc()

    def keep_clearing(self):
        """What a thread of the app does."""
        try:
            self.go_on()
        except Exception:
            traceback.print_exc()
        last_day = None
        while True:
            now = self.clock()
            today = datetime.fromtimestamp(now).date()
            tonight = midnight(now, after=True)
            try:
                self.sweep(expire=today != last_day)
                last_day = today
            except Exception:
                traceback.print_exc()
            time.sleep(max(0, min(EVERY, tonight - self.clock())))
