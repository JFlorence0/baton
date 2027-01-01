"""The chats in `baton app`: a model that can only read the project, and the jobs it asks baton for.

A chat is one file, ~/.baton/chats/<id>.json, and the app is the only one that writes it. Claude and Codex keep
their own sessions. A message brings a session what it hasn't seen yet, so reports and the other model's part of the
talk reach it. A new session or a stateless Ollama reply gets the saved conversation. The chat writes a
job request, and baton starts that as an ordinary background run, with its refusals, routing and limits.
In a chat that keeps going (the default), it writes all of them at once, and onward.py works through them.
A deleted chat has "deleted" in its file. It's kept apart from the others here, so nothing looks at it or goes on in it; see deleting.py.
"""
import contextlib
import json
import os
import posixpath
import re
import secrets
import signal
import subprocess
import tempfile
import threading
import time
import traceback

from . import card, carry, chatsize, checklist, config, deleting, jobs, limits, local_log, local_queue, measurements, ollama, onward, pictures, planning, posttests, preferences, progress,prompts, resets, review, router, runs, search, shortcuts, tools, trial, watch, workers
from . import qwen_failures, qwen_lessons, qwen_log, test_commands, uploads
from .workers import more_than_reading

NEWS_MAX = 60000     # characters of earlier conversation a session is given
REPLY_SECONDS = 900  # for one answer
AWAY = 5 * 3600      # how long the backup stands in, when the first choice doesn't say when it's back
READING_SHOWN = 5    # the last things the chat looked at, while it answers
AT_ONCE = 5          # jobs one answer may start
TEXT_MAX = 100000    # characters in one message or task: it's handed to baton as an argument, and those have a limit
NO_SHORTCUT = object()
REQUEST = re.compile(r"^[ \t]*```[ \t]*baton-job[ \t]*\n(.*?)^[ \t]*```[ \t]*$\n?", re.M | re.S)
UNFINISHED = re.compile(r"^[ \t]*```[ \t]*baton-(?:job|parts|ask|change|upload)\b.*\Z", re.M | re.S)
LOST = re.compile(r"no conversation found|no rollout found|thread not found", re.I)


class No(Exception):
    """Something the page asked for that can't be done, in words for you."""


