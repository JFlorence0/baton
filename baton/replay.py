"""How many past jobs the Qwen trial would have taken, for `baton trial-replay`.

It only reads the saved jobs and the projects' settings. It starts no model, changes nothing in ~/.baton or a project,
and runs before baton tidies the permissions in ~/.baton.
Jobs of deleted chats are counted, but nothing about them is shown."""
from collections import Counter

from . import config, runs, trial

# Matches qwen_trial in the README's SoKal opt-in example.
EXAMPLE = {
    "starts_at": "2026-12-31T00:00:00Z",
    "writing_paths": ["backend/content/blog/", "docs/"],
    "frontend_paths": ["web/src/webcal/"],
    "bulk_paths": ["backend/content/blog/", "docs/", "web/src/webcal/"],
    "code_paths": ["web/src/webcal/"],
}


def shipped():
    return config.load(config.BATON_DIR / "baton")  # a folder without a .baton.json: the example's settings


def read_settings(path):
    """Trial settings from a file: the object itself, or a whole .baton.json with qwen_trial in it."""
    data = config._read(path)
    settings = data.get("qwen_trial", data)
    if settings is None:
        raise config.ConfigError(f"{path} has no trial settings: its 'qwen_trial' is null")
    config.validate_trial(dict(shipped(), qwen_trial=settings))
    return settings


def config_for(project, given):
    """(The project's settings with a trial in them, whether that trial is its own)."""
    try:
        cfg = config.load(project)
    except (config.ConfigError, OSError):  # moved, unreadable or broken since: its jobs still count
        cfg = shipped()
    own = not given and bool(cfg["qwen_trial"])
    return dict(cfg, qwen_trial=given or cfg["qwen_trial"] or EXAMPLE), own


def count(settings=None):
    """Put every saved job through the trial's own eligibility check. settings replaces every project's."""
    return _count(runs.all_runs(), settings, {})


def _count(visible, settings, cfgs):
    routes, reasons, types = {}, Counter(), Counter()
    allowed, gone, total = [], 0, 0
    for run in visible:
        s = run.state
        if runs.gone(s):
            gone += 1
            continue
        total += 1
        if s["project"] not in cfgs:
            cfgs[s["project"]] = config_for(s["project"], settings)
        scope, reason = trial.worker_scope(cfgs[s["project"]][0], s)
        route = routes.setdefault(s["route"], dict(total=0, allowed=0, reasons=Counter()))
        route["total"] += 1
        if scope:
            route["allowed"] += 1
            types[scope["task_type"]] += 1
            allowed.append(dict(id=run.id, project=s["project"], route=s["route"], type=scope["task_type"],
                                targets=scope["targets"], task=" ".join(s["task"].split())))
        else:
            route["reasons"][reason] += 1
            reasons[reason] += 1
    return dict(total=total, gone=gone, allowed=allowed, types=types, reasons=reasons, routes=routes,
                own=sum(own for _, own in cfgs.values()), projects=len(cfgs), given=bool(settings))


def preview(project, visible):
    """Replay only the app-selected project's visible history, even if visible contains other projects."""
    cfg, own = config_for(project, None)
    found = _count((r for r in visible if r.state["project"] == project), None, {project: (cfg, own)})
    return dict(project=project, example=not own, total=found["total"],
                jobs=[dict(id=j["id"], task=j["task"][:trial.TASK_LIMIT], type=j["type"], targets=j["targets"])
                      for j in reversed(found["allowed"])],
                reasons=[dict(code=reason, count=n, label=trial.EXCLUSION_REASONS[reason])
                         for reason, n in found["reasons"].most_common()])


def view(found, listed=False):
    n, total = len(found["allowed"]), found["total"]
    lines = [f"{n} of {total} past job{'' if total == 1 else 's'} would qualify for the Qwen trial."]
    if found["gone"]:
        lines.append(f"{found['gone']} more from deleted chats {'was' if found['gone'] == 1 else 'were'} left out.")
    if found["given"]:
        lines.append("Settings: the file you gave, for every project.")
    else:
        lines.append(f"Settings: the SoKal example, except for {found['own']} of {found['projects']} projects with their own.")
    if found["types"]:
        lines += ["", "By type"] + [f"  {kind:<16}{k:>5}" for kind, k in found["types"].most_common()]
    if found["reasons"]:
        lines += ["", "Why the others wouldn't"]
        lines += [f"  {reason:<16}{k:>5}  {trial.EXCLUSION_REASONS[reason]}" for reason, k in found["reasons"].most_common()]
    if found["routes"]:
        lines += ["", "By route"]
        for name, r in sorted(found["routes"].items(), key=lambda item: -item[1]["total"]):
            why = ", ".join(f"{reason} {k}" for reason, k in r["reasons"].most_common())
            lines.append(f"  {name:<12}{r['allowed']:>4} of {r['total']:<5}" + (f" not: {why}" if why else ""))
    if listed:
        lines += ["", "Jobs that would qualify"]
        for job in found["allowed"]:
            task = job["task"] if len(job["task"]) <= trial.TASK_LIMIT else job["task"][:trial.TASK_LIMIT - 1] + "…"
            lines += [f"  {job['id']}  {job['type']}  {job['route']}  {job['project']}",
                      f"    {task}", f"    files: {', '.join(job['targets'])}"]
    return "\n".join(line.rstrip() for line in lines)


def show(path=None, listed=False):
    print(view(count(read_settings(path) if path else None), listed))
    return 0
