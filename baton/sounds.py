"""The sounds and notifications of `baton app`: one when something finished, another when something needs you.

The app's server listens, not the page, because browsers slow down hidden tabs. It only reads what runs and
background jobs leave in ~/.baton, so every project counts, and jobs started elsewhere too. On a Mac it plays one of
the built-in sounds with afplay. Elsewhere the page plays a tone. Nothing here can reach a job: if a sound or the player is
missing, it's just quiet.
"""
import os
import subprocess
import sys
import threading
import time

from . import jobs, runs, watch
from .chats import short

TOGETHER = 2     # seconds: what stops within them makes one sound
NEWS_KEPT = 50
PLAY_SECONDS = 15
AFPLAY = "/usr/bin/afplay"
FOLDER = "/System/Library/Sounds"
NAMES = ("Basso", "Blow", "Bottle", "Frog", "Funk", "Glass", "Hero", "Morse", "Ping", "Pop", "Purr", "Sosumi", "Submarine", "Tink")
DEFAULTS = {"on": True, "volume": 70, "done": "Glass", "needs": "Funk"}
ALLOWED = {"on": lambda v: isinstance(v, bool), "volume": lambda v: type(v) is int and 0 <= v <= 100,
           "done": lambda v: isinstance(v, str) and v in NAMES, "needs": lambda v: isinstance(v, str) and v in NAMES}
TITLES = {"done": "Job finished", "needs_decision": "A job is waiting for you", "error": "Job stopped: error", "not_finished": "Job stopped: not finished",
          "checks_failed": "Job stopped: checks failed", "out_of_plans": "Job stopped: out of plans", "limit_stopped": "Job stopped at a limit",
          "interrupted": "Job stopped: interrupted", "refused": "A job was refused", "not_started": "A job didn't start",
          "reply": "The chat replied", "no_reply": "The chat couldn't answer",
          # a chat that keeps going: only when it needs you, and once at the end
          "decisions": "A decision is waiting for you", "migration": "A migration is waiting for you", "halted": "Everything stopped: three parts in a row failed",
          "upload": "A picture is waiting for you",
          "finished": "Everything is finished", "leftover": "Finished, but not everything worked",
          # a chat you wanted gone and that is still there
          "kept": "A chat wasn't deleted", "undo_left": "An undo needs a look"}


def settings(saved):
    """The saved choices, with the default for any that's missing or isn't allowed."""
    saved = saved if isinstance(saved, dict) else {}
    return {k: saved[k] if k in saved and ok(saved[k]) else DEFAULTS[k] for k, ok in ALLOWED.items()}


def player():
    """The program that plays sounds here, or None when that's left to the page. Tests name a pretend one."""
    return os.environ.get("BATON_PLAYER") or (AFPLAY if sys.platform == "darwin" and os.access(AFPLAY, os.X_OK) else None)


