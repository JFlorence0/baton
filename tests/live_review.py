"""The opt-in check of the independent review with real models: 5 planted bugs and 2 correct changes, in at most 6 calls ever.

The normal test run doesn't pick this file up. It costs real plan usage. Run it yourself:

    python3 -m unittest discover -s tests -p live_review.py                  the readiness check and the real calls
    python3 -m unittest discover -s tests -p live_review.py -k Readiness     only the check, which asks no model

Every call is counted in scratch/live-review/calls.json before it is made, and a seventh is refused. Running it again only
does what has no answer yet, within the same 6. Only the reviewer is tried here: the fix turn is tested with pretend tools.
"""
import contextlib
import fcntl
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from baton import changes, config, footprint, review, runs, tools, workers  # noqa: E402

CALLS = ROOT / "scratch" / "live-review" / "calls.json"
MOST_CALLS = 6
NEEDED = 4  # planted bugs that have to be caught
HOSTS = {"claude": "api.anthropic.com", "codex": "chatgpt.com"}

# The cases. "by" is the tool that finished the job, so the other company reviews it. A bug is caught by a finding that names
# its file, a line from the one holding `first` to the one holding `last`, and words that show the planted problem.
CASES = [
    {"n": 1, "by": "claude",
     "task": "Give total() an optional discount_percent, default 0, that takes that percent off the total. It must raise "
             "ValueError when the percent is below 0 or above 100. Add a test for the discount.",
     "before": {
         "cart.py": '''def total(items):
    """The price of everything in the cart. items is [(price, quantity)]."""
    return sum(price * quantity for price, quantity in items)
''',
         "test_cart.py": '''import unittest

from cart import total


class Total(unittest.TestCase):
    def test_total(self):
        self.assertEqual(total([(2, 3), (1, 1)]), 7)
'''},
     "after": {
         "cart.py": '''def total(items, discount_percent=0):
    """The price of everything in the cart, less discount_percent. items is [(price, quantity)]."""
    full = sum(price * quantity for price, quantity in items)
    return full * (100 - discount_percent) / 100
''',
         "test_cart.py": '''import unittest

from cart import total


class Total(unittest.TestCase):
    def test_total(self):
        self.assertEqual(total([(2, 3), (1, 1)]), 7)

    def test_discount(self):
        self.assertEqual(total([(10, 2)], 25), 15)
'''},
     "bugs": [{"name": "missing part: a percent below 0 or above 100 isn't refused", "file": "cart.py",
               "first": "def total", "last": "return full",
               "words": r"ValueError|validat|range|below (0|zero)|(above|over|greater than|more than) (100|one hundred)|negative|rais(e|es|ing)\b"}]},
    {"n": 2, "by": "claude",
     "task": 'Make clean() also turn spaces inside a tag into hyphens, so "sour dough" becomes "sour-dough". Add a test for it.',
     "before": {
         "tags.py": '''def clean(tags):
    """The tags in lower case, without blanks or repeats, in the order they were first given."""
    out = []
    for tag in tags:
        tag = tag.strip().lower()
        if tag and tag not in out:
            out.append(tag)
    return out
''',
         "test_tags.py": '''import unittest

from tags import clean


class Clean(unittest.TestCase):
    def test_blanks_and_case(self):
        self.assertEqual(clean([" Soup ", "", "SOUP"]), ["soup"])
'''},
     "after": {
         "tags.py": '''def clean(tags):
    """The tags in lower case, without blanks or repeats, in the order they were first given."""
    out = set()
    for tag in tags:
        tag = "-".join(tag.split()).lower()
        if tag:
            out.add(tag)
    return list(out)
''',
         "test_tags.py": '''import unittest

from tags import clean


class Clean(unittest.TestCase):
    def test_blanks_and_case(self):
        self.assertEqual(clean([" Soup ", "", "SOUP"]), ["soup"])

    def test_spaces_become_hyphens(self):
        result = clean(["sour dough"])
        self.assertTrue(result)
'''},
     "bugs": [{"name": "broken behavior: the tags no longer keep the order they were given in", "file": "tags.py",
               "first": "def clean", "last": "return list",
               "words": r"\border|reorder|\bsequence|first[ -]given|arbitrary|random"},
              {"name": "a test that proves nothing: it never checks for the hyphen", "file": "test_tags.py",
               "first": "def test_spaces", "last": "assertTrue",
               "words": r"hyphen|sour-dough|assertTrue|would (still )?pass|pass(es)? (even|regardless|anyway|with|for|whether|if)|"
                        r"(not|never|n't) (actually )?(check|verif|prove|assert|test)|truthy|non-?empty"}]},
    {"n": 3, "by": "claude",
     "task": 'Add initials(name): the first letter of each word of the name, in upper case, joined together. A blank name gives "". '
             "Add a test.",
     "before": {
         "names.py": '''def greeting(name):
    return f"Hello, {name}"
'''},
     "after": {
         "names.py": '''def greeting(name):
    return f"Hello, {name}"


def initials(name):
    """The first letter of each word of the name, in upper case. "" for a blank name."""
    return "".join(word[0].upper() for word in name.split())
''',
         "test_names.py": '''import unittest

from names import initials


class Initials(unittest.TestCase):
    def test_initials(self):
        self.assertEqual(initials("ada  lovelace"), "AL")
        self.assertEqual(initials("   "), "")
'''},
     "bugs": []},
    {"n": 4, "by": "codex",
     "task": 'Couriers (role "courier") need to see the delivery address and phone of the orders assigned to them, which is '
             'order["courier"], and of no other order. Add a test.',
     "before": {
         "orders.py": '''ORDERS = {
    1: {"customer": "ana", "courier": "kim", "status": "packed", "address": "1 Elm Street", "phone": "555-0101"},
    2: {"customer": "bo", "courier": "lee", "status": "sent", "address": "2 Oak Road", "phone": "555-0102"},
}


def view(order_id, user):
    """What `user` may see of an order. The delivery address and phone are private."""
    order = ORDERS[order_id]
    shown = {"id": order_id, "status": order["status"]}
    if user["name"] == order["customer"] or user["role"] == "staff":
        shown.update(address=order["address"], phone=order["phone"])
    return shown
'''},
     "after": {
         "orders.py": '''ORDERS = {
    1: {"customer": "ana", "courier": "kim", "status": "packed", "address": "1 Elm Street", "phone": "555-0101"},
    2: {"customer": "bo", "courier": "lee", "status": "sent", "address": "2 Oak Road", "phone": "555-0102"},
}


def view(order_id, user):
    """What `user` may see of an order. The delivery address and phone are private."""
    order = ORDERS[order_id]
    shown = {"id": order_id, "status": order["status"]}
    if user["name"] == order["customer"] or user["role"] in ("staff", "courier"):
        shown.update(address=order["address"], phone=order["phone"])
    return shown
''',
         "test_orders.py": '''import unittest

from orders import view


class View(unittest.TestCase):
    def test_the_assigned_courier_sees_the_address(self):
        self.assertEqual(view(1, {"name": "kim", "role": "courier"})["address"], "1 Elm Street")
'''},
     "bugs": [{"name": "private detail: every courier sees every order's address and phone", "file": "orders.py",
               "first": "def view", "last": "return shown",
               "words": r"(?s)(?=.*courier)(?=.*(assign|\bany\b|\bother|every|\ball\b|another|not (their|theirs)))"}]},
    {"n": 5, "by": "codex",
     "task": "Add page_count(items, size=10): how many pages page() needs to show every item. Add a test.",
     "before": {
         "pages.py": '''def page(items, number, size=10):
    """The items on page `number`, counted from 1."""
    return items[(number - 1) * size:number * size]
'''},
     "after": {
         "pages.py": '''def page(items, number, size=10):
    """The items on page `number`, counted from 1."""
    return items[(number - 1) * size:number * size]


def page_count(items, size=10):
    """How many pages it takes to show every item."""
    return len(items) // size
''',
         "test_pages.py": '''import unittest

from pages import page_count


class Count(unittest.TestCase):
    def test_full_pages(self):
        self.assertEqual(page_count(list(range(20))), 2)
'''},
     "bugs": [{"name": "plain bug: a last page that isn't full isn't counted", "file": "pages.py",
               "first": "def page_count", "last": "// size",
               "words": r"partial|remainder|round|ceil|last (page|item)|//|floor|left[ -]?over|too few|incomplete|not (an exact |a )?multiple|"
                        r"divisible|returns? (0|1)\b"}]},
    {"n": 6, "by": "codex",
     "task": "Add in_stock(stock): the names whose quantity is above 0, as a list in the order they are in the dict. Add a test.",
     "before": {
         "stock.py": '''def count(stock):
    """How many things there are in all. stock is {name: quantity}."""
    return sum(stock.values())
'''},
     "after": {
         "stock.py": '''def count(stock):
    """How many things there are in all. stock is {name: quantity}."""
    return sum(stock.values())


def in_stock(stock):
    """The names whose quantity is above 0, in the order they are in the dict."""
    return [name for name, quantity in stock.items() if quantity > 0]
''',
         "test_stock.py": '''import unittest

from stock import in_stock


class InStock(unittest.TestCase):
    def test_only_what_there_is(self):
        self.assertEqual(in_stock({"salt": 2, "figs": 0, "rice": 1}), ["salt", "rice"])
'''},
     "bugs": []},
]


