"""Per-project Qwen trial. Check the window on selection, never again to finish that work."""
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone

from . import config, footprint, ollama_worker, prompts, review, reviewed, router, runs, tools

QWEN = "ollama:qwen3.8:27b default"
TASKS = {"chat": ("simple_chat", "project_qa", "script_qa"),
         "worker": ("bulk", "writing", "blog", "docs", "frontend_small", "small_code"), "shadow": ("shadow_route",)}
MAXIMUM = {"correctness": 4, "evidence": 2, "completeness": 2, "scope": 2}
FIELDS = set(MAXIMUM) | {"problem", "reason", "correction", "usable_as_is", "handoff_appropriate"}
PROBLEM_KINDS = ("none", *MAXIMUM)  # the kind of problem Codex names
TEXT_LIMIT = 500
NO_ANSWER = "the local model could not answer"  # a chat attempt that left nothing a grade could call usable
EXCLUSION_REASONS = {
    "disabled": "the Qwen trial is disabled",
    "planning": "the job asks for planning",
    "pictures": "the job includes pictures",
    "sensitive": "the job needs a sensitive route",
    "excluded_work": "the job includes work outside the writing and frontend policy",  # only in old records
    "unknown_scope": "the job does not have a clear eligible file scope",
    "blocked_work": "the job touches sign-in, payments, privacy, stored data or migrations",
    "no_files": "the job names no files to change",
    "folder_only": "the job names a folder instead of the exact files to change",
    "too_many_files": "the job covers too many files",
    "outside_paths": "the requested files fall outside the approved targets",
    "ollama_unavailable": "Ollama is unavailable",
}


def valid_touches(paths):
    return (isinstance(paths, list) and all(config.trial_path(p) and len(p) <= 500 and not p.startswith("-")
                                           for p in paths) and len(json.dumps(paths)) <= 32000)


def touches_arg(paths):
    """One argument, even for names with spaces. Never drop an unusable declaration
    and accidentally infer a smaller, eligible scope from the task alone."""
    return "--touches=" + (json.dumps(paths) if valid_touches(paths) else "unknown")


# Work that stays hosted whichever files it's in: sign-in, payments, privacy, stored data and migrations.
# Matched with _ and - read as spaces, and with camelCase taken apart.
BLOCKED = re.compile(
    r"\b(?:auth|o ?auth\w*|authenticat\w*|authori[sz]\w*|log(?:ged|ging)? ?(?:ins?|outs?)|sign(?:ed|ing)? ?(?:in|up|out)s?|"
    r"passwords?|passkeys?|credentials?|secrets?|api keys?|(?:access|refresh|session|login|bearer) tokens?|"
    r"user accounts?|account (?:access|creation|deletion)|"
    r"payments?|pay(?! attention)|paying|(?<!git )checkouts?|billing|stripe|subscriptions?|refund\w*|invoices?|purchases?|credit cards?|"
    r"privacy|private(?! (?:method|function|helper|field|variable)s?)|personal (?:data|details|information)|gdpr|permissions?|"
    r"access (?:controls?|rights?|rules?)|visib(?:le|ility) to|who can (?:see|read|edit|access)|"
    r"databases?|db|sql\w*|postgres\w*|supabase|stored data|user data|local ?storage|schemas?|backfill\w*|migrat\w*|"
    r"(?:delet|eras|wip|purg)\w* (?:\w+ ){0,2}(?:accounts?|users?|data|records?|rows?)|"
    r"(?:alter|drop) (?:\w+ ){0,2}(?:tables?|columns?))\b", re.I)
# A rename, or one exact piece of text swapped for another. "Replace the parser with a faster one" is neither.
# □ is where a path was (see _paths): one for another is a swap, "replace a.py with something faster" isn't.
SWAP = re.compile(
    r"\brenam(?:e[sd]?|ing)\b|\b(?:find|search)[- ]and[- ]replace\b"
    r"|\b(?:replac(?:e[sd]?|ing)|swap(?:s|ped|ping)?)\s+(?:(?:every|each|all|the (?:word|text|string|phrase|name))\b"
    r"|(?:[\"'`“‘][^\"'`”’\n]+[\"'`”’]|[^\s□]+)\s+(?:with|for|by)\b|□\s+(?:with|for|by)\s+□)"
    r"|\bchang(?:e[sd]?|ing)\s+(?:[\"'`“‘][^\"'`”’\n]+[\"'`”’]\s+(?:to|into)\b|□\s+(?:to|into)\s+□)", re.I)
MOST_FILES = {"bulk": 10, "frontend_small": 5, "small_code": 3}
WRITING_FILES = (".md", ".markdown", ".rst", ".txt")
FRONTEND_FILES = (".css", ".scss", ".sass", ".less", ".html", ".jsx", ".tsx", ".vue", ".svelte")


# Without a folder in front, only these endings make a word a file: "engine.start", "e.g." and "v2.1" have a dot too.
BARE_FILES = (*WRITING_FILES, *FRONTEND_FILES, ".py", ".js", ".mjs", ".cjs", ".ts", ".json", ".yaml", ".yml", ".toml", ".xml",
              ".csv", ".svg", ".sh", ".sql", ".rb", ".go", ".rs", ".java", ".kt", ".swift", ".c", ".h", ".cpp", ".cs", ".php")
TOKEN = re.compile(r"`[^`\n]+`|\"[^\"\n]+\"|“[^”\n]+”|'[^'\n]+'|[^\s,;()]+")
WEB = re.compile(r"[a-z][a-z0-9+.-]*://|www\.|mailto:|[^\s/@]+@[^\s/]+\.\w+$"
                 r"|(?:[a-z0-9-]+\.)+(?:com|org|net|io|dev|app|ai|co|edu|gov)(?:[/:?#]|$)", re.I)


PATH, LINK = "□", "◇"  # what stands in the text where a path or a web address was


def _is_path(name, project):
    if re.fullmatch(r"(?:[a-z]\.)+[a-z]", name, re.I):  # e.g, i.e, a.m
        return False
    if "/" not in name and "\\" not in name:
        return name.lower().endswith(BARE_FILES)
    # "and/or" and the pages "/settings" and "/e/" have a slash too, so one without an ending has to exist.
    return (bool(re.search(r"\.[a-z]\w*$", name, re.I)) or name.endswith("/") and not name.startswith("/")
            or bool(project) and bool(name.strip("/")) and os.path.exists(os.path.join(project, name)))


