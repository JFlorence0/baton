"""What the test runs in a job say, from the commands and output baton saw. Never from a worker's word.

A command only counts when it runs tests: one that searches or lists test files doesn't, and neither do type
checks and linters, which the activity list still shows.
"""
import re

from .runs import plain

NAMES = 40  # failed tests named per run
HEREDOC = re.compile(r"<<-?\s*['\"]?(\w+)['\"]?[^\n]*\n.*?\n\s*\1\b", re.S)
LOOKS = {"grep", "egrep", "fgrep", "rg", "ag", "ack", "sed", "awk", "cat", "head", "tail", "nl", "less", "more", "bat", "ls", "find", "fd", "tree", "wc",
         "sort", "uniq", "cut", "tr", "diff", "cmp", "stat", "file", "du", "jq", "echo", "printf", "cd", "pushd", "popd", "pwd", "export", "set", "unset",
         "source", ".", "sleep", "true", "false", "test", "[", "[[", "which", "command", "type", "git", "gh", "cp", "mv", "rm", "mkdir", "rmdir", "touch",
         "chmod", "ln", "tee", "xargs", "kill", "pkill", "pgrep", "ps", "curl", "open", "for", "while", "if", "do", "then", "else", "fi", "done", "docker",
         "tsc", "eslint", "prettier", "biome", "ruff", "mypy", "flake8", "clippy", "lint", "pip", "pip3", "brew"}
BEFORE = {"time", "env", "nice", "nohup", "exec", "npx", "bunx", "pnpx", "xvfb-run", "then", "do", "!"}
THROUGH = {("npm", "exec"), ("pnpm", "exec"), ("yarn", "exec"), ("yarn", "dlx"), ("pnpm", "dlx"), ("uv", "run"), ("poetry", "run"), ("bundle", "exec"), ("cargo", "+nightly")}
JS = {"vitest", "jest", "mocha", "ava", "playwright", "npm", "pnpm", "yarn", "bun", "node"}
ABSENT = re.compile(r"No module named '?(?:pytest|unittest)|command not found|npm (?:ERR!|error) Missing script|could not determine executable|"
                    r"no such command: `?nextest|not recognized as an internal")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
COUNTS = (  # how each runner sums up: (what to look for, the groups for failed and passed)
    re.compile(r"^test result: \w+\. (?P<passed>\d+) passed; (?P<failed>\d+) failed", re.M),                       # cargo
    re.compile(r"^\s*Tests:?\s+(?=.*\d+ (?:passed|failed|total))(?:.*?(?P<failed>\d+) failed)?(?:.*?(?P<passed>\d+) passed)?", re.M),  # vitest, jest
    re.compile(r"^(?:=+ )?(?=.*\d+ (?:passed|failed|error).* in [\d.]+)(?:(?P<failed>\d+) failed)?(?:, )?(?:(?P<passed>\d+) passed)?", re.M),  # pytest
)
UNITTEST = re.compile(r"^FAILED \((?=.*(?:failures|errors)=)(?:failures=(\d+))?(?:, )?(?:errors=(\d+))?", re.M)
UNITTEST_OK = re.compile(r"^Ran (\d+) tests? in \S+\s+^OK", re.M)
BROKEN = re.compile(r"^\s*Test Files:?\s+\d+ failed|^Test Suites:\s+\d+ failed|^error: (?:test failed|\d+ targets? failed)|^FAIL\t|^--- FAIL: ", re.M)
FAILED = (  # how each one names a test that failed
    (re.compile(r"^(?:FAIL|ERROR): (\w+) \(([\w.]+)\)", re.M), lambda m: _unittest(m.group(1), m.group(2))),
    (re.compile(r"^(?:FAILED|ERROR) (\S+::\S+)", re.M), lambda m: m.group(1)),
    (re.compile(r"^test (\S+) \.\.\. FAILED", re.M), lambda m: m.group(1)),
    (re.compile(r"^\s*--- FAIL: (\S+)", re.M), lambda m: m.group(1)),
    (re.compile(r"^\s*FAIL\s+(\S.*? > .+?)\s*$", re.M), lambda m: m.group(1)),
    (re.compile(r"^\s*● (.+? › .+?)\s*$", re.M), lambda m: m.group(1)),
)
FILES = (  # how each one names a file with a failed test
    re.compile(r"`(?:-p \S+ )?--test (\S+?)`"),                                                 # cargo: "to rerun pass `--test x`"
    re.compile(r"^\s*(?:FAIL\s+|❯\s+)(\S+?\.(?:test|spec)\.\w+)(?=[\s:]|$)", re.M),          # vitest, jest
)
FAILED_FILES = re.compile(r"^\s*(?:Test Files:?|Test Suites:)\s+(\d+) failed|^error: (\d+) targets? failed", re.M)


