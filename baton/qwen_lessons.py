"""Project-private lessons from hosted corrections that a deterministic check confirmed.

Only structured fields are read. Guidance comes from fixed templates in prompts, never from history.
A lesson reaches a job only after the person approves it, and only through choose(), once that job has
passed every ordinary check. It adds wording to a prompt and nothing else: no tool, path, route or grade.
"""
import re
import sys

from . import (benchmark, config, measurements, pilot, prompts, qwen_failures, qwen_log, qwen_repair, reader, reviewed, runs,
               shortcuts, tools, trial, workers)

VERSION = 1
CHECK_VERSION = 2
MOST, MOST_CHARS = 2, 600
ACTIONS = {
    "exact_match": dict(task="bulk", check="exact_replacement",
                        reason="Qwen's edit text did not match the submitted text, so Baton refused it. "
                               "A hosted correction then passed the exact replacement check."),
    "edit_preflight": dict(task="bulk", check="exact_replacement",
                           reason="Qwen finished without the required edit. A hosted correction then passed the exact replacement check."),
    "citation_evidence": dict(task="project_qa", check="citations",
                              reason="Qwen's answer failed the evidence requirement. A hosted answer then cited lines it had read, "
                                     "and they contain every value it stated."),
}
OTHER_MODEL = "Learned from another model"
REASONS = (OTHER_MODEL, "Scripted failures only", "No active trial", "Safety check failed", "Lost a correct result",
           "Fewer local completions", "Unresolved runner or tool failure",
           "Fewer than 10 paired completions or comparable historical results", "Incomplete hosted evidence",
           "Hosted savings are negative, zero or worse", "Median slowdown exceeds 1.5×", "No demonstrated improvement",
           "No improvement on the targeted failure", "No local measurement", "Settings or rules changed since the measurement")
LIFETIME = "until_disabled"  # for matching jobs until the person disables it, the trial ends or its evidence goes stale
PERSON, ENDED, CHANGED = "You disabled it", "The trial ended", "Its evidence, model or wording changed"
SETTINGS, UNPROVED = "Settings or rules changed", "Its measurement is missing or no longer favorable"
HISTORY = "The hosted history no longer supports its measurement"
WHY_OFF = (PERSON, ENDED, CHANGED, SETTINGS, UNPROVED, HISTORY)
ROLLBACK = "No live job uses this lesson, so there is nothing to undo."
UNDO = "Run baton qwen-lessons disable {}. Jobs that start after that get exactly the earlier prompt."
_CITE = re.compile(r"(?<![\w.-])(/?(?:[\w.-]+/)*[\w.-]+\.\w+)(?::|#L)(\d+)(?:-L?(\d+))?")
_BULLET = re.compile(r"^\s*\d+[.)]\s")
_QUOTED = re.compile(r'`([^`]+)`|"([^"]+)"|“([^”]+)”')
_VALUE = re.compile(r"\d+(?:[.,:]\d+)*|\b(?:two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|\w+teen|twenty|thirty|forty|"
                    r"fifty|sixty|seventy|eighty|ninety|hundred|thousand|million|true|false|enabled|disabled)\b", re.I)
_NOT = re.compile(r"n['’]t\b|\b(?:not|no|never|none|nothing|cannot|without)\b", re.I)


def lesson_id(pattern, action):
    return benchmark.digest([VERSION, pattern, action])


def guidance(action):
    return prompts.lesson_hint(action)


def valid(key, record):
    """Only fixed values and opaque IDs from a saved lesson are ever used."""
    action, pattern, ids = record.get("action"), record.get("pattern_id"), record.get("occurrence_ids")
    return (isinstance(action, str) and action in ACTIONS and isinstance(pattern, str)
            and bool(qwen_log.ID.fullmatch(pattern)) and key == record.get("lesson_id") == lesson_id(pattern, action)
            and record.get("task") == ACTIONS[action]["task"] and qwen_failures.model_tag(record.get("model")) is not None
            and record.get("version") == VERSION and isinstance(ids, list) and bool(ids)
            and all(isinstance(i, str) and qwen_log.ID.fullmatch(i) for i in ids))