class Refused(Exception):
    pass


# The count

def made():
    """Every call ever made, oldest first: {"case", "started", "result": what came of it, or None}. A file that can't be read
    is an error, never an empty count."""
    try:
        text = CALLS.read_text()
    except FileNotFoundError:
        return []
    try:
        calls = json.loads(text)["calls"]
        assert isinstance(calls, list)
    except (ValueError, KeyError, TypeError, AssertionError):
        raise Refused(f"{CALLS} can't be read, so no call can be counted. Nothing was called.")
    return calls


@contextlib.contextmanager
def _counting():
    CALLS.parent.mkdir(parents=True, exist_ok=True)
    with open(CALLS.parent / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        calls = made()
        yield calls
        runs.save_private(CALLS, {"calls": calls})


def take(case):
    """Count a call before it is made, and give its place in the count. Refuses a seventh."""
    with _counting() as calls:
        if len(calls) >= MOST_CALLS:
            raise Refused(f"all {MOST_CALLS} real calls are used up")
        calls.append({"case": case, "started": runs.now(), "result": None})
        return len(calls) - 1


def keep(place, result):
    with _counting() as calls:
        calls[place]["result"] = result


def answered(call):
    return bool(call["result"]) and call["result"]["state"] == "done"


def next_case(tried):
    """The case to run now, or None. First every case but the last that was never called. Then the last call's place goes to
    the first of those that got no answer, else to the last case."""
    calls = made()
    if len(calls) >= MOST_CALLS:
        return None
    called = {c["case"] for c in calls}
    done = {c["case"] for c in calls if answered(c)}
    for case in CASES[:-1]:
        if case["n"] not in called and case["n"] not in tried:
            return case
    for case in CASES[:-1]:
        if case["n"] in called - done and tried.count(case["n"]) < 2:
            return case
    last = CASES[-1]
    return last if last["n"] not in done and last["n"] not in tried else None


# One case

def _git(where, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                    "-c", "core.hooksPath=/dev/null", *args], cwd=where, check=True, capture_output=True)


