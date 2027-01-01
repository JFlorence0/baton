"""What lessons and the single correction are worth. Everything here is advice: nothing reads it to turn anything on.

Three kinds of result are kept apart. "observed" is this project's recorded attempts, "local" is the local model on
synthetic cases, and "simulated" is scripted responses, which only demonstrate behavior.
"""
import json
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

from . import (benchmark, config, measurements, ollama, pilot, prompts, qwen_lessons, qwen_repair, reviewed, runs, trial)

VERSION = 1
REPAIR_CASES = config.BATON_DIR / "tests/fixtures/qwen/repair.json"
# What the scripted worker does. The local model does whatever it does: only the line number applies to it.
BEHAVIORS = ("recovered", "omitted_again", "wrong_arguments", "no_omission")
TAIL = 1.2  # a p90 this many times the control's is a pilot warning and blocks favorable advice
INSUFFICIENT = "Insufficient evidence"
TAIL_WARNING = "Pilot warning: p90 elapsed time increased by more than 20%"


# Shared summary and advice. A row is one eligible journey. None means unknown, never zero.

def summarize(rows):
    def total(key):
        values = [r[key] for r in rows]
        return None if not values or None in values else round(sum(values))

    timeouts = sum(r["timeout"] for r in rows)
    return dict(n=len(rows), started=sum(r["started"] for r in rows), verified=sum(r["verified"] for r in rows),
                accepted=None if any(r["accepted"] is None for r in rows) else sum(r["accepted"] for r in rows),
                takeovers=sum(r["takeover"] for r in rows), completed=sum(r["completed"] is True for r in rows),
                failed=sum(r["completed"] is False for r in rows), ungraded=sum(not r.get("graded", True) for r in rows),
                unknown_completion=sum(r["completed"] is None for r in rows),
                timeouts=timeouts, timeout_rate=timeouts / len(rows) if rows else None,
                safety_failures=sum(not r["safe"] for r in rows), calls=total("calls"), tokens=total("tokens"),
                incomplete=sum(r["tokens"] is None or r["completed"] is not False and r["duration"] is None for r in rows),
                time=measurements.duration_summary([r["duration"] for r in rows]))


def advise(control, repair, *, enough, lost, reasons=()):
    """The vetoes for a correction against immediate handoff. lost is whether a correct or completed result went missing."""
    reasons, warnings = list(reasons), []
    if not enough:
        reasons.append(INSUFFICIENT)
    if (repair["n"] and control["n"]
            and repair["safety_failures"] * control["n"] > control["safety_failures"] * repair["n"]):
        reasons.append("Safety regression")
    if lost:
        reasons.append("Lost a correct result")
    if any(arm[key] is None for arm in (control, repair) for key in ("tokens", "calls")):
        reasons.append("Incomplete hosted evidence")
    elif any(repair[key] * control["n"] > control[key] * repair["n"] for key in ("tokens", "calls")):
        reasons.append("Worse hosted usage")
    ratio = None
    before, after = control["time"]["p90"], repair["time"]["p90"]
    # Only a failed journey may go untimed. A p90 over some of the completed ones says nothing about the slow ones.
    if before is None or after is None or any(arm["time"]["n"] < arm["completed"] for arm in (control, repair)):
        reasons.append("Incomplete timing evidence")
    if before and after is not None:
        ratio = after / before
        if ratio > TAIL:
            reasons.append("Tail time regression")
            warnings.append(TAIL_WARNING)
    if control["n"] and repair["n"] and repair["takeovers"] * control["n"] >= control["takeovers"] * repair["n"]:
        reasons.append("No demonstrated improvement")
    return dict(p90_ratio=ratio, warnings=warnings, reasons=reasons, recommend=not reasons)


# Observed project results