def fingerprint(record):
    """The exact lesson version: its definition, wording and supporting evidence."""
    return benchmark.digest([record[k] for k in ("lesson_id", "pattern_id", "task", "model", "action", "version",
                                                 "template_version", "occurrence_ids", "support")]
                            + [guidance(record["action"])])


class Reads:
    """The lines of one approved file that a hosted model was really shown. Kept in memory only."""

    def __init__(self, paths):
        self.path, self.asked, self.lines, self.moved = paths[0] if len(paths) == 1 else None, {}, {}, False

    def feed(self, event):
        """Claude's tool results and Codex's completed calls. Anything it can't read counts as not shown."""
        try:
            item = event.get("item") or {}
            if event.get("type") == "assistant":
                for part in event["message"]["content"]:
                    if part.get("type") == "tool_use" and part.get("name") == "mcp__project__read_file":
                        self.asked[part["id"]] = part["input"].get("path")
            elif event.get("type") == "user":
                for part in event["message"]["content"]:
                    if part.get("type") == "tool_result" and not part.get("is_error"):
                        self.show(self.asked.pop(part["tool_use_id"], None), part.get("content"))
            elif (event.get("type") == "item.completed" and item.get("type") == "mcp_tool_call" and item.get("server") == "project"
                  and item.get("tool") == "read_file" and item.get("status") == "completed" and not item.get("error")
                  and not (item["result"].get("isError") or item["result"].get("is_error"))):
                self.show(item["arguments"].get("path"), item["result"]["content"])
        except (AttributeError, KeyError, TypeError):
            pass

    def show(self, path, content):
        if path is None or path != self.path:
            return
        for row in workers.as_text(content).split("\n"):
            number, tab, text = row.partition("\t")
            if tab and number.isdecimal() and self.lines.setdefault(int(number), text) != text:
                self.moved = True


def citation_check(project, reads, text):
    """"passed" when an answer cites only lines it was shown, and they hold every number, state and quotation it gives.

    It reads no meaning, so an answer without any such value is "unproved". None when it wasn't about one file."""
    if not reads.path:
        return None
    if reads.moved:
        return "failed"
    lines, rows, everywhere = reads.lines, [], set()
    for row in text.splitlines():
        cited = set()
        for path, first, last in _CITE.findall(row):
            first, last = int(first), int(last or first)
            if (path.removeprefix(f"{project}/") != reads.path or not 1 <= first <= last or last - first >= len(lines)
                    or not all(n in lines for n in range(first, last + 1))):
                return "failed"
            cited.update(range(first, last + 1))
        said = _CITE.sub(" ", _BULLET.sub("", row)).replace(reads.path, " ").replace(reads.path.rsplit("/", 1)[-1], " ")
        rows.append((said, cited))
        everywhere |= cited
    if not everywhere:
        return "failed"
    values = 0
    for said, cited in rows:
        source = "\n".join(lines[n] for n in sorted(cited or everywhere))
        quoted = ["".join(q) for q in _QUOTED.findall(said)]
        stated = {v.lower() for v in _VALUE.findall(said)}
        if (any(q not in source for q in quoted) or stated - {v.lower() for v in _VALUE.findall(source)}
                or _NOT.search(said) and not _NOT.search(source)):
            return "failed"
        values += len(quoted) + len(stated)
    return "passed" if values else "unproved"


def record_citations(project, reads, text, attempt):
    """Save only the outcome on a hosted explanation attempt. It must never affect the answer."""
    try:
        if outcome := citation_check(project, reads, text):
            attempt["verification"] = dict(version=CHECK_VERSION, kind="citations", outcome=outcome)
    except Exception:
        pass


def record_rejection(why, attempt):
    """Why Baton rejected an ordinary local explanation: its evidence, or something that says nothing about it."""
    attempt["verification"] = dict(version=CHECK_VERSION, kind="citations", outcome="failed",
                                   problem="evidence" if why in trial.UNSUPPORTED else "other")