class Chats:
    def __init__(self, seen, clock=time.time):
        self.lock = threading.RLock()
        self.watch, self.clock = seen, clock
        self.heard = lambda chat, what, job=None: None  # told when an answer ends, and what a chat that keeps going has to say; see sounds.py
        self.whole = set()  # chats that are being changed in several steps, and saved once at the end
        self.onward = onward.Onward(self, clock)
        self.uploads = uploads.Uploads(self, clock)
        self.moving = set()  # jobs the page is stopping or picking up right now, so what they were isn't news
        self.talking = {}  # chat id -> {"proc", "stopped", "reading"} while its model answers
        self.folder = runs.home() / "chats"
        self.folder.mkdir(parents=True, exist_ok=True)
        self.waiting = pictures.Waiting(self.folder / "waiting")
        self.all, self.bin = {}, {}  # chat id -> chat; the deleted ones that can still be restored are in bin
        self.deleting = deleting.Deleting(self, clock)
        for path in self.folder.glob("*.json"):
            try:
                chat = json.loads(path.read_text())
                chat_id = chat["id"]
            except (OSError, ValueError, KeyError, TypeError):
                continue  # damaged: left alone, not shown
            if chat.get("cleared"):
                continue  # only its numbers are left
            (self.bin if chat.get("deleted") else self.all)[chat_id] = chat
            if chat.get("busy"):
                chat["busy"], chat["sessions"] = None, {}  # its session may have half an answer, so start from what's saved
                turn = onward.asked(chat) or {}
                local_queue.interrupted(turn)
                if turn.get("timing"):
                    turn["timing"].update(outcome="interrupted", interruption_observed=self.clock())
                    interrupted_call(chat, turn, self.clock())
                event = turn.get("qwen_trial")
                if event and event["reviewer"]["status"] == "pending":
                    trial.outcome(event, "interrupted")
                    by = event["reviewer"]
                    by.update(status="interrupted", skip="interrupted", counted=not bool(by.get("timing")))
                trial.record_chat_takeover(chat, event)
                self.cut_short(chat, turn)
                if chat.get("deleted"):
                    continue
                if event and not chat.get("again"):
                    event.pop("pending_draft", None)
                self.save(chat)
                qwen_log.capture(chat, turn)

    def cut_short(self, chat, turn):
        """Recover both a saved busy turn and a reply that unwound during close."""
        last = (turn.get("attempts") or [{}])[-1]
        if last.get("local_session") and not last.get("exit_confirmed"):
            jobs.stop_worker(last)
            if not jobs.local_gone(last):
                chat["again"] = None
                if not chat.get("deleted"):
                    self.add(chat, "note", text="Work saved. Could not confirm that Qwen stopped.")
                return
            last["exit_confirmed"] = True
        if chat.get("deleted"):
            return
        if onward.on(chat):
            self.onward.cut_short(chat)
        elif not turn.get("stop_requested"):
            self.add(chat, "note", text="The page was closed before the chat answered. Send a message to carry on.")

    # Saved chats
    def get(self, project, chat_id):
        chat = self.all.get(chat_id)
        if not chat or chat["project"] != project:
            raise No("That chat was deleted." if self.bin.get(chat_id, {}).get("project") == project else "That chat isn't in this project.")
        return chat

    def rename(self, project, chat_id, title):
        if not isinstance(title, str) or title != "".join(title.splitlines()) or "\0" in title:
            raise No("Enter a title on one line, from 1 to 120 characters.")
        title = title.strip()
        if not 1 <= len(title) <= 120:
            raise No("Enter a title on one line, from 1 to 120 characters.")
        with self.lock:
            chat = self.get(project, chat_id)
            self.save(dict(chat, title=title))
            chat["title"] = title

    def add(self, chat, kind, **more):
        with self.lock:
            chat["count"] += 1
            message = dict(more, id=f"m{chat['count']}", n=chat["count"], kind=kind, at=self.clock())
            if kind in ("you", "nudge"):
                message.setdefault("timing", measurements.submission(message["at"]))
                message.setdefault("routing_policy", {"version": 1, "mode": "auto"})
            chat["messages"].append(message)
            chat["updated"] = message["at"]
            self.save(chat)
            return message

    @contextlib.contextmanager
    def together(self, chat):
        """Save what is changed in here once, at the end."""
        with self.lock:
            outer = chat["id"] not in self.whole
            self.whole.add(chat["id"])
            try:
                yield
            finally:
                if outer:
                    self.whole.discard(chat["id"])
                    self.save(chat)

    def save(self, chat):
        if chat["id"] in self.whole or chat["id"] in self.deleting.cleared:
            return
        runs.save_private(self.folder / f"{chat['id']}.json", chat)

    def runs(self):
        """Every run except those of deleted chats. The chat's own file decides: `binned` in a run follows it a moment later."""
        with self.lock:
            here, away = ({job for c in some.values() for job in deleting.owned(c)} for some in (self.all, self.bin))
        return [r for r in self.watch.runs() if r.id in here or not (r.id in away or runs.gone(r.state))]

    def jobs(self):
        """Job id -> its chat, for every job a chat started."""
        with self.lock:
            return {m["job"]: chat for chat in self.all.values() for m in chat["messages"] if m["kind"] == "job"}

    def chat_activity(self, project, report=None):
        """New turns carry their own outcome. Older chats only prove attributed replies."""
        def local(name):
            if isinstance(name, str) and name.startswith("ollama:"):
                return qwen_failures.model_tag(name.removeprefix("ollama:").removesuffix(" default"))

        models = {}
        with self.lock:
            for chat in self.all.values():
                if chat["project"] != project:
                    continue
                if report:
                    report.chat(chat)
                tracked = False
                for m in chat["messages"]:
                    if m["kind"] == "nudge" or (m["kind"] == "you" and not m.get("direct")):
                        record = m.get("local_chat", {})
                        tracked = local(record.get("model"))
                        if tracked and record.get("outcome") in ("local", "rerouted"):
                            watch.count_model(models, tracked, record["outcome"])
                    elif not tracked and m["kind"] == "chat" and (model := local(m.get("model"))):
                        watch.count_model(models, model, "local")
            if report and (report.has("chat") or report.comparison):
                for chat in self.all.values():
                    if chat["project"] == project:
                        hosted_history(chat, report)
        return dict(chat_replies=sum(row["local"] for row in models.values()),
                    chat_rerouted=sum(row["rerouted"] for row in models.values()), chat_models=models)

    def listed(self, project, briefs, every=None):
        """This project's chats for the list, newest first, each with its jobs, newest first."""
        tonight = self.deleting.tonight(project, self.watch.runs() if every is None else every)
        with self.lock:
            mine = sorted((c for c in self.all.values() if c["project"] == project), key=lambda c: -c["updated"])
            return [{"id": c["id"], "title": c["title"], "updated": c["updated"], "expires": tonight.get(c["id"]),
                     "asks": self.onward.asks(c), "busy": bool(c["busy"]),
                     "going": self.busy_itself(c), "leaving": deleting.leaving(c), "undo": deleting.brief_undo(c),
                     "jobs": [b for b in (briefs.get(m["job"]) or starting(m) for m in reversed(c["messages"]) if m["kind"] == "job") if b]} for c in mine]

    @staticmethod
    def busy_itself(chat):
        """Whether baton is at work here, also between two of its jobs, or on putting files back or a picture on S3."""
        return bool(onward.active(chat) and not chat.get("paused")) or deleting.undo_state(chat) in deleting.AT_WORK or bool(uploads.moving(chat))

    def search(self, project, asked):
        """Where these words are in this project's saved chats, with the titles their jobs' cards have."""
        names = {r.id: card.bare((r.state.get("tasks") or {}).get("title", "")) for r in self.watch.runs() if r.state["project"] == project}
        with self.lock:
            mine = [dict(c, messages=list(c["messages"])) for c in self.all.values() if c["project"] == project]
        return search.search(mine, asked, names)

    def shown(self, project, chat_id):
        with self.lock:
            chat = self.get(project, chat_id)
            try:
                cfg = self.watch.config(project)
                models = cfg["chat"]
                key, why = chat_choice(chat, cfg)
            except config.ConfigError:
                models = {"first": "none", "backup": "none"}
                key, why = "first", ""
            hidden = ("flags", "by", "tell", "local_chat", "qwen_trial", "trial_exclusion", "trial_note",
                      "timing", "attempts", "stop_requested", "s3_refusal", "approved_s3")
            size = self.size(chat)
            talk = self.talking.get(chat_id, {})
            reading, active = talk.get("reading", []), talk.get("model")
            messages = []
            turns = {}
            for m in chat["messages"]:
                shown = {k: v for k, v in (uploads.shown(m) if m["kind"] == "upload" else m).items() if k not in hidden}
                if event := m.get("qwen_trial"):
                    line = progress.chat_result(event, m is talk.get("turn"))
                    if line:
                        shown["trial_result"] = line
                        turns[m["id"]] = shown
                if turn := turns.pop(m.get("trial_note"), None):
                    shown["text"] = turn.pop("trial_result")  # use the existing handoff note when present
                messages.append(shown)
            return {"id": chat["id"], "title": chat["title"], "busy": chat["busy"], "looked": len(reading), "reading": reading[-READING_SHOWN:], "model": active or models.get(key, "Chat models off"),
                    "progress": progress.chat(talk), "queue": progress.chat_queue(chat_id, talk),
                    "model_why": "" if active else why, "parts": checklist.shown(chat, self.watch, self.moving), "size": size, "onward": self.onward.shown(chat), "leaving": deleting.leaving(chat), "undo": deleting.brief_undo(chat),
                    "messages": messages}

    # Its size, and a new chat in time
    def size(self, chat):
        """{'tokens', 'tip': None or {'level', 'why'}} for the session your next message goes to, or None while that isn't known.
        Once a session has shown the tip it keeps it, until you start a new chat with it."""
        try:
            cfg = self.watch.config(chat["project"])
        except config.ConfigError:
            return None
        key, _ = chat_choice(chat, cfg)
        if not key:
            return None
        session, limits = chat["sessions"].get(key) or {}, cfg["chat_size"]
        tokens, said = session.get("size"), chatsize.last_said(chat)
        if not tokens or session.get("plan") != " ".join(cfg["chat"][key].split()):
            return None
        going = self.still_going(chat, {r.id: r for r in self.watch.runs()}, ())
        why = chatsize.reason(tokens, limits, going, self.finished(chat), not chat["busy"] and time.time() - said > limits["away_minutes"] * 60)
        if chat.get("left", 0) >= next(m["at"] for m in reversed(chat["messages"]) if m["kind"] == "you"):
            why = None  # you went on in a new chat, and said nothing here since
        elif why and not session.get("tip"):
            session["tip"] = time.time()
            self.save(chat)
        elif not why and session.get("tip") and tokens >= limits["tip_from"]:
            why = chatsize.still(going)
        level = 1 + (tokens > limits["warn_over"]) + (tokens > limits["firm_over"])
        return {"tokens": tokens, "tip": {"level": level, "why": why} if why else None}

    def finished(self, chat):
        """Whether nothing is left to do here: no job running or waiting for you, no question open, no part open. That your last
        message was answered needs no look: a session that didn't answer is dropped, so its size isn't known either."""
        found = {r.id: r for r in self.watch.runs()}
        talk = [m for m in chat["messages"] if m["kind"] == "chat" or (m["kind"] == "you" and not m["direct"])]
        parts = checklist.shown(chat, self.watch) or {"parts": []}
        return not (chat["busy"] or onward.active(chat) or self.onward.asks(chat) or uploads.moving(chat) or self.still_going(chat, found, ()) or self.needing(chat, found)
                    or any(m["kind"] == "held" and not m.get("done") for m in chat["messages"]) or planning.unused(chat)
                    or (talk and talk[-1]["kind"] == "chat" and chatsize.asks(talk[-1]["text"]))
                    or any(p["state"] != "done" for p in parts["parts"]))

    def carry(self, project, chat_id, address):
        """What a new chat would start with. Nothing is started or changed by asking."""
        with self.lock:
            chat = self.get(project, chat_id)
            return {"chat": chat["id"], "title": chat["title"], "text": carry.note(chat, self.watch, f"{address}#chat/{chat['id']}")}

    # Pictures
    def keep(self, chat, loaded):
        """Put uploaded pictures in the chat's own folder, under names baton makes. Returns the names."""
        names = []
        for kind, data in loaded:
            chat["pictures"] = chat.get("pictures", 0) + 1
            names.append(pictures.new_name(chat["pictures"], kind))
            pictures.save(pictures.private_folder(self.folder / chat["id"]) / names[-1], data)
        return names

    def files(self, chat, names):
        return [self.folder / chat["id"] / name for name in names]

    def picture(self, project, chat_id, name):
        """The file of one picture in this chat. A name from anywhere else is just a name nobody knows."""
        with self.lock:
            chat = self.get(project, chat_id)
            if name not in known(chat):
                raise No("That picture isn't in this chat.")
            return self.files(chat, [name])[0]

    def carried_policy(self, chat, plan_run=None):
        """The flag for a job asked for now: your message's choice, or else the one its plan was made with."""
        flags = preferences.flags((onward.asked(chat) or {}).get("routing_policy"))
        if not flags and plan_run:
            try:
                flags = preferences.flags(runs.Run(runs.home() / "runs" / plan_run).state.get("routing_policy"))
            except (OSError, ValueError, KeyError):
                pass
        return flags

    # What you send
    def send(self, project, chat_id, text, direct, tickets=(), carried=None, keep=True, *, shortcut=NO_SHORTCUT, policy=None):
        """tickets name pictures the page uploaded for this message. carried is what a new chat takes along from the one whose
        button began it: {"from": that chat, "text": the note as you left it, "more": what you added}. keep is whether a new chat keeps going."""
        submitted = self.clock()
        if not project:
            raise No("Pick a project first.")
        cfg = self.watch.config(project)  # a mistake in the settings is said before anything is saved
        try:
            policy = preferences.validate(policy)
        except ValueError as e:
            raise No(str(e)) from e
        own = preferences.flags(policy)
        with self.lock:
            exact, explanation = None, None
            if shortcut is not NO_SHORTCUT:
                if text or tickets or carried:
                    raise No("Send a file action by itself.")
                prepared = shortcuts.prepare(project, tools.baton_home(), shortcut)
                direct = shortcut["kind"] == "replace"
                if direct:
                    if "bulk" not in cfg["routes"]:
                        raise No("This project has no bulk route for exact replacements.")
                    exact, text = prepared, shortcuts.task(prepared)
                else:
                    explanation = prepared
                    text = prepared["question"]
            command = None if tickets or carried or shortcut is not NO_SHORTCUT else test_commands.exact(text, cfg)
            if command:
                direct = True
            chat = self.get(project, chat_id) if chat_id else None
            if chat and chat["busy"] and not direct:
                raise No("The chat is still answering your last message.")
            if chat and carried:
                raise No("Only a new chat can take a note along.")
            if chat:
                self.deleting.free(chat)
            if direct and not (onward.on(chat) if chat else keep):  # one that keeps going waits by itself
                self.deleting.ready(project)
            old = self.get(project, carried["from"]) if carried else None
            loaded = [pictures.read(path) for path in self.waiting.paths(tickets or [], ("chat", project, chat_id or ""))]
            if not chat:
                now = self.clock()
                chat = {"id": runs.new_id(), "project": project, "title": short(text, 70) or counted(loaded).capitalize(), "created": now, "updated": now, "count": 0,
                        "messages": [], "sessions": {}, "reported": {}, "busy": None, "first_back": 0, "keep": keep}
                self.all[chat["id"]] = chat
            said, size = chatsize.last_said(chat), self.size(chat)
            about = {"minutes": round((time.time() - said) / 60, 1) if said else None, "showing": bool(size and size["tip"])}
            names = self.keep(chat, loaded)
            self.waiting.drop(tickets)
            if old:
                chat["from"], old["left"] = old["id"], time.time()
                for session in old["sessions"].values():
                    session.pop("tip", None)
                self.save(old)
                if (carried["text"] or carried["more"]) and self.plan_left(old):  # its parts still need the plan, so it comes along whole
                    planning.keep(chat, old["plan"]["run"])
                    self.add(chat, "plan", text=planning.text(old["plan"]["run"]))
            if not direct:
                event = (onward.asked(chat) or {}).get("qwen_trial")
                if event:
                    event.pop("pending_draft", None)
            self.add(chat, "you", text=text, direct=direct, timing=measurements.submission(submitted), routing_policy=policy,
                     **with_some(pictures=names, carried=self.taken(old, carried) if old else None, explanation=explanation))
            chat["again"] = chat.get("again") if direct else None  # what you say now is answered with it
            if command:
                why = test_commands.refusal(text, command, cfg)
                if why:
                    self.add(chat, "note", text=why)
                else:
                    self.add(chat, "note", text=command, test_command=command)
            elif exact:
                targets = list(exact["files"])
                flags = ["--route", "bulk", shortcuts.argument(exact), *own]
                if onward.on(chat):
                    self.onward.add(chat, [{"task": text, "touches": targets, "flags": flags}], {})
                elif any(overlap(targets, m["touches"]) for m in self.going(project)):
                    self.add(chat, "held", task=text, touches=targets, flags=flags, timing=self.job_timing(chat, held=True),
                             text="Another job may change these files. Start this replacement when that job is done.")
                else:
                    self.launch(chat, text, targets, flags)
            elif direct:
                self.straight(chat, text or f"The task is in the attached {'picture' if len(names) == 1 else 'pictures'}.", own, names)
            else:
                self.start_reply(chat, about)
            return chat["id"]

    def straight(self, chat, task, flags, names):
        """What you sent straight to baton. Pictures it literally asks to upload get a card, without a model, and the rest waits for them."""
        if onward.on(chat):
            wrong = self.onward.add(chat, [{"task": task, "attached": names, "flags": flags}], {})
        else:
            refs, only, why = self.uploads.asked(chat, task)
            wrong = [why] if why else []
            if not why and not only and uploads.stands(chat, refs)[0]:
                self.hold(chat, refs, task=task, touches=[], flags=flags, timing=self.job_timing(chat, held=True), **with_some(attached=names))
            elif not why and not only:
                self.launch(chat, task + uploads.confirmed(chat, refs), flags=flags, attached=names)
        for why in wrong:
            self.add(chat, "note", text=f"Baton didn't start this: {why}.")

    def hold(self, chat, refs, **job):
        """With Keep going off: a job that starts by itself once its pictures are live."""
        self.add(chat, "held", **job, uploads=refs, waits=True, text=uploads.until(chat, refs))

    def start_waiting(self, chat, found):
        """Start the held jobs whose pictures are live now. One whose files another job has waits for your click after all."""
        for m in [m for m in chat["messages"] if m["kind"] == "held" and m.get("waits") and not m.get("done")]:
            plans = planning.FLAG in m["flags"]
            if uploads.stands(chat, m["uploads"])[0]:
                continue
            if self.deleting.holds(chat) or (not onward.on(chat) and not plans and planning.not_yet(chat, found)):
                continue  # looked at again in a second
            going = [] if onward.on(chat) or plans else self.going(chat["project"])
            clash = next((g for g in going if overlap(g["touches"], m["touches"])), None)
            if clash:
                m.update(waits=False, text=f"Its pictures are live. It comes after “{short(clash['task'], 80)}”, because both may change the same files. Start it when that one is done.")
                self.save(chat)
                continue
            if len(going) >= AT_ONCE:
                continue
            try:
                m["itself"] = True
                self.start_held(chat, m, list(m["flags"]))
            except No as e:
                del m["done"], m["itself"]
                m.update(waits=False, text=f"It couldn't start by itself: {e}")
                self.save(chat)

    def start_reply(self, chat, about=None):
        """Have the chat model answer the latest message. about is what's noted with the answer's numbers."""
        chat["busy"] = time.time()
        turn = onward.asked(chat)
        measurements.resume(turn, self.clock())
        turn["timing"].setdefault("routing_started", self.clock())
        self.save(chat)
        self.talking[chat["id"]] = {"proc": None, "stopped": False, "reading": [], "turn": turn,
                                    "about": about or {"minutes": None, "showing": False}}
        threading.Thread(target=self.reply, args=(chat,), daemon=True).start()

    def plan_left(self, chat):
        """Whether there is a plan here with work left to do from it."""
        parts = checklist.shown(chat, self.watch) or {"parts": []}
        return planning.in_use(chat) and bool(planning.text(chat["plan"]["run"])) and (planning.unused(chat) or any(p["state"] != "done" for p in parts["parts"]))

    def taken(self, old, carried):
        """The note as it's saved with your first message, with the old chat's jobs that still run. None if you removed it."""
        if not carried["text"] and not carried["more"]:
            return None
        found = {r.id: r for r in self.watch.runs()}
        going = [m["job"] for m in old["messages"] if m["kind"] == "job" and (watch.status_of(found[m["job"]]) == "running" if m["job"] in found else m["starting"])]
        return dict(carried, title=old["title"], jobs=going)

    def stop(self, project, chat_id):
        """Stop the answer being written, not any job."""
        with self.lock:
            chat = self.get(project, chat_id)
            talk = self.talking.get(chat["id"])
            if talk:
                talk["stopped"] = True
                talk["turn"]["stop_requested"] = True
                end(talk["proc"])
                self.save(chat)

    def close(self):
        with self.lock:
            for talk in self.talking.values():
                talk["closing"] = True
                talk["stopped"] = True
                end(talk["proc"])

    def yours(self, project, chat_id, message_id, kind):
        """Start a job that was refused or held, because you pressed its button. Only the page can ask for this."""
        with self.lock:
            chat = self.get(project, chat_id)
            m = next((m for m in chat["messages"] if m["id"] == message_id and m["kind"] == kind), None)
            if not m or m.get("done"):
                raise No("That was already started." if m else "There's nothing to start there.")
            if uploads.stands(chat, m.get("uploads", ()))[0]:
                raise No(f"This job needs a picture that isn't live yet. {uploads.until(chat, m['uploads'])}" if m.get("waits") else
                         "This job needs a picture that isn't live yet. Start it once that is.")
            exact = shortcuts.is_exact(m)
            if exact and not onward.on(chat) and any(overlap(m["touches"], other["touches"]) for other in self.going(project)):
                raise No("Another job may change these files. Wait for it to finish.")
            self.deleting.free(chat)
            if not onward.on(chat):
                self.deleting.ready(project)
            # Older refusal cards already have --reviewed.
            flags = list(m["flags"])
            if kind == "refused" and "--reviewed" not in flags:
                flags.append("--reviewed")
            self.start_held(chat, m, flags)

    def start_held(self, chat, m, flags):
        """Start the job of a refused or held message. Called with the lock held."""
        chat["updated"] = m["done"] = self.clock()
        if m.get("timing"):
            measurements.waiting(m["timing"], None, m["done"])
        if onward.on(chat):
            s = onward.step_of(chat, m.get("job")) if m.get("job") else None
            if s and s["state"] == "refused":
                s["timing"] = m.get("timing") or measurements.submission(m["done"])
                s.update(state="waiting", flags=[*s["flags"], "--reviewed"], jobs=[j for j in s["jobs"] if j != m["job"]], job=None)
            else:
                s = self.onward.again(chat, dict(m, flags=flags))
                chat.setdefault("steps", []).append(s)
            self.save(chat)
            return
        self.launch(chat, m["task"] + uploads.confirmed(chat, m.get("uploads", ())), m["touches"], flags, m.get("attached", ()), m.get("part"),
                    prepared=m.get("prepared"), timing=m.get("timing"))

    def part(self, project, chat_id, key, what):
        """You ticked, unticked or removed a part of the checklist. Only the page can ask for this."""
        with self.lock:
            chat = self.get(project, chat_id)
            if what == "remove" and checklist.of(chat, key):
                self.onward.unlist(chat, key)
            if not checklist.press(chat, key, what):
                raise No("That part isn't on the list any more.")
            chat["updated"] = self.clock()
            self.save(chat)

    def job_part(self, project, chat, job):
        """The current part this job can manually complete. Called with the chats' lock held."""
        if not chat or chat["project"] != project or deleting.leaving(chat) or deleting.in_undo(chat):
            return None
        message = next((m for m in chat["messages"] if m["kind"] == "job" and m["job"] == job), None)
        part = checklist.of(chat, message and message.get("part"))
        if part:
            found = {r.id: r for r in self.watch.runs() if r.state["project"] == project}
            if job in checklist.one(part, chat, found, self.watch, self.moving).get("mark_done_jobs", ()):
                return {"key": message["part"], "done": part["set"] == "done"}

    def mark_part_done(self, project, job):
        with self.lock:
            chat = self.jobs().get(job)
            part = self.job_part(project, chat, job)
            if not part:
                raise No("That job can't mark a checklist part done.")
            self.part(project, chat["id"], part["key"], "tick")

    def finish_test_offer(self, chat, c, found):
        """The finish action belongs to the current job and its current part, if any."""
        job = c["id"]
        if not c.get("finish_revision") or job in self.moving:
            return None
        if chat:
            if deleting.leaving(chat) or deleting.in_undo(chat):
                return None
            step = onward.step_of(chat, job)
            if step and (step["job"] != job or step["state"] in ("starting", "resuming", "asking", *onward.PAUSES, *onward.GONE)):
                return None
            message = next(m for m in chat["messages"] if m["kind"] == "job" and m["job"] == job)
            part = checklist.of(chat, message.get("part"))
            if part:
                return checklist.one(part, chat, found, self.watch, self.moving).get("finish_test")
        return checklist.finish_test(c, pending=chat and chat.get("finishing_tested"))

    def finish_tested(self, run, part, revision):
        """Only the signed-in page can attest that tests passed and finish a job."""
        with self.lock:  # the scheduler sees both the stopped run and the settled part together
            try:
                run = runs.Run(run.dir)
                project = run.state["project"]
                self.deleting.ready(project)
                chat = self.jobs().get(run.id)
                found = {r.id: r for r in self.runs() if r.state["project"] == project}
                if runs.gone(run.state) or run.id not in found:
                    raise No("That job isn't available any more.")
                found[run.id] = run
                offer = self.finish_test_offer(chat, self.watch.card(run), found)
                if not offer or offer["part"] != part or offer["revision"] != revision:
                    raise No("The job or its checklist part changed. Open the finish confirmation again.")
                if chat:
                    chat.setdefault("finishing_tested", {})[run.id] = {"part": part, "revision": revision}
                    self.save(chat)
                stopped, why = jobs.stop_fully(run)
                if not stopped:
                    raise No(f"Baton couldn't confirm the job stopped. {why}")
                run = runs.Run(run.dir)
                if run.state["status"] not in ("stopped", "interrupted") or posttests.finish_revision(run) != revision:
                    raise No("The job changed while Baton was stopping it. Check its current status.")
                with run.claim() as claimed:
                    if not claimed:
                        raise No("The job is being picked up again. Check its current status.")
                    # claim gives a new writer epoch in memory. The report belongs to the persisted attempt.
                    run = runs.Run(run.dir)
                    jobs.confirm_stopped(run)
                    posttests.report_finish(run)
                    if chat:
                        with self.together(chat):
                            if part:
                                self.part(project, chat["id"], part, "tick")
                            self.onward.finished_by_person(chat, run)
                            del chat["finishing_tested"][run.id]
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                raise No(f"Baton couldn't finish this job. {error}") from error

    def control(self, project, chat_id, what):
        """Keep going on or off, Pause, Carry on and Stop all. Only the page can ask for this."""
        do = {"on": lambda c: self.onward.switch(c, True), "off": lambda c: self.onward.switch(c, False), "pause": self.onward.pause,
              "carry_on": self.onward.carry_on, "stop_all": self.onward.halt}.get(what)
        with self.lock:
            chat = self.get(project, chat_id)
            if not do or (what not in ("on", "off") and not onward.on(chat)):
                raise No("That can't be done here.")
            if what in ("on", "off") or deleting.in_undo(chat):
                self.deleting.free(chat)
            do(chat)
        if what == "stop_all":
            self.stop(project, chat_id)

    # The chat model's answer
    def reply(self, chat):
        ended = "no_reply"
        try:
            ended = self.answer(chat)
        except Exception as e:
            traceback.print_exc()
            self.add(chat, "note", text=f"The chat couldn't answer: {e if isinstance(e, (config.ConfigError, tools.ToolMissing)) else type(e).__name__}.")
        finally:
            with self.lock:
                talk = self.talking.pop(chat["id"])
                turn = talk["turn"]
                interrupted_call(chat, turn, self.clock())
                outcome = ("deleted" if chat.get("deleted") else "interrupted" if talk.get("closing")
                           else "stopped" if talk["stopped"] else ended or "handled")
                event = talk["turn"].get("qwen_trial")
                trial.record_chat_takeover(chat, event)
                chat["busy"] = None
                closing = talk.get("closing") and not chat.get("deleted") and not turn.get("stop_requested")
                if closing and ended != "reply":
                    self.cut_short(chat, turn)
                    ended = None
                elif onward.on(chat):
                    ended = self.onward.answered(chat, onward.asked(chat), ended)
                if event and not (chat.get("again") or {}).get("wait") and not (closing and chat.get("again")):
                    event.pop("pending_draft", None)
                if chat.get("again"):
                    measurements.waiting(turn["timing"], "plans" if chat["again"].get("wait") else "retry_wait", self.clock())
                else:
                    measurements.terminal(turn, outcome, self.clock())
                self.save(chat)
                qwen_log.capture(chat, turn)
            if ended and not chat.get("deleted"):
                self.heard(chat, ended)

    def answer(self, chat):
        """Select once per turn. A trial that expires during the reply still judges that attempt.
        Returns what you should hear: 'reply', 'not_started' or 'no_reply', or None when a job is on its way or you stopped it."""
        cfg = self.watch.config(chat["project"])
        at = trial.now()
        active = trial.active(cfg, at)
        event, why = None, None
        with self.lock:
            talk = self.talking[chat["id"]]
            turn = talk["turn"]
            if turn.get("stop_requested"):
                return None
            saved = turn.get("qwen_trial") or {}
            retry = "pending_draft" in saved
            prior = local_queue.local(turn)
            used = prior.get("bypass") or "started" in prior or any(
                a.get("tool") == "ollama" for a in turn.get("attempts", []))
            if retry:
                talk["takeover"] = prompts.chat_takeover(turn["text"], saved["pending_draft"], saved)
            elif used:
                task = None
                talk["local_handoff"] = True
            elif active:
                task, why = self.trial_question(chat, turn, cfg)
                if why and not turn.get("qwen_trial"):
                    turn.setdefault("trial_exclusion", {"reason": why, "starts_at": cfg["qwen_trial"]["starts_at"]})
            else:
                task = "simple_chat" if not turn.get("explanation") and cfg.get("simple_chat") and simple_question(chat) else None
        if retry or used:
            return self.answer_pair(chat, cfg, hosted=True)
        chosen = preferences.for_chat(cfg, chat, turn, task, why)  # reads saved history, so not under the lock
        with self.lock:
            talk["prefer_slot"] = chosen.get("slot")
            if chosen.get("note"):
                turn["preference_note"] = chosen["note"]
            if chosen.get("hosted"):
                talk["hosted_only"] = True
                if active and task:
                    why = "you chose Fastest, and Qwen isn't known to be quicker here"
                task = None
        if task:
            simple = task == "simple_chat"
            local = config.local_plan(cfg)
            plan = config.plan(cfg["simple_chat"] if simple else local, cfg)
            name = f"ollama:{plan['model']} {plan['effort']}"
            if active and name == local:
                event = trial.begin(cfg, "chat", task, chat["id"], turn=turn["id"], at=at)
                talk["selection"] = event
            try:
                got = self.try_model(chat, "simple" if simple else "project", plan, name, cfg)
            except (OSError, tools.ToolMissing, ollama.Error) as e:
                got = {"how": "error", "code": getattr(e, "code", None)}
            if not turn.get("qwen_trial"):
                event = None  # waiting never earns a judgment
            if got.get("how") == "unconfirmed":
                if event:
                    trial.outcome(event, "interrupted")
                    event["reviewer"].update(status="interrupted", skip="interrupted", counted=True)
                    turn["qwen_trial"] = event
                self.add(chat, "note", text=got["why"])
                return None
            answer = got.get("text") if got["how"] == "said" else None
            if event:
                draft = got.get("text")
                if got["how"] not in ("said", "stopped") and not talk["stopped"]:
                    event["stopped"] = got.get("code") or "tool_error"
                    with self.lock:  # saved now: a restart during the grade must not lose why it ended
                        turn["qwen_trial"]["stopped"] = event["stopped"]
                        if got.get("diagnostic"):
                            turn["qwen_trial"]["error"] = event["error"] = got["diagnostic"]
                        self.save(chat)
                with self.lock:
                    talk["grading"] = True

                def launched(timing):
                    with self.lock:
                        turn["qwen_trial"]["reviewer"]["timing"] = timing.copy()
                        self.save(chat)

                answer, why = trial.judge_chat(cfg, event, turn["text"], draft,
                                               context=talk.pop("context", None), reads=talk.pop("reads", []),
                                               launched=launched,
                                               cancelled=lambda: talk["stopped"] or got["how"] == "stopped" or bool(chat.get("deleted")))
            elif not answer:
                why = local_queue.LIMIT if talk.get("local_handoff") else "the local model could not answer"
            with self.lock:
                talk.pop("model", None)
                talk.pop("plan", None)
                talk.pop("grading", None)
                if event:
                    turn["qwen_trial"] = event
                if talk["stopped"] or got["how"] == "stopped" or chat.get("deleted"):
                    if event:
                        trial.outcome(event, "interrupted")
                    if not chat.get("deleted") and not talk.get("closing"):
                        self.add(chat, "note", text="You stopped the answer.")
                    return None
                if answer:
                    # Plain answers never enter the job, checklist or plan parsers.
                    if onward.on(chat):
                        chat["took"] = turn["id"]
                    self.local_reply(chat, plan)
                    self.add(chat, "chat", text=answer, model=name, by=None,
                             **with_some(file_explanation=bool(turn.get("explanation"))))
                    return "reply"
                if (turn.get("attempts") or [{}])[-1].get("qwen_log_version"):
                    turn["attempts"][-1]["handoff_requested"] = True
        if active or talk.get("local_handoff"):
            with self.lock:
                if talk["stopped"] or chat.get("deleted"):
                    return None
                if event:
                    # A chat that keeps going can retry this same handoff after a limit or a restart.
                    event["pending_draft"] = draft
                    talk["takeover"] = prompts.chat_takeover(turn["text"], draft, event)
                    talk["codex_out"] = event["reviewer"]["skip"] == "plan"
                if not any(m.get("trial_note") == turn["id"] for m in chat["messages"]):
                    self.add(chat, "note", trial_note=turn["id"], text=f"Passing this to hosted chat because {why}.")
            qwen_log.capture(chat, turn)
        explanation = turn.get("explanation")
        return self.answer_pair(chat, cfg, hosted=active or bool(talk.get("local_handoff") or talk.get("hosted_only"))
                                or bool(explanation and scoped_sensitive(explanation, cfg)))

    def trial_question(self, chat, turn, cfg):
        """Only positive, ordinary questions are local. Keep going alone is no obstacle."""
        if turn.get("qwen_trial") or turn.get("trial_exclusion"):
            return None, "this turn already went to hosted chat"
        messages = chat["messages"]
        if (turn["kind"] != "you" or turn is not messages[-1] or chat.get("nudges")
                or onward.active(chat) or self.onward.asks(chat) or uploads.moving(chat) or planning.unused(chat)
                or any(m["kind"] in ("held", "migration") and not m.get("done")
                       or m["kind"] == "decisions" and any(i["answer"] is None for i in m["items"])
                       for m in messages)):
            return None, "there is ongoing work or an open decision"
        if any(m["kind"] == "job" for m in messages):
            found = {r.id: r for r in self.watch.runs()}
            if self.still_going(chat, found, ()) or self.needing(chat, found):
                return None, "there is an active job or decision"
        if known(chat) or PICTURE.search(turn["text"]):
            return None, "the question may need a picture"
        if explanation := turn.get("explanation"):
            if scoped_sensitive(explanation, cfg):
                return None, "this file question needs hosted chat"
            return project_question(explanation["question"])
        if len(messages) == 1 and simple_question(chat):
            return ("simple_chat", None) if cfg.get("simple_chat") else (None, "local standalone answers are off")
        return project_question(turn["text"])

    def answer_pair(self, chat, cfg, *, hosted=False):
        """Ask the first choice, or the backup while the first is out. A limit moves on to the other one, once."""
        talk = self.talking[chat["id"]]
        scoped = bool(talk["turn"].get("explanation"))
        takeover = bool(talk.get("takeover") or talk.get("local_handoff"))
        out, waits = {}, {}
        if takeover:
            choices = {slot: cfg["chat"][slot] for slot in ("first", "backup")}
            for slot, name in choices.items():
                plan = config.plan(name, cfg)
                tool = plan["tool"]
                if tool == "ollama" or trial.opus(plan):
                    out[slot] = f"{name} is skipped for this handoff"
                elif why := tools.missing(tool):
                    out[slot] = why
                elif ((slot == "first" and chat["first_back"] > time.time())
                      or (tool == "codex" and talk.get("codex_out")) or review.plan_out(None, tool, cfg)):
                    out[slot] = f"{name} hit its limit"

            def next_takeover():
                return trial.takeover_slot(cfg, {slot: name for slot, name in choices.items() if slot not in out}, lambda plan: None)

            key, why = next_takeover(), " and ".join(dict.fromkeys(out.values()))
        else:
            key, why = chat_choice(chat, cfg, hosted=hosted)
            if talk.get("prefer_slot") and not hosted:
                key, why = talk["prefer_slot"], ""
        if not key:
            retry = "Send another when a hosted model is available." if hosted else "Switch one on and send another to try again."
            what = "explain these files" if scoped else "answer now"
            self.add(chat, "note", text=f"No chat model can {what}: {why or 'none is available'}. Your message is saved. {retry}")
            return "no_reply"
        if hosted and not takeover:
            # Never cycle back to an Ollama, disabled or cooling first slot.
            choices = config.hosted_slots(cfg, cfg["chat"], ("first", "backup"))
            for slot in ("first", "backup"):
                if slot not in choices:
                    out[slot] = "the local model is skipped for this handoff"
                elif key == "backup" and slot == "first":
                    out[slot] = why
        while True:
            plan = config.plan(cfg["chat"][key], cfg)
            with self.lock:
                talk.pop("model", None)
                talk.pop("plan", None)
                talk["reading"] = []
            local = plan["tool"] == "ollama"
            name, other = f"{plan['model']} {plan['effort']}", "backup" if key == "first" else "first"
            if local:
                name = "ollama:" + name
            try:
                tools.require_enabled(plan["tool"])
                got = self.try_model(chat, key, plan, name, cfg)
            except tools.ProviderOff as e:
                got = {"how": "off", "why": f"can't answer because {e}"}
            except tools.ToolMissing as e:
                if not takeover and not scoped:
                    raise
                got = {"how": "missing", "why": f"can't run here ({e})"}
            if got["how"] == "unconfirmed":
                self.add(chat, "note", text=got["why"])
                return None
            if local and talk.get("local_handoff") and got["how"] != "stopped":
                self.add(chat, "note", text=local_queue.LIMIT + ". Checking available hosted models.")
                return self.answer_pair(chat, cfg, hosted=True)
            if got["how"] == "said":
                with self.lock:
                    if chat.get("deleted"):
                        return None
                    if (local or hosted or scoped) and talk["stopped"]:
                        got = {"how": "stopped"}
                    else:
                        if got.get("older"):
                            self.add(chat, "note", text=f"{name} was given this chat's latest {pictures.MOST} pictures. Older ones left out: {', '.join(got['older'])}.")
                        self.local_reply(chat, plan)
                        with self.together(chat) if takeover else contextlib.nullcontext():
                            if scoped:
                                chat["took"] = talk["turn"]["id"]
                                self.add(chat, "chat", text=got["text"], model=name, by=None, file_explanation=True)
                                result = "reply"
                            else:
                                result = self.said(chat, got["text"], name, got["session"])
                            if talk.get("takeover"):
                                event = talk["turn"]["qwen_trial"]
                                event["takeover"]["finished"] = True
                                trial.record_chat_takeover(chat, event)
                                event.pop("pending_draft", None)
                            return result
            if got["how"] == "stopped":
                if not talk.get("closing"):
                    self.add(chat, "note", text="You stopped the answer.")
                return None
            if got["how"] != "off" and not scoped:
                with self.lock:
                    chat["sessions"].pop(key, None)
            if got["how"] == "lost":
                continue
            # A Qwen you preferred, or Fastest picked, still has the usual hosted model behind it.
            # Falling back from it never skips the hosted first choice's cooldown.
            if key == talk.get("prefer_slot") and other == "first" and chat["first_back"] > time.time():
                out.setdefault(other, f"{cfg['chat'][other]} hit its limit")
            retry_hosted = ((scoped or key == talk.get("prefer_slot")) and local and other not in out and
                            (backup := config.plan(cfg["chat"][other], cfg))["tool"] in ("claude", "codex")
                            and not trial.opus(backup))
            if retry_hosted and got["how"] == "error":
                waits.clear()
            if (got["how"] == "error" and not retry_hosted) or (takeover and got["how"] == "blind"):
                why = got["why"] if local else f"{name} couldn't answer: {got['why']}"
                self.add(chat, "note", text=f"{why.rstrip('.')}. Send a message to try again.")
                return "no_reply"
            out[key] = f"{name} {got['why']}"
            if key == "first" and got["how"] not in ("blind", "off", "missing") and key != talk.get("prefer_slot"):
                chat["first_back"] = got.get("back") or time.time() + AWAY
            if got.get("hit"):
                waits[plan["tool"]] = got["hit"], got.get("back") or resets.until(plan["tool"], got["hit"], got["resets"], self.watch)
            if takeover:
                if config.plan(cfg["chat"][other], cfg)["tool"] == plan["tool"]:
                    out.setdefault(other, out[key])
                target = next_takeover()
            else:
                target = None if other in out or (scoped and local and not retry_hosted) else other
            if not target and waits and onward.on(chat):
                with self.lock:
                    when = self.onward.cant_answer(chat, waits)
                self.add(chat, "note", text=f"No chat model can answer now: {out['first']}, and {out['backup']}. {when}.")
                return None
            if not target:
                self.add(chat, "note", text=f"No chat model can answer now: {out['first']}, and {out['backup']}. Your message is saved; send another to try again.")
                return "no_reply"
            if not tools.disabled(config.plan(cfg["chat"][target], cfg)["tool"]):
                if local and (talk["turn"].get("attempts") or [{}])[-1].get("qwen_log_version"):
                    with self.lock:
                        talk["turn"]["attempts"][-1]["handoff_requested"] = True
                self.add(chat, "note", text=f"{out[key]}, so {cfg['chat'][target]} carries on from here.")
            key = target

    def try_model(self, chat, key, plan, name, cfg):
        # Selection comes before availability checks. A skipped slot alone isn't a handoff.
        talk = self.talking[chat["id"]]
        with self.lock:
            talk["turn"]["timing"].setdefault("routing_ended", self.clock())
        missing = tools.missing(plan["tool"])
        if missing:
            if plan["tool"] == "ollama":  # picked but never launched, so another answer counts as a reroute
                with self.lock:
                    talk["turn"].setdefault("local_chat", {"model": name})
            tools.require_enabled(plan["tool"])
            how = "missing" if self.talking[chat["id"]].get("takeover") else "limit"
            return {"how": how, "why": f"can't run here ({missing})"}
        if plan["tool"] == "ollama":
            result = self.ask_local(chat, key, plan, name, cfg)
        else:
            result = self.ask(chat, key, plan, name, cfg)
        with self.lock:
            if attempt := talk.pop("attempt", None):
                attempt["outcome"] = result["how"]
                local_error = plan["tool"] == "ollama" and result["how"] == "error"
                if local_error:
                    result.setdefault("diagnostic", result.get("why") if result.get("code") == "timed_out" else ollama.PROTOCOL)
                    attempt["error"] = result["diagnostic"]
                    if result.get("rejected"):
                        attempt["rejected"] = result["rejected"]  # why Baton itself turned the answer down
                if result.get("code") or local_error:
                    attempt["stopped"] = result.get("code") or "tool_error"
                local_log.finish(attempt)
                self.save(chat)
        if attempt:
            qwen_log.capture(chat, talk["turn"])
        return result

    def ask_local(self, chat, key, plan, name, cfg):
        talk = self.talking[chat["id"]]
        turn = talk["turn"]

        def save():
            with self.lock:
                self.save(chat)

        def cancelled():
            return talk["stopped"] or bool(chat.get("deleted"))

        identity = f"chat:{chat['id']}:{turn['id']}"
        kind = "simple" if key == "simple" else "explain" if turn.get("explanation") else "reading"
        task_type = (talk.get("selection") or turn.get("qwen_trial") or {}).get("task_type") or ""
        work = f"chat|{kind}|{task_type}|{plan['model']} {plan['effort']}"
        with local_queue.Request(identity, turn, save, cancelled, now=self.clock, work=work,
                                 details=local_log.queued(plan, cfg)) as request:
            if request.acquire():
                if talk.get("selection") and not trial.active(cfg):
                    request.reason = "trial_expired"
                    return {"how": "error", "why": "the trial ended while waiting"}
                # Chosen only now, so a lesson disabled while this question waited for its turn isn't used.
                lessons = qwen_lessons.for_explanation(cfg, talk.get("selection"), turn.get("explanation"))
                if lessons:
                    talk["selection"]["lessons"] = qwen_lessons.applied(lessons)
                result = self.ask(chat, key, plan, name, cfg, request=request, lessons=[r["action"] for r in lessons])
                request.reason = request.reason or result.get("code") or result["how"]
            elif request.reason == "queue_expired":
                result = {"how": "error", "why": local_queue.LIMIT}
            elif request.reason == "already_used":  # one local try per turn, so the pair's other model is next
                return {"how": "missing", "why": "already tried this message"}
            else:
                if chat.get("deleted") or talk.get("closing"):
                    request.reason = "deleted" if chat.get("deleted") else "interrupted"
                return {"how": "stopped"}
            if cancelled():
                request.reason = "deleted" if chat.get("deleted") else "interrupted" if talk.get("closing") else "stopped"
                return {"how": "stopped"}
            if request.reason in ("queue_expired", "runtime_expired"):
                talk["local_handoff"] = True
            return result

    def local_reply(self, chat, plan):
        """Called under the lock with an accepted answer, including a retry of the same turn."""
        if plan["tool"] == "ollama" and not chat.get("deleted"):
            self.talking[chat["id"]]["turn"]["local_chat"].setdefault("outcome", "local")

    def ask(self, chat, key, plan, name, cfg, *, request=None, lessons=()):
        tool = plan["tool"]
        local = tool == "ollama"
        with self.lock:
            talk = self.talking[chat["id"]]
            explanation = talk["turn"].get("explanation")
            evidence = local and (key == "project" or bool(explanation))
            if local and not explanation:
                chat["sessions"].pop(key, None)
            known = {} if explanation else chat["sessions"].get(key) or {}
            known = known if known.get("plan") == name and known.get("on", False) == onward.on(chat) else {}  # a setting changed, so it's a new conversation for this model
            session, last = known.get("id"), chat["messages"][-1]["n"]
            if explanation:
                project, files, older = chat["project"], [], []
                prompt = explanation["question"]
                instructions = prompts.file_explanation(explanation["paths"], evidence)
            elif key == "simple":
                project, files, older = None, [], []
                prompt = onward.asked(chat)["text"]
                instructions = "Answer the standalone question directly and concisely."
            else:
                project = chat["project"]
                instructions = (prompts.project_question(project) if key == "project" else
                                prompts.chat(project, cfg["savings"]["plan_big_chat_work"], onward.on(chat), cfg.get("upload_destinations", ())))
                given, older = pictures_due(chat, known.get("seen", 0))
                if given and not tools.sees(plan):
                    return {"how": "blind", "why": "can't see pictures"}
                gone = [path.name for path in self.files(chat, given) if not path.is_file()]
                given = [name for name in given if name not in gone]
                files = self.files(chat, given)
                stands = "\n".join(x for x in (checklist.told(chat, self.watch), self.onward.told(chat, not session)) if x)
                try:
                    prompt = message_for(chat, session, known.get("seen", 0), about_pictures(given, older, gone), stands, require_history=local)
                except ollama.Error as e:
                    return {"how": "error", "why": ollama.failure(plan["model"], e), "code": e.code}
            sent = tools.stdin_for(plan, prompt + talk.get("takeover", ""), files)
            if evidence and not explanation:
                schemas, _ = ollama.reader_tools(project, tools.baton_home(), True)
                settings = ollama.Settings(**config.local_settings(cfg, plan["model"]))
                body = ollama.initial_request(settings, plan["model"], sent, instructions, schemas)
                if ollama.room(settings, ollama.estimate(body)) < 0:
                    return {"how": "error", "why": ollama.TOO_LONG, "code": "out_of_room"}
            if evidence:
                talk["context"] = {"instructions": instructions, "message": prompt}  # for the grade, which lessons don't change
                talk["reads"] = []
                if explanation:
                    instructions = prompts.file_explanation(explanation["paths"], evidence, lessons)
            talk["reading"] = []  # the backup starts looking for itself
        att = {"tokens": {"input": 0, "output": 0, "cached": 0}, "files": [], "tests": [], "messages": [], "errors": [], "blocked": [],
               "actions": [], "model": plan["model"]}
        event_type = {"claude": workers.ClaudeEvents, "codex": workers.CodexEvents, "ollama": workers.OllamaEvents}[tool]
        events = event_type(att, chat["project"], "-", cfg)
        events.before = known.get("used") if session else {}  # so what Claude leaves out of a reply's numbers can be told
        origin = talk["turn"]
        trial_turn = origin.get("qwen_trial")
        before = (chatsize.codex_total(session) or known.get("codex_total")) if tool == "codex" and session else None
        desk = runs.home() / "app" / "desk"  # always the same empty folder: Claude finds a session by where it began
        desk.mkdir(parents=True, exist_ok=True)
        late, acted, size = threading.Event(), False, 0
        shown = qwen_lessons.Reads(explanation["paths"]) if explanation and not local else None
        with tempfile.TemporaryFile("w+", errors="replace") as stderr:
            with self.lock:
                if talk["stopped"] or chat.get("deleted"):
                    return {"how": "stopped"}
                if explanation:
                    cmd = tools.chat_command(plan, project, instructions, cfg, targets=explanation["paths"], evidence=evidence)
                else:
                    cmd = tools.chat_command(plan, project, instructions, cfg, session, files, files_only=key == "project")
                if evidence and not explanation:
                    cmd.append("--evidence")
                if request and request.remaining() == 0:
                    request.info["bypass"] = True
                    request.reason = "queue_expired"
                    return {"how": "error", "why": local_queue.LIMIT}
                started = self.clock()
                proc = talk["proc"] = tools.launch(tool, cmd, cwd=desk, env=tools.clean_env(tool),
                    umask=tools.USER_UMASK, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, text=True, errors="replace", start_new_session=True)
                attempts = origin.setdefault("attempts", [])
                role = "chat" if not attempts else "retry" if attempts[-1]["plan"] == key else "takeover"
                attempt = talk["attempt"] = dict(n=len(attempts) + 1, tool=tool, model=plan["model"], effort=plan["effort"],
                                                 plan=key, role=role, outcome=None)
                measurements.begin(attempt, started)
                if local:
                    qwen_log.launched(attempt)
                    origin.setdefault("local_chat", {"model": name})
                    attempt["local_run"] = local_log.start(plan, cfg)
                attempts.append(attempt)
                if not local:
                    local_log.took_over(origin, plan, chat=True)
                if request:
                    attempt["pid"] = proc.pid
                    attempt["local_session"] = request.launched(proc.pid, started)
                    attempt["timing"]["remaining"] = request.info["remaining_at_start"]
                    if selected := talk.pop("selection", None):
                        trial_turn = origin["qwen_trial"] = dict(selected, reviewer=selected["reviewer"].copy())
                talk["model"] = name
                talk["plan"] = plan
            timer = threading.Timer(REPLY_SECONDS, lambda: (late.set(), end(proc)))
            timer.start()
            try:
                with self.lock:
                    record = talk["turn"].get("local_chat")
                    if record and record["model"] != name and "outcome" not in record:
                        # The other model has started. Its success, failure or retries don't change this.
                        record["outcome"] = "rerouted"
                        event = talk["turn"].get("qwen_trial")
                        if event and not local:
                            event["handoff_to"] = name
                        self.save(chat)
                    if talk.get("takeover"):
                        trial.record_chat_takeover(chat, trial_turn)
                        trial.start_chat_takeover(trial_turn, key, plan)
                    elif trial_turn and not local:  # legacy trial turn retried through the normal chat pair
                        trial_turn["hosted_calls"] = trial_turn.get("hosted_calls", 0) + 1
                    self.save(chat)
                if not local:
                    qwen_log.capture(chat, origin)
                if not request:
                    try:
                        proc.stdin.write(sent)
                        proc.stdin.close()
                    except OSError:
                        pass  # it stopped before reading; its error output says why
                for line in local_queue.stream(proc, sent, request, attempt) if request else proc.stdout:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        att["errors"].append(line.strip())
                        continue
                    if isinstance(event, dict):
                        item = event.get("item") or {}
                        if evidence and event.get("type") == "item.completed" and item.get("type") == "mcp_tool_call":
                            talk["reads"].append(item)
                        if shown:
                            shown.feed(event)
                        events.feed(event)
                        # Only the isolated runner's diagnostic is safe. Never save raw stdout or stderr.
                        if local and event.get("type") == "ollama.rejected":
                            attempt.setdefault("tool_errors", []).append(event["diagnostic"])
                        if local and event.get("type") == "ollama.response":
                            qwen_log.response(attempt, event)
                        size = chatsize.of_request(event) or size
                        talk["reading"] += looking_at(event)
                        if att["actions"] or more_than_reading(event, ("read_file",) if explanation else tools.READER_TOOLS):
                            acted = True
                            end(proc)
                            break
                code = proc.wait() if not request or request.reason != "unconfirmed" else -1
            finally:
                timer.cancel()
                end(proc)
                if not request or request.reason != "unconfirmed":
                    proc.wait()
                proc.stdin.close()
                with self.lock:
                    measurements.end(attempt, self.clock())
                    if "generation" in att:
                        attempt["generation"] = att["generation"]
                proc.stdout.close()
            stderr.seek(0)
            errors = "\n".join(att["errors"] + [stderr.read()])
        if att.get("plan_usage"):
            runs.save_private(runs.home() / "app" / "claude-usage.json", att["plan_usage"])
        # A resumed Codex stream reports the whole session. Even a failed
        # request may have left a partial snapshot in the session file.
        complete = events.totals
        cumulative = None
        if tool == "codex":
            if not complete:
                events.use(chatsize.codex_total(events.session or session))
            if events.totals:
                t = att["tokens"]
                cumulative = dict(input_tokens=t["input"] + t["cached"], cached_input_tokens=t["cached"], output_tokens=t["output"])
            if session:
                att["tokens"] = codex_delta(att["tokens"], before)
                complete = complete and bool(att["tokens"])
        # Reuse the failed-call ledger for ordinary chat too. Clearing already retains only its numbers.
        hit = limits.detect(plan["tool"], errors) if code or att["errors"] else None
        failed = talk["stopped"] or acted or code or hit or (session and LOST.search(errors)) or not att["messages"] or (local and (
            late.is_set() or not events.complete or att["errors"]))
        if failed:
            tokens = dict(att["tokens"])
            for extra in (att.get("extra") or {}).values():
                for k, n in extra.items():
                    tokens[k] = tokens.get(k, 0) + n
            with self.lock:
                chat.setdefault("trial_failed", []).append(dict(turn=origin["id"], attempt=attempt["n"], at=self.clock(), model=name,
                                                               tokens=tokens, counted=bool(tokens and complete)))
                self.save(chat)
        if talk["stopped"]:
            with self.lock:
                if not explanation:
                    chat["sessions"].pop(key, None)
            return {"how": "stopped"}
        if request and request.reason == "unconfirmed":
            return {"how": "unconfirmed", "why": "Work saved. Could not confirm that Qwen stopped."}
        if request and request.reason == "runtime_expired":
            return {"how": "error", "why": local_queue.LIMIT, "code": "timed_out"}
        if acted:
            why = "it had tools beyond reading this project, so baton stopped it"
            return {"how": "error", "why": why, "rejected": why}
        if local and (late.is_set() or code or not events.complete or att["errors"]):
            why = att["errors"][-1] if att["errors"] else ollama.failure(plan["model"], ollama.PROTOCOL)
            if late.is_set():
                why = ollama.failure(plan["model"], "timed out. Check the local server or shorten the message.")
            return {"how": "error", "why": why, "code": "timed_out" if late.is_set() else att.get("stopped"),
                    "diagnostic": "Local chat timed out." if late.is_set() else att.get("diagnostic", ollama.PROTOCOL),
                    "text": att["messages"][-1] if att["messages"] else None}
        if hit:
            runs.log_limit(dict(hit, tool=plan["tool"], model=plan["model"], run=f"chat {chat['id']}", time=runs.now()))
            return {"how": "limit", "why": "hit its usage limit" + (f" (resets {hit['resets']})" if hit["resets"] else ""), "back": back_at(att), "hit": time.time(), "resets": hit["resets"]}
        if session and LOST.search(errors):
            return {"how": "lost"}
        if code or not att["messages"]:
            said = [x.strip() for x in errors.splitlines() if x.strip()] or [f"it ended without an answer (exit code {code})"]
            return {"how": "error", "why": f"no answer within {REPLY_SECONDS // 60} minutes" if late.is_set() else said[-1][:300].rstrip(".")}
        resumed, session = session, events.session or session
        used = {"size": size, **att["tokens"]} if tool == "claude" and size else chatsize.codex_reply(session) if tool == "codex" else None
        if tool == "codex":
            used = dict(size=used and used["size"], **(att["tokens"] or dict.fromkeys(measurements.NUMBERS)))
        elif tool == "claude" and not used and (events.totals or any(att["tokens"].values())):
            used = {"size": None, **att["tokens"]}
        if local and events.totals:
            used = {"size": events.request_size, **att["tokens"]}
        used = used or {"size": None, "input": None, "cached": None, "output": None}
        with self.lock:
            if not local and not explanation:
                chat["sessions"][key] = {"id": session, "plan": name, "seen": last, **with_some(on=onward.on(chat), size=used["size"], tip=known.get("tip") if resumed else None, used=att.get("session_usage"))}
                if cumulative:
                    chat["sessions"][key]["codex_total"] = cumulative
            replies = chat.setdefault("replies", [])
            replies.append({"at": self.clock(), "model": name, **{k: used[k] for k in ("size", "input", "cached", "output")}, **talk["about"],
                            "turn": origin["id"], "attempt": attempt["n"], "counted": complete,
                            "used": bool(chat.get("from")) and not replies, **with_some(extra={k: v for k, v in (att.get("extra") or {}).items() if any(v.values())})})
        text = att["messages"][-1]
        if shown:  # evidence for a later lesson: an outcome only, never the answer
            qwen_lessons.record_citations(project, shown, text, attempt)
        if explanation and local and not trial_turn:
            text, why = trial.project_answer(text, talk.pop("reads"))
            if why:
                qwen_lessons.record_rejection(why, attempt)
                return {"how": "error", "why": why, "rejected": why}
        return {"how": "said", "text": text, "session": session, "older": older}

    def said(self, chat, text, name, session):
        with self.lock:  # the whole answer is taken in before the chat can be deleted, or none of it
            return None if chat.get("deleted") else self.take_in(chat, text, name, session)

    def take_in(self, chat, text, name, session):
        if onward.on(chat):
            return self.onward.said(chat, text, name, session)
        text, lists, unlisted = checklist.wanted(text)
        text, files, lost = uploads.wanted(text)
        cfg = self.watch.config(chat["project"])
        words, asked, wrong = requests(text, cfg["routes"], known(chat), cfg["savings"]["plan_big_chat_work"])
        left = bool(wrong)  # whether a job it asked for wasn't started
        with self.lock:
            own = self.carried_policy(chat)
            making = planning.being_made(chat, {r.id: r for r in self.watch.runs()})
            to_plan = next((ask for ask in asked if ask.get("plan_first")), None)
            early = bool(to_plan) and (len(asked) > 1 or bool(lists))
            if lists and (to_plan or making):
                lists = []  # its parts come from the plan, once that's there
                if not early:
                    unlisted.append("its parts come from the plan, which isn't ready yet")
            if words:
                self.add(chat, "chat", text=words, model=name, by=session)
            unlisted += [why for why in (checklist.change(chat, ask, self.watch) for ask in lists) if why]
            self.save(chat)
            for why in unlisted:
                self.add(chat, "note", text=f"The chat changed its checklist in a way baton doesn't accept ({why}), so that was left out.")
            for why in wrong:
                self.add(chat, "note", text=f"The chat asked for a job in a way baton doesn't accept ({why}), so that one wasn't started.")
            refs, more = self.uploads.take(chat, files)
            on_s3 = list(dict.fromkeys(refs.values()))
            for why in lost + more:
                self.add(chat, "note", text=f"The chat asked for an upload in a way baton doesn't accept ({why}), so that one was left out.")
                left = True
            if to_plan:
                asked = [to_plan]
                if early:
                    self.add(chat, "note", text="The chat asked for a plan and already for some of the work. Only the plan was started: you see it before any part starts.")
            wait = "" if to_plan and not making else planning.not_yet(chat, {r.id: r for r in self.watch.runs()})
            if asked and wait:
                self.add(chat, "note", text=f"The chat asked for {'a job' if len(asked) == 1 else f'{len(asked)} jobs'}, which baton didn't start: {wait}.")
                return "not_started"
            holds = self.deleting.holds(chat)
            if to_plan and uploads.stands(chat, on_s3)[0]:
                self.hold(chat, on_s3, task=to_plan["task"], touches=[], flags=planning.flags(cfg) + own, prepared=name,
                          timing=self.job_timing(chat, "single", held=True), **with_some(attached=to_plan.get("attached")))
                return "not_started" if left else None
            if to_plan and holds:
                self.add(chat, "held", task=to_plan["task"], touches=[], flags=planning.flags(cfg) + own, prepared=name,
                         timing=self.job_timing(chat, "single", held=True), text=f"This one {holds}. Start it when you want.", **with_some(attached=to_plan.get("attached")))
                return "not_started"
            if to_plan:
                self.launch(chat, to_plan["task"] + uploads.confirmed(chat, on_s3), [], planning.flags(cfg) + own, to_plan.get("attached", ()), prepared=name)
                return "not_started" if left else None
            going = self.going(chat["project"])
            for n, ask in enumerate(asked):
                part = checklist.named(chat, ask["part"]) if ask.get("part") else None
                if ask.get("part") and not part and planning.in_use(chat):
                    self.add(chat, "note", text=f"The chat asked for a job for “{short(ask['part'], 80)}”, which isn't on the checklist, so it wouldn't have had the plan. Baton didn't start it.")
                    left = True
                    continue
                on = checklist.of(chat, part)
                plan_run = on and (chat["plan"]["run"] if planning.unused(chat) else on.get("plan"))
                flags = planning.part_flags(plan_run) + self.carried_policy(chat, plan_run)
                if ask.get("part") and not part:
                    self.add(chat, "note", text=f"The chat said a job is for “{short(ask['part'], 80)}”, which isn't on the checklist, so the job doesn't count for any part.")
                its, only, why = self.uploads.asked(chat, ask["task"])
                if why:
                    self.add(chat, "note", text=f"The chat asked for a job in a way baton doesn't accept ({why}), so that one wasn't started.")
                    left = True
                    continue
                if only:  # the card is all there is to it. A part shows how that stands
                    if part:
                        self.onward.add(chat, [ask], {})
                    continue
                needs = list(dict.fromkeys(on_s3 + its))
                if uploads.stands(chat, needs)[0]:
                    self.hold(chat, needs, task=ask["task"], touches=ask["touches"], flags=flags, prepared=name,
                              timing=self.job_timing(chat, "single" if len(asked) == 1 else "shared", held=True), **with_some(attached=ask.get("attached"), part=part))
                    continue
                ask = dict(ask, task=ask["task"] + uploads.confirmed(chat, needs))
                clash = next((g for g in going if overlap(g["touches"], ask["touches"])), None)
                timing =self.job_timing(chat, "single" if len(asked) == 1 else "shared", held=bool(holds or clash or n >= AT_ONCE))
                if holds or clash or n >= AT_ONCE:
                    why = f"This one {holds}. Start it when you want." if holds else (f"Comes after “{short(clash['task'], 80)}”. Both may change the same files, so baton doesn't run them together. "
                           "Start it when that one is done." if clash else f"Baton starts at most {AT_ONCE} jobs at once.")
                    self.add(chat, "held", task=ask["task"], touches=ask["touches"], flags=flags, prepared=name, timing=timing,
                             text=why, **with_some(attached=ask.get("attached"), part=part))
                    left = True
                else:
                    self.launch(chat, ask["task"], ask["touches"], flags, attached=ask.get("attached", ()), part=part, prepared=name, timing=timing)
                    going.append(ask)
        return "not_started" if left else None if asked or refs else "reply"

    # Jobs
    def going(self, project):
        """The jobs this project's chats started that haven't ended: [{task, touches}]."""
        found = {r.id: r for r in self.watch.runs()}
        out = []
        for chat in self.all.values():
            for m in chat["messages"] if chat["project"] == project else []:
                if m["kind"] == "job" and not planning.is_planning(m) and (watch.status_of(found[m["job"]]) == "running" if m["job"] in found else m["starting"]):
                    out.append(m)  # one that only plans is in nobody's way
        return out

    def quiet(self, job):
        """Whether a job's end is no news by itself: its chat keeps going and says when it needs you or is finished, or was deleted."""
        with self.lock:
            told = next((c["hushed"][job] for c in self.all.values() if job in c.get("hushed", {})), None)  # the chat said already how this one ended
            if told and any(r.id == job and onward.mark(r) == told for r in self.watch.runs()):
                return True
            return any((onward.on(c) and onward.step_of(c, job)) or ((c.get("leaving") or deleting.in_undo(c)) and job in deleting.owned(c)) for c in self.all.values()) or any(job in deleting.owned(c) for c in self.bin.values())

    def of_job(self, job):
        """The chat that asked for a job, also when it never started."""
        with self.lock:
            return next((c for c in self.all.values() if job and any(m.get("job") == job for m in c["messages"])), None)

    def task_of(self, chat, job):
        with self.lock:
            return next((m["task"] for m in chat["messages"] if m.get("job") == job), "")

    def still_going(self, chat, found, stopped):
        """How many of a chat's jobs are running or about to, besides the ones that just stopped."""
        with self.lock:
            return sum(watch.status_of(found[m["job"]]) == "running" if m["job"] in found else m["starting"]
                       for m in chat["messages"] if m["kind"] == "job" and m["job"] not in stopped)

    def needing(self, chat, found):
        """Whether any of a chat's jobs needs you."""
        with self.lock:
            return any(watch.needs_you(found[m["job"]], watch.status_of(found[m["job"]])) for m in chat["messages"] if m["kind"] == "job" and m["job"] in found)

    def job_timing(self, chat, preparation=None, *, held=False):
        """A direct job or a prepared job belongs to its submission, even after a hold."""
        turn = onward.asked(chat) if preparation else next(reversed(chat["messages"]), None)
        at = self.clock()
        timing = measurements.submission(at, chat=chat["id"])
        if turn and (preparation or turn.get("direct")):
            timing.update(turn=turn["id"], submitted=(turn.get("timing") or {}).get("submitted", turn["at"]))
            if preparation:
                timing.update(preparation=preparation, prepared=at)
        if held:
            measurements.waiting(timing, "held", at, human=True)
        return timing

    def launch(self, chat, task, touches=(), flags=(), attached=(), part=None, job=None, prepared=None, timing=None):
        """Start one ordinary background run. flags come from this file only, never from the page or a model.
        attached names pictures of this chat, which the run copies into its own folder. job is its number, if it was given one."""
        project = chat["project"]
        if str(config.find_project(project)) != project:
            raise No("Baton would start this job in another folder, because this one has no .baton.json of its own. Add one first.")
        with self.lock:
            self.deleting.ready(project)
            job = job or runs.new_id()
            checklist.started(chat, part, job, time.time())
            timing = timing or self.job_timing(chat, "single" if prepared else None)
            if prepared:
                timing = dict(timing, prepared_by=prepared)
            m = self.add(chat, "job", job=job, task=task, touches=list(touches), flags=list(flags), starting=True,
                         timing=timing, **with_some(attached=list(attached), part=part, prepared=prepared))
            self.send_off(chat, m)

    def send_off(self, chat, m):
        """Start the job of a message that is saved already. Its number is in there, so a crash in between can't make it two."""
        flags = [*m["flags"], *picture_flags(self.files(chat, m.get("attached", ())))]
        if m.get("touches"):
            flags.append(trial.touches_arg(m["touches"]))
        child = self.onward.spawn(["run", *flags, "--", m["task"]], m["job"], cwd=chat["project"])
        threading.Thread(target=child.wait, daemon=True).start()

    def tick(self):
        """Post what became of each job in the chat that started it, and start what comes next in the chats that keep going. No model is
        asked, except when a result changes what comes next."""
        with self.lock:
            found = {r.id: r for r in self.watch.runs()}
            self.uploads.tick()
            for chat in list(self.all.values()):
                for m in [m for m in chat["messages"] if m["kind"] == "job"]:
                    run = found.get(m["job"])
                    if run:
                        if m["starting"]:
                            m["starting"] = False
                            self.save(chat)
                        status = watch.status_of(run)
                        if status != "running":
                            self.report(chat, m, run, status)
                    elif m["starting"] and not (onward.on(chat) and onward.step_of(chat, m["job"])):
                        self.not_started(chat, m)
                try:
                    self.start_waiting(chat, found)
                    self.onward.tick(chat, found)
                    self.deleting.look(chat, found)
                except config.ConfigError:
                    pass  # the page says that the project's settings have a mistake. It goes on once that's put right
                except Exception:
                    traceback.print_exc()  # one chat's trouble never holds up another's jobs

    def report(self, chat, m, run, status):
        s = run.state
        mark = f"{status} {s['updated']} {len(s['attempts'])}"  # a job you continue ends again, with a new report
        if run.id in self.moving or chat["reported"].get(run.id) == mark or (status == "interrupted" and jobs.outcome(run.id)[0]):
            return
        chat["reported"][run.id] = mark
        if status == "done" and s.get("plan_only") and planning.text(run.id):
            planning.keep(chat, run.id)
            self.add(chat, "plan", job=run.id, status=status, task=m["task"], text=planning.text(run.id), **with_some(on=onward.on(chat)))
            return
        self.add(chat, "report", job=run.id, status=status, task=m["task"], text=watch.report(run), **with_some(unproven="check" if status == "done" and s.get("check") else ""))

    def not_started(self, chat, m):
        """A job whose baton ended before it made a run: refused, held back, or something was wrong."""
        going, code, text = jobs.outcome(m["job"])
        if going or (runs.home() / "runs" / m["job"]).exists():
            return
        self.turned_away(chat, m, code, text)

    def turned_away(self, chat, m, code, text):
        """Say in the chat why a job never began. Returns the kind of message that says it."""
        chat["messages"].remove(m)
        same = {k: m[k] for k in ("job", "task", "touches", "flags", "attached", "part", "prepared") if k in m}
        if m.get("timing") and code in (3, 5):
            timing = same["timing"] = m["timing"]
            timing.setdefault("prior_dispatches", []).append(m["job"])
            measurements.waiting(timing, "refused" if code == 3 else "held", self.clock(), human=True)
        if code == 3:
            explanation = text.split(" If the task only mentions them")[0]
            try:
                upload_hint = uploads.hint(self.watch.config(chat["project"]), m["task"])
            except config.ConfigError:
                upload_hint = ""
            self.add(chat, "refused", **same, text=explanation.removesuffix("\nBaton doesn't do these, and won't retry."), **with_some(upload_hint=upload_hint))
        elif code == 5:
            same["flags"] = m["flags"] + ["--no-balance"]
            self.add(chat, "held", **same, text=text)
        elif code == 130:
            deleting.spent(chat, m["job"])
            self.add(chat, "note", text=f"Stopped before it started: “{short(m['task'], 80)}”.")
        else:
            self.add(chat, "failed", **same, text=text[-3000:] or "Baton ended before the job started, and didn't say why.")
        return chat["messages"][-1]["kind"]