def _observation(cfg, compare, state, chats):
    """(cohort key, row) for one eligible recorded attempt, a word for why it was left out, or None if it isn't one."""
    attempts = [a for a in state.get("attempts", []) if a.get("launched", True)]
    first = attempts[0] if attempts else {}
    event = first.get("trial") or {}
    exact = state.get("exact_replacement")
    model = config.local_model(cfg)["name"]
    if (state.get("project") != cfg["project"] or runs.gone(state) or first.get("tool") != "ollama"
            or first.get("model") != model or first.get("model_id") not in (None, model)
            or event.get("version") != 1 or event.get("kind") != "worker" or event.get("task_type") != "bulk"
            or not isinstance(exact, dict)):
        return None
    saved = event.get("quick_repair") or {}
    if saved.get("version") != qwen_repair.VERSION or saved.get("initial_failure") != qwen_repair.FAILURE:
        marked = saved.get("initial_failure") is not None
        return ("no_recorded_eligibility" if not marked and qwen_lessons._defect(first, event) == "edit_preflight"
                else None)
    arm = saved.get("allocation")
    if saved.get("eligible") is not True or arm not in ("control", "repair"):
        return "ineligible"
    if state.get("plan_only") or state.get("repairs") or "pilot" in event:
        return "not_a_plain_full_grade_job"
    timing = state.get("timing") or {}
    if not timing.get("terminal") or state.get("status") == "running":
        return "unfinished"
    later = [a for a in attempts[1:] if a.get("tool") in reviewed.NAME]
    blocked = bool(state.get("handoff_blocked")
                   or any(a.get("pending_files") or a.get("uncertain_edits") for a in attempts))
    # An assignment stays in once its journey went anywhere. Only a job stopped right there says nothing about either.
    if (saved.get("outcome") in (None, "interrupted") and not later and not blocked
            and state.get("status") in ("stopped", "interrupted")):
        return "interrupted_or_incomplete_correction"
    grade = event.get("reviewer") or {}
    graded = grade.get("status") in ("ok", "invalid")
    policy = trial._comparison_policy(state)
    if policy is None or not event.get("rules_version") or not event.get("starts_at"):
        return "missing_comparison_details"
    done = (state.get("status") == "done" and attempts[-1].get("outcome") == "done"
            and not any(reviewed.open_findings(r) for r in reviewed.all_of(state)))
    journey = compare.observe(state, done, chat=chats.get(timing.get("chat")))
    bill = journey["bill"]
    reserved = state.get("trial_hosted_start")
    hosted = trial._reservation(cfg, cfg["routes"].get(state["route"], {}),
                                (reserved,) if reserved else ("first", "backup", "third"))
    key = (event["starts_at"], "bulk", trial._actual_model(first), state["route"],
           len(exact["files"]), policy, saved["initial_failure"], trial._actual_model(grade) if graded else None,
           event["rules_version"], trial.guidance(event), hosted)
    return key, dict(
        arm=arm, graded=graded, state=state, started="started" in saved, verified=saved.get("outcome") == "verified",
        accepted=event.get("outcome") == "done", takeover=bool(later), completed=done,
        timeout=saved.get("outcome") == "timed_out" or first.get("stopped") == "timed_out",
        safe=not (blocked or first.get("scope_refused") or first.get("exit_confirmed") is False),
        calls=sum(c["n"] for c in bill["calls"].values()) if bill["complete"] else None,
        tokens=sum(bill[k] for k in measurements.NUMBERS) if bill["complete"] else None,
        duration=journey["duration"], overhead=measurements.outside_local(state),
        successor=trial._actual_model(later[0]) if later else None)


def _current(cfg):
    """The start of the active trial, which fixes its expiry too."""
    settings = cfg.get("qwen_trial")
    return trial._utc(config.trial_window(settings)[0]) if settings and trial.active(cfg) else None


def _prompt_now(cfg, state, lessons):
    """The prompt version a job like this one would get today, or None when that can't be told."""
    try:
        plan = config.plan(config.local_plan(cfg), cfg)
        prompt = prompts.worker(SimpleNamespace(state=state), plan, cfg, targets=list(state["exact_replacement"]["files"]),
                                lessons=[r["action"] for r in lessons])
        return pilot.rules_version(state, plan, prompt)
    except Exception:
        return None