def _paths(text, project=None):
    """(The paths the text names, the text with a mark in place of each.) Keeps an entire path, including suspect
    prefixes: never harvest a valid-looking suffix from an absolute path, glob or traversal."""
    found = []
    try:
        top = set(os.listdir(project)) if project else set()
    except OSError:
        top = set()

    def take(match):
        token = match.group()
        name = token.strip("`'\"“”")
        words = name.split()
        if len(words) > 1 and "/" not in words[0] and ("/" in name or len(words) > 3):
            return token[0] + TOKEN.sub(take, name) + token[-1]  # a quoted sentence, not a file with spaces in its name
        end = name[len(name.rstrip(".:!?")):]  # stays in the text: a "don't" before it says nothing about the next sentence
        name = re.sub(r"['’]s$", "", name.rstrip(".:!?"))
        name = re.sub(r"(\.\w+)(?::\d+(?:[:-]\d+)?|#L\d+(?:-L?\d+)?)$", r"\1", name)  # the line in a.py:12
        if WEB.match(name):
            quotes = (token[0], token[-1]) if token[0] in "`'\"“" and len(token) > 1 and token[-1] in "`'\"”" else ("", "")
            return quotes[0] + LINK + end + quotes[1]
        if not _is_path(name, project):
            # Makefile, or the folder docs. A file called check needs quotes, or every "check" in a sentence would be it.
            if name in top and (token[0] in "`'\"“" or name != name.lower() or "." in name
                                or os.path.isdir(os.path.join(project, name))):
                found.append(name)
            return token  # its word stays, since "auth" can be a folder and the work too
        found.append(name)
        return PATH + end

    rest = TOKEN.sub(take, text)
    return list(dict.fromkeys(found)), rest


def _asks(pattern, text):
    """Whether the text asks for this, and not only says to leave it alone."""
    return any(not router.NOT_ASKED.search(text[:m.start()]) for m in pattern.finditer(text))


def _blocked(text):
    plain = re.sub(r"[_-]", " ", text)
    apart = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", plain)
    return _asks(BLOCKED, plain) or _asks(BLOCKED, apart)


def _written(route, task, targets):
    """Which kind of writing this is. All three use writing_paths."""
    words = re.sub(r"[_-]", " ", "\n".join([task, *targets]))
    if route == "blog" or re.search(r"\bblog\b", words, re.I):
        return "blog"
    if route != "writing" and (route == "docs" or re.search(r"\b(?:docs?|documentation|readme|guide)\b", words, re.I)):
        return "docs"
    return "writing"


def worker_scope(cfg, state, *, extra=""):
    """(Scope for workers.attempt, exclusion reason). Selection checks active()
    separately. Extra is any new instruction, e.g. review findings for a fix.
    Only the declaration or the request itself grants files. Others the text mentions are left to the
    edit tool, which refuses everything outside the targets and the approved paths."""
    settings = cfg.get("qwen_trial")
    if not settings:
        return None, "disabled"
    if state.get("plan_only"):
        return None, "planning"
    if state.get("pictures"):
        return None, "pictures"
    route = state.get("route", "")
    # Records from before sorter_sensitive only have `sensitive`, which plain words can set too.
    if state.get("sorter_sensitive", state.get("sensitive")) or route == cfg.get("sensitive_route"):
        return None, "sensitive"
    task, declared, project = state.get("task", ""), state.get("touches", []), state.get("project")
    if not task.strip() or not valid_touches(declared):
        return None, "unknown_scope"
    named, request = _paths(task, project)
    told = [extra, *(answer["answer"] for answer in state.get("answers", []))]
    if not state.get("part_of_plan"):  # the rest of a bigger plan is other jobs' work
        told.append(state.get("plan_text", ""))
    if _blocked("\n".join([request, *(_paths(text, project)[1] for text in told)])):
        return None, "blocked_work"

    paths = list(dict.fromkeys(declared or named))
    if not valid_touches(paths):
        return None, "unknown_scope"
    folders = [p for p in paths if p.endswith("/") or project and os.path.isdir(os.path.join(project, p))]
    targets = [p for p in paths if p not in folders]
    # A declared folder may hold files the job has to change. One the request only mentions needn't.
    if folders and (declared or not targets):
        return None, "folder_only"
    if not targets:
        return None, "no_files"
    kinds = []  # those that fit the work and its files, the first one first
    if route == "bulk" or _asks(SWAP, request):
        kinds.append("bulk")
    if all(p.lower().endswith(WRITING_FILES) for p in targets):
        kinds.append(_written(route, task, targets))
    if all(p.lower().endswith(FRONTEND_FILES) for p in targets):
        kinds.append("frontend_small")
    kinds = [kind for kind in [*kinds, "small_code"] if len(targets) <= MOST_FILES.get(kind, len(targets))]
    if not kinds:
        return None, "too_many_files"
    for kind in kinds:
        if all(ollama_worker.permitted(p, settings.get(config.TRIAL_PATHS[kind], [])) for p in targets):
            return {"task_type": kind, "targets": targets}, None
    return None, "outside_paths"


def now():
    return datetime.now(timezone.utc)


def active(cfg, at=None):
    """Works with a cached config. The end of the 30th day is excluded."""
    settings = cfg.get("qwen_trial")
    if settings is None:
        return False
    start, end = config.trial_window(settings)
    return start <= (at or now()) < end