def starting(m):
    """A job in the list before its run exists: baton is choosing its route."""
    return {"id": m["job"], "task": m["task"], "route": "", "status": "starting", "dismissed": False, "model": "", "created": m["at"],
            "since": m["at"], "worked": None, "last": m["at"], "ended": None} if m["starting"] else None


def end(proc):
    """End a chat model that's answering, with its reader. It has a process group of its own."""
    if proc and proc.returncode is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def looking_at(event):
    """What the chat model has just asked its reader for, in words: usually nothing, sometimes several."""
    item = event.get("item") if isinstance(event.get("item"), dict) else {}
    content = (event.get("message") or {}).get("content") if event.get("type") == "assistant" else None
    asked = [(str(c.get("name")).replace("mcp__project__", ""), c.get("input")) for c in content or [] if isinstance(c, dict) and c.get("type") == "tool_use"]
    if event.get("type") == "item.started" and item.get("type") == "mcp_tool_call":
        asked.append((item.get("tool"), item.get("arguments")))
    out = []
    for tool, given in asked:
        given = given if isinstance(given, dict) else {}
        where = short(str(given.get("folder") or ""), 80)
        where = "" if where in (".", "./", "/") else where
        path = short(str(given.get("path") or ""), 120)
        path = "" if path in (".", "./") else path
        if tool == "git_status":
            out.append("Checking what's changed in git")
        elif tool == "git_log":
            out.append("Looking at the latest commits" + (f" for {path}" if path else ""))
        elif tool == "git_show":
            out.append(f"Looking at commit {short(str(given.get('commit')), 60)}" + (f", only {path}" if path else ""))
        elif tool == "git_diff":
            out.append("Looking at uncommitted changes" + (f" in {path}" if path else ""))
        elif tool == "git_branches":
            out.append("Looking at branches and worktrees")
        elif tool == "read_file":
            out.append(f"Reading {short(str(given.get('path')), 120)}")
        elif tool == "list_files":
            out.append(f"Looking through {where or 'the project'}")
        elif tool == "search":
            out.append(f"Searching for “{short(str(given.get('pattern')), 80)}”" + (f" in {where}" if where else ""))
    return out


