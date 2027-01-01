"""`baton show <run>`: the evidence for one run, from what the tools themselves reported. Read-only."""
from . import counting, finding, local_log, local_queue, reviewed
from .balance import numbers_lines
from .config import describe
from .overview import short, status_of
from .runs import GONE, OUTSIDE, gone, plain
from .workers import answer_text


def show(run, cfg):
    s = run.state
    if gone(s):
        return numbers_only(run)
    atts = s["attempts"]
    body, problems = [], []
    for i, a in enumerate(atts):
        reported, wrong = reported_model(a, cfg)
        problems += wrong
        body.append(f"  {a['n']}. {a['plan']:8} asked for {describe(a)}; {reported}")
        detail = f": {a['detail']}" if a.get("detail") else ""
        body.append(f"     session {a.get('session') or 'none'} · {a.get('outcome') or 'unfinished'}{detail}"[:220])
        if a["tool"] == "ollama" and a.get("responses"):
            last = a["responses"][-1]
            body.append(f"     http://{last['host']}:{last['port']}{last['path']} · {len(a['responses'])} completed stream(s)"
                        f" · last stream {last['frames']} frames, done ({last['done_reason']})")
        if record := a.get("local_run"):
            body.append(f"     local model {local_log.figures(record)}")
            if room := local_log.room_words(record):
                body.append(f"     {room}")
            if fell := local_log.fallback_words(record):
                body.append(f"     {fell}")
        why = takeover_reason(atts, i, s)
        if why:
            body.append(f"     {why}")
        body += [f"     MISMATCH: {w}" for w in wrong]
    info = local_queue.local(s)
    if "fell_back" in info and info.get("ended") is not None and "started" not in info:
        fell = local_log.fallback_words(info)
        body.append(f"  local model {info['model']} never started" + (f" · {fell}" if fell else ""))

    hidden = [f"dismissed {s['dismissed']}: not listed under \"Needs you\" (`baton dismiss --undo {s['id']}` "
              "brings it back)"] if s.get("dismissed") else []
    lines = [f"run {s['id']} · {s['route']} · {status_of(run)}",
             "mismatches: none" if not problems else f"MISMATCHES: {len(problems)}, marked below"] + hidden + [
             f"project: {s['project']}",
             "task: " + s["task"].replace("\n", "\n      "),
             f"route: {s['route']}, because {s['reason']}"] + [
             "only planned: it wrote a plan and could change nothing" for _ in range(bool(s.get("plan_only")))] + [
             f"one part of the plan from {s['part_of_plan']}" for _ in range(bool(s.get("part_of_plan")))] + [
             f"picture: {run.picture(name)}" for name in s.get("pictures", [])] + [
             "refusal check: " + n.removeprefix("baton → ") for n in s.get("refusal_check", [])] + area_lines(s) + balance_lines(s) + [
             f"started {s['started']}, last update {s['updated']}",
             "attempts:"] + (body or ["  none"])

    lines += savings_lines(s) + counting.of_run(run, short)
    lines.append(finding.line(run))
    files = run.files_touched()
    lines += ["files touched (from the workers' own events):"] + ([f"  {f}" for f in files] or ["  none"])
    lines.append("test runs (from the workers' own events, oldest first):")
    for t in run.tests():
        result = "NOT RUN" if t.get("blocked") else "FAILED" if t["failed"] else "passed"
        lines.append(f"  {result:8}{plain(t['command']).splitlines()[0][:150]}" + ("  (before any edit)" if t["before_edits"] else "")
                     + (" " + OUTSIDE if t.get("outside") else ""))
    if not run.tests():
        lines.append("  none")
    lines += reviewed.evidence(s)
    for label, items in (("MISSING here, so it couldn't finish", s.get("missing")), ("not run here, for you to run", run.not_run()),
                         ("already failing before the run (not counted)", _all(atts, "already_failing")),
                         ("blocked", _all(atts, "blocked")),
                         ("run yourself", _all(atts, "run_yourself"))):
        if items:
            lines += [f"{label}:"] + [f"  {x}" for x in items]
    if s.get("message"):
        lines.append(f"baton said: {s['message']}")
    final = answer_text(atts[-1]["messages"][-1]) if atts and atts[-1]["messages"] else ""
    lines += ["final answer:"] + ([("  " + row).rstrip() for row in final.splitlines()] or ["  none"])
    lines += [f"handoff note: {run.dir / 'handoff.md'}",
              f"raw log: {run.dir / 'events.jsonl'}  (prompts: attempt-N.prompt.txt, errors: attempt-N.stderr)"]
    return "\n".join(lines)