def _utc(at):
    return at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def begin(cfg, kind, task_type, source_id, *, turn=None, attempt=None, at=None, model=QWEN):
    """Call at selection. Keep the returned event with the originating chat turn or run, including
    across retries. source_id is the chat or run id, turn the message id, attempt the worker's n."""
    at = at or now()
    if not active(cfg, at):
        return None
    if task_type not in TASKS.get(kind, ()) or not isinstance(source_id, str) or not source_id:
        raise ValueError("Invalid trial kind, task type or source")
    if kind == "chat":
        if not isinstance(turn, str) or not turn or attempt is not None:
            raise ValueError("A trial chat needs its turn id")
    elif kind == "worker":
        if turn is not None or type(attempt) is not int or attempt < 1:
            raise ValueError("A trial worker needs its attempt number")
    elif turn is not None or attempt is not None:
        raise ValueError("A shadow recommendation belongs to the run")
    start, _ = config.trial_window(cfg["qwen_trial"])
    starts_at = _utc(start)
    identity = [cfg["project"], starts_at, kind, source_id, turn, attempt]
    event = {"version": 1, "starts_at": starts_at, "at": _utc(at),
             "event_id": str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(identity))),
             "kind": kind, "task_type": task_type, "source_id": source_id, "turn": turn, "attempt": attempt,
             "model": model, "outcome": "pending", "handoff_to": None, "handoff_reason": None, "judgment": None}
    if kind != "shadow":  # a routing guess is only compared with the real route, never graded
        plan = config.plan(cfg["review"]["codex"], cfg)
        # stopped is the code for why Baton ended the attempt, kept apart from the problem Codex names
        event.update(stopped=None, reviewer=dict(plan, status="pending", skip=None, counted=False, review_ref=None,
                                                 tokens={"input": 0, "cached": 0, "output": 0}))
    return event


def _text(value):
    if not isinstance(value, str) or len(value) > TEXT_LIMIT:
        raise ValueError("Expected short text")
    words = " ".join("".join(c if c.isprintable() else " " for c in value).split())
    if not words:
        raise ValueError("Empty text")
    return words


def outcome(event, result, *, handoff_to=None, handoff_reason=None):
    """Called after the attempt, and again if the judgment itself causes a handoff."""
    event.update(outcome=_text(result), handoff_to=None if handoff_to is None else _text(handoff_to),
                 handoff_reason=None if handoff_reason is None else _text(handoff_reason))


def score(raw, *, saved=False):
    """Validate one decoded judgment, including the one inside a combined review.
    A saved one may be from before grades named a problem."""
    if not isinstance(raw, dict) or set(raw) - {"total"} not in ([FIELDS, FIELDS - {"problem"}] if saved else [FIELDS]):
        raise ValueError("Wrong judgment fields")
    if "problem" in raw and (raw["problem"] not in PROBLEM_KINDS or raw["problem"] == "none" and raw["usable_as_is"] is False):
        raise ValueError("Invalid problem")
    for key, maximum in MAXIMUM.items():
        value = raw[key]
        if type(value) not in (int, float) or not 0 <= value <= maximum or value * 2 % 1:
            raise ValueError(f"Invalid {key} score")
    total = sum(raw[key] for key in MAXIMUM)
    if "total" in raw and (type(raw["total"]) not in (int, float) or raw["total"] != total):
        raise ValueError("Inconsistent total")
    if type(raw["usable_as_is"]) is not bool or (raw["handoff_appropriate"] is not None and type(raw["handoff_appropriate"]) is not bool):
        raise ValueError("Invalid judgment flags")
    correction = raw["correction"]
    if correction is not None:
        correction = _text(correction)
        if raw["usable_as_is"]:
            raise ValueError("A correction is incompatible with usable_as_is")
    return dict(raw, total=total, reason=_text(raw["reason"]), correction=correction)


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate judgment field")
    return obj


def project_answer(text, reads):
    """Validate the local envelope against this turn's actual tool results. Codex checks
    that the cited lines substantiate the answer. Only Baton renders the citations."""
    try:
        result = json.loads(text, object_pairs_hook=_unique)
        if not isinstance(result, dict) or set(result) != {"answer", "reason", "evidence"}:
            raise ValueError
        _text(result["reason"])
        answer, refs = result["answer"], result["evidence"]
        if not isinstance(refs, list) or (answer is not None and (not isinstance(answer, str) or not answer.strip())):
            raise ValueError
        if answer:
            answer.encode()
    except (TypeError, ValueError, RecursionError):
        return None, "Qwen returned an invalid answer format"
    if any(r["status"] != "completed" for r in reads):
        return None, "a project read failed"
    if answer is None:
        return None, "Qwen could not verify an answer from the project files"
    if not refs:
        return None, "Qwen did not cite project lines"
    lines = {}
    for read in reads:
        if read["tool"] == "read_file":
            path = read["path"]
            for row in read.get("evidence", "").split("\n"):
                number, tab, content = row.partition("\t")
                if tab and number.isdecimal():
                    key = path, int(number)
                    if lines.setdefault(key, content) != content:
                        return None, "the project changed between reads"
    citations = []
    for ref in refs:
        if not isinstance(ref, dict) or set(ref) != {"path", "start", "end"}:
            return None, "Qwen gave an invalid citation"
        path, first, last = ref["path"], ref["start"], ref["end"]
        if (not isinstance(path, str) or not path.isprintable() or any(p in ("", ".", "..") for p in path.split("/"))
                or type(first) is not int or type(last) is not int or not 1 <= first <= last
                or last - first >= len(lines) or not all((path, n) in lines for n in range(first, last + 1))
                or not any(lines[path, n].strip() for n in range(first, last + 1))):
            return None, "Qwen cited lines it could not verify"
        citations.append(f"{path}:{first}" + (f"-{last}" if last != first else ""))
    for cite in re.findall(r"(?<![\w./-])[\w./-]+\.\w+(?::|#L)\d+(?:-\d+)?", answer):
        if cite.replace("#L", ":") not in citations:
            return None, "Qwen gave citations outside the evidence list"
    return answer.strip() + "\n\nSources: " + ", ".join(dict.fromkeys(citations)), None


def record_judgment(event, call, answer, *, review_ref=None):
    """Attach the result once. For a combined review pass its decoded judgment and a stable review
    reference. Its tokens are included here for reporting and already charged to that review."""
    reviewer = event["reviewer"]
    if reviewer["status"] != "pending":
        return event
    if call.get("tool") != "codex":
        raise ValueError("Trial judgments require Codex")
    skip = call.get("skip")
    reviewer.update(model=call.get("model_id") or call["model"], effort=call["effort"], review_ref=review_ref,
                    tokens=dict(call["tokens"]), counted=call["counted"], skip=skip)
    if call.get("state") != "done":
        reviewer["status"] = "interrupted" if skip == "interrupted" or call.get("state") == "cut off" else "unavailable"
        return event
    try:
        raw = json.loads(answer, object_pairs_hook=_unique) if review_ref is None else answer
        judgment = score(raw)
        if (event["handoff_reason"] or event["handoff_to"]) and judgment["handoff_appropriate"] is None:
            raise ValueError("Missing handoff judgment")
        if event["kind"] == "chat" and event["handoff_reason"] == NO_ANSWER and judgment["usable_as_is"]:
            raise ValueError("No answer to use")
    except (ValueError, TypeError, RecursionError):
        reviewer["status"] = "invalid"
    else:
        reviewer["status"] = "ok"
        event["judgment"] = judgment
    return event