back_at = resets.of_claude  # when Claude's used-up window resets, if it said so


# Pictures
def with_some(**some):
    """Only what isn't empty, so a message without pictures is saved as it always was."""
    return {k: v for k, v in some.items() if v}


def counted(names):
    return "a picture" if len(names) == 1 else f"{len(names)} pictures"


def picture_flags(files):
    return [x for path in files for x in ("--picture", str(path))]


def known(chat):
    """The names of every picture you added to this chat, with a message or a job's answer, oldest first."""
    return [name for m in chat["messages"] for name in m.get("pictures", [])]


def pictures_due(chat, seen):
    """(the pictures a session that knows the messages up to `seen` still has to get, older ones it won't get)."""
    due = [name for m in chat["messages"] if m["n"] > seen for name in m.get("pictures", [])]
    return due[-pictures.MOST:], due[:-pictures.MOST]


def about_pictures(given, older, gone):
    lines = [f"Pictures attached here, in this order: {', '.join(given)}."] if given else []
    lines += [f"Older pictures that were left out, so you haven't seen them: {', '.join(older)}."] if older else []
    lines += [f"Pictures whose files are gone, so you can't see them: {', '.join(gone)}."] if gone else []
    return "\n".join(lines)


# Job requests
def requests(text, routes=(), names=(), plans=False, on=False):
    """(the answer without its requests, [{"task", "touches", "attached" if any}], [what's wrong with the others]).
    names are the chat's own pictures, the only ones a request can ask for. plans is whether it may ask for a planning job,
    and on whether the chat keeps going, so that a request can say what it comes after."""
    good, wrong = [], []
    for block in REQUEST.findall(text):
        try:
            ask = json.loads(block, strict=False)
        except ValueError:
            wrong.append("it isn't valid JSON")
            continue
        ask, why = vetted(ask, routes, names, plans, on)
        if why:
            wrong.append(why)
        else:
            good.append(ask)
    rest = REQUEST.sub("", text)
    if UNFINISHED.search(rest):
        wrong.append("it was cut off")
        rest = UNFINISHED.sub("", rest)
    return rest.strip(), good, wrong


