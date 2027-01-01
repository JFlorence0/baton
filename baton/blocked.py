"""Tests that Codex's sandbox stopped: whether they are all that's left of a job, and running them here, outside that sandbox.

The sandbox has no network, not even localhost, and refuses ps, whatever it is allowed. A worker that can't run such a test has
still finished its work. Something the work itself needs is another matter, and stops the job as before: when it isn't clear which
of the two a worker means, it's that one.
"""
import re

from . import posttests, test_commands, testruns, workers
from .runs import plain, tasks_text

SANDBOX = re.compile(r"\bsandbox", re.I)
# What the sandbox refuses by name. Nobody needs these to write code, only to run it.
REFUSED = re.compile(r"\blocal ?host\b|\bloopback\b|\b127\.0\.0\.1\b|\bsockets?\b|\b(?:bind|listen)(?:ing|s)?\b|\bsetuid\b|(?<![\w.-])(?:/bin/)?ps\b(?!\.\w)|"
                     r"\bprocess (?:list|table|inspection)", re.I)
TESTS = re.compile(r"\b(?:tests?|testing|suites?|specs?|unittest|pytest|checks|verification)\b|\btest_\w+", re.I)
# Work that is still to be done, or something that it needs
WORK = re.compile(r"\b(?:download|install|fetch|generat|compil|implement)\w*|\bcredentials?\b|\b(?:api|access) (?:keys?|tokens?)\b|"
                  r"\b(?:isn['\u2019]?t|aren['\u2019]?t|wasn['\u2019]?t|weren['\u2019]?t|not|never) (?:yet )?(?:been )?(?:written|started|changed|added|built|created|fixed|updated|edited)\b|"
                  r"\b(?:work|code|feature|change|fix|edits?|files?|parts?) (?:\w+ )?(?:isn['\u2019]?t|aren['\u2019]?t|not|left|remains?|missing|unfinished|incomplete|undone)\b"
                  r"(?! (?:be |been |yet )*(?:run|tested|checked|verified)\b)|"
                  r"\b(?:work|code|task|feature|job|change|fix) (?:itself )?needs?\b|\bneeded (?:by|for) (?:the |this )?(?:work|code|task|feature|job|change|fix)\b|"
                  r"\bto (?:write|build|finish|edit|change|add|update|fix)\b|"
                  r"\bto (?:make|create|read) (?!(?:\w+ ){0,2}(?:sockets?|servers?|process|processes|ports?|connections?)\b)", re.I)
SERVICES = re.compile(r"\b(browser|chrome|chromium|playwright|puppeteer|simulator|emulator|postgres|mysql|redis|database|docker|network)", re.I)
RUNS_TESTS = re.compile(r"\s*(?:re-?)?(?:run|verify|check|confirm|test)\b", re.I)
CHANGES = re.compile(r"\b(?:add|write|update|create|fix|change|implement|document|remove|build)\b", re.I)


def settle(run, cfg, att):
    """After a Codex worker ended: when only such tests are left, its work is done. Then run the ones Baton may run, and return
    those that fail because of the job. The rest stays listed for the person."""
    s = run.state
    if att["tool"] != "codex" or s.get("plan_only") or s.get("exact_replacement"):
        return []
    only = att["outcome"] in ("missing", "not_finished") and only_tests_left(run, cfg, att)
    if only:
        att.update(outcome="done", detail="")
        att.pop("missing", None)
    if att["outcome"] != "done":
        return []
    ran, failed, pattern = [], [], cfg["test_command_pattern"]
    for command in commands(run, cfg, att):
        words = test_commands.permitted(command, cfg)
        if not words:
            continue
        run.save()
        print(f"baton: Codex's sandbox blocks this test, so baton runs it itself: {command}", flush=True)
        test = test_commands.outside(run, command, words)
        if test:
            att["tests"].append(test)
            ran.append(test)
            if test["failed"] and command in testruns.result(run, pattern)["commands"]:  # else it failed before the job's first edit too
                failed.append(test)
        print(f"baton: it {'failed' if test and test['failed'] else 'passed' if test else 'could not be run here either'}.", flush=True)
    left = run.not_run(pattern)
    if not failed and (ran or left):
        settle_tasks(run, cfg, done=not left)
    if only and ran and not left and not any(t["failed"] for t in ran):
        att["summary"] = (att.get("summary", "").rstrip() + " Baton then ran the tests Codex's sandbox blocks, and they passed.").strip()
    run.save()
    return failed