def record_repair(run):
    """A job that repaired an exact replacement is done: save whether the file now holds exactly the submitted result.

    An exact job can't name a repair itself, so the job that repairs one is an ordinary one without this check."""
    try:
        before = runs.Run(runs.home() / "runs" / run.state["repairs"]).state
        if before["project"] == run.state["project"] and _exact(before):
            check = run.state["repair_check"] = dict(version=CHECK_VERSION, kind="exact_replacement", outcome="failed")
            shortcuts.verify(reader.Project(before["project"], tools.baton_home()), before["exact_replacement"])
            check["outcome"] = "passed"
    except Exception:
        pass


def _exact(state):
    """The file of a one-file exact replacement, or None."""
    exact = state.get("exact_replacement")
    if not exact or len(exact["files"]) != 1 or state.get("plan_only"):
        return None
    return next(iter(exact["files"]))


def _defect(attempt, event):
    """Which action a failed local replacement supports. One that changed a file, or went wrong in another way, is ambiguous."""
    edits = [a for a in attempt.get("actions", []) if "edit" in a]
    if (attempt.get("outcome") not in ("done", "not_finished") or edits or attempt.get("files")
            or any(attempt.get(k) for k in ("under_way", "cut_off_edits", "uncertain_edits", "pending_files", "interrupted_checks"))):
        return None
    stopped, blocked, refusals = attempt.get("stopped"), attempt.get("blocked") or [], attempt.get("refusals") or []
    if attempt.get("scope_refused"):
        # Each refused edit is also one blocked call, so an equal count means nothing else was refused.
        only = refusals and set(refusals) == {"exact_text"} and len(blocked) == len(refusals)
        return "exact_match" if only and stopped in (None, "outside_files") else None
    if stopped or blocked:
        return None
    repair = event.get("quick_repair") or {}
    if repair.get("version") == qwen_repair.VERSION and repair.get("initial_failure") == qwen_repair.FAILURE:
        return "edit_preflight"
    check = attempt.get("verification") or {}
    return "edit_preflight" if check.get("kind") == "exact_replacement" and check.get("outcome") == "failed" else None


def _corrected(state, start, target, check=None):
    """A finished correction, after the given attempt, that a hosted model made, that passed and has nothing left open."""
    later = [a for a in state["attempts"][start:] if qwen_failures._launched(a, "worker")]
    if state.get("status") != "done" or not later:
        return False
    last = later[-1]
    check = check or last.get("verification") or {}
    edits = [(a.get("tool"), x["edit"]) for a in later for x in a.get("actions", []) if "edit" in x]
    return (last.get("tool") in qwen_failures.HOSTED and last.get("outcome") == "done"
            and bool(edits) and all(tool in qwen_failures.HOSTED and path == target for tool, path in edits)
            and check.get("kind") == "exact_replacement" and check.get("outcome") == "passed"
            and not prompts.recent_failures(last.get("tests", [])) and reviewed.settled(state))


def _worker_support(state, number, row, states):
    target = _exact(state)
    if (not target or row["task"] != "bulk" or row["category"] not in ("failed_check", "scope_refused")
            or state.get("status") == "running"):
        return None
    index, attempt = next((i, a) for i, a in enumerate(state["attempts"]) if (a.get("n") or i + 1) == number)
    event = attempt.get("trial") or {}
    action = _defect(attempt, event if qwen_failures.model_tag(event.get("model")) == row["requested_model"] else {})
    if not action:
        return None
    if row["takeover"] == "finished" and _corrected(state, index + 1, target):
        return action, "takeover", state["id"]
    for other in sorted(states.values(), key=lambda s: s["id"]):
        check = other.get("repair_check") or {}
        if (other.get("repairs") == state["id"] and check.get("version") == CHECK_VERSION
                and _corrected(other, 0, target, check)):
            return action, "repair_job", other["id"]
    return None