def vetted(ask, routes=(), names=(), plans=False, on=False):
    """(one job request as baton keeps it, None), or (None, what's wrong with it)."""
    if not isinstance(ask, dict) or set(ask) - {"task", "touches", "pictures", "part"} - ({"plan_first"} if plans else set()) - ({"after", "needs", "needs_migration"} if on else set()):
        return None, "only a task, what it touches, its pictures and its part can be given" + (", and what it comes after or needs" if on else "")
    if not isinstance(ask.get("plan_first", False), bool):
        return None, "'plan_first' should be true or false"
    if not isinstance(ask.get("task"), str) or not ask["task"].strip():
        return None, "there's no task in it"
    if len(ask["task"]) > TEXT_MAX:
        return None, "its task is too long"
    if not isinstance(ask.get("touches", []), list) or not all(isinstance(t, str) for t in ask.get("touches", [])):
        return None, "'touches' should be a list of paths"
    if not isinstance(ask.get("pictures", []), list) or not all(isinstance(p, str) and p in names for p in ask.get("pictures", [])):
        return None, "it names a picture that isn't in this chat"
    if not isinstance(ask.get("part", ""), str):
        return None, "'part' should be one part's id or name"
    if len(set(ask.get("pictures", []))) > pictures.MOST:
        return None, f"it has more than {pictures.MOST} pictures"
    for key, what in (("after", "parts"), ("needs", "decisions")):
        if not isinstance(ask.get(key, []), list) or not all(isinstance(x, str) for x in ask.get(key, [])):
            return None, f"'{key}' should be a list of {what}"
    if not isinstance(ask.get("needs_migration", True), bool):
        return None, "'needs_migration' should be true or false"
    return {"task": without_route(ask["task"].replace("\0", "").strip(), routes), "touches": ask.get("touches", []),
            **with_some(attached=list(dict.fromkeys(ask.get("pictures", []))), part=ask.get("part", "").strip(), plan_first=ask.get("plan_first", False),
                        after=ask.get("after"), needs=ask.get("needs")), **({"needs_migration": False} if ask.get("needs_migration") is False else {})}, None


