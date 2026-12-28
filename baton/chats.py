"""The chats in `baton app`: a model that can only read the project, and the jobs it asks baton for.

A chat is one file, ~/.baton/chats/<id>.json, and the app is the only one that writes it. Each model keeps its
own session. A message brings a session what it hasn't seen yet, so reports and the other model's part of the
talk reach it, and a new session gets the whole conversation. The chat never starts anything itself: it writes a
job request, and baton starts that as an ordinary background run, with its refusals, routing and limits.
"""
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

from . import config, jobs, limits, prompts, runs, tools, watch, workers

NEWS_MAX = 60000     # characters of earlier conversation a session is given
REPLY_SECONDS = 900  # for one answer
AWAY = 5 * 3600      # how long the backup stands in, when the first choice doesn't say when it's back
READING_SHOWN = 5    # the last things the chat looked at, while it answers
AT_ONCE = 5          # jobs one answer may start
TEXT_MAX = 100000    # characters in one message or task: it's handed to baton as an argument, and those have a limit
REQUEST = re.compile(r"^[ \t]*```[ \t]*baton-job[ \t]*\n(.*?)^[ \t]*```[ \t]*$\n?", re.M | re.S)
UNFINISHED = re.compile(r"^[ \t]*```[ \t]*baton-job\b.*\Z", re.M | re.S)
LOST = re.compile(r"no conversation found|no rollout found|thread not found", re.I)


class No(Exception):
    """Something the page asked for that can't be done, in words for you."""