def _unittest(name, where):
    """'test_x (test_git.InRepo.test_x)' and the older 'test_x (test_git.InRepo)' are both test_git.test_x."""
    return f"{where.split('.')[0] if not where.startswith('tests.') else where.split('.')[1]}.{name}"


def read(output):
    """What a runner's output says: {'failed', 'passed', 'names'}, each only if it says so. A command can hide a failure
    from its exit code (`pytest | tail`), so this is looked at too."""
    text, out = ANSI.sub("", output or ""), {}
    for pattern in COUNTS:
        for m in pattern.finditer(text):
            for key in ("failed", "passed"):
                if m.group(key):
                    out[key] = out.get(key, 0) + int(m.group(key))
    for m in UNITTEST.finditer(text):
        out["failed"] = out.get("failed", 0) + sum(int(n) for n in m.groups() if n)
    for m in UNITTEST_OK.finditer(text):
        out["passed"] = out.get("passed", 0) + int(m.group(1))
    names = list(dict.fromkeys(name(m)[:200] for pattern, name in FAILED for m in pattern.finditer(text)))
    if names:
        out["names"] = names[:NAMES]
    files = list(dict.fromkeys(f for pattern in FILES for f in pattern.findall(text)))
    said = [int(a or b) for a, b in FAILED_FILES.findall(text)]
    if files:
        out["files"] = files[:NAMES]
    if said or "to rerun pass `" in text:  # without a total, cargo stopped at the first one
        out["failed_files"] = sum(said) or 1
    if BROKEN.search(text):
        out["broken"] = True  # something failed, also when no count says how many
    if ABSENT.search(text) and not out:
        out["absent"] = True  # the runner isn't there, so nothing ran
    return out


def parts(command):
    """A shell line as its separate commands, each as words. Quotes keep their contents together."""
    out, words, word, quote, i = [], [], None, "", 0

    def end_word():
        nonlocal word
        if word is not None:
            words.append(word)
            word = None
    while i < len(command):
        c = command[i]
        if quote:
            if c == quote:
                quote = ""
            else:
                word += c
        elif c in "'\"":
            quote, word = c, word or ""
        elif c == "\\" and i + 1 < len(command):
            i += 1
            if command[i] != "\n":
                word = (word or "") + command[i]
        elif c == "&" and (command[i - 1:i] == ">" or command[i + 1:i + 2] == ">"):  # 2>&1 and &>
            word = (word or "") + c
        elif c in ";|&()\n":
            end_word()
            if words:
                out.append(words)
                words = []
        elif c.isspace():
            end_word()
        else:
            word = (word or "") + c
        i += 1
    end_word()
    return out + [words] if words else out


