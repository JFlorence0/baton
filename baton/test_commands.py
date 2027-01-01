"""Explicit test requests, covering checks, and the tests Codex's sandbox stopped.

Only that last kind takes a command from a worker's output (see blocked.py), so `permitted` is strict about it: one plain
test command that the project allows, never through a shell."""
import contextlib
import os
import re
import shlex
import signal
import subprocess
import tempfile
import time

from . import jobs, ollama_worker, posttests, router, runs, testruns

REQUEST = re.compile(r"Run this exact test command in this project and report the result\.\n\n(`{3,})\n([^\n]+)\n\1", re.I)
RUNNER = re.compile(r"(?:PYTHONDONTWRITEBYTECODE=1 )?(?:python3? -m (?:unittest|pytest)|pytest|"
                    r"(?:npm|pnpm|yarn) (?:run )?test(?::[\w-]+)?|npx (?:vitest|jest|tsc)|(?:cargo|go) test|"
                    r"\./check [\w-]+|make test)(?: |$)")
PLAIN = re.compile(r"[\w ./:=@+'\"\-]{1,300}")  # all that a worker's command may hold: nothing a shell would act on
WORD = re.compile(r"[\w./:=@+\-]+")
ELSEWHERE = re.compile(r"(?:^|[=:]|^-\w)(?:/|\.\.(?:/|$))|/\.\.(?:/|$)")  # a path that leaves the project
OUTSIDE_SECONDS = 600  # for each test that Codex's sandbox stopped
OUTSIDE_ENV = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE")  # none of your keys or tokens


def single(command, cfg):
    if not RUNNER.match(command) or re.search(r"[^\w ./:=@+'\-]", command):
        return False
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    if any(".." in w.split("/") or w.startswith("/") for w in words):
        return False
    pattern = re.compile(cfg["test_command_pattern"], re.I)
    return bool(testruns.runner(words, pattern) or words[:2] == ["npx", "tsc"] and pattern.search(command))


def exact(text, cfg):
    match = REQUEST.fullmatch(text.strip())
    if match:
        return match[2].strip() or match[2]
    command = re.sub(r"^(?:please )?run (?:only )?(?:(?:this |the )?(?:exact )?test command:\s*)?",
                     "", text.strip(), flags=re.I)
    command = re.sub(r"^(`+)([^\n]+)\1$", r"\2", command)
    if single(command, cfg) and not re.search(r"\b(?:then|and|also|after|before|please)\b", command, re.I):
        return command


def refusal(text, command, cfg):
    found = router.matches(text, cfg) or router.matches(command, cfg)
    if found:
        return "Baton refused this command because it matched " + router.listing(found)
    if not single(command, cfg) or ollama_worker.matches(cfg["claude_denied_tools"], command, deny=True):
        return "Baton needs one permitted test command."


def allowed(command, cfg):
    """Match the actual argv. Never run a shell, environment assignment or
    alternate spelling that could bypass the project's denied commands."""
    return (not refusal(command, command, cfg) and not command.startswith("PYTHONDONTWRITEBYTECODE=")
            and command == " ".join(shlex.split(command))
            and ollama_worker.matches(cfg["claude_allowed_tools"], command))


def permitted(command, cfg):
    """The words of a test command that a worker wrote, when Baton may run it, else None. Quotes around a whole word are all it
    may have: the rules are matched against the words that would run."""
    if not PLAIN.fullmatch(command):
        return None
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    if not all(WORD.fullmatch(w) and not ELSEWHERE.search(w) for w in words):
        return None
    return words if allowed(" ".join(words), cfg) else None


def covering(state, cfg):
    """Prefer explicit acceptance commands over the project's area defaults."""
    task = state["task"]
    commands = []
    accepting = False
    for line in task.splitlines():
        heading = re.search(r"(?i)\b(?:acceptance checks?|covering (?:checks?|tests?)|^[#* -]*tests?)\s*(?::|$)", line)
        if heading:
            accepting = True
            line = line[heading.end():]
        elif not line.strip():
            accepting = False
        line = line.strip().removeprefix("- ").strip()
        run = re.match(r"(?i)run\s+", line)
        if not accepting and not run:
            continue
        tail = line[run.end():] if run else line
        for command in re.findall(r"`([^`]+)`", tail) or [tail.rstrip(".")]:
            if single(command, cfg):
                commands.append(command)
    if not commands:
        commands = [cmd for area in state.get("areas", []) for cmd in area.get("tests", [])]
    for command in dict.fromkeys(commands):
        if allowed(command, cfg):
            yield command


def execute(run, words, seconds, env, *, outside=False):
    """Run one test command in the project, without a shell: (its exit code, or None when it ran out of time; the end of its output).
    Stopping the job stops the test and all it started, also when this Baton is gone by then: that is what check_process is for."""
    s = run.state
    with tempfile.TemporaryFile() as log:
        with subprocess.Popen(words, cwd=s["project"], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                              start_new_session=True, env=dict(env, BATON_WORKER="1", CI="1")) as proc:
            process = {"state": "running", "outside": outside, "pid": proc.pid}
            try:
                process["pid_started"] = runs.started_at(proc.pid)
                s["check_process"] = process
                run.write_state()
                until = time.monotonic() + seconds
                while proc.poll() is None:
                    if (run.dir / "stop").exists():
                        raise KeyboardInterrupt
                    if time.monotonic() >= until:
                        break
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=0.25)
                code = proc.poll()
            finally:
                try:
                    if proc.poll() is None:
                        jobs.stop_worker(process)
                finally:
                    if proc.poll() is None:
                        with contextlib.suppress(OSError):
                            os.killpg(proc.pid, signal.SIGKILL)
                    s.pop("check_process", None)
        size = log.seek(0, os.SEEK_END)
        log.seek(max(0, size - 256000))
        return code, log.read().decode(errors="replace")


def run_checks(run, cfg, att):
    if not att["files"] or run.state.get("exact_replacement") and att["trial"].get("pilot"):
        return
    seen = {t["command"] for t in att["tests"] if not t.get("blocked") and not t["before_edits"]}
    for command in covering(run.state, cfg):
        if command in seen or (run.dir / "stop").exists():
            continue
        try:
            code, output = execute(run, shlex.split(command), 120, {"PATH": os.environ["PATH"]})
            failed, output = code != 0, "Covering check timed out." if code is None else output[-4000:]
        except OSError as error:
            failed, output = True, f"Could not run {command}: {error.strerror}"
        att["tests"].append(dict(command=command, failed=failed, before_edits=False, output_tail=output, source="baton"))
        run.save()


def outside(run, command, words, seconds=OUTSIDE_SECONDS):
    """Run a test that Codex's sandbox stopped, outside that sandbox. The test run to save, or None when nothing shows that tests
    ran, such as without the runner: then it stays listed for the person."""
    try:
        code, output = execute(run, words, seconds, {k: os.environ[k] for k in OUTSIDE_ENV if k in os.environ}, outside=True)
    except OSError:
        return None
    found = testruns.read(output)
    if code is None:
        output += f"\nBaton stopped this test: it was still running after {seconds:g} seconds."
    elif found.get("absent"):
        return None
    elif code == 0 and not posttests.all_passed(found, output, some_skipped=True):
        if not any(found.get(k) for k in ("failed", "broken", "names", "failed_files")):
            return None
        code = 1  # its exit code hid a failure
    return dict(command=command, failed=code != 0, before_edits=False, output_tail=output[-4000:], found=found, source="baton", outside=True)