def commands(run, cfg, att):
    """The tests to run now: those that the sandbox stopped or codex_cant_run names, and when the worker says the sandbox was in the
    way, all it listed. Then the ones Baton ran for this job before, when they failed or something was edited since."""
    attempts, final = run.state["attempts"], att["messages"][-1] if att["messages"] else ""
    said = "\n".join(line for line in final.splitlines() if not re.match(r"[\s*_`]*NOT_RUN:", line))
    told = bool(SANDBOX.search(said) or REFUSED.search(said))
    out = [c for c in run.not_run(cfg["test_command_pattern"]) if known(run, cfg, c) or told and c in att["not_run"]]
    before = {t["command"]: t for a in attempts if a is not att for t in a["tests"] if t.get("outside")}
    return list(dict.fromkeys(out + [c for c, t in before.items() if t["failed"] or att["files"]]))


def known(run, cfg, command):
    """Whether Baton saw the sandbox stop this test, or codex_cant_run names it."""
    return named(command, cfg) or any(t.get("blocked") and plain(t["command"]) == command
                                      for a in run.state["attempts"] if a["tool"] == "codex" for t in a["tests"])


def named(command, cfg):
    """Whether codex_cant_run, which is free text, names this command, or the file or folder it runs. A * there is part of a name."""
    text = cfg.get("codex_cant_run") or ""
    if re.search(rf"(?<![\w./-]){re.escape(command)}[ `'\")]*(?:$|[,;\n]|\.(?:\s|$))", text):
        return True
    names = [dotted(w) for w in re.findall(r"[\w./*-]+", text) if "/" in w.strip("/.") or w.endswith("/") or w.startswith("test_") or w.endswith(".py")]
    for target in targets(command, cfg):
        for name in filter(None, names):
            if re.search(r"(?:^|\.)" + re.escape(name).replace(r"\*", r"\w*") + r"(?:\.|$)", dotted(target)):
                return True
    return False


def targets(command, cfg):
    """The files, folders and modules one command runs. None of them when it runs everything."""
    found = posttests.scope(command, cfg["test_command_pattern"])
    if found:
        return found[1]
    return [t for words in testruns.parts(command) for t in (testruns.runner(words, re.compile(cfg["test_command_pattern"], re.I)) or ("", []))[1]]


def dotted(name):
    """tests/test_git.py, tests.test_git and tests/test_git.py::InRepo in one form, so they can be compared."""
    return re.sub(r"\.py(?=::|$)", "", name.strip(".")).replace("::", ".").replace("/", ".").strip(".")


def only_tests_left(run, cfg, att):
    """Whether everything a worker gives as its reason for not finishing is that the sandbox stopped its tests."""
    final = att["messages"][-1] if att["messages"] else ""
    if not att["not_run"] or re.search(r"^\s*CAUSE_NOT_FOUND\b", final, re.M):
        return False
    if workers.checks(dict(att), final)[0] != "done" and testruns.result(run, cfg["test_command_pattern"])["state"] == "failed":
        return False  # a test it could run fails
    lacks, ended = att.get("missing") or [], workers.RESULT.findall(final)
    why = ended[-1][1].strip() if ended and ended[-1][0].lower() != "finished" else ""
    if not lacks and not why:
        return False
    if not all(about_tests(run, cfg, att, x) for x in lacks):
        return False
    if why and not about_tests(run, cfg, att, why) and not (lacks and TESTS.search(why) and not WORK.search(why)):
        return False
    return all(t["is"] == "done" or waits(run, cfg, att, t) for t in (run.state.get("tasks") or {}).get("list", []))


def about_tests(run, cfg, att, reason):
    """Whether this reason is only that the sandbox stops tests."""
    if WORK.search(reason):
        return False
    if REFUSED.search(reason) or SANDBOX.search(reason) and TESTS.search(reason):
        return True
    if TESTS.search(reason) and all(known(run, cfg, c) for c in att["not_run"]):
        return True
    services = {x.lower() for x in SERVICES.findall(reason)}  # like a database that codex_cant_run says its tests need
    return bool(services & {x.lower() for x in SERVICES.findall(cfg.get("codex_cant_run") or "")}) and all(named(c, cfg) for c in att["not_run"])


def waits(run, cfg, att, task):
    """Whether a task on the worker's list is only still open because its tests couldn't run."""
    if task.get("why"):
        return about_tests(run, cfg, att, task["why"])
    return bool(RUNS_TESTS.match(task["text"]) and not CHANGES.search(task["text"]))


def settle_tasks(run, cfg, done):
    """Tick the tasks that only waited for those tests. With some left for the person, they are open, not failed."""
    run.read_tasks()
    tasks, att = run.state.get("tasks") or {}, run.state["attempts"][-1]
    waiting = [t for t in tasks.get("list", []) if t["is"] != "done" and waits(run, cfg, att, t)]
    if not waiting:
        return
    for t in waiting:
        t["is"] = "done" if done else "open"
        t.pop("why", None)
    run.tasks_path.write_text(tasks_text(tasks) + "\n")