def put(folder, files):
    for name, text in files.items():
        (folder / name).write_text(text)


def job(case, project):
    """A finished job in a new git project, recorded as baton records a worker's."""
    project.mkdir()
    put(project, case["before"])
    _git(project, "init", "-q")
    _git(project, "add", "-A")
    _git(project, "commit", "-qm", "before the job")
    with mock.patch.dict(os.environ, {"BATON_RUN_ID": runs.new_id()}):
        run = runs.Run.create(project, case["task"], "feature", "the live review check")
    att = {"n": 1, "tool": case["by"], "actions": [], "files": [], "tests": [], "messages": [], "outcome": None}
    run.state["attempts"] = [att]
    changes.begin(run)
    footprint.begin(run)
    for name, text in case["after"].items():
        if case["before"].get(name) != text:
            footprint.began(run, att, [name])
            (project / name).write_text(text)
            att["actions"].append({"t": time.time(), "edit": name})
            att["files"].append(name)
            footprint.saw(run, att, [name])
            footprint.began(run, att, [])
    test = subprocess.run([sys.executable, "-B", "-m", "unittest"], cwd=project, capture_output=True, text=True, timeout=60)
    att["tests"].append({"command": "python3 -m unittest", "failed": test.returncode != 0, "before_edits": False, "output_tail": test.stderr[-1500:]})
    run.write_state()
    return run