class Chats:
    def __init__(self, seen):
        self.lock = threading.RLock()
        self.watch = seen
        self.moving = set()  # jobs the page is stopping or picking up right now, so what they were isn't news
        self.talking = {}  # chat id -> {"proc", "stopped", "reading"} while its model answers
        self.folder = runs.home() / "chats"
        self.folder.mkdir(parents=True, exist_ok=True)
        self.all = {}
        for path in self.folder.glob("*.json"):
            try:
                chat = json.loads(path.read_text())
                self.all[chat["id"]] = chat
            except (OSError, ValueError, KeyError, TypeError):
                continue  # damaged: left alone, not shown
            if chat.get("busy"):
                chat["busy"], chat["sessions"] = None, {}  # its session may have half an answer, so start from what's saved
                self.add(chat, "note", text="The page was closed before the chat answered. Send a message to carry on.")

    # Saved chats
    def get(self, project, chat_id):
        chat = self.all.get(chat_id)
        if not chat or chat["project"] != project:
            raise No("That chat isn't in this project.")
        return chat

    def add(self, chat, kind, **more):
        with self.lock:
            chat["count"] += 1
            message = dict(more, id=f"m{chat['count']}", n=chat["count"], kind=kind, at=time.time())
            chat["messages"].append(message)
            chat["updated"] = message["at"]
            self.save(chat)
            return message

    def save(self, chat):
        runs.save_private(self.folder / f"{chat['id']}.json", chat)

    def jobs(self):
        """Job id -> its chat, for every job a chat started."""
        with self.lock:
            return {m["job"]: chat for chat in self.all.values() for m in chat["messages"] if m["kind"] == "job"}

    def listed(self, project, briefs):
        """This project's chats for the list, newest first, each with its jobs, newest first."""
        with self.lock:
            mine = sorted((c for c in self.all.values() if c["project"] == project), key=lambda c: -c["updated"])
            return [{"id": c["id"], "title": c["title"], "updated": c["updated"],
                     "jobs": [b for b in (briefs.get(m["job"]) or starting(m) for m in reversed(c["messages"]) if m["kind"] == "job") if b]} for c in mine]

    def shown(self, project, chat_id):
        with self.lock:
            chat = self.get(project, chat_id)
            try:
                models = self.watch.config(project)["chat"]
            except config.ConfigError:
                models = {"first": "none", "backup": "none"}
            away = chat["first_back"] > time.time()
            hidden = ("flags", "by", "tell")
            reading = self.talking.get(chat_id, {}).get("reading", [])
            return {"id": chat["id"], "title": chat["title"], "busy": chat["busy"], "looked": len(reading), "reading": reading[-READING_SHOWN:], "model": models["backup" if away else "first"],
                    "model_why": f"{models['first']} hit its limit" if away else "",
                    "messages": [{k: v for k, v in m.items() if k not in hidden} for m in chat["messages"]]}

    # What you send
    def send(self, project, chat_id, text, direct):
        if not project:
            raise No("Pick a project first.")
        self.watch.config(project)  # a mistake in the settings is said before anything is saved
        with self.lock:
            chat = self.get(project, chat_id) if chat_id else None
            if chat and chat["busy"] and not direct:
                raise No("The chat is still answering your last message.")
            if not chat:
                now = time.time()
                chat = {"id": runs.new_id(), "project": project, "title": short(text, 70), "created": now, "updated": now, "count": 0,
                        "messages": [], "sessions": {}, "reported": {}, "busy": None, "first_back": 0}
                self.all[chat["id"]] = chat
            self.add(chat, "you", text=text, direct=direct)
            if direct:
                self.launch(chat, text)
            else:
                chat["busy"] = time.time()
                self.save(chat)
                self.talking[chat["id"]] = {"proc": None, "stopped": False, "reading": []}
                threading.Thread(target=self.reply, args=(chat,), daemon=True).start()
            return chat["id"]

    def stop(self, project, chat_id):
        """Stop the answer being written, not any job."""
        with self.lock:
            talk = self.talking.get(self.get(project, chat_id)["id"])
            if talk:
                talk["stopped"] = True
                end(talk["proc"])

    def close(self):
        with self.lock:
            for talk in self.talking.values():
                end(talk["proc"])

    def yours(self, project, chat_id, message_id, kind):
        """Start a job that was refused or held, because you pressed its button. Only the page can ask for this."""
        with self.lock:
            chat = self.get(project, chat_id)
            m = next((m for m in chat["messages"] if m["id"] == message_id and m["kind"] == kind), None)
            if not m or m.get("done"):
                raise No("That was already started." if m else "There's nothing to start there.")
            m["done"] = time.time()
            self.launch(chat, m["task"], m["touches"], m["flags"])

    # The chat model's answer
    def reply(self, chat):
        try:
            self.answer(chat)
        except Exception as e:
            traceback.print_exc()
            self.add(chat, "note", text=f"The chat couldn't answer: {e if isinstance(e, (config.ConfigError, tools.ToolMissing)) else type(e).__name__}.")
        finally:
            with self.lock:
                self.talking.pop(chat["id"], None)
                chat["busy"] = None
                self.save(chat)

    def answer(self, chat):
        """Ask the first choice, or the backup while the first is out. A limit moves on to the other one, once."""
        cfg = self.watch.config(chat["project"])
        key, out = "backup" if chat["first_back"] > time.time() else "first", {}
        while True:
            plan = config.plan(cfg["chat"][key], cfg)
            name, other = f"{plan['model']} {plan['effort']}", "backup" if key == "first" else "first"
            missing = tools.missing(plan["tool"])
            got = {"how": "limit", "why": f"can't run here ({missing})"} if missing else self.ask(chat, key, plan, name, cfg)
            if got["how"] == "said":
                return self.said(chat, got["text"], name, got["session"])
            if got["how"] == "stopped":
                return self.add(chat, "note", text="You stopped the answer.")
            with self.lock:
                chat["sessions"].pop(key, None)  # after any trouble, the next message starts from what's saved here
            if got["how"] == "lost":
                continue
            if got["how"] == "error":
                return self.add(chat, "note", text=f"{name} couldn't answer: {got['why']}. Send a message to try again.")
            out[key] = f"{name} {got['why']}"
            if key == "first":
                chat["first_back"] = got.get("back") or time.time() + AWAY
            if other in out:
                return self.add(chat, "note", text=f"No chat model can answer now: {out['first']}, and {out['backup']}. Your message is saved; send another to try again.")
            self.add(chat, "note", text=f"{out[key]}, so {cfg['chat'][other]} carries on from here.")
            key = other

    def ask(self, chat, key, plan, name, cfg):
        with self.lock:
            known = chat["sessions"].get(key) or {}
            known = known if known.get("plan") == name else {}  # the setting changed, so it's a new conversation for this model
            session, last = known.get("id"), chat["messages"][-1]["n"]
            prompt = message_for(chat, session, known.get("seen", 0))
            talk = self.talking[chat["id"]]
            talk["reading"] = []  # the backup starts looking for itself
        att = {"tokens": {"input": 0, "output": 0, "cached": 0}, "files": [], "tests": [], "messages": [], "errors": [], "blocked": [],
               "actions": [], "model": plan["model"]}
        events = (workers.ClaudeEvents if plan["tool"] == "claude" else workers.CodexEvents)(att, chat["project"], "-", cfg)
        desk = runs.home() / "app" / "desk"  # always the same empty folder: Claude finds a session by where it began
        desk.mkdir(parents=True, exist_ok=True)
        late, acted = threading.Event(), False
        with tempfile.TemporaryFile("w+", errors="replace") as stderr:
            with self.lock:
                if talk["stopped"]:
                    return {"how": "stopped"}
                proc = talk["proc"] = subprocess.Popen(
                    tools.chat_command(plan, chat["project"], prompts.chat(chat["project"]), session), cwd=desk, env=tools.clean_env(),
                    umask=tools.USER_UMASK, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, text=True, errors="replace", start_new_session=True)
            timer = threading.Timer(REPLY_SECONDS, lambda: (late.set(), end(proc)))
            timer.start()
            try:
                try:
                    proc.stdin.write(prompt)
                    proc.stdin.close()
                except OSError:
                    pass  # it stopped before reading; its error output says why
                for line in proc.stdout:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        att["errors"].append(line.strip())
                        continue
                    if isinstance(event, dict):
                        events.feed(event)
                        talk["reading"] += looking_at(event)
                        if att["actions"] or more_than_reading(event):  # never expected: it has no such tools
                            acted = True
                            end(proc)
                            break
                code = proc.wait()
            finally:
                timer.cancel()
                end(proc)
                proc.wait()
                proc.stdout.close()
            stderr.seek(0)
            errors = "\n".join(att["errors"] + [stderr.read()])
        if att.get("plan_usage"):
            runs.save_private(runs.home() / "app" / "claude-usage.json", att["plan_usage"])
        if talk["stopped"]:
            with self.lock:
                chat["sessions"].pop(key, None)
            return {"how": "stopped"}
        if acted:
            return {"how": "error", "why": "it had tools beyond reading this project, so baton stopped it"}
        hit = limits.detect(plan["tool"], errors) if code or att["errors"] else None
        if hit:
            runs.log_limit(dict(hit, tool=plan["tool"], model=plan["model"], run=f"chat {chat['id']}", time=runs.now()))
            return {"how": "limit", "why": "hit its usage limit" + (f" (resets {hit['resets']})" if hit["resets"] else ""), "back": back_at(att)}
        if session and LOST.search(errors):
            return {"how": "lost"}
        if code or not att["messages"]:
            said = [x.strip() for x in errors.splitlines() if x.strip()] or [f"it ended without an answer (exit code {code})"]
            return {"how": "error", "why": f"no answer within {REPLY_SECONDS // 60} minutes" if late.is_set() else said[-1][:300].rstrip(".")}
        session = events.session or session
        with self.lock:
            chat["sessions"][key] = {"id": session, "plan": name, "seen": last}
        return {"how": "said", "text": att["messages"][-1], "session": session}

    def said(self, chat, text, name, session):
        words, asked, wrong = requests(text, self.watch.config(chat["project"])["routes"])
        with self.lock:
            if words:
                self.add(chat, "chat", text=words, model=name, by=session)
            for why in wrong:
                self.add(chat, "note", text=f"The chat asked for a job in a way baton doesn't accept ({why}), so that one wasn't started.")
            going = self.going(chat["project"])
            for n, ask in enumerate(asked):
                clash = next((g for g in going if overlap(g["touches"], ask["touches"])), None)
                if clash or n >= AT_ONCE:
                    why = (f"Comes after “{short(clash['task'], 80)}”. Both may change the same files, so baton doesn't run them together. "
                           "Start it when that one is done." if clash else f"Baton starts at most {AT_ONCE} jobs at once.")
                    self.add(chat, "held", task=ask["task"], touches=ask["touches"], flags=[], text=why)
                else:
                    self.launch(chat, ask["task"], ask["touches"])
                    going.append(ask)

    # Jobs
    def going(self, project):
        """The jobs this project's chats started that haven't ended: [{task, touches}]."""
        found = {r.id: r for r in self.watch.runs()}
        out = []
        for chat in self.all.values():
            for m in chat["messages"] if chat["project"] == project else []:
                if m["kind"] == "job" and (watch.status_of(found[m["job"]]) == "running" if m["job"] in found else m["starting"]):
                    out.append(m)
        return out

    def launch(self, chat, task, touches=(), flags=()):
        """Start one ordinary background run. flags come from this file only, never from the page or a model."""
        project = chat["project"]
        if str(config.find_project(project)) != project:
            raise No("Baton would start this job in another folder, because this one has no .baton.json of its own. Add one first.")
        with self.lock:
            job = runs.new_id()
            self.add(chat, "job", job=job, task=task, touches=list(touches), flags=list(flags), starting=True)
            child = jobs.spawn(["run", *flags, "--", task], job, cwd=project)
        threading.Thread(target=child.wait, daemon=True).start()

    def tick(self):
        """Post what became of each job in the chat that started it. No model is asked."""
        with self.lock:
            found = {r.id: r for r in self.watch.runs()}
            for chat in self.all.values():
                for m in [m for m in chat["messages"] if m["kind"] == "job"]:
                    run = found.get(m["job"])
                    if run:
                        if m["starting"]:
                            m["starting"] = False
                            self.save(chat)
                        status = watch.status_of(run)
                        if status != "running":
                            self.report(chat, m, run, status)
                    elif m["starting"]:
                        self.not_started(chat, m)

    def report(self, chat, m, run, status):
        s = run.state
        mark = f"{status} {s['updated']} {len(s['attempts'])}"  # a job you continue ends again, with a new report
        if run.id in self.moving or chat["reported"].get(run.id) == mark or (status == "interrupted" and jobs.outcome(run.id)[0]):
            return
        chat["reported"][run.id] = mark
        self.add(chat, "report", job=run.id, status=status, task=m["task"], text=watch.report(run))

    def not_started(self, chat, m):
        """A job whose baton ended before it made a run: refused, held back, or something was wrong."""
        going, code, text = jobs.outcome(m["job"])
        if going or (runs.home() / "runs" / m["job"]).exists():
            return
        chat["messages"].remove(m)
        same = {k: m[k] for k in ("task", "touches", "flags")}
        if code == 3:
            same["flags"] = m["flags"] + ["--reviewed"]
            self.add(chat, "refused", **same, text=text.split(" If the task only mentions them")[0])
        elif code == 5:
            same["flags"] = m["flags"] + ["--no-balance"]
            self.add(chat, "held", **same, text=text)
        elif code == 130:
            self.add(chat, "note", text=f"Stopped before it started: “{short(m['task'], 80)}”.")
        else:
            self.add(chat, "failed", **same, text=text[-3000:] or "Baton ended before the job started, and didn't say why.")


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