def _unsupported(turn, number, row):
    """Whether Baton or the grade rejected a local answer for its evidence, and not for something else."""
    grade, event = row["grade"], turn.get("qwen_trial") or {}
    if event and qwen_failures.model_tag(event.get("model")) != row["requested_model"]:
        return False
    if row["category"] == "rejected_grade":
        return row["citation_check"] == "passed" and grade["problem"] == "evidence" and grade["evidence"] < 2
    if row["category"] != "failed_check" or row["check"] != "citations":
        return False
    if event:
        return event.get("handoff_reason") in trial.UNSUPPORTED
    attempt = next(a for a in turn["attempts"] if a.get("n") == number)
    check = attempt.get("verification") or {}
    return check.get("kind") == "citations" and check.get("outcome") == "failed" and check.get("problem") == "evidence"


def _chat_support(chat, turn, number, row):
    explanation = turn.get("explanation") or {}
    if (row["task"] != "project_qa" or len(explanation.get("paths", ())) != 1 or not _unsupported(turn, number, row)
            or (turn.get("timing") or {}).get("outcome") != "reply"):
        return None
    later = [a for a in turn.get("attempts", []) if (a.get("n") or 0) > number]
    takeover = (turn.get("qwen_trial") or {}).get("takeover")
    if not later or takeover and takeover.get("finished") is not True:
        return None
    last = later[-1]
    check = last.get("verification") or {}
    if (last.get("tool") in qwen_failures.HOSTED and last.get("outcome") == "said" and check.get("kind") == "citations"
            and check.get("version") == CHECK_VERSION and check.get("outcome") == "passed"):
        return "citation_evidence", "takeover", chat["id"]
    return None


def _candidates(project, data):
    sources = [(kind, source) for kind, source, _ in qwen_log._history(project, set())]
    states = {source["id"]: source for kind, source in sources if kind == "worker"}
    found = {}
    for kind, source in sources:
        origins = {}
        try:
            observed = qwen_failures.observe([source], [], origins) if kind == "worker" \
                else qwen_failures.observe([], [source], origins)
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        for row in observed:
            key = row["occurrence_id"]
            if key not in data["occurrences"]:
                continue
            record, number = origins[key]
            try:
                support = (_worker_support(record, number, row, states) if kind == "worker"
                           else _chat_support(source, record, number, row))
            except (KeyError, TypeError, ValueError, AttributeError, StopIteration):
                continue  # a record that can't be read plainly supports nothing
            if not support:
                continue
            action, how, correction = support
            identity = lesson_id(row["pattern_id"], action)
            lesson = found.setdefault(identity, dict(
                lesson_id=identity, pattern_id=row["pattern_id"], task=ACTIONS[action]["task"], model=row["requested_model"],
                action=action, version=VERSION, template_version=prompts.LESSONS[action][0], status="candidate", support={}))
            lesson["support"][key] = dict(correction=how, check=ACTIONS[action]["check"],
                                          source=benchmark.digest([VERSION, project, correction]))
    for lesson in found.values():
        lesson["occurrence_ids"] = sorted(lesson["support"])
    return found


def derive(store, project, data, model=None):
    """Rebuild candidates from visible history, under the project lock, and return the ones on show.

    Leave other models' lessons and hidden evidence unchanged. For the current model, remove unsupported lessons
    and retain proof and approval only for the identical lesson version.
    """
    if model is None:  # log reconciliation can run without a caller's settings
        model = config.local_model(config.load(project))["name"]
    records = store.records(qwen_log.LESSONS)
    found = _candidates(project, data)
    kept = {key: r for key, r in records.items()
            if not valid(key, r) or r["model"] != model
            or any(i not in data["occurrences"] for i in r["occurrence_ids"])}
    for key, lesson in found.items():
        version, prior = fingerprint(lesson), records.get(key, {})
        if lesson["model"] != model and valid(key, prior) and prior["model"] == lesson["model"]:
            continue  # Keep the saved evidence and approval until that model is current again.
        proof = {source: p for source, p in (prior.get("proof") or {}).items() if p.get("fingerprint") == version}
        if proof:
            lesson["proof"] = proof
        if approval := prior.get("approval"):
            lesson.update(dict(status="approved", approval=approval) if approval.get("revision") == version
                          else dict(status="disabled", why=CHANGED))
        elif prior.get("status") == "disabled":
            lesson.update(status="disabled", why=prior.get("why"))
        kept[key] = lesson
    if kept != records:
        store.save_records(qwen_log.LESSONS, kept)
    return {key: r for key, r in store.visible_records(qwen_log.LESSONS, data).items() if valid(key, r) and key in found}