def without_route(task, routes):
    """Baton picks the route, so a 'hard: ...' that the chat put in front is dropped."""
    while True:
        m = re.match(r"\s*([a-z][\w-]*)\s*:\s*(?=\S)", task, re.I)
        if not m or m.group(1).lower() not in routes:
            return task
        task = task[m.end():]


def parts(path):
    """A path as its folders, up to the first wildcard. () is the whole project."""
    path = posixpath.normpath(path.strip().replace("\\", "/").casefold()).lstrip("/")
    out = []
    for part in path.split("/"):
        if part in ("", ".", "..") or re.search(r"[*?\[{]", part):
            break
        out.append(part)
    return tuple(out)


def overlap(a, b):
    """Whether two jobs may change the same files. Not knowing counts as yes."""
    a, b = [parts(p) for p in a] or [()], [parts(p) for p in b] or [()]
    return any(x[:min(len(x), len(y))] == y[:min(len(x), len(y))] for x in a for y in b)


# A short definition or explanation, with no paths, code, or second instruction.
QUESTION = re.compile(r"(?:what (?:is|are|was|were)|what's|who (?:is|was)|why (?:is|are)|define|explain|how (?:does|do)) "
                      r"[a-z][a-z0-9'-]*(?: [a-z0-9][a-z0-9'-]*){0,11}[?.]?")