def numbers_only(run):
    """A run of a deleted chat: what it used and how it ended, with none of its text."""
    s = run.state
    body = [f"  {a['n']}. {a['plan']:8} {a['tool']} {a.get('model_id') or a['model']} {a['effort']} · {a.get('outcome') or 'unfinished'}"
            for a in s["attempts"]]
    return "\n".join([f"run {s['id']} · {s['route']} · {status_of(run)}", GONE, f"project: {s['project']}",
                      f"started {s.get('started') or 'unknown'}, last update {s['updated']}", "attempts:"] + (body or ["  none"])
                     + counting.of_run(run, short) + [finding.line(run)] + reviewed.numbers(s))


def reported_model(a, cfg):
    """What the tool said it ran, and every way that differs from what baton asked for."""
    wrong = []
    if a["tool"] == "claude":
        want = cfg.get("expected_claude_models", {}).get(a["model"]) if a["model"] in cfg["claude_models"] else a["model"]
        got = a.get("model_id")
        if not got:
            return "Claude Code didn't report a model (unconfirmed)", wrong
        if want and not got.startswith(want):
            wrong.append(f"asked for {a['model']}, which should be {want}, but Claude Code reported {got}")
        return f"Claude Code reported {got} (it doesn't report effort)", wrong
    if a["tool"] == "ollama":
        got = a.get("model_id")
        if not got:
            asked = f" ({local_log.thinking_words(a['local_run'])})" if a.get("local_run") else ""
            return f"Ollama didn't report a model (unconfirmed){asked}", wrong
        if got != a["model"]:
            wrong.append(f"asked for {a['model']}, but Ollama reported {got}")
        return f"Ollama reported {got} ({local_log.thinking_words(a.get('local_run'))})", wrong
    if a["tool"] == "grok":
        got = a.get("model_id")
        if not got:
            return "Grok didn't report a model (unconfirmed)", wrong
        if got != a["model"]:
            wrong.append(f"asked for {a['model']}, but Grok reported {got}")
        return f"Grok reported {got} (it doesn't report effort here)", wrong
    got, effort = a.get("model_id"), a.get("confirmed_effort")
    if not got:
        return "Codex's session file didn't name a model (unconfirmed)", wrong
    if got != a["model"]:
        wrong.append(f"asked for {a['model']}, but Codex reported {got}")
    if effort and effort != a["effort"]:
        wrong.append(f"asked for effort {a['effort']}, but Codex reported {effort}")
    return f"Codex reported {got}" + (f", effort {effort}" if effort else ", effort not reported"), wrong


def savings_lines(s):
    if "savings" not in s:
        return ["savings settings: not recorded (this run started before baton had them)"]
    on, off = ([k for k, v in s["savings"].items() if v is is_on] for is_on in (True, False))
    return [f"savings settings: on: {', '.join(on) or 'none'}" + (f"; off: {', '.join(off)}" if off else "")]


def area_lines(s):
    return [f"area: {a['name']}, starting in {', '.join(a['files'] + a['remembered']) or 'nothing (its files are gone)'}"
            for a in s.get("areas", [])]


def balance_lines(s):
    d = s.get("balance")
    if not d:
        return ["balance: not recorded (this run started before baton had balancing)"]
    if d.get("off"):
        return [f"balance: off, because {d['off']}"]
    head = "SHIFTED to the backup" if d.get("shifted") else "stayed on the first choice"
    setting = "usage gap" if d.get("gap_tool") else d["setting"]
    return [f"balance ({setting}): {head}", f"  {d['line']}", "  the numbers behind it, as the tools reported them:"] \
        + numbers_lines(d, "    ")


def takeover_reason(atts, i, s=None):
    a = atts[i]
    if i == 0 and a["plan"] == "third":
        return "started on the third choice: neither the first choice's tool nor the backup's was available"
    if i == 0 and a["plan"] == "backup":
        if ((s or {}).get("balance") or {}).get("shifted"):
            return "started on the backup by balancing (see balance above)"
        return "started on the backup: the first choice's tool wasn't available"
    if i == 0:
        return ""
    before = atts[i - 1]
    if before.get("trial") and a.get("tool") != "ollama":
        return f"handoff: {describe(a)} took over after Qwen’s trial attempt"
    if a["plan"] == before["plan"]:
        if a["tool"] != before["tool"] or a["model"] != before["model"]:
            return f"handoff: the configured model changed from {describe(before)}"
        return ""
    if a["plan"] == "escalate":
        after = "because it gave up" if before.get("outcome") == "not_finished" else "after failed checks"
        return f"moved up from {describe(before)} {after}, starting from the handoff note"
    if before.get("outcome") == "limit":
        return f"handoff: took over from {describe(before)} when its usage limit ran out"
    if before.get("outcome") == "cant_see":
        return f"handoff: took over from {describe(before)}, which couldn't see the pictures"
    if before.get("outcome") == "too_many_requests":
        return f"handoff: took over from {describe(before)} when it still said too many requests after waiting (not a used-up plan)"
    return f"handoff: took over from {describe(before)} with `baton continue --switch`"


def _all(atts, key):
    return list(dict.fromkeys(x for a in atts for x in a.get(key, [])))