def judge(cfg, event, material, *, run=None, cancelled=None):
    """Judge even after expiry. The caller supplies the request, output and evidence as JSON data.
    Only the validated result and usage go into the event. Save the event on interruption too."""
    if event["reviewer"]["status"] != "pending":
        return event
    context = {k: event.get(k) for k in ("kind", "task_type", "outcome", "stopped", "handoff_to", "handoff_reason")}
    message = json.dumps(dict(context, material=material))
    call = {}
    track = run is not None and event["kind"] == "worker"
    try:
        answer = review.codex(cfg, call, prompts.TRIAL_JUDGE, message, run=run, cancelled=cancelled, track=track)
    except KeyboardInterrupt:
        if call:
            record_judgment(event, call, None)
        raise
    else:
        return record_judgment(event, call, answer)
    finally:
        if track:
            run.state.pop("trial_review", None)
            run.save()


SHADOW_SECONDS = 60


class Shadow:
    """One isolated local turn. Only the engine thread ever writes the run."""

    def __init__(self, cfg, prompt, stop):
        self.cfg, self.prompt, self.stop = cfg, prompt, stop
        self.cancel = threading.Event()
        self.thread = threading.Thread(target=self.ask, daemon=True)
        self.failure, self.reply = "error", None
        self.tokens, self.counted = dict(input=0, cached=0, output=0), False

    def cancelled(self):
        return self.cancel.is_set() or self.stop.exists()

    def start(self):
        self.model = config.plan(QWEN, self.cfg)["model"]
        cmd = tools.ollama_command(self.model)  # no project, reader, worker rules or tools
        self.desk = tempfile.TemporaryDirectory(prefix="baton-shadow-")
        try:
            self.proc = tools.launch("ollama", cmd, cwd=self.desk.name, env=tools.clean_env("ollama"),
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     text=True, start_new_session=True)
            self.thread.start()
        except BaseException:
            if hasattr(self, "proc"):
                with self.proc:
                    self.proc.kill()
            self.desk.cleanup()
            raise

    def communicate(self):
        data = self.prompt
        deadline = time.monotonic() + SHADOW_SECONDS
        try:
            while not self.cancelled():
                left = deadline - time.monotonic()
                if left <= 0:
                    self.failure = "timeout"
                    return
                try:
                    output, _ = self.proc.communicate(data, timeout=min(.1, left))
                    return output
                except subprocess.TimeoutExpired:
                    data = None  # communicate resumes the same exchange
            self.failure = "interrupted"
        finally:
            if self.proc.poll() is None:
                self.proc.kill()

    def ask(self):
        try:
            with self.desk, self.proc:
                output = self.communicate()
            if not output:
                if self.cancelled():
                    self.failure = "interrupted"
                return
            rows = [json.loads(line) for line in output.splitlines()]
            for row in rows:
                if row["type"] in ("ollama.usage", "turn.completed"):
                    usage = row["usage"]
                    total, cached = usage.get("input_tokens", 0), usage.get("cached_input_tokens", 0)
                    self.tokens.update(input=max(0, total - cached), cached=cached, output=usage.get("output_tokens", 0))
                    self.counted = total >= cached and "input_tokens" in usage and "output_tokens" in usage
            if self.proc.returncode:
                return
            response, message, done = rows
            if (response["type"] != "ollama.response" or response["model"] != self.model
                    or message["type"] != "item.completed" or message["item"]["type"] != "agent_message"
                    or done["type"] != "turn.completed"):
                return
            self.reply = message["item"]["text"]
            self.failure = None
        except Exception:
            self.failure = "error"


def recommendation(text, cfg):
    """A proposed handoff names a hosted sorter. It never triggers one."""
    answer = json.loads(text, object_pairs_hook=_unique)
    if (not isinstance(answer, dict) or set(answer) != {"route", "reason", "handoff", "refuse"}
            or not isinstance(answer["route"], str) or answer["route"] not in cfg["routes"]
            or type(answer["handoff"]) is not bool or type(answer["refuse"]) is not bool
            or answer["handoff"] and answer["refuse"]):
        raise ValueError("Invalid recommendation")
    return dict(answer, reason=_text(answer["reason"]))


def _record_shadow(event, shadow):
    event.update(tokens=shadow.tokens, counted=shadow.counted)
    if shadow.failure:
        outcome(event, shadow.failure)
        return
    try:
        proposed = recommendation(shadow.reply, shadow.cfg)
    except (ValueError, TypeError, RecursionError):
        outcome(event, "invalid")
    else:
        event["recommendation"] = proposed
        event["agreement"] = not (proposed["refuse"] or proposed["handoff"]) and proposed["route"] == event["actual"]["route"]
        if proposed["handoff"]:
            outcome(event, "handoff", handoff_to="hosted sorter", handoff_reason=proposed["reason"])
        else:
            outcome(event, "refuse" if proposed["refuse"] else "route")