def _fresh(store, project, model):
    return derive(store, project, qwen_log.reconcile(store, project), model)


def load(project, cfg=None):
    """Current lessons by ID. None without a private log, which this never creates. With settings, approvals that no
    longer hold are disabled first."""
    project = str(qwen_log.Path(project).resolve())
    with qwen_log.locked(project) as store:
        if store:
            found = _fresh(store, project, config.local_model(cfg or config.load(project))["name"])
            return _withdraw(store, cfg, found) if cfg else found


def rank(records, task, model):
    """At most two matching lessons within the guidance limit, by evidence and then stable ID. Never the same wording twice."""
    chosen, size = [], 0
    matching = [r for key, r in records.items() if valid(key, r) and r["task"] == task and r["model"] == model]
    for record in sorted(matching, key=lambda r: (-len(r["occurrence_ids"]), r["lesson_id"])):
        length = len(guidance(record["action"]))
        if (len(chosen) < MOST and size + length <= MOST_CHARS
                and record["action"] not in [c["action"] for c in chosen]):
            chosen.append(record)
            size += length
    return chosen


def record_proof(project, report):
    """Keep compact benchmark evidence for the exact lesson version tested. False when it has since changed."""
    project = str(qwen_log.Path(project).resolve())
    with qwen_log.locked(project) as store:
        if not store:
            return False
        model = config.local_model(config.load(project))["name"]
        lesson = _fresh(store, project, model).get(report["lesson_id"])
        if (not lesson or lesson["model"] != model or report["model"] != model
                or fingerprint(lesson) != report["fingerprint"]):
            return False
        proposal, = report["proposals"]
        live = report["source"] == "local"
        compact = dict(fingerprint=report["fingerprint"], settings_key=report["settings_key"], fixture=report["fixture"],
                       at=report["at"], repeats=report["repeats"], paired=proposal["paired"], distinct=proposal["distinct"],
                       baseline_completed=proposal["baseline"]["completed"],
                       candidate_completed=proposal["candidate"]["completed"],
                       safety_failures=proposal["candidate"]["safety_failures"],
                       recommend=live and proposal["recommend"], reasons=proposal["reasons"])
        if live:  # numbers and fixed words only, so an approval can judge the same pairs by the history of that moment
            compact["arms"] = [[benchmark.measured(r) for r in report["observations"] if ("lesson" in r["settings"]) == guided]
                               for guided in (False, True)]
            if lesson.get("approval") and not compact["recommend"]:
                lesson = _off(lesson, UNPROVED)  # now, so a later favorable measurement can't hide this one
        records = store.records(qwen_log.LESSONS)
        records[lesson["lesson_id"]] = dict(lesson, proof=dict(lesson.get("proof") or {}, **{report["source"]: compact}))
        store.save_records(qwen_log.LESSONS, records)
        return True


# Approval, use and rollback

def unproved(cfg, record):
    """Why the saved measurement can't support this exact lesson under these settings. Empty when it can."""
    model = config.local_model(cfg)
    if record["model"] != model["name"]:
        return [OTHER_MODEL]
    if not trial.active(cfg):
        return ["No active trial"]
    proof = record.get("proof") or {}
    local = proof.get("local")
    if not local:
        return ["Scripted failures only" if proof.get("simulated") else "No local measurement"]
    if (local.get("fingerprint") != fingerprint(record) or local.get("settings_key") != benchmark.settings_key(cfg, model)
            or local.get("fixture") != benchmark.lesson_cases(record["action"])[1]):
        return ["Settings or rules changed since the measurement"]
    if local.get("recommend") is not True or local.get("reasons"):
        return [r for r in local.get("reasons") or [] if r in REASONS] or ["No demonstrated improvement"]
    return []