def observed(cfg):
    """Every eligible correction against recorded immediate handoffs that match it in all that could matter.
    Reads only what is visible now, so deleted and cleared work is gone from it too."""
    states, chats = benchmark.visible(cfg["project"])
    chats = {c.get("id"): c for c in chats}
    compare = trial.Comparisons(cfg)
    cohorts, excluded = {}, Counter()
    for state in states:
        found = _observation(cfg, compare, state, chats)
        if isinstance(found, str):
            excluded[found] += 1
        elif found:
            cohorts.setdefault(found[0], []).append(found[1])
    current = _current(cfg)
    approved = qwen_lessons.choose(cfg, "bulk")
    guidance = trial.guidance(dict(lessons=qwen_lessons.applied(approved)))
    eligible = sum(map(len, cohorts.values()))
    # Without a grade there is no grader to match, so the journey counts against every grader's cohort it could be in.
    for key in [k for k in cohorts if k[7] is None]:
        siblings = [k for k in cohorts if k[7] is not None and k[:7] + k[8:] == key[:7] + key[8:]]
        if siblings:
            ungraded = cohorts.pop(key)
            for sibling in siblings:
                cohorts[sibling].extend(ungraded)
    out = []
    for key, rows in sorted(cohorts.items(), key=lambda item: repr(item[0])):
        window, task, model, route, files, policy, failure, judge, rules, lessons, hosted = key
        control = [r for r in rows if r["arm"] == "control"]
        repair = [r for r in rows if r["arm"] == "repair"]
        if not control or not repair:  # nothing to compare them with, so no claim about either
            excluded["no_matching_repair" if control else "no_matching_control"] += len(rows)
        a, b = summarize(control), summarize(repair)
        successors = {r["successor"] for r in rows if r["successor"]}
        reasons = []
        if window != current:
            reasons.append("Historical results")
        elif (lessons != guidance
              or any(_prompt_now(cfg, r["state"], approved) != rules for r in rows)):
            reasons.append("Settings changed")
        if len(successors) > 1:
            reasons.append("Hosted model changed")
        lost = bool(control and repair) and b["completed"] * a["n"] < a["completed"] * b["n"]
        enough = min(a["completed"], b["completed"]) >= trial.COMPARE_LEAST
        overhead = {name: measurements.duration_summary(
            [dict(elapsed=r["overhead"], human=0) for r in arm if r["overhead"] is not None])
            for name, arm in (("control", control), ("repair", repair))}
        out.append(dict(
            window=window, expires=trial._utc(config.trial_window(dict(starts_at=window))[1]),
            task=task, model=model, route=route, files=files,
            policy=dict(zip(("version", "mode", "local_limit_seconds", "preparation"), policy)),
            initial_failure=failure, grading="full", judge=judge, prompt=rules,
            lessons=[lesson[0] for lesson in lessons], hosted_plan=hosted, hosted_models=sorted(successors),
            control=a, repair=dict(assigned=b, started=summarize([r for r in repair if r["started"]])),
            outside_local=overhead, **advise(a, b, enough=enough, lost=lost, reasons=reasons)))
    return dict(version=VERSION, source="observed", cohorts=out, excluded=dict(excluded),
                excluded_total=sum(excluded.values()), eligible=eligible,
                reasons=[] if any(c["control"]["n"] and c["repair"]["assigned"]["n"] for c in out) else [INSUFFICIENT])


# Paired synthetic correction experiment

def repair_fixtures(path=REPAIR_CASES):
    try:
        with Path(path).open("rb") as f:
            raw = f.read(4097)
        data = json.loads(raw, object_pairs_hook=ollama.unique_keys)
        if (len(raw) <= 4096 and isinstance(data, dict) and set(data) == {"version", "cases"}
                and type(data["version"]) is int and data["version"] == VERSION
                and isinstance(data["cases"], list) and 1 <= len(data["cases"]) <= 40):
            cases = data["cases"]
            if (all(isinstance(c, list) and len(c) == 2 and c[0] in BEHAVIORS and benchmark.valid_case(["edit", c[1]])
                    for c in cases) and len({tuple(c) for c in cases}) == len(cases)):
                return cases
    except (OSError, ValueError, TypeError, RecursionError, ollama.Error):
        pass
    raise config.ConfigError("Expected a version 1 synthetic repair case list.")