def runner(words, pattern):
    """(kind, what it was asked to run) if this command runs tests, else None. pattern is the config's test_command_pattern."""
    words = list(words)
    while words:
        if re.match(r"\w+=", words[0]) or words[0] in BEFORE:
            words = words[1:]
        elif words[0] == "timeout":
            words = words[2:]
        elif tuple(words[:2]) in THROUGH:
            words = words[2:]
        elif words[0].startswith("-"):
            words = words[1:]  # a flag of what ran it, like npx --no-install
        else:
            break
    if not words:
        return None
    program, rest = words[0].rsplit("/", 1)[-1], words[1:]
    if program in LOOKS:
        return None
    kind = "js" if program in JS else "py" if re.fullmatch(r"python[\d.]*|pytest|py\.test|tox", program) else program
    if kind == "js" and program in ("npm", "pnpm", "yarn", "bun"):
        rest = _past_flags(rest, ("--prefix", "-C", "--cwd", "--filter", "-w", "--workspace"))
        rest = rest[1:] if rest[:1] == ["run"] else rest
        if not rest or not re.search(r"\btests?\b|^t$|vitest|jest|\be2e\b", rest[0]):
            return None
        rest = rest[1:]
    elif program == "node":
        if "--test" not in rest and not (rest and re.search(r"(^|[/._-])tests?([/._-]|$)", rest[0])):
            return None
    elif program in ("playwright", "cargo", "go", "swift", "dotnet", "mix"):
        rest = _past_flags(rest, ())
        if not rest or rest[0] not in ("test", "nextest"):
            return None
        rest = rest[1:]
    elif kind == "py" and program not in ("pytest", "py.test", "tox"):
        if rest[:1] == ["-m"] and rest[1:2] and rest[1] in ("pytest", "unittest"):
            rest = rest[2:]
        elif not (rest and re.search(r"(^|/)(test_[\w-]+|[\w-]+_test|manage)\.py$", rest[0])) or (rest[0].endswith("manage.py") and rest[1:2] != ["test"]):
            return None
    elif program not in ("vitest", "jest", "mocha", "ava", "pytest", "py.test", "tox", "rspec", "phpunit", "bats", "ctest"):
        if not pattern.search(" ".join([program] + rest[:1])):  # the project's own way, like `make test`
            return None
    return kind, _targets(rest)


def _past_flags(words, valued):
    while words and words[0].startswith("-"):
        words = words[2 if words[0] in valued else 1:]
    return words


def _targets(words):
    """The files, folders and modules it was pointed at. Empty means everything."""
    out, skip = [], False
    for w in words:
        if skip:
            skip = False
        elif re.fullmatch(r"\d*>>?|<|&>", w):
            skip = True  # where the output goes
        elif w in ("-t", "-k", "--testNamePattern", "--reporter", "--config", "-c", "--project", "-n", "-m", "--maxWorkers", "--pool", "-s", "-o", "--color"):
            skip = True  # its value isn't a file. `-s tests` only says where unittest starts looking
        elif not w.startswith("-") and not re.match(r"\d*[<>]", w) and w not in ("run", "discover", "watch"):
            out.append(w.strip("./*"))
    return [t for t in out if t]


def overlap(a, b):
    """Whether two runs may cover the same tests: either ran everything, or they share a file, a folder or a module."""
    if not a or not b:
        return True

    return any(_same(x, y) or y.startswith(x) for x in a for y in b)


def covers(later, earlier):
    """Whether a run looked at everything an earlier one did."""
    return not later or bool(earlier) and all(any(_same(x, y) for y in later) for x in earlier)


def _same(x, y):
    """Whether pointing at y also runs x: the same file, or one in that folder."""
    return x == y or x.startswith(y) or _bare(x) == _bare(y)


def _bare(target):
    return re.sub(r"(\.py|::.*)$", "", target).rsplit("/", 1)[-1].split(".")[0]


def suggestions(commands, pattern):
    """The activity log also includes inspections. Offer only lines that invoke a runner,
    keeping the original quoting and setup even when result coverage can't be inferred."""
    pattern = pattern if hasattr(pattern, "search") else re.compile(pattern, re.I)
    out = []
    for command in dict.fromkeys(commands):
        split = parts(HEREDOC.sub("", plain(command)))
        if any(runner(words, pattern) and not {"--collect-only", "--co", "--help", "--version", "--listTests"} & set(words)
               for words in split):
            out.append(command)
    return out


def observed(tests, pattern):
    """Recorded commands that ran tests, with their classification and result."""
    pattern = pattern if hasattr(pattern, "search") else re.compile(pattern, re.I)
    for t in tests:
        if t.get("blocked"):
            continue
        command = plain(t["command"])
        split = parts(command)
        kinds = [k for k in (runner(w, pattern) for w in split) if k]
        if not kinds:
            continue
        found = t["found"] if "found" in t else read(t.get("output_tail"))
        if not found.get("absent"):
            yield dict(t, command=command, kinds=kinds, found=found,
                       failed=t["failed"] or bool(found.get("failed") or found.get("broken")),
                       narrowed=any(narrowed(w) for w in split))