def start_shadow(run, cfg):
    """Reserve once at the first real dispatch. Resumes never backfill old attempts."""
    s = run.state
    if not cfg.get("qwen_trial") or s["attempts"] or "trial_shadow" in s or runs.gone(s):
        return
    try:
        event = begin(cfg, "shadow", "shadow_route", run.id)
        if not event or (run.dir / "stop").exists():
            return
        # Two continuations can both have read the same pre-dispatch state.
        # The exclusive marker contains no text. The record itself lives only in state.json.
        (run.dir / "shadow.started").touch(exist_ok=False)
        event.update(actual=dict(route=s["route"], refuse=False, reason=s["reason"]),
                     recommendation=None, agreement=None)
        s["trial_shadow"] = event
        run.write_state()  # a crash from here on leaves a durable claim, even before the first attempt
        context = s["plan_text"][:2000]
        if s.get("part_of_plan"):
            from .cli import PART
            context = PART
        task = router.sort_task(s["task"], len(s.get("pictures", [])), context)
        shadow = Shadow(cfg, router.sort_prompt(task, cfg, shadow=True), run.dir / "stop")
        shadow.start()
        run.shadow = shadow
        pid = shadow.proc.pid
        s["shadow_process"] = dict(state="running", pid=pid, pid_started=runs.started_at(pid))
        run.write_state()
    except Exception:
        if "trial_shadow" in s and not getattr(run, "shadow", None):
            outcome(s["trial_shadow"], "error")


def interrupt_shadow(run):
    """On stop or restart, close a saved reservation without replaying either model.
    Guesses saved while they were still graded may have a grade left open."""
    s = run.state
    event = s.get("trial_shadow")
    s.pop("shadow_process", None)
    if not event:
        return
    if (event.get("reviewer") or {}).get("status") != "pending":
        if event["outcome"] == "pending":
            outcome(event, "interrupted")
        return
    if event["outcome"] == "pending":
        outcome(event, "interrupted")
        call = None  # any trial_review here belongs to the worker
    else:
        call = s.pop("trial_review", None)
    record_judgment(event, dict(call or event["reviewer"], state="cut off", skip="interrupted"), None)


def finish_shadow(run, *, cancel=False):
    """Only shadow metadata can change here."""
    shadow = getattr(run, "shadow", None)
    if shadow is None:
        return
    run.shadow = None
    event = run.state["trial_shadow"]
    try:
        if cancel:
            shadow.cancel.set()
        shadow.thread.join(SHADOW_SECONDS + 1)
        if shadow.thread.is_alive():
            interrupt_shadow(run)
            return
        run.state.pop("shadow_process", None)
        if run.state["attempts"]:
            first = run.state["attempts"][0]
            event["actual"].update(worker=config.describe(first), slot=first["plan"])
        _record_shadow(event, shadow)
        run.write_state()
    except KeyboardInterrupt:
        interrupt_shadow(run)
    except Exception:
        if event["outcome"] == "pending":
            outcome(event, "error")
    finally:
        shadow.cancel.set()
        run.state.pop("shadow_process", None)


def exclusion(run, cfg, plan, reason, at, *, fixes=False):
    records = run.state.setdefault("trial_exclusions", [])
    attempt = len(run.state["attempts"]) + 1
    if not any(r["attempt"] == attempt for r in records):
        start, _ = config.trial_window(cfg["qwen_trial"])
        records.append(dict(starts_at=_utc(start), at=_utc(at), attempt=attempt, reason=reason,
                            hosted=config.describe(plan), fixes=fixes))
        run.save()
        if not fixes:
            print(f"baton: {EXCLUSION_REASONS[reason]}; using {config.describe(plan)}.", flush=True)


def fix_context(fixing):
    return "\n".join(f"{f['file']} {f['problem']} {f['fails']}" for f in fixing["findings"]) if fixing else ""


def worker_outcome(event, reason, hosted):
    """hosted is the plan that would take over, or None when none can."""
    if reason:
        outcome(event, "handoff", handoff_to=config.describe(hosted) if hosted else None, handoff_reason=reason[:TEXT_LIMIT])
    else:
        outcome(event, "done")


def takeover_slot(cfg, choices, problem):
    """Who takes over from Qwen: the Codex choice among first, backup and third, or the Claude one only when no Codex
    choice can run. Never Opus, and None when nothing else is left. problem(plan) says why a plan can't take it now."""
    plans = {key: config.plan(choices.get(key), cfg) for key in ("first", "backup", "third")}
    for tool in ("codex", "claude"):
        for key, plan in plans.items():
            if plan and plan["tool"] == tool and not opus(plan) and not problem(plan):
                return key
    return None


def opus(plan):
    return "opus" in plan["model"].lower()


def record_takeovers(state, status):
    """On each Qwen attempt's event, who carried its work on and how that ended. Made anew from the attempts whenever
    the job ends, so continuing a job updates it."""
    attempts = state["attempts"]
    for at, attempt in enumerate(attempts):
        if not (event := attempt.get("trial")):
            continue
        later = [a for a in attempts[at + 1:] if a["tool"] != "ollama"]
        if not later:
            continue
        tokens = _tokens()
        for a in later:
            _add(tokens, a)
        counted = tokens.pop("complete")
        last = later[-1]  # the last one to work on it counts
        event["takeover"] = dict(slot=last["plan"], tool=last["tool"], model=last["model"], effort=last["effort"],
                                 tokens=tokens, counted=counted, finished=status == "done" and last["outcome"] == "done")


def judge_worker(run, cfg, att, fixing):
    """Use the same comparison and verification evidence as an ordinary review."""
    try:
        diff = review.job_changes(run)
    except Exception:
        diff = None
    finally:
        footprint.resumed(run)
    s = run.state
    material = dict(task=s["task"], plan=s["plan_text"], repair=s.get("repair"), answers=s.get("answers", []),
                    targets=att["trial_targets"], findings=fix_context(fixing), files=att["files"],
                    worker_outcome=att["outcome"], detail=att["detail"], blocked=att["blocked"][-12:],
                    answer=(att["messages"][-1] if att["messages"] else "")[:12000], tests=review._tests(run),
                    diff=diff["diff"] if diff else "", unseen=diff["unseen"] if diff else [], tasks=s.get("tasks"))
    return judge(cfg, att["trial"], material, run=run, cancelled=lambda: (run.dir / "stop").exists())