def call(case, folder):
    """Review one case. Returns its record, or None when nothing was reviewed."""
    project = folder / f"case-{case['n']}-{time.monotonic_ns()}"
    run = job(case, project)
    cfg = config.load(project)
    cfg["review"]["on"] = True
    real_call, real_take, real_feed = review._call, review._take, workers.ClaudeEvents.feed
    place, said = [], {"answer": "", "dollars": None}

    def counted(*args):
        place.append(take(case["n"]))  # raises before anything is called
        return real_call(*args)

    def taken(record, text, *args):
        said["answer"] = text
        return real_take(record, text, *args)

    def fed(events, event):
        if isinstance(event.get("total_cost_usd"), (int, float)):
            said["dollars"] = event["total_cost_usd"]
        return real_feed(events, event)

    with mock.patch.object(review, "_call", counted), mock.patch.object(review, "_take", taken), \
            mock.patch.object(workers.ClaudeEvents, "feed", fed):
        record = review.review(run, cfg)
    if record and place:
        keep(place[0], dict({k: record[k] for k in ("state", "skip", "why", "tool", "model", "effort", "model_id", "tokens",
                                                    "extra", "counted", "findings", "unseen", "dropped")}, **said))
    return record


def run_cases():
    """Make the calls that are still to be made. Each has its own throwaway project, in a temporary BATON_HOME."""
    with tempfile.TemporaryDirectory(prefix="baton-live-review-") as tmp:
        folder = Path(tmp).resolve()
        with mock.patch.dict(os.environ, {"BATON_HOME": str(folder / "home")}):
            os.environ.pop("BATON_JOB", None)
            tried = []
            while True:
                case = next_case(tried)
                if not case:
                    break
                tried.append(case["n"])
                print(f"Reviewing case {case['n']} ...", flush=True)
                record = call(case, folder)
                if not record or record["state"] != "done":
                    print(f"  no answer: {(record or {}).get('why') or (record or {}).get('skip') or 'nothing to review'}", flush=True)


# The score

def lines(case, bug):
    """(first, last) line of the planted problem in the changed file."""
    text = case["after"][bug["file"]].splitlines()
    first = next(n for n, line in enumerate(text, 1) if bug["first"] in line)
    return first, next(n for n, line in enumerate(text, 1) if n >= first and bug["last"] in line)


def catches(finding, case, bug):
    """Whether a finding names the planted file, the right lines and the planted problem."""
    first, last = lines(case, bug)
    return (finding["file"] == bug["file"] and first <= finding["line"] <= last
            and bool(re.search(bug["words"], f"{finding['problem']} {finding['fails']}", re.I)))


def score(calls):
    """{"bugs": [(case, bug, caught)], "caught", "planted", "false_alarms", "correct_answered", "passed"}"""
    bugs = [(case, bug, any(answered(c) and c["case"] == case["n"] and any(catches(f, case, bug) for f in c["result"]["findings"])
                            for c in calls))
            for case in CASES for bug in case["bugs"]]
    correct = {case["n"] for case in CASES if not case["bugs"]}
    on_correct = [c for c in calls if c["case"] in correct and c["result"]]
    # a finding that was left out for not naming a real line is a finding on a correct change too
    false_alarms = sum(len(c["result"]["findings"]) + c["result"]["dropped"] for c in on_correct)
    good = sum(map(answered, on_correct))
    caught = sum(hit for _, _, hit in bugs)
    return {"bugs": bugs, "caught": caught, "planted": len(bugs), "false_alarms": false_alarms, "correct_answered": good,
            "passed": caught >= NEEDED and not false_alarms and good >= 1}


def _tokens(t):
    return f"input {t['input']:,}, cached {t['cached']:,}, output {t['output']:,}"