def result(run, pattern):
    """How a run's tests ended: {'state': 'passed', 'failed', 'before' or 'none', 'count', 'names', 'old', 'commands', 'claimed'}.

    A failed run counts until a later one that covers the same tests passes. A failure that was already there before the
    job's first edit isn't the job's. 'before' means tests only ran before the change, so they say nothing about it.
    'claimed' is what claimed() below says of the failures: they still count as failed, since that's only the worker's word."""
    edited, old_names, old_commands, open_runs, ran, before = False, set(), set(), [], 0, 0
    passes, fresh_runs = [], []
    for a in run.state["attempts"]:
        for t in observed(a["tests"], pattern):
            command, kinds, found, bad = t["command"], t["kinds"], t["found"], t["failed"]
            if not bad and found.get("passed") and not t["narrowed"]:  # one that was sent to the background, or only built, shows nothing
                passes += kinds
            if not edited and t["before_edits"] and run.files_touched():
                before += 1
                if bad:
                    old_names.update(found.get("names", []))
                    old_commands.add(command)
                continue
            ran += 1
            same = covers if bad else lambda later, earlier: overlap(earlier, later)
            open_runs = [o for o in open_runs if o["command"] != command and not any(k == q and same(y, x) for k, x in o["kinds"] for q, y in kinds)]
            if bad:
                open_runs.append({"command": command, "kinds": kinds, "names": found.get("names", []), "count": found.get("failed") or None,
                                  "files": found.get("files", []), "failed_files": found.get("failed_files"), "passes": list(passes)})
        edited = edited or bool(a["files"])
    names, counts, commands, old = [], [], [], 0
    for o in open_runs:
        fresh = [n for n in o["names"] if n not in old_names]
        every = o["count"] is not None and len(o["names"]) == o["count"]  # whether each failure is named
        if (o["names"] and not fresh and every) or (not o["names"] and o["command"] in old_commands):
            old += 1
            continue
        fresh_runs.append(dict(o, names=fresh, every=every))
        names += [n for n in fresh if n not in names]
        commands.append(o["command"])
        counts.append(len(fresh) if every else o["count"] and o["count"] - (len(o["names"]) - len(fresh)))
        named = every if len(commands) == 1 else named and every
    count = None if not commands else len(names) if named else counts[0] if len(counts) == 1 else None  # two runs may name the same one
    state = "failed" if commands else "passed" if ran else "before" if before else "none"
    return {"state": state, "count": count, "names": names[:NAMES], "old": old, "commands": commands,
            "claimed": claimed(fresh_runs, [x for a in run.state["attempts"] for x in a.get("already_failing", [])])}


# What the worker says was failing before the job began
def claimed(failed, claims):
    """[{'name', 'note'}] for the failures when the worker's ALREADY_FAILING lines account for every one of them, else [].

    Baton has to know which tests or files failed to compare them, so a failure it can't name isn't accounted for. Neither is
    one in a file that baton saw pass earlier in the job: then the job broke it, whatever the worker says."""
    out = {}
    for run in failed if claims else []:
        files, whole = failing_files(run, failed)
        for name in run["names"]:
            where = _file_of(name) or (files[0] if whole and len(files) == 1 else None)
            claim = next((c for c in claims if re.search(rf"(?<!\w){re.escape(_leaf(name))}(?!\w)", c)), None) or \
                next((c for c in claims if where and _mentions(c, where) and not _tests_in(c)), None)
            if not claim or (where and seen_passing(where, run)):
                return []
            out.setdefault(name, claim)
        if run["every"]:
            continue
        if not whole:
            return []
        for file in files:
            about = [c for c in claims if _mentions(c, file)]
            only = [t for c in about for t in _tests_in(c)]  # it names tests, so another one in that file isn't covered
            if not about or seen_passing(file, run) or (only and all(map(_tests_in, about)) and (run["count"] is None or run["count"] > len(only))):
                return []
            if not any(_file_of(n) == file for n in run["names"]):
                out.setdefault(file, about[0])
    return [{"name": name, "note": _note(claim)} for name, claim in out.items()]


