"""Auto, Prefer Qwen and Fastest, with an optional local wait limit.

A preference only picks between choices that are already permitted. Refusals, eligibility, sensitive work,
provider switches, limits and the one local attempt stay where they are, and are applied first.

A job carries its preference as one flag, so a held job, a queued step, a repair and a restart keep it. The
limit itself is spent in local_queue.py.
"""
import json
import math
import time

from . import config, jobs, local_queue, runs, tools, trial

MODES = ("auto", "prefer_qwen", "fastest")
NAMES = {"auto": "Auto", "prefer_qwen": "Prefer Qwen", "fastest": "Fastest"}
FLAG = "--routing-policy="
RECENT = 30 * 24 * 3600  # older service times say little about this computer today


def validate(raw):
    """The saved form of what the page or the command line asked for. Raises ValueError."""
    if raw is None:
        return {"version": 1, "mode": "auto"}
    if (not isinstance(raw, dict) or set(raw) - {"version", "mode", "local_limit_seconds"}
            or raw.get("version", 1) != 1 or raw.get("mode") not in MODES):
        raise ValueError("Choose Auto, Prefer Qwen or Fastest.")
    policy = {"version": 1, "mode": raw["mode"]}
    limit = raw.get("local_limit_seconds")
    if limit is not None:
        if type(limit) is not int or not 60 <= limit <= 3600 or limit % 60:
            raise ValueError("The local wait limit is a whole number of minutes, from 1 to 60.")
        policy["local_limit_seconds"] = limit
    return policy


def flags(policy):
    """Nothing for Auto with no limit, so such a request stays exactly as it was."""
    if not policy or policy.get("mode", "auto") == "auto" and not policy.get("local_limit_seconds"):
        return []
    return [FLAG + json.dumps(validate(policy), sort_keys=True, separators=(",", ":"))]


def decode(value):
    if len(value) > 200:
        raise ValueError("Invalid routing policy.")
    return validate(json.loads(value))


def _queue():
    with local_queue.locked("ollama") as rows:
        return [row for row in rows if local_queue.live(row)]


def _saved_chats(project):
    for path in (runs.home() / "chats").glob("*.json"):
        try:
            chat = json.loads(path.read_text())
            if chat["project"] == project and not chat.get("deleted") and not chat.get("cleared"):
                yield chat
        except (OSError, ValueError, KeyError, TypeError):
            continue


def comparisons(cfg):
    """The scorecard's comparable journeys for this project."""
    from . import watch  # which reads progress.py, which reads this
    from .chats import hosted_history

    report = trial.Report(cfg, compare=True)
    for chat in _saved_chats(cfg["project"]):
        report.chat(chat)
        hosted_history(chat, report)
    report.jobs(watch.countable(cfg["project"], runs.all_runs()))
    return report.comparison.results()["rows"]


def service_times(project, work):
    """Recent local attempt lengths of the same kind of work: see local_queue.Request."""
    if work.startswith("chat|"):
        records = [m for chat in _saved_chats(project) for m in chat.get("messages", ())]
    else:
        records = [r.state for r in runs.all_runs() if r.state["project"] == project and not runs.gone(r.state)]
    out, since = [], time.time() - RECENT
    for record in records:
        if local_queue.local(record).get("work") != work:
            continue
        for attempt in record.get("attempts", ()):
            span = attempt.get("timing") or {}
            if (attempt.get("tool") == "ollama" and attempt.get("outcome") and "ended" in span
                    and span.get("started", 0) >= since and span["ended"] >= span["started"]):
                out.append(span["ended"] - span["started"])
    return sorted(out)


def _ahead(row):
    """(project, the saved record) for a queue entry, or None when it can't be read."""
    try:
        kind, _, rest = row["id"].partition(":")
        if kind == "run":
            state = runs.Run(runs.home() / "runs" / rest).state
            return state["project"], state
        chat_id, turn = rest.split(":", 1)
        chat = json.loads((runs.home() / "chats" / f"{chat_id}.json").read_text())
        return chat["project"], next(m for m in chat["messages"] if m["id"] == turn)
    except (OSError, ValueError, KeyError, TypeError, StopIteration):
        return None


def _remaining(rows):
    """[(recent service times, seconds already spent)] for each of these queue entries, each judged by its own
    kind of work. None when any of them can't be told."""
    out = []
    for i, row in enumerate(rows):
        found = _ahead(row)
        if not found:
            return None
        project, record = found
        info = local_queue.local(record)
        samples = service_times(project, info["work"]) if info.get("work") else []
        if len(samples) < trial.COMPARE_LEAST:
            return None
        spent = 0
        if i == 0 and info.get("started") is not None and row.get("runner") and jobs.alive(row["runner"]):
            spent = max(0, time.time() - info["started"])
        if spent > samples[-1]:
            return None  # longer than anything seen: there's no telling when it ends
        out.append((samples, spent))
    return out