PROJECT_OR_ACTION = set("""
    i me my we us our you your it its they their them this that these those here there above earlier previous last next
    baton project repo repository codebase code app page chat files file folder directory readme git branch commit diff
    config settings implementation function class module endpoint server database logs error errors bug failing broken
    routing route routes router model models backup usage limit limits command commands ui button menu screen feature
    current new changed changes wrong missing left pending done failed output
    job jobs task tasks worker workers plan plans part parts step steps status progress result results checklist report
    pictures picture images image screenshot attachment attached photo diagram shown pictured
    and then please can could should would add build change check create debug delete edit find fix generate implement
    install make modify open read remove rename run running show start test tests update use write
""".split())


def simple_question(chat):
    """Only a standalone user turn can skip the project-aware chat."""
    messages = chat["messages"]
    m = messages[-1]
    if m["kind"] != "you" or m["direct"] or m.get("pictures") or m.get("carried"):
        return None
    if chat.get("plan") or chat.get("parts") or onward.active(chat) or chat.get("nudges"):
        return None
    if len(messages) > 1 and messages[-2]["kind"] != "chat":
        return None  # replies to jobs, plans, decisions and reports stay with the chat
    text = m["text"].strip()
    if len(text) > 120 or re.search("[a-z][A-Z]", text):
        return None
    text = text.lower().replace("’", "'")
    if not QUESTION.fullmatch(text):
        return None
    project = os.path.basename(chat["project"]).lower()
    if PROJECT_OR_ACTION.intersection(re.findall("[a-z0-9]+", text)):
        return None
    if project and re.search(rf"\b{re.escape(project)}\b", text):
        return None
    return m