def failing_files(run, failed):
    """(the files with a failure in one run, whether that's all of them), from its output, from what it was pointed at, or from
    another failed run of some of the same tests: workers often run the one that failed again, to see why."""
    files = list(run["files"])
    # Cargo's -p selects a package. unittest discover's -p selects a filename pattern.
    aimed = [t for kind, targets in run["kinds"] for t in targets
             if kind != "cargo" or not re.search(rf"(?:-p|--package)[ =]{re.escape(t)}(?!\S)", run["command"])]
    if not files and len(aimed) == 1 and (run["kinds"][0][0] == "cargo" or re.search(r"\.\w+$|(^|/|\.)test_\w+", aimed[0])):
        return aimed, True
    most = run["failed_files"]
    if most and len(files) < most:
        files += [f for other in failed if other is not run for f in other["files"] if f not in files and any(_same_file(f, t) for t in aimed)]
    return files, most is not None and len(files) >= most


def seen_passing(file, run):
    """Whether an earlier run that passed had looked at this file: at all of them, at everything this run did, at it or at its folder."""
    def at(target, kind):
        if "::" in target:
            return False  # one test of it
        if kind == "py" and "/" not in target and not target.endswith(".py"):
            target = target.replace(".", "/")  # tests.test_git
        return _same_file(file, target) or f"/{target}/" in f"/{file}"
    return any(kind == k and (covers(targets, mine) or any(at(t, kind) for t in targets)) for kind, targets in run["passes"] for k, mine in run["kinds"])


def narrowed(words):
    """Whether a command runs only some of the tests in the files it names, so passing says nothing about the rest."""
    if {"-t", "-k", "--testNamePattern", "--grep", "-g", "--skip", "-run", "--exact"} & set(words):
        return True
    if "cargo" not in words:
        return False
    valued = ("--test", "-p", "--package", "--bin", "--example", "--features", "--config", "-j", "--profile", "--target", "--manifest-path", "--color", "-E")
    rest = words[words.index("cargo") + 1:]
    return any(not w.startswith(("-", "+")) and w not in ("test", "nextest", "run") and not re.match(r"\d*[<>&]", w) and (i == 0 or rest[i - 1] not in valued)
               for i, w in enumerate(rest))


def _leaf(name):
    return re.split(r" > | › |::", name)[-1] if re.search(r" > | › |::", name) else name.rsplit(".", 1)[-1]


def _file_of(name):
    """The file a failed test is in, when its name says so."""
    if " > " in name:
        return name.split(" > ")[0]
    if "::" in name:
        first = name.split("::")
        return first[0] if first[0].endswith(".py") else "/".join(p for p in first[:-1] if p != "tests") or None
    return name.rsplit(".", 1)[0] if re.fullmatch(r"\w+\.\w+", name) else None


def _mentions(claim, file):
    return any(_same_file(file, word.strip(".")) for word in re.findall(r"[\w./@\[\]$-]+", claim))


def _same_file(a, b):
    """'widget/x.test.ts' and 'web/widget/x.test.ts', or 'ics_import' and 'backend/tests/ics_import.rs'."""
    a, b = a.strip("/").split("/"), b.strip("/").split("/")
    if ("." in a[-1]) != ("." in b[-1]):
        a[-1], b[-1] = a[-1].rsplit(".", 1)[0], b[-1].rsplit(".", 1)[0]
    n = min(len(a), len(b))
    return bool(a[-1]) and a[-n:] == b[-n:]


def _tests_in(claim):
    """The tests a claim names, besides files: 'x.rs (a_test_name)' says nothing about the other tests in x.rs."""
    words = re.findall(r"(?<![\w./-])(?:\w+::)*([a-z]\w*)(?![\w./-]*[/.]\w)", claim)
    words = [w for w in words if w.startswith("test_") or w.count("_") >= 2]
    return list(dict.fromkeys(words + re.findall(r"\w\.(test_\w+)", claim)))


def _note(claim):
    """The worker's own words about it, when it said more than which file it is."""
    return claim[:300] if len(claim.split()) > 1 else ""