def start_range(identity):
    """(earliest, latest) seconds until this queued request may start, or None. Only with a known queue and
    at least 10 recent comparable service times for everything ahead of it."""
    rows = _queue()
    position = next((i for i, row in enumerate(rows) if row["id"] == identity), None)
    ahead = _remaining(rows[:position]) if position else None
    if ahead is None:
        return None
    return (sum(max(0, samples[len(samples) // 4] - spent) for samples, spent in ahead),
            sum(max(0, samples[math.ceil(.9 * len(samples)) - 1] - spent) for samples, spent in ahead))


def faster(cfg, *, task, route, files, handling, model, hosted_plan, window=None):
    """("local" or "hosted", why), or (None, why) without enough comparable evidence. hosted_plan is the model
    and effort that would be dispatched: another hosted model's times say nothing about it."""
    # Worker rows name the model and effort. Chat rows also include the provider.
    worker = f"{model} default"
    chat = f"ollama:{worker}"
    current = config.local_plan(cfg)
    rows = [r for r in comparisons(cfg)
            if (r["type"], r["route"], r["files"], r["handling"]) == (task, route, files, handling)
            and (handling != "trial" or r["window"] == window) and r["hosted_plan"] == hosted_plan
            and chat == current and r["model"] in (worker, chat)
            and min(r["time"]["n"], r["hosted_time"]["n"]) >= trial.COMPARE_LEAST]
    if not rows:
        return None, f"there aren't yet {trial.COMPARE_LEAST} comparable finished results for both Qwen and a hosted model"
    row = max(rows, key=lambda r: r["time"]["n"])
    local = row["time"]["median"] * row["attempts"] / row["finished"]  # unfinished work makes a result take longer
    ahead = _remaining(_queue())
    if ahead is None:
        return None, "Qwen is busy and how long that will take isn't known"
    local += sum(max(0, samples[len(samples) // 2] - spent) for samples, spent in ahead)
    hosted = row["hosted_time"]["median"]
    figures = f"Qwen takes about {round(local)} s to a usable result, hosted about {round(hosted)} s"
    return ("local" if local < hosted else "hosted"), figures


def _local_problem(plan, want, cfg):
    from . import engine

    if not plan:
        return "this route has no Qwen choice"
    return engine.unfit(plan, want)


def _trial_window(cfg):
    return trial._utc(config.trial_window(cfg["qwen_trial"])[0])


def kept_hosted(cfg, project, choice, plan_text="", part=False):
    """for_job's note when Fastest keeps this trial job hosted even if the sorter clears it, from whichever hosted slot it
    starts. None when Qwen could still get it. Looked at before the sorter is paid for that answer."""
    from . import engine

    if choice["routing_policy"]["mode"] != "fastest":
        return None
    want = {"exact_replacement": choice.get("exact_replacement"), "sensitive": choice["sensitive"]}
    route, notes = cfg["routes"][choice["route"]], []
    for key in config.hosted_slots(cfg, route):
        if engine.unfit(config.plan(route[key], cfg), want):
            continue  # it can't start there
        _, note = for_job(cfg, project, dict(choice, sorter_sensitive=False), want, key, plan_text, part)
        if not note or not note["skip_local"]:
            return None
        notes.append(note)
    return notes[0] if notes else None


def for_job(cfg, project, choice, want, key, plan_text="", part=False):
    """(the route slot to start on, what to note about the preference or None). key is Auto's slot.
    The note is {"note": text, "skip_local": bool}. skip_local keeps an eligible trial job hosted."""
    from . import engine

    if choice.get("kept_hosted"):
        return key, choice["kept_hosted"]  # settled before the sorter was asked, so without its answer
    mode = (choice.get("routing_policy") or {}).get("mode", "auto")
    if mode == "auto":
        return key, None
    name = NAMES[mode]
    route = cfg["routes"][choice["route"]]
    plans = {slot: config.plan(route.get(slot), cfg) for slot in ("first", "backup", "third")}
    state = dict(want, project=str(project), task=choice["task"], route=choice["route"],
                 touches=choice.get("touches", []), sensitive=choice.get("sensitive"), plan_text=plan_text,
                 part_of_plan=part)
    if "sensitive" in choice:
        state["sorter_sensitive"] = choice.get("sorter_sensitive")

    def noted(text, skip=False, slot=key):
        return slot, {"note": text, "skip_local": skip}

    if trial.active(cfg):
        # The trial alone decides whether Qwen may try: a preference can't enroll a job or widen its paths.
        scope, excluded = trial.worker_scope(cfg, state)
        local = config.plan(config.local_plan(cfg), cfg)
        why = (trial.EXCLUSION_REASONS.get(excluded, excluded) if not scope else engine.unfit(local, want))
        if why:
            return noted(f"{name} couldn't use Qwen: {why}") if mode == "prefer_qwen" else (key, None)
        if mode == "prefer_qwen":
            return noted("Qwen goes first, as you preferred")
        if engine.unfit(plans[key], want):
            return noted("Fastest kept Qwen first, because no hosted choice is available now")
        best, why = faster(cfg, task=scope["task_type"], route=choice["route"], files=len(scope["targets"]),
                           handling="trial", model=local["model"], window=_trial_window(cfg),
                           hosted_plan=trial._model(plans[key]))
        if best == "local":
            return noted(f"Fastest chose Qwen: {why}")
        return noted(f"Fastest chose the hosted model: {why}", True)

    local = next((slot for slot, p in plans.items() if p and p["tool"] == "ollama"), None)
    problem = _local_problem(plans.get(local), want, cfg)
    if not problem and choice.get("sensitive") and plans[key]["tool"] != "ollama":
        problem = "a sensitive task keeps the route's usual choice"
    if problem:
        return noted(f"{name} couldn't use Qwen: {problem}") if mode == "prefer_qwen" else (key, None)
    if mode == "prefer_qwen":
        return noted("Qwen goes first, as you preferred", slot=local)
    hosted = key if plans[key]["tool"] != "ollama" else next(
        (slot for slot, p in plans.items() if p and p["tool"] != "ollama" and not engine.unfit(p, want)), None)
    if not hosted or engine.unfit(plans[hosted], want):
        return noted("Fastest kept Auto's choice, because no hosted choice is available now")
    scope = trial._job_scope(cfg, state, ordinary=True)
    best, why = faster(cfg, task=scope["task_type"] if scope else choice["route"], route=choice["route"],
                       files=len(scope["targets"]) if scope else 0, handling="ordinary", model=plans[local]["model"],
                       hosted_plan=trial._model(plans[hosted]))
    if best == "local":
        return noted(f"Fastest chose Qwen: {why}", slot=local)
    slot, note = noted(f"Fastest chose the hosted model: {why}", slot=hosted)
    if plans[key]["tool"] == "ollama":
        note["passed_over"] = key  # never tried, so it's still there if the hosted plan runs out
    return slot, note


def for_chat(cfg, chat, turn, task, excluded):
    """What a chat turn's preference changes, given Auto's local task (or None) and, in a trial, why it has
    none. Returns {} or any of "note", "slot" (the chat choice to ask first) and "hosted" (skip Qwen)."""
    from .chats import chat_choice, history_question, scoped_sensitive
    from . import router

    mode = (turn.get("routing_policy") or {}).get("mode", "auto")
    if mode == "auto":
        return {}
    active = trial.active(cfg)
    slots = {slot: config.plan(cfg["chat"][slot], cfg) for slot in ("first", "backup")}
    slot = None if active else next((s for s, p in slots.items() if p["tool"] == "ollama"), None)
    explanation = turn.get("explanation")
    sensitive = (explanation and scoped_sensitive(explanation, cfg)
                 or cfg["sensitive_words"] and router.sensitive_words(turn.get("text", ""), cfg))
    local = None
    if task:
        local = config.plan(cfg["simple_chat"] if task == "simple_chat" else config.local_plan(cfg), cfg)
    elif slot and not sensitive:
        local = slots[slot]
    problem = None
    if not local:
        problem = excluded or ("this needs the hosted chat" if sensitive else "this chat has no permitted Qwen choice")
    elif missing := tools.missing("ollama"):
        problem = missing
    if problem:
        return {"note": f"Prefer Qwen couldn't be used: {problem}."} if mode == "prefer_qwen" else {}
    chosen = {} if task else {"slot": slot}
    if mode == "prefer_qwen":
        return chosen
    # The hosted slot that would answer: one that's switched on, isn't cooling down and can actually run.
    hosted = next((p for s, p in slots.items() if p["tool"] != "ollama" and not tools.disabled(p["tool"])
                   and not (s == "first" and chat["first_back"] > time.time()) and not tools.missing(p["tool"])), None)
    if not hosted:
        return dict(chosen, note="Fastest kept Qwen, because no hosted chat model is available now.")
    kind = (turn.get("qwen_trial") or {}).get("task_type") or (task if active else history_question(chat, turn))
    best, why = faster(cfg, task=kind or "ordinary_chat", route="chat", files=0,
                       handling="trial" if active else "ordinary", model=local["model"],
                       window=_trial_window(cfg) if active else None, hosted_plan=trial._model(hosted))
    if best == "local":
        return dict(chosen, note=f"Fastest chose Qwen: {why}.")
    return {"hosted": True, "note": f"Fastest chose the hosted chat: {why}."}