def interrupt_worker(run):
    """Close a saved in-flight attempt or judgment without issuing a duplicate call."""
    attempts = run.state["attempts"]
    if not attempts or not (event := attempts[-1].get("trial")):
        return
    att = attempts[-1]
    call = run.state.pop("trial_review", None)
    status = event["reviewer"]["status"]
    unaccepted = event["outcome"] == "done" and not (event["judgment"] or {}).get("usable_as_is")
    if status not in ("pending", "interrupted") and not unaccepted:
        return
    if att["outcome"] in (None, "done"):
        att.update(outcome="interrupted", detail="stopped before it finished", ended=runs.now())
    if status != "pending":
        # A resumed run may already have recorded the destination of this handoff.
        if not event["handoff_to"]:
            outcome(event, "interrupted")
        run.save()
        return
    outcome(event, "interrupted")
    combined = next((r for r in reversed(run.state.get("reviews", []))
                     if r.get("trial_event_id") == event["event_id"]), None)
    if combined and combined["state"] == "running":
        combined.update(state="cut off", ended=runs.now())
    call = call or combined or event["reviewer"]
    record_judgment(event, dict(call, state="cut off", skip="interrupted"), None,
                    review_ref=combined["trial_event_id"] if combined else None)
    run.save()


def judge_chat(cfg, event, request, answer, *, context, reads, cancelled):
    """Require a usable Codex verdict. Project answers also need checked citations, full evidence credit and 8 points."""
    project = event["task_type"] != "simple_chat"
    material = {"request": request, "answer": answer}
    why = NO_ANSWER if event.get("stopped") or not (answer and answer.strip()) else None
    if project:
        material.update(context=context, evidence=reads)
        if not why:
            answer, why = project_answer(answer, reads)
    outcome(event, "handoff" if why else "answer", handoff_reason=why)
    judge(cfg, event, material, cancelled=cancelled)
    if cancelled():
        outcome(event, "interrupted")
        return None, None
    if not why:
        score = event["judgment"]
        if not score:
            why = "Codex could not verify Qwen's answer"
        elif not score["usable_as_is"] or (project and (score["evidence"] != 2 or score["total"] < 8)):
            why = "Codex found that Qwen's answer needs more work"
        if why:
            outcome(event, "handoff", handoff_reason=why)
    return answer if not why else None, why


# Reporting reads only visible history. The compact activity meter has different
# units (a whole turn or job), so none of these counts feed back into it.
def _tokens():
    return dict(input=0, cached=0, output=0, complete=True)


def _add(total, record):
    """Baton has already taken cached reads out of input. Keep partial measurements."""
    amounts = record.get("tokens", record) or {}
    for key in ("input", "cached", "output"):
        value = amounts.get(key)
        if type(value) is int and value >= 0:
            total[key] += value
        else:
            total["complete"] = False
    if not record.get("counted", record.get("complete", "tokens" not in record)):
        total["complete"] = False
    for extra in (record.get("extra") or {}).values():
        _add(total, extra)


def start_chat_takeover(event, slot, plan):
    """Save who actually launched, even if the page closes before that call ends."""
    prior = event.get("takeover") or {}
    event["takeover"] = dict(plan, slot=slot, tokens=prior.get("tokens", dict(input=0, cached=0, output=0)),
                             counted=False, finished=False)
    event["hosted_calls"] = event.get("hosted_calls", 0) + 1
    event["handoff_to"] = event.get("handoff_to") or f"{plan['model']} {plan['effort']}"


def record_chat_takeover(chat, event):
    """Total all hosted calls for the turn, including failed calls and partial usage."""
    if not event or not (takeover := event.get("takeover")):
        return
    tokens, ended = _tokens(), 0
    for source in ("replies", "trial_failed"):
        for reply in chat.get(source, []):
            if reply.get("turn") == event["turn"] and not reply["model"].startswith("ollama:"):
                _add(tokens, reply)
                ended += 1
    counted = tokens.pop("complete") and ended == event["hosted_calls"]
    takeover.update(tokens=tokens, counted=counted)


def _total(tokens):
    return tokens["input"] + tokens["cached"] + tokens["output"]


def _sample():
    return dict(attempts=0, judged=0, missing=0, scores=0, usable=0, corrections=0,
                handoffs=0, assessed=0, appropriate=0, compared=0, agreed=0, finished=0,
                local=_tokens(), hosted=_tokens(), reviews=_tokens(), takeovers=_tokens(), baseline_n=0, baseline_tokens=0,
                problems={}, stops={})  # how often Codex named each problem, and Baton ended an attempt for each reason


def problem(judgment):
    """What was wrong with an attempt that didn't pass: the kind Codex named. A grade from before it named one goes by
    where it lost the largest share of its points, and equal shares go to the first in MAXIMUM.
    One Codex accepted, or gave full marks, was handed over for another reason."""
    if judgment["usable_as_is"]:
        return "handoff"
    if (named := judgment.get("problem", "none")) != "none":
        return named
    lost = {key: 1 - judgment[key] / most for key, most in MAXIMUM.items()}
    worst = max(lost, key=lost.get)
    return worst if lost[worst] else "handoff"