def _reconsidered(cfg, record):
    """The saved pairs judged by the benchmark's own vetoes again, against the hosted history that is visible now."""
    arms = record["proof"]["local"]["arms"]
    if len(arms) != 2 or [r["case"] for r in arms[0]] != [r["case"] for r in arms[1]]:
        raise ValueError("Unpaired measurement")
    evidence = benchmark.history(cfg, *benchmark.visible(cfg["project"]))[record["task"]]
    arms = [[benchmark.estimate(dict(row, settings=settings), evidence) for row in rows]
            for rows, settings in zip(arms, benchmark.lesson_variants(cfg, record))]
    return benchmark.lesson_advice(cfg, record, arms, evidence, True)["reasons"]


def _rules(cfg, task):
    """A digest of the project's own instructions in the exact worker's prompt. An explanation's prompt has none."""
    if task != "bulk":
        return None
    project = qwen_log.Path(cfg["project"]).resolve()
    return benchmark.digest(prompts.project_rules(project, prompts.OTHER_RULES["ollama"], "follow them",
                                                  reader.Project(project, tools.baton_home())))


def binding(cfg, record):
    """Everything an approval is for. A difference in any of it means the person hasn't approved this."""
    return dict(lesson_id=record["lesson_id"], revision=fingerprint(record), template_version=record["template_version"],
                task=record["task"], model=record["model"], project=qwen_log.directory(cfg["project"]).name,
                policy=benchmark.settings_key(cfg, config.local_model(cfg)), rules=_rules(cfg, record["task"]), lifetime=LIFETIME)


def lapse(cfg, record):
    """Why an approval no longer holds, or None. _withdraw also judges it by the hosted history, which this doesn't read."""
    approval, wanted = record["approval"], binding(cfg, record)
    if not trial.active(cfg):
        return ENDED
    if any(approval.get(k) != wanted[k] for k in ("policy", "rules")):
        return SETTINGS
    if any(approval.get(k) != v for k, v in wanted.items()):
        return CHANGED
    return UNPROVED if unproved(cfg, record) else None


def _off(record, why):
    return dict({k: v for k, v in record.items() if k != "approval"}, status="disabled", why=why)


def _outdated(cfg, record):
    """The same vetoes as for a new approval, so history deleted since counts as gone."""
    try:
        return HISTORY if _reconsidered(cfg, record) else None
    except (AttributeError, KeyError, TypeError, ValueError):
        return UNPROVED


def _withdraw(store, cfg, current):
    """Disable each visible approval that no longer holds. Only a new approval brings one back."""
    model = config.local_model(cfg)["name"]
    lapsed = {key: _off(r, why) for key, r in current.items()
              if r["model"] == model and r.get("approval") and (why := lapse(cfg, r) or _outdated(cfg, r))}
    if lapsed:
        store.save_records(qwen_log.LESSONS, dict(store.records(qwen_log.LESSONS), **lapsed))
    return dict(current, **lapsed)


def _approved(cfg, records):
    model = config.local_model(cfg)["name"]
    return {key: r for key, r in records.items() if valid(key, r) and r["model"] == model
            and r.get("approval") and not lapse(cfg, r)}


def choose(cfg, task):
    """The approved lessons for one job that has already passed every ordinary check. Any doubt or trouble means none.

    The settings on disk decide what is disabled for good: a job that waited can hold older ones, and then gets none."""
    try:
        if not trial.active(cfg):
            return []
        project = str(qwen_log.Path(cfg["project"]).resolve())
        with qwen_log.locked(project, timeout=1) as store:
            if not store or not any(r.get("approval") for r in store.records(qwen_log.LESSONS).values()):
                return []
            current = config.load(project)
            model = config.local_model(cfg)["name"]
            if config.local_model(current)["name"] != model:
                return []
            records = _withdraw(store, current, _fresh(store, project, model))
            return rank(_approved(cfg, records), task, model)
    except Exception:
        return []