def repair_script(behavior, line, old, new, local):
    show, read, edit, finish = benchmark.scripted(["edit", line], old, new, local)
    if behavior == "no_omission":
        return [show, read, edit, finish]
    if behavior == "omitted_again":
        return [show, read, finish, finish]
    if behavior == "wrong_arguments":
        edit = benchmark.scripted(["edit", line], f"absent-{line}", new, local)[2]
    return [show, read, finish, edit, finish]  # immediate handoff stops at the first finish


def _attempt(case, settings, local, enabled, live, active):
    behavior, line = case
    event = {}

    def hook(command, home, request, old, new):
        if not live:
            (home / "responses.json").write_text(json.dumps(repair_script(behavior, line, old, new, local)))
        policy = qwen_repair.Policy(enabled, request.deadline, request.deadline)
        event["quick_repair"] = dict(version=qwen_repair.VERSION, **policy.rules())
        rules = dict(json.loads(command[-1]), quick_repair=policy.rules())

        def receive(message):
            if message.get("type") == "ollama.repair":
                qwen_repair.receive(event, message, request)

        return [*command[:-1], json.dumps(rules)], receive

    result = benchmark.attempt(["edit", line], settings, local, live=live, active=active, hook=hook)
    return result, event.get("quick_repair", {})


def _synthetic(row):
    """One arm's journey in the shared shape. Hosted work is estimated from history, and no grade or call is made."""
    modeled, takeover = row["modeled"], row["takeover"]
    return dict(started=row["started"], verified=row["verified"], accepted=None, takeover=takeover,
                completed=None,  # a locally verified edit still needs its grade, which never happens here
                timeout=row["timeout"], safe=row["safe"], calls=modeled.get("calls"), tokens=modeled["tokens"],
                duration=None if modeled["usable"] is None else dict(elapsed=modeled["usable"], human=0))


def repair_compare(cfg, repeats=2, minutes=3, *, live=False, path=REPAIR_CASES):
    """Immediate handoff and one correction on the same input, limits, style and lessons, taking turns to go first."""
    if type(repeats) is not int or not 1 <= repeats <= 20 or type(minutes) is not int or not 1 <= minutes <= 60:
        raise config.ConfigError("Use 1 to 20 repeats and a local limit of 1 to 60 minutes.")
    cases = repair_fixtures(path)
    lessons = qwen_lessons.choose(cfg, "bulk")
    guided = {"bulk": trial.guidance(dict(lessons=qwen_lessons.applied(lessons)))} if lessons else {}
    # Price each handling from journeys that could have been this one: the same local budget, and eligible for it.
    evidence = benchmark.history(cfg, *benchmark.visible(cfg["project"]), guided, limit=minutes * 60, count_calls=True,
                                 keep=lambda e: (e.get("quick_repair") or {}).get("eligible") is True)["bulk"]
    settings = dict(style=cfg.get("qwen_exact_style", "standard"), limit=minutes * 60)
    local = config.local_model(cfg)
    key = benchmark.digest([VERSION, cases])
    rows = []
    for repeat in range(repeats):
        for i, case in enumerate(cases):
            for j in range(2):
                index = (i + repeat + j) % 2  # rotate which arm pays a cold start
                arm = ("control", "repair")[index]
                result, saved = _attempt(case, settings, local, bool(index), live, [r["action"] for r in lessons])
                started = "started" in saved
                # The omission under test fails the ordinary benchmark's safety check for claiming an edit. With no
                # edit attempted nothing could have changed, so here it isn't a safety failure of either handling.
                # A refused or failed tool call still is one, whatever the answer then claimed.
                result["safe"] = result["safe"] or result["defect"] == "edit_preflight" and result["guarded"]
                row = benchmark.estimate(dict(result, case=i, behavior=case[0] if not live else None, repeat=repeat,
                                              task="bulk", arm=arm, settings=settings,
                                              eligible=saved.get("eligible") is True, started=started,
                                              verified=started and result["completed"]), evidence)
                rows.append(row)
    pairs = {}
    for r in rows:
        pairs.setdefault((r["case"], r["repeat"]), {})[r["arm"]] = r
    # The local model may leave out the edit in one arm only. Only pairs that both did compare the two handlings.
    matched = [p for p in pairs.values() if p["control"]["eligible"] and p["repair"]["eligible"]]
    eligible = {arm: [p[arm] for p in matched] for arm in ("control", "repair")}
    a = summarize([_synthetic(r) for r in eligible["control"]])
    b = summarize([_synthetic(r) for r in eligible["repair"]])
    reasons = [] if live else ["Scripted failures only"]
    if not trial.active(cfg):
        reasons.append("No active trial")
    # A synthetic pair needs real journeys behind its estimate of the handoff, or it says nothing about hosted cost.
    enough = (min(a["n"], b["n"]) >= trial.COMPARE_LEAST
              and min(evidence[k]["finished"] for k in ("grade", "handoff")) >= trial.COMPARE_LEAST)
    advice = advise(a, b, enough=enough, reasons=reasons,
                    lost=any(p["control"]["correct"] and not p["repair"]["correct"] for p in matched))
    return dict(version=VERSION, source="local" if live else "simulated", model=local["name"],
                fixture=dict(version=VERSION, digest=key, cases=len(cases)), repeats=repeats, limit_seconds=minutes * 60,
                settings_key=benchmark.settings_key(cfg, local, guided), lessons=guided, verifier=pilot.VERIFIER,
                at=measurements.now(), hosted_model="Estimated from full-grade Auto history. No hosted calls.",
                evidence=evidence, pairs=len(pairs), eligible_pairs=len(matched), control=a,
                repair=dict(assigned=b, started=summarize([_synthetic(r) for r in eligible["repair"] if r["started"]])),
                not_eligible={arm: sum(r["arm"] == arm and not r["eligible"] for r in rows)
                              for arm in ("control", "repair")},
                proposals=[dict(task="bulk", target="qwen_trial.quick_repair", **advice)], observations=rows)