def play(name, volume):
    """Play a built-in sound without waiting for it. A name that isn't on the list, or no player, is silence."""
    program = player()
    if not program or name not in NAMES:
        return
    try:
        child = subprocess.Popen([program, "-v", f"{volume / 100:g}", f"{FOLDER}/{name}.aiff"], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return
    threading.Thread(target=_see_off, args=(child,), daemon=True).start()


def _see_off(child):
    try:
        child.wait(PLAY_SECONDS)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


class Bell:
    """Notices what stopped since the app started. `news` is for the page's notifications, `chime` the last sound."""

    def __init__(self, seen, chats, chosen, play=play, clock=time.time):
        self.watch, self.chats, self.chosen, self.play, self.clock = seen, chats, chosen, play, clock
        self.lock = threading.Lock()
        self.began = int(clock())
        self.news, self.chime, self.last = [], None, 0
        self.waiting, self.since = [], None  # what stopped and hasn't been told yet, and when the first of it did
        self.doubt = set()  # looked crashed a moment ago; it may only have been saving its end, so it's looked at twice
        self.known = {r.id: mark(r, watch.status_of(r)) for r in seen.runs()}  # run id -> how it ended, None while it runs
        self.settled = {j for j in self.started() if made_a_run(j) or not jobs.outcome(j)[0]}  # background jobs with nothing more to say

    def tick(self):
        """Once a second: look, and tell once what stopped together is all in."""
        every, doubt = self.watch.runs(), set()
        self.look_at_runs(every, doubt)
        self.look_at_starts(doubt)
        self.doubt = doubt
        with self.lock:
            if not self.waiting or doubt or self.clock() - self.since < TOGETHER:
                return
            batch, self.waiting = self.waiting, []
        self.tell(batch, {r.id: r for r in every})

    def look_at_runs(self, every, doubt):
        for run in every:
            if run.id in self.chats.moving:
                continue  # the page is stopping it or picking it up
            status = watch.status_of(run)
            new, ended = run.id not in self.known, mark(run, status)
            if not new and self.known[run.id] == ended:
                continue
            if crashed(run, status) and run.id not in self.doubt:
                doubt.add(run.id)
                continue
            self.known[run.id] = ended
            if ended and not runs.gone(run.state) and not self.chats.quiet(run.id) and not (new and watch.seconds(run.state["updated"]) < self.began) and not yours(run, status):
                self.add(status, job=run.id)

    def look_at_starts(self, doubt):
        """Background jobs whose baton ended before it made a run, wherever they were started."""
        for job in self.started() - self.settled:
            going, code, _ = (False, 0, "") if made_a_run(job) else jobs.outcome(job)
            if going:
                continue
            if code is None and job not in self.doubt:
                doubt.add(job)
                continue
            self.settled.add(job)
            if code not in (0, 130) and not made_a_run(job) and not self.chats.quiet(job):  # 0 was only a dry run, and 130 is you stopping it
                self.add("refused" if code == 3 else "not_started", job=job)

    @staticmethod
    def started():
        try:
            return {e.name.rpartition(".")[0] for e in os.scandir(runs.home() / "jobs") if e.name.endswith((".who", ".exit"))}
        except OSError:
            return set()  # no background job yet

    def replied(self, chat, what, job=None):
        """A chat's answer ended: 'reply', 'no_reply', or 'not_started' for a job it asked for. Or what a chat that keeps going says
        for its jobs, which are quiet by themselves."""
        self.add(what, job=job, chat=chat)

    def add(self, what, job=None, chat=None):
        with self.lock:
            if not self.waiting:
                self.since = self.clock()
            self.waiting.append({"what": what, "job": job, "chat": chat})

    # Telling
    def tell(self, batch, found):
        batch = [e for e in batch if not (e["job"] in found and found[e["job"]].state.get("dismissed"))]
        batch = [e for e in batch if not (e["chat"] or {}).get("deleted") and not self.chats.deleting.has(e["job"])]  # deleted in the meantime
        if not batch:
            return
        chosen, kind = self.chosen(), "needs" if any(kind_of(e["what"]) == "needs" for e in batch) else "done"
        if chosen["on"]:
            self.chime = {"n": self.number(), "kind": kind}
            self.play(chosen[kind], chosen["volume"])
        stopped = {e["job"] for e in batch}
        self.news = (self.news + [self.item(e, found, stopped) for e in batch])[-NEWS_KEPT:]

    def item(self, e, found, stopped):
        """One notification. `job` is there only if it has a page to open."""
        run, chat = found.get(e["job"]), e["chat"] or self.chats.of_job(e["job"])
        project = run.state["project"] if run else chat["project"] if chat else jobs.who(e["job"]).get("project")
        lines = [short(run.state["task"], 140)] if run else []
        if not run and e["job"]:
            lines = [short(self.chats.task_of(chat, e["job"]) if chat else jobs.outcome(e["job"])[2], 140)]
        where = f" in {os.path.basename(project)}" if project else ""
        if chat:
            lines.append(f"Chat “{short(chat['title'], 60)}”{where}")
            going = self.chats.still_going(chat, found, stopped)
            if going:
                lines.append(f"{going} job{'' if going == 1 else 's'} still running in this chat")
            elif e["what"] not in ("reply", "no_reply", "decisions", "migration", "upload", "halted", "finished", "leftover", "kept", "undo_left"):
                needy = kind_of(e["what"]) == "needs" or self.chats.needing(chat, found)
                lines.append("No other jobs in this chat are running" if needy else "All jobs in this chat are finished")
        else:
            lines.append(f"Started outside the app{where}")
        return {"n": self.number(), "title": TITLES.get(e["what"], "Job stopped"), "body": "\n".join(x for x in lines if x), "project": project,
                "job": run.id if run else None, "chat": chat and chat["id"], "tag": e["job"] or f"chat-{chat['id']}"}

    def told(self):
        """The news for the page, without what was about a chat that is deleted now."""
        return [n for n in self.news if not n["chat"] or n["chat"] in self.chats.all]

    def number(self):
        """Always higher than the last, also after a restart, so a page left open knows what's new."""
        self.last = max(self.last + 1, int(time.time() * 1000))
        return self.last


def kind_of(what):
    return "done" if what in ("done", "reply", "finished", "leftover") else "needs"


def mark(run, status):
    """How a run ended, or None while it runs. One that's picked up again and ends has another mark."""
    return None if status == "running" else (status, run.state["updated"], len(run.state["attempts"]))


def crashed(run, status):
    return status == "interrupted" and run.state["status"] == "running"


def yours(run, status):
    """Whether you ended it yourself: `baton stop`, the page's Stop, or Ctrl-C where it ran."""
    return status == "stopped" or (status == "interrupted" and (not crashed(run, status) or (run.dir / "stop").exists()))


def made_a_run(job):
    return (runs.home() / "runs" / job).exists()