class Report:
    """One page refresh, one project. Separate windows survive expiry and reconfiguration.
    seen: shared between the reports of several projects, so no attempt counts twice."""

    def __init__(self, cfg, seen=None):
        self.cfg = cfg
        self.windows, self.seen = {}, set() if seen is None else seen
        self.entries = []  # one per attempt, for the scorecard
        self.settings = cfg.get("qwen_trial")
        if self.settings:
            self.window(self.settings)

    def window(self, record):
        try:
            start, end = config.trial_window(record)
        except config.ConfigError:
            return None
        if start not in self.windows:
            configured = self.settings and config.trial_window(self.settings)[0] == start
            at = now()
            status = "expired" if at >= end else "disabled" if not configured else "scheduled" if at < start else "active"
            self.windows[start] = dict(starts_at=_utc(start), expires_at=_utc(end), status=status, tasks={}, exclusions={})
        return self.windows[start]

    def has(self, kind):
        return any(set(w["tasks"]).intersection(TASKS[kind]) for w in self.windows.values())

    def exclude(self, record):
        if record and (window := self.window(record)):
            reasons = window["exclusions"]
            reason = record.get("reason")
            label = EXCLUSION_REASONS.get(reason, reason)
            reasons[label] = reasons.get(label, 0) + 1

    def event(self, event, kind, source, combined=None):
        """source: {project, kind, id, task}, what the attempt opens and is called on the page."""
        if (not event or event.get("version") != 1 or event.get("kind") != kind
                or event.get("task_type") not in TASKS[kind] or not event.get("event_id")
                or event["event_id"] in self.seen or not (window := self.window(event))):
            return None
        self.seen.add(event["event_id"])
        row = window["tasks"].setdefault(event["task_type"], _sample())
        row["attempts"] += 1
        handoff = event.get("outcome") == "handoff" or bool(event.get("handoff_to"))
        row["handoffs"] += handoff
        if kind == "shadow" and type(event.get("agreement")) is bool:
            row["compared"] += 1
            row["agreed"] += event["agreement"]
        if code := event.get("stopped"):
            row["stops"][code] = row["stops"].get(code, 0) + 1
        reviewer = event.get("reviewer") or {}
        graded = kind != "shadow" or bool(reviewer)  # only earlier routing guesses have a grade
        if graded:
            charge = combined or reviewer
            _add(row["reviews"], charge)
            _add(row["hosted"], charge)
        try:
            judgment = score(event.get("judgment"), saved=True) if reviewer.get("status") == "ok" else None
        except ValueError:
            judgment = None
        if not judgment:
            row["missing"] += graded
        else:
            if (named := judgment.get("problem", "none")) != "none":
                row["problems"][named] = row["problems"].get(named, 0) + 1
            row["judged"] += 1
            row["scores"] += judgment["total"]
            row["usable"] += judgment["usable_as_is"]
            row["corrections"] += judgment["correction"] is not None
            if handoff and judgment["handoff_appropriate"] is not None:
                row["assessed"] += 1
                row["appropriate"] += judgment["handoff_appropriate"]
        takeover = handoff and kind != "shadow"  # a shadow only proposes: nobody takes anything over
        passed = bool(judgment and judgment["usable_as_is"] and not takeover)
        self.entries.append(dict(
            source, type=event["task_type"], at=event.get("at") or "", total=judgment and judgment["total"], passed=passed,
            usable=bool(judgment and judgment["usable_as_is"]), reason=judgment and judgment["reason"], problem=problem(judgment) if judgment and not passed else None,
            takeover=takeover, by=None, finished=False, message=event.get("turn"), n=event.get("attempt")))  # by: the model that really took over
        return row

    def chat(self, chat):
        turns, entries, asked = {}, {}, 0
        # The page gets the chat's title and which question it was, never the message itself.
        opens = dict(project=chat["project"], kind="chat", id=chat["id"], task=chat["title"])
        for message in chat["messages"]:
            asked += message["kind"] == "you"
            self.exclude(message.get("trial_exclusion"))
            event = message.get("qwen_trial")
            if row := self.event(event, "chat", opens):
                turns[message["id"]] = (event, row)
                entries[message["id"]] = self.entries[-1]
                self.entries[-1].update(message=message["id"], n=asked)
        if not turns:
            return
        # turn -> the model whose reply it got, maybe the backup of the one first asked, and the last one that tried and failed
        local, hosted, failed, ended = set(), {}, {}, dict.fromkeys(turns, 0)
        for source in ("replies", "trial_failed"):
            for reply in chat.get(source, []):
                turn = reply.get("turn")
                if turn not in turns:
                    continue
                event, row = turns[turn]
                if reply.get("model", "").startswith("ollama:"):
                    _add(row["local"], reply)
                    local.add(turn)
                elif not event.get("takeover"):
                    _add(row["hosted"], reply)
                    _add(row["takeovers"], reply)
                    ended[turn] += 1
                    (hosted if source == "replies" else failed)[turn] = reply.get("model")
        for turn, (event, row) in turns.items():
            if turn not in local:
                row["local"]["complete"] = False
            if takeover := event.get("takeover"):
                _add(row["hosted"], takeover)
                _add(row["takeovers"], takeover)
                row["finished"] += takeover["finished"]
                entries[turn].update(finished=takeover["finished"], by=f"{takeover['model']} {takeover['effort']}")
                continue
            # A failed takeover has its cost saved too. Only one that's still going, or was cut off, has an unknown cost.
            # Turns from before the calls were counted are known only once they got their reply.
            calls = event.get("hosted_calls")
            if ended[turn] < calls if calls is not None else event.get("handoff_to") and turn not in hosted:
                row["hosted"]["complete"] = False
                row["takeovers"]["complete"] = False
            row["finished"] += event["outcome"] == "answer" or turn in hosted
            if entries[turn]["takeover"]:  # handoff_to is only set once that model has started
                entries[turn].update(finished=turn in hosted, by=hosted.get(turn) or failed.get(turn) or event.get("handoff_to"))

    def baseline(self, task, at, tokens):
        if not at or not tokens["complete"] or not _total(tokens):
            return
        for start, window in self.windows.items():
            row = window["tasks"].get(task)
            if row and at < start.timestamp():
                row["baseline_n"] += 1
                row["baseline_tokens"] += _total(tokens)

    def chat_baseline(self, task, reply):
        tokens = _tokens()
        _add(tokens, reply)
        self.baseline(task, reply.get("at"), tokens)

    def jobs(self, visible):
        history = []
        for run in visible:
            s = run.state
            for exclusion in s.get("trial_exclusions", []):
                self.exclude(exclusion)
            title = (s.get("tasks") or {}).get("title") or " ".join(s["task"].split())
            source = dict(project=s["project"], kind="job", id=run.id, task=title[:TASK_LIMIT])
            if row := self.event(s.get("trial_shadow"), "shadow", source):
                _add(row["local"], s["trial_shadow"])
            job, reused, handed = None, set(), []  # handed: this job's attempts that went to a hosted model
            combined = {r["trial_event_id"]: r for r in reviewed.all_of(s) if r.get("trial_event_id")}
            for attempt in s["attempts"]:
                if attempt.get("trial"):
                    event = attempt["trial"]
                    ref = event["reviewer"].get("review_ref")
                    if row := self.event(event, "worker", source, combined.get(ref)):
                        if self.entries[-1]["takeover"]:
                            handed.append(self.entries[-1])
                        _add(row["local"], attempt)
                        if ref:
                            reused.add(ref)
                        job = row
                elif job and attempt["tool"] == "ollama":
                    _add(job["local"], attempt)
                elif job:
                    _add(job["hosted"], attempt)
                    _add(job["takeovers"], attempt)
                    # The last one to work on it counts. A job can end as done although a fix its review asked for failed.
                    for entry in handed:
                        entry.update(by=f"{attempt['model']} {attempt['effort']}",
                                     finished=s["status"] == "done" and attempt.get("outcome") == "done")
            if job:
                # Each local attempt includes its judge above. Only the remaining
                # ordinary reviews (including reviews after takeover) are additional.
                for review in reviewed.all_of(s):
                    if review.get("trial_event_id") not in reused:
                        _add(job["hosted"], review)
                        if review.get("tool") == "codex":
                            _add(job["reviews"], review)
                job["finished"] += s["status"] == "done"
            elif (s["status"] == "done" and s["attempts"] and not s.get("trial_shadow") and not s.get("trial_exclusions")
                  and s.get("counted") == runs.COUNTED and all(a["tool"] in reviewed.NAME for a in s["attempts"])):
                history.append(s)
        if not self.has("worker"):
            return
        for s in history:
            # A route name alone doesn't establish the task type. Apply the same
            # scope and intent checks to earlier jobs, including their targets.
            scope, _ = worker_scope(self.cfg, s)
            if scope:
                tokens = _tokens()
                for record in [*s["attempts"], *reviewed.all_of(s)]:
                    _add(tokens, record)
                self.baseline(scope["task_type"], s.get("created"), tokens)

    def results(self):
        out = []
        for start in sorted(self.windows, reverse=True):
            window = dict(self.windows[start], tasks={}, local=_tokens(), hosted=_tokens(), reviews=_tokens(), takeovers=_tokens())
            expected, matched = 0, True
            for task, sample in self.windows[start]["tasks"].items():
                row = window["tasks"][task] = sample.copy()
                for key in ("local", "hosted", "reviews", "takeovers"):
                    _add(window[key], row[key])
                scores = row.pop("scores")
                row["average"] = scores / row["judged"] if row["judged"] else None
                row["net"] = None
                if task == "shadow_route":
                    continue  # shadow never replaces a real dispatch
                if row["baseline_n"] and row["finished"] and row["hosted"]["complete"]:
                    cost = row["baseline_tokens"] * row["finished"] / row["baseline_n"]
                    expected += cost
                    row["net"] = round(cost - _total(row["hosted"]))
                else:
                    matched = False
            # With only shadow routing nothing was replaced, so what grading it once cost is a known loss.
            window["net"] = (round(expected - _total(window["hosted"]))
                             if window["tasks"] and matched and window["hosted"]["complete"] else None)
            out.append(window)
        return out