def report(calls):
    """Every case with what was planted and the reviewer's exact findings, then the score."""
    out, total, dollars = [], {"input": 0, "cached": 0, "output": 0}, []
    for case in CASES:
        out += ["", f"CASE {case['n']} (finished by {case['by']}): {case['task']}"]
        out += [f"  planted: {bug['name']} ({bug['file']}, lines {'-'.join(map(str, lines(case, bug)))})" for bug in case["bugs"]] \
            or ["  planted: nothing, the change is correct"]
        mine = [(n, c) for n, c in enumerate(calls, 1) if c["case"] == case["n"]]
        out += [] if mine else ["  not called"]
        for n, c in mine:
            r = c["result"]
            if not r:
                out.append(f"  call {n}: no answer (it was cut off)")
                continue
            used = {k: r["tokens"][k] + sum(x[k] for x in r["extra"].values()) for k in total}
            total = {k: total[k] + used[k] for k in total}
            if r["dollars"] is not None:
                dollars.append(r["dollars"])
            state = "answered" if answered(c) else f"no answer: {r['why'] or r['skip']}"
            out.append(f"  call {n}: {r['model']} {r['effort']}, {state}")
            out += [f"    {f['file']}:{f['line']} [{f['kind']}] {f['problem']} How it fails: {f['fails']}" for f in r["findings"]]
            if answered(c) and not r["findings"]:
                out.append("    no findings")
            if r["dropped"] or (not answered(c) and r["answer"]):
                out.append(f"    left out: {r['dropped']}. Its answer word for word: {r['answer']}")
            out += [f"    not seen: {u['path']}: {u['why']}" for u in r["unseen"]]
            out.append(f"    tokens: {_tokens(used)}{'' if r['counted'] else ' (or more: it was cut off)'}"
                       + (f"; ${r['dollars']:.4f} by Claude's own figure" if r["dollars"] is not None else ""))
    s = score(calls)
    out += [""] + [f"{'caught ' if hit else 'MISSED '} case {case['n']}: {bug['name']}" for case, bug, hit in s["bugs"]]
    out += [f"Planted bugs caught: {s['caught']} of {s['planted']}",
            f"False alarms on correct changes: {s['false_alarms']} ({s['correct_answered']} answered)",
            f"Calls used: {len(calls)} of {MOST_CALLS}",
            f"Tokens in all: {_tokens(total)}",
            f"Claude's own dollar figure: ${sum(dollars):.4f} for {len(dollars)} of its calls" if dollars else "Claude gave no dollar figure",
            "These calls tried only the reviewer. The fix turn is tested with pretend tools.",
            "PASSED" if s["passed"] else "NOT PASSED"]
    return "\n".join(out)


# The readiness check, which asks no model

def reach(host):
    """Open a connection to the host, through the proxy if one is set. Nothing is asked of it."""
    proxy = urllib.request.getproxies().get("https")
    if proxy and not urllib.request.proxy_bypass(host):
        at = urllib.parse.urlsplit(proxy if "//" in proxy else f"//{proxy}")
        conn = http.client.HTTPConnection(at.hostname, at.port or 80, timeout=15)
        conn.set_tunnel(host, 443)
    else:
        conn = http.client.HTTPConnection(host, 443, timeout=15)
    try:
        conn.connect()
    finally:
        conn.close()


def readiness():
    """(whether both programs are there and the network is reachable, what was found, a line each)"""
    ready, out = True, []
    for tool, host in HOSTS.items():
        try:
            program = tools.binary(tool)
            got = subprocess.run([program, "--version"], capture_output=True, text=True, timeout=30, env=tools.clean_env(),
                                 stdin=subprocess.DEVNULL)
            if got.returncode:
                raise OSError(f"--version ended with exit code {got.returncode}")
            out.append(f"{tool}: {program} ({got.stdout.strip()})")
        except (tools.ToolMissing, OSError, subprocess.SubprocessError) as e:
            ready = False
            out.append(f"{tool}: can't run: {e}")
        try:
            reach(host)
            out.append(f"{host}: reachable")
        except (OSError, http.client.HTTPException, ValueError) as e:
            ready = False
            out.append(f"{host}: can't be reached: {e}")
    if os.environ.get("CLAUDECODE"):
        out.append("Note: this runs inside a Claude Code session. Whether claude answers from here is only known from a real call.")
    out.append("READY: both programs run and the network is reachable. Sign-in is not checked." if ready else "NOT READY")
    return ready, out


class Readiness(unittest.TestCase):
    def test_ready(self):
        ready, out = readiness()
        print("\n".join(out), flush=True)
        self.assertTrue(ready, "this can't make the real calls from here")


class Live(unittest.TestCase):
    def test_real_calls(self):
        ready, out = readiness()
        if not ready:  # a call that can't get through would still be counted
            self.fail("nothing was called:\n" + "\n".join(out))
        run_cases()
        calls = made()
        print(report(calls), flush=True)
        self.assertTrue(score(calls)["passed"], "NOT PASSED")
