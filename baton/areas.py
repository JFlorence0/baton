"""Areas: a small map of the project, so a worker starts in the right files instead of searching for them.

The map is `areas` in .baton.json. A task gets an area from --area, or from the sorter when it is
asked anyway, or else from the words in the task. No extra model call is ever made for this.
On top of the map, baton remembers which files earlier finished runs changed in the same area.
"""
import re
from pathlib import Path

from . import runs
from .config import ConfigError

MOST = 3        # a task about more areas than this isn't about any of them
REMEMBERED = 6  # files from earlier runs shown to a worker


def named(names, cfg):
    """--area, checked. Order kept, repeats dropped."""
    for name in names:
        if name not in cfg["areas"]:
            known = ", ".join(cfg["areas"]) or "none yet (add 'areas' to .baton.json)"
            raise ConfigError(f"no area called '{name}'. Areas: {known}")
    return list(dict.fromkeys(names))


def in_words(task, cfg):
    """Areas whose name or 'words' are in the task: whole words, any simple plural or -ed/-ing form."""
    found = []
    for name, area in cfg["areas"].items():
        if any(_word(w).search(task) for w in [name] + area.get("words", [])):
            found.append(name)
    return found


def _word(word):
    stem = re.escape(re.sub(r"(?<=\w\w\w)s$", "", word.strip()))
    stem = stem.replace(r"\ ", r"[\s_-]+").replace(r"\-", r"[\s_-]+")
    return re.compile(rf"(?<!\w){stem}(?:s|es|d|ed|ing)?(?!\w)", re.I)


def pick(task, cfg, flag=None, sorter=None):
    """Returns (names, how they were picked). sorter is the 'areas' list from its answer, or None."""
    if flag:
        return named(flag, cfg), "passed with --area"
    if isinstance(sorter, list):
        names = [n for n in dict.fromkeys(x for x in sorter if isinstance(x, str)) if n in cfg["areas"]]
        how = "picked by the sorter"
    else:
        names, how = in_words(task, cfg), "named in the task"
    return (names, how) if len(names) <= MOST else ([], "")


def look_up(names, cfg, project):
    """What the worker is told, fixed when the run starts. missing: map entries that no longer exist."""
    found = []
    for name in names:
        area = cfg["areas"][name]
        there = [f for f in area["files"] if exists(project, f)]
        others = [f for other, a in cfg["areas"].items() if other != name for f in a["files"]]
        found.append({"name": name, "about": area.get("about", ""), "files": there, "tests": area.get("tests", []),
                      "note": area.get("note", ""), "missing": [f for f in area["files"] if f not in there],
                      "remembered": remembered(name, project, there, others)})
    return found


def exists(project, entry):
    if re.search(r"[*?\[]", entry):
        return next(Path(project).glob(entry), None) is not None
    return (Path(project) / entry).exists()


def remembered(name, project, mapped, others):
    """Files that finished runs in only this area changed, most often first, then newest. Files the
    map already covers, files only another area's map covers (others), and files that are gone, are left out."""
    count, order = {}, {}
    for i, run in enumerate(runs.all_runs()):
        s = run.state
        if s["project"] != str(project) or s["status"] != "done" or [a["name"] for a in s.get("areas", [])] != [name]:
            continue
        for f in run.files_touched():
            count[f], order[f] = count.get(f, 0) + 1, i
    keep = [f for f in count if not f.startswith("..") and (Path(project) / f).is_file() and not covered(f, mapped + others, project)]
    return sorted(keep, key=lambda f: (-count[f], -order[f]))[:REMEMBERED]


def covered(file, mapped, project):
    path = Path(file)
    for entry in mapped:
        if re.search(r"[*?\[]", entry):
            if (Path(project) / file) in Path(project).glob(entry):
                return True
        elif path == Path(entry) or Path(entry) in path.parents:
            return True
    return False


def lines(found, how):
    """For the chat: which areas, and any map entry that needs fixing."""
    if not found:
        return []
    parts = [a["name"] + (f" (+{len(a['remembered'])} from earlier runs)" if a["remembered"] else "") for a in found]
    out = [f"area: {', '.join(parts)} · {how}"]
    return out + [f"area: {a['name']}: {', '.join(a['missing'])} no longer exists; fix it in .baton.json"
                  for a in found if a["missing"]]


def prompt(found):
    """The worker's section, or '' when the task has no area (it searches as it always did)."""
    if not found:
        return ""
    out = ["", "WHERE TO LOOK",
           "Start with these files; don't search the whole project first. Search further only for what they",
           "don't cover. This map can be out of date: when it and the code disagree, trust the code."]
    for a in found:
        out.append(f"{a['name']}" + (f": {a['about']}" if a["about"] else ""))
        out += [f"- {f}" for f in a["files"]]
        if a["remembered"]:
            out.append(f"- also changed by earlier tasks here: {', '.join(a['remembered'])}")
        if a["tests"]:
            out.append("- covering tests: " + " ; ".join(a["tests"]))
        if a["note"]:
            out.append(f"- note: {a['note']}")
    return "\n".join(out) + "\n"


def view(cfg, project):
    """`baton areas`: the map, what is missing from disk, and what earlier runs would add."""
    if not cfg["areas"]:
        return f"no areas yet for {project}. Add 'areas' to .baton.json (see Areas in the README)."
    out = []
    for a in look_up(cfg["areas"], cfg, project):
        out.append(a["name"] + (f": {a['about']}" if a["about"] else ""))
        out += [f"  {f}" for f in a["files"]] + [f"  MISSING: {f}" for f in a["missing"]]
        out += [f"  from earlier runs: {f}" for f in a["remembered"]]
        out += [f"  test: {t}" for t in a["tests"]]
    return "\n".join(out)