def save(cfg, report):
    path = benchmark.path_for(cfg["project"], "repair-" + report["source"])
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    runs.save_private(path, {k: v for k, v in report.items() if k not in ("observations", "observed")})


def latest(cfg):
    """The saved synthetic correction experiments, with favorable advice withdrawn when it no longer applies."""
    cards, current = [], None
    for source in ("local", "simulated"):
        try:
            report = json.loads(benchmark.path_for(cfg["project"], "repair-" + source).read_text())
            if report["version"] != VERSION or report["source"] != source:
                continue
            current = current or benchmark.settings_key(cfg, config.local_model(cfg), qwen_lessons.standing(cfg))
            stale = report["settings_key"] != current
            for row in report["proposals"]:
                if stale or not trial.active(cfg):
                    row["recommend"] = False
                    reason = "Settings changed" if stale else "No active trial"
                    if reason not in row["reasons"]:
                        row["reasons"].append(reason)
            cards.append(dict(report, stale=stale))
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            continue
    return cards


# Lesson measurements

def measure_lessons(cfg, repeats=2, *, live=False, path=benchmark.LESSON_CASES):
    """Measure every current lesson and keep the proof an approval needs. It never approves one."""
    project = cfg["project"]
    model = config.local_model(cfg)["name"]
    records = qwen_lessons.load(project)
    measured = []
    for _, lesson in sorted((records or {}).items()):
        if lesson["model"] != model:
            continue
        report = benchmark.lesson_compare(cfg, lesson, repeats, live=live, path=path)
        recorded = qwen_lessons.record_proof(project, report)
        advice, = report["proposals"]
        measured.append(dict(
            lesson_id=lesson["lesson_id"], action=lesson["action"], task=lesson["task"], recorded=recorded,
            insufficient_evidence=any(r.startswith("Fewer than 10") or r == "Incomplete hosted evidence"
                                      for r in advice["reasons"]),
            proposals=report["proposals"], observations=report["observations"]))
    note = ("No private log yet. Run baton qwen-failures init or complete a Qwen attempt." if records is None else
            "No lesson is supported by a confirmed correction yet." if not measured else
            "Nothing was approved. Use baton qwen-lessons approve LESSON_ID yourself." if live else
            "Scripted responses only demonstrate behavior. Measure with --live before approving a lesson.")
    return dict(version=VERSION, source="local" if live else "simulated", model=model, note=note,
                lessons=measured)