def more_than_reading(event):
    """Whether a tool says it has, or used, anything besides reader.py. The command turns all of it off; this
    notices if a new version of the tool ever brings something back."""
    if event.get("type") == "system" and event.get("subtype") == "init":
        return bool(set(event.get("tools") or []) - {f"mcp__project__{t}" for t in tools.READER_TOOLS})
    item = event.get("item") if isinstance(event.get("item"), dict) else {}
    return item.get("type") == "web_search" or (item.get("type") == "mcp_tool_call" and item.get("server") != "project")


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
        if tool == "read_file":
            out.append(f"Reading {short(str(given.get('path')), 120)}")
        elif tool == "list_files":
            out.append(f"Looking through {where or 'the project'}")
        elif tool == "search":
            out.append(f"Searching for “{short(str(given.get('pattern')), 80)}”" + (f" in {where}" if where else ""))
    return out


def back_at(att):
    """When Claude's used-up window resets, if it said so."""
    windows = ((att.get("plan_usage") or {}).get("info") or {}).get("unifiedWindows") or {}
    full = [w["resetsAt"] for w in windows.values() if isinstance(w, dict) and isinstance(w.get("resetsAt"), (int, float)) and (w.get("utilization") or 0) >= 1]
    return max(full, default=None)


# Job requests
def requests(text, routes=()):
    """(the answer without its requests, [{"task", "touches"}], [what's wrong with the others])."""
    good, wrong = [], []
    for block in REQUEST.findall(text):
        try:
            ask = json.loads(block, strict=False)
        except ValueError:
            wrong.append("it isn't valid JSON")
            continue
        if not isinstance(ask, dict) or set(ask) - {"task", "touches"}:
            wrong.append("only a task and what it touches can be given")
        elif not isinstance(ask.get("task"), str) or not ask["task"].strip():
            wrong.append("there's no task in it")
        elif len(ask["task"]) > TEXT_MAX:
            wrong.append("its task is too long")
        elif not isinstance(ask.get("touches", []), list) or not all(isinstance(t, str) for t in ask.get("touches", [])):
            wrong.append("'touches' should be a list of paths")
        else:
            good.append({"task": without_route(ask["task"].replace("\0", "").strip(), routes), "touches": ask.get("touches", [])})
    rest = REQUEST.sub("", text)
    if UNFINISHED.search(rest):
        wrong.append("it was cut off")
        rest = UNFINISHED.sub("", rest)
    return rest.strip(), good, wrong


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