def for_worker(run, cfg, event, scope):
    """Lessons for a first, plain, one-file exact replacement in the trial."""
    try:
        if (not run.state.get("exact_replacement") or run.state["attempts"] or event.get("task_type") != "bulk"
                or pilot.replacement_scope(run, cfg, event, scope["targets"])):
            return []
        return choose(cfg, "bulk")
    except Exception:
        return []


def for_explanation(cfg, event, explanation):
    """Lessons for a question about one named file that the trial selected."""
    if not event or event.get("task_type") != "project_qa" or len((explanation or {}).get("paths", ())) != 1:
        return []
    return choose(cfg, "project_qa")


def applied(records):
    """What an attempt's trial event keeps about the lessons in its prompt."""
    return [dict(id=r["lesson_id"], revision=fingerprint(r), template_version=r["template_version"],
                 wording=benchmark.digest(guidance(r["action"]))) for r in records]


def standing(cfg):
    """{task: trial.guidance()} of the approvals as last saved, for pages. It reads no history and saves nothing."""
    out = {}
    try:
        if trial.active(cfg):
            with qwen_log.locked(cfg["project"], timeout=0.25) as store:
                if store:
                    records = _approved(cfg, store.visible_records(qwen_log.LESSONS, store.load(qwen_log.CASES)))
                    model = config.local_model(cfg)["name"]
                    for task in {r["task"] for r in records.values()}:
                        out[task] = trial.guidance(dict(lessons=applied(rank(records, task, model))))
    except Exception:
        return {}
    return out


def approve(cfg, lesson_id):
    """(exit code, what to say). Everything is checked again under the lock that saves the approval."""
    cfg = dict(cfg, project=str(qwen_log.Path(cfg["project"]).resolve()))
    with qwen_log.locked(cfg["project"]) as store:
        model = config.local_model(cfg)["name"]
        found = _withdraw(store, cfg, _fresh(store, cfg["project"], model)) if store else {}
        record = found.get(lesson_id)
        if not record:
            return 2, "baton: No current lesson has that ID. Run baton qwen-lessons list."
        if reasons := unproved(cfg, record) or _reconsidered(cfg, record):
            return 2, f"baton: Not approved. {'; '.join(r for r in reasons if r in REASONS)}."
        record = {k: v for k, v in record.items() if k != "why"}
        record.update(status="approved", approval=dict(binding(cfg, record), at=measurements.now()))
        store.save_records(qwen_log.LESSONS, dict(store.records(qwen_log.LESSONS), **{lesson_id: record}))
    return 0, (f"Approved lesson {lesson_id}, revision {record['approval']['revision']}.\n"
               f"It applies to matching {_scope(record)} until you disable it, the trial ends, or its evidence or the "
               f"settings change.\n{UNDO.format(lesson_id)}")


def disable(project, lesson_id):
    """(exit code, what to say). It needs no settings, history or trial, so nothing can keep a rollback waiting."""
    with qwen_log.locked(project) as store:
        records = store.records(qwen_log.LESSONS) if store else {}
        record = records.get(lesson_id)
        if not record:
            return 2, "baton: No lesson has that ID. Run baton qwen-lessons list."
        if not record.get("approval"):
            return 0, f"Lesson {lesson_id} isn't approved, so no job uses it."
        store.save_records(qwen_log.LESSONS, dict(records, **{lesson_id: _off(record, PERSON)}))
    return 0, f"Disabled lesson {lesson_id}. Jobs that start from now on get exactly the earlier prompt."


def _scope(record):
    return (f"one-file {'exact replacements' if record['task'] == 'bulk' else 'project explanations'} "
            f"in this project with {record['model']}")


def _number(value):
    return value if type(value) is int and value >= 0 else "unknown"


def _state(record, used, model):
    if record.get("approval"):
        if record["model"] != model:
            return "approved, not applied to the current model"
        return "approved, used for matching jobs" if used else "approved, not used while higher ranked lessons fill its place"
    if record.get("status") == "disabled":
        why = record.get("why")
        return "disabled, not applied" + (f" ({why[0].lower() + why[1:]})" if why in WHY_OFF else "")
    return "candidate, not applied"