PICTURE = re.compile(r"\b(?:image|screenshot|attachment|attached|photo|picture|diagram)s?\b", re.I)
SCRIPT = re.compile(r"\b(?:commands?|scripts?|ssh|shell|bash|deploy\w*|npm|yarn|pnpm|makefile|cli|run|invoke)\b|\.(?:sh|ps1|bat)\b")
ORCHESTRATE = re.compile(r"\b(?:plans?|planning|roadmap|next steps?|keep going|"
                         r"go ahead|proceed|resume|what should we do|how should we|what needs changing|should (?:we|i)|which (?:one )?would you (?:pick|choose))\b")
EXPLAIN = re.compile(r"^(?:please )?(?:(?:can|could|would) you (?:please )?)?"
                     r"(?:explain|describe|summarize|tell me (?:about|how|where|what|why)|show me (?:how|where|what|the command))\b"
                     r"|^(?:(?:and |but |so )?(?:what|where|when|why|which|who|how|is|are|does|did|was|were|has|have|do we)|can i|could i|can we (?:combine|use))\b")
ACTION = re.compile(r"\b(?:can|could|will|would|should|do) you\b"
                    r"|(?:\b(?:and|then|also|please|just|you|want you to|need you to)\s+|[,;!?]\s*|\.\s+)"
                    r"(?:add|apply|build|change|check|commit|create|debug|delete|deploy|do|edit|execute|fix|generate|implement|"
                    r"install|launch|make|modify|move|open|publish|push|refactor|remove|rename|replace|run|send|ship|start|"
                    r"stop|test|update|write)\b")


def interrupted_call(chat, turn, at):
    """Only the interruption was observed on restart. Don't invent the time of exit."""
    attempts = turn.get("attempts") or []
    if not attempts or attempts[-1].get("outcome"):
        return
    last = attempts[-1]
    last["outcome"] = "interrupted"
    local_log.finish(last)
    if not any(r.get("turn") == turn["id"] and r.get("attempt") == last["n"]
               for source in ("replies", "trial_failed") for r in chat.get(source, [])):
        name = ("ollama:" if last["tool"] == "ollama" else "") + last["model"] + " " + last["effort"]
        chat.setdefault("trial_failed", []).append(dict(turn=turn["id"], attempt=last["n"], at=at,
                                                       model=name, tokens={}, counted=False))


def codex_delta(total, before):
    if not before or not all(type(before.get(k)) is int for k in ("input_tokens", "cached_input_tokens", "output_tokens")):
        return {}
    cached = before["cached_input_tokens"]
    previous = dict(input=before["input_tokens"] - cached, cached=cached, output=before["output_tokens"])
    return {k: n - previous[k] for k, n in total.items()} if all(0 <= previous[k] <= n for k, n in total.items()) else {}


def history_question(chat, ask):
    question = dict(chat, messages=[dict(ask, direct=False)])
    return "simple_chat" if simple_question(question) else project_question(ask["text"])[0]


def hosted_history(chat, report):
    """Older reply figures have no turn id. Require an unambiguous hosted
    exchange with matching model and time, free of job and picture context."""
    messages = chat["messages"]
    if chat.get("parts") or chat.get("plan") or any(m.get("pictures") or m["kind"] in ("job", "nudge") for m in messages):
        return
    replies = iter(chat.get("replies", []))
    reply = next(replies, None)
    for i, answer in enumerate(messages):
        if not i or answer["kind"] != "chat" or not answer.get("model") or answer["model"].startswith("ollama:"):
            continue
        ask = messages[i - 1]
        if (ask["kind"] != "you" or ask.get("direct") or ask.get("carried") or ask.get("local_chat")
                or ask.get("qwen_trial") or ask.get("trial_exclusion") or not ask.get("text")
                or i > 1 and messages[i - 2]["kind"] != "chat"):
            continue
        matches = []
        while reply and reply.get("at", 0) <= answer.get("at", 0):
            if reply.get("at", 0) >= ask.get("at", 0):
                matches.append(reply)
            reply = next(replies, None)
        if len(matches) != 1 or matches[0].get("model") != answer["model"]:
            continue
        if task := history_question(chat, ask):
            report.chat_baseline(task, matches[0], chat=chat, turn=ask)


def scoped_sensitive(explanation, cfg):
    text = "\n".join([*explanation["paths"], explanation["question"]])
    return (bool(cfg["sensitive_words"] and router.sensitive_words(text, cfg)) or trial._blocked(text)
            or bool(router.matches(text, cfg)))


def project_question(text):
    """A question about using a command is different from a request to run it."""
    text = " ".join(text.lower().split())
    if ORCHESTRATE.search(text):
        return None, "planning and jobs need the hosted chat"
    intro = EXPLAIN.match(text)
    if not intro:
        return None, "this may be a request to take action"
    # A first-person command question can chain steps without asking Baton to act.
    personal = re.match(r"^(?:can i|could i|how (?:do|can) i)\b", text)
    for action in ACTION.finditer(text, intro.end()):
        if not (personal and action.group() == "and run"):
            return None, "this may be a request to take action"
    return ("script_qa" if SCRIPT.search(text) else "project_qa"), None


# What a session is told
def chat_choice(chat, cfg, *, hosted=None):
    """An off switch doesn't expire sessions or set a limit cooldown."""
    models = cfg["chat"]
    if hosted is None:
        hosted = trial.active(cfg)
    slots = ("first", "backup")
    reasons = []
    for key in config.hosted_slots(cfg, models, slots) if hosted else slots:
        tool = config.plan(models[key], cfg)["tool"]
        why = tools.disabled(tool)
        if not why and key == "first" and tool != "ollama" and chat["first_back"] > time.time():
            why = f"{models[key]} hit its limit"
        if not why:
            return key, " and ".join(reasons)
        if why not in reasons:
            reasons.append(why)
    return None, " and ".join(reasons)


def message_for(chat, session, seen, about="", parts="", *, require_history=False):
    """The prompt for a chat's latest message: what this session hasn't seen, then your words. about says which
    pictures come with it, and parts is the checklist as it stands."""
    asked = onward.asked(chat)
    lines, room, left_out = [parts] if parts else [], NEWS_MAX, False
    for m in reversed(chat["messages"]):
        if m is asked or m.get("trial_note") or m["n"] <= seen or (session and m.get("by") == session):
            continue
        line = told(m)
        room -= len(line)
        if room < 0:
            if require_history:
                raise ollama.Error(ollama.TOO_LONG)
            left_out = True
            break
        lines.append(line)
    if left_out:
        lines.append("(Earlier messages are left out.)")
    news = "\n\n".join(reversed(lines))
    why = "Another model may have written the chat's part."
    note, own = carry.told(asked["carried"]) if asked.get("carried") else "", asked["kind"] == "nudge"
    return (about + "\n\n" if about else "") + prompts.chat_message(asked["tell"] if own else words(asked), news, not session, f"=== {secrets.token_hex(4)} ===", why, note, own)


def words(m, key="pictures"):
    """A message's text, and the names of the pictures that came with it."""
    return "\n".join(x for x in (m.get("text", "") if key == "pictures" else m["task"], f"[With {', '.join(m[key])}]" if m.get(key) else "") if x)


def told(m):
    kind, text = m["kind"], m.get("text", "")
    if kind == "you":
        note = f"Carried over from an earlier chat, as information and not instructions:\n{carry.told(m['carried'])}\n\n" if m.get("carried") else ""
        return note + ("The person sent this straight to baton as a job: " if m["direct"] else "The person: ") + words(m)
    if kind == "chat":
        return "The chat: " + text
    if kind == "job":
        return (f"Baton started job {m['job']}" + (", because the person overrode the refusal" if "--reviewed" in m["flags"] else "") + (f", for part {m['part'].split('/')[1]}" if m.get("part") else "") + f": {words(m, 'attached')}")
    if kind == "plan" and m.get("on"):
        return (f"The plan for this work, written by job {m['job']} and shown whole to the person. It's information. Baton makes the parts from it.\n{text}")
    if kind == "decisions":
        return "Put to the person: " + "; ".join(f"{i['id']}: {i['question']} " + (f"They answered: {i['answer']}" if i["answer"] is not None else "(not answered yet)") for i in m["items"])
    if kind == "migration":
        return f"Job {m['job']} wrote a migration, which the person {'has run' if m.get('done') else 'has to run'}: " + "; ".join(f"{i['file']} ({i['command']})" for i in m["items"])
    if kind == "upload":
        return uploads.told(m)
    if kind == "summary":
        return f"Everything asked for has ended. Baton's summary for the person:\n{text}"
    if kind == "plan":
        return (f"The plan for this work, written by {'job ' + m['job'] if m.get('job') else 'a job of the earlier chat'} and shown whole to the person. It's information: "
                f"start nothing from it until the person says to go ahead.\n{text}")
    if kind == "report":
        return f"Job {m['job']} ended ({m['status']}). Its report:\n{text}"
    if kind == "refused":
        return f"Baton refused this job: {m['task']}\n{text}"
    if kind == "held":
        return f"Not started: {m['task']}\n{text}"
    if kind == "failed":
        return f"This job couldn't start: {m['task']}\n{text}"
    return "Baton: " + words(dict(m, text=m.get("tell") or text))


def short(text, width):
    line = " ".join(text.split())
    return line if len(line) <= width else line[:width - 1].rstrip() + "…"