# What a session is told
def message_for(chat, session, seen):
    """The prompt for a chat's latest message: what this session hasn't seen, then your words."""
    asked = next(m for m in reversed(chat["messages"]) if m["kind"] == "you" and not m["direct"])
    lines, room, left_out = [], NEWS_MAX, False
    for m in reversed(chat["messages"]):
        if m is asked or m["n"] <= seen or (session and m.get("by") == session):
            continue
        line = told(m)
        room -= len(line)
        if room < 0:
            left_out = True
            break
        lines.append(line)
    if left_out:
        lines.append("(Earlier messages are left out.)")
    news = "\n\n".join(reversed(lines))
    why = "Another model may have written the chat's part."
    return prompts.chat_message(asked["text"], news, not session, f"=== {secrets.token_hex(4)} ===", why)


def told(m):
    kind, text = m["kind"], m.get("text", "")
    if kind == "you":
        return ("The person sent this straight to baton as a job: " if m["direct"] else "The person: ") + text
    if kind == "chat":
        return "The chat: " + text
    if kind == "job":
        return (f"Baton started job {m['job']}" + (", because the person overrode the refusal" if "--reviewed" in m["flags"] else "") + f": {m['task']}")
    if kind == "report":
        return f"Job {m['job']} ended ({m['status']}). Its report:\n{text}"
    if kind == "refused":
        return f"Baton refused this job: {m['task']}\n{text}"
    if kind == "held":
        return f"Not started: {m['task']}\n{text}"
    if kind == "failed":
        return f"This job couldn't start: {m['task']}\n{text}"
    return "Baton: " + (m.get("tell") or text)


def short(text, width):
    line = " ".join(text.split())
    return line if len(line) <= width else line[:width - 1].rstrip() + "…"