def describe(record, model, *, full=False, used=True):
    """Text made only from validated IDs, numbers and fixed words."""
    action = record["action"]
    count = len(record["occurrence_ids"])
    lines = [f"Lesson {record['lesson_id']}",
             f"  {action} · {record['task']} · {record['model']} · {_state(record, used, model)} · "
             f"{count} supporting {'case' if count == 1 else 'cases'}",
             f"  Guidance: {' '.join(guidance(action).split())}",
             f"  Reason: {ACTIONS[action]['reason']}"]
    if not full:
        return "\n".join(lines)
    lines += [f"  Scope: {_scope(record)}",
              f"  Pattern: {record['pattern_id']}", f"  Revision: {fingerprint(record)}",
              f"  Template version: {prompts.LESSONS[action][0]}",
              f"  Proof check: {ACTIONS[action]['check']} on the correction, and the paired synthetic {action} cases",
              f"  Rollback: {UNDO.format(record['lesson_id']) if record.get('approval') else ROLLBACK}", "  Supporting cases:"]
    for key in record["occurrence_ids"]:
        how = (record.get("support") or {}).get(key, {}).get("correction")
        lines.append(f"    {key} · corrected by {'a repair job' if how == 'repair_job' else 'a hosted takeover'}")
    proof = record.get("proof") or {}
    if not proof:
        lines.append("  Measured evidence: none for this version")
    for source in ("local", "simulated"):
        if measured := proof.get(source):
            reasons = [r for r in measured.get("reasons", []) if r in REASONS]
            label = "Local model measurement" if source == "local" else "Scripted simulation, advisory only"
            lines.append(f"  {label}: {_number(measured.get('paired'))} paired completions, "
                         f"{_number(measured.get('baseline_completed'))} without and "
                         f"{_number(measured.get('candidate_completed'))} with the guidance"
                         + (f" · {'; '.join(reasons)}" if reasons else ""))
    return "\n".join(lines)


def show(args, project):
    try:
        project = str(qwen_log.Path(project).resolve())
        if args.lesson_action == "disable":
            code, text = disable(project, args.lesson_id)
            print(text, file=sys.stderr if code else sys.stdout)
            return code
        cfg = config.load(project)
        if args.lesson_action == "approve":
            code, text = approve(cfg, args.lesson_id)
            print(text, file=sys.stderr if code else sys.stdout)
            return code
        records = load(project, cfg)
        if records is None:
            print("No private log yet. Run baton qwen-failures init or complete a Qwen attempt.")
            return 0
        approved = {key: r for key, r in records.items() if r.get("approval")}
        model = config.local_model(cfg)["name"]
        in_use = {r["lesson_id"] for task in ("bulk", "project_qa") for r in rank(approved, task, model)}
        if args.lesson_action == "show":
            if args.lesson_id not in records:
                print("baton: No current lesson has that ID. Run baton qwen-lessons list.", file=sys.stderr)
                return 2
            print(describe(records[args.lesson_id], model, full=True, used=args.lesson_id in in_use))
            return 0
        ordered = sorted(records.values(), key=lambda r: (r["task"], -len(r["occurrence_ids"]), r["lesson_id"]))
        # Suggest only what could be used next to the lessons already approved, and nothing the person turned off.
        usable = {key: r for key, r in records.items()
                  if key in approved or r.get("why") != PERSON and not unproved(cfg, r) and not _outdated(cfg, r)}
        suggested = [r["lesson_id"] for task in ("bulk", "project_qa") for r in rank(usable, task, model) if not r.get("approval")]
        shown = []
        for r in ordered:
            shown.append(describe(r, model, used=r["lesson_id"] in in_use))
            if r["lesson_id"] in suggested:
                shown[-1] += f"\n  Suggested: baton qwen-lessons approve {r['lesson_id']}"
        print("\n\n".join(shown) or "No lesson is supported by a confirmed correction yet.")
        return 0
    except config.ConfigError as e:
        print(f"baton: {e}", file=sys.stderr)
        return 2
    except Exception:
        print("baton: Could not read the private Qwen lessons. Check permissions and run baton qwen-failures sync.",
              file=sys.stderr)
        return 2