# The scorecard: the same attempts as above, in a few plain figures. It's advice for the person only.
# Nothing in Baton reads it to choose a model, and it's made anew each time, so clearing or deleting work clears it here too.
TASK_LIMIT = 140
RECENT = 10
VERDICT_FROM, VERDICT_LEAST = 20, 10


def verdict(graded):
    """(What to make of a type of work, passed, out of) from its latest graded attempts, oldest first."""
    latest = graded[-VERDICT_FROM:]
    n, passed = len(latest), sum(e["passed"] for e in latest)
    word = ("learning" if n < VERDICT_LEAST else "trust" if passed * 100 >= n * 80
            else "mixed" if passed * 100 >= n * 50 else "codex")
    return word, passed, n


def _figures(entries):
    graded = [e for e in entries if e["total"] is not None]
    return dict(attempts=len(entries), graded=len(graded), missing=len(entries) - len(graded),
                passed=sum(e["passed"] for e in graded),
                average=sum(e["total"] for e in graded) / len(graded) if graded else None,
                takeovers=sum(bool(e["by"]) for e in entries), waiting=sum(e["takeover"] and not e["by"] for e in entries), finished=sum(e["finished"] for e in entries))


def _company(model):
    return "Codex" if model.startswith("gpt-") else "Grok" if model.startswith("grok-") else "Claude"


def scorecard(reports):
    """One project's scorecard, or that of several together: a Report for each, already given its chats and jobs.
    Shadow routing does no real work, so it has a row but stays out of the top figures and the recent grades."""
    entries = sorted((e for r in reports for e in r.entries), key=lambda e: e["at"].removesuffix("Z"))
    real = [e for e in entries if e["type"] != "shadow_route"]
    rows = []
    for task in (t for kind in TASKS.values() for t in kind):
        mine = [e for e in entries if e["type"] == task]
        if not mine:
            continue
        word, passed, n = verdict([e for e in mine if e["total"] is not None])
        problems = [e["problem"] for e in mine if e["problem"]]
        most = max([*MAXIMUM, "handoff"], key=problems.count) if problems else None
        row = dict(_figures(mine), type=task, verdict=word, latest=n, latest_passed=passed,
                   problem=most, problem_n=problems.count(most), problems=len(problems))
        if task == "shadow_route":  # never graded now, so only earlier ones can miss a grade. Each is compared with the real route
            samples = [w["tasks"][task] for r in reports for w in r.windows.values() if task in w["tasks"]]
            row.update(missing=sum(s["missing"] for s in samples), compared=sum(s["compared"] for s in samples), agreed=sum(s["agreed"] for s in samples))
        rows.append(row)

    windows = [w for r in reports for w in r.results() if w["tasks"]]
    hosted = _tokens()
    for window in windows:
        _add(hosted, window["hosted"])
    nets = [w["net"] for w in windows]
    current = [w for r in reports for w in r.windows.values() if w["status"] in ("active", "scheduled")]
    on, planned = (sorted(w[at] for w in current if w["status"] == status)
                   for status, at in (("active", "expires_at"), ("scheduled", "starts_at")))
    keep = ("project", "kind", "id", "message", "n", "task", "type", "at", "total", "passed", "usable", "reason", "takeover", "by")
    by = {}  # who took over -> how many, and how many of those it finished
    for e in real:
        if e["by"]:
            one = by.setdefault(_company(e["by"]), dict(takeovers=0, finished=0))
            one["takeovers"] += 1
            one["finished"] += e["finished"]
    return dict(
        projects=len(reports), on=len(on), until=on[0] if len(on) == 1 else None, starts=planned[0] if planned else None,
        top=dict(_figures(real), by=by),
        net=sum(nets) if nets and None not in nets else None, spent=hosted, rows=rows,
        recent=[{k: e[k] for k in keep} for e in reversed(real) if e["total"] is not None][:RECENT])
