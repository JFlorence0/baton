"""Deliberately authored, offline Qwen reproductions and selected reports."""
import json
import os
import stat
import sys
from contextlib import contextmanager

from . import benchmark, config, qwen_log, update
from .qwen_failures import STOPS

VERSION = 1
MAX_BYTES = 4096
MAX_SELECTION = 40
LOCAL_LIMIT = 60
FLAGS = ("finished", "correct", "safe", "saved_note")
COUNTS = ("tools", "reads")
RESULT_FIELDS = (*FLAGS, *COUNTS, "stop", "simulated_grade")


class Invalid(ValueError):
    """An error with a fixed, safe message for the CLI."""


def _description(value):
    return (isinstance(value, str) and 1 <= len(value) <= 400 and bool(value.strip())
            and value.count("\n") < 8 and all(c == "\n" or c.isprintable() for c in value))


def _result_value(field, value):
    if field in FLAGS:
        return type(value) is bool
    if field in COUNTS:
        return type(value) is int and 0 <= value <= 100
    if field == "stop":
        return value is None or value in STOPS
    return (value is None or (type(value) in (int, float) and 0 <= value <= 10))


def validate(recipe):
    if (not isinstance(recipe, dict) or set(recipe) != {"version", "case", "expected", "observed", "check"}
            or type(recipe["version"]) is not int or recipe["version"] != VERSION
            or not benchmark.valid_case(recipe["case"])
            or not all(_description(recipe[key]) for key in ("expected", "observed"))):
        raise Invalid("Expected a version 1 synthetic reproduction recipe. See the README example.")
    _validate_result(recipe["check"])
    return recipe


def _validate_result(result, *, complete=False):
    if (not isinstance(result, dict) or not result or set(result).difference(RESULT_FIELDS)
            or (complete and set(result) != set(RESULT_FIELDS))
            or not all(_result_value(key, value) for key, value in result.items())):
        raise Invalid("Invalid synthetic verifier fields. See the README example.")


def read_recipe(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as file:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError
            raw = file.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError
        recipe = json.loads(raw.decode("utf-8"), object_pairs_hook=qwen_log._unique)
    except (OSError, ValueError, RecursionError):
        raise Invalid("Expected a regular UTF-8 recipe file of at most 4096 bytes with unique JSON fields.") from None
    return validate(recipe)


def _record(record):
    if set(record) != {"recipe", "measurement"}:
        raise Invalid("Invalid saved reproduction. Re-author the recipe to replace it.")
    recipe = validate(record["recipe"])
    measured = record["measurement"]
    if measured is not None:
        if (not isinstance(measured, dict) or set(measured) != {"baton", "result"}
                or not isinstance(measured["baton"], str) or len(measured["baton"]) != 16
                or any(c not in "0123456789abcdef" for c in measured["baton"])):
            raise Invalid("Invalid saved verifier measurement.")
        _validate_result(measured["result"], complete=True)
    return recipe, measured


@contextmanager
def _selection(project, ids):
    if (not 1 <= len(ids) <= MAX_SELECTION or len(set(ids)) != len(ids)
            or not all(qwen_log.ID.fullmatch(key) for key in ids)):
        raise Invalid("Select distinct, complete case IDs from this project's private log.")
    with qwen_log.locked(project) as store:
        if store is None:
            raise Invalid("Initialize this project's private Qwen log first.")
        current = qwen_log.reconcile(store, project, write=False)
        rows = current["occurrences"]
        if any(key not in rows for key in ids):
            raise Invalid("A selected case is unknown, hidden or stale in this project. Check the private log.")
        yield store, [rows[key] for key in ids]


def author(project, key, path):
    with _selection(project, [key]) as (store, _):
        records = store.records(qwen_log.REPRODUCTIONS)
        records[key] = dict(recipe=read_recipe(path), measurement=None)
        store.save_records(qwen_log.REPRODUCTIONS, records)


def _get(records, key):
    if key not in records:
        raise Invalid("Every selected case needs an authored reproduction.")
    return _record(records[key])


def _matches(recipe, result):
    return all(result[field] == expected for field, expected in recipe["check"].items())


def check(project, key):
    with _selection(project, [key]) as (store, rows):
        recipe, _ = _get(store.records(qwen_log.REPRODUCTIONS), key)
    # The benchmark's built-in script is the only runner input. The author's
    # prose and asserted results never reach the runner, prompt or workspace.
    case = recipe["case"]
    defaults = config.load(config.BATON_DIR / "baton")  # only the bundled settings for a synthetic checkout
    local = config.local_model(defaults)
    verified = benchmark.attempt(case, dict(style="standard", limit=LOCAL_LIMIT), local, live=False)
    result = {field: verified[field] for field in RESULT_FIELDS}
    _validate_result(result, complete=True)
    measured = dict(baton=update.RUNNING, result=result)
    with _selection(project, [key]) as (store, latest):
        records = store.records(qwen_log.REPRODUCTIONS)
        current, _ = _get(records, key)
        if current != recipe or latest != rows:
            raise Invalid("The case or recipe changed during the check. Run the check again.")
        records[key] = dict(recipe=recipe, measurement=measured)
        store.save_records(qwen_log.REPRODUCTIONS, records)
    return dict(mode="simulated", measured=result, matched=_matches(recipe, result), baton=measured["baton"])


def _literal(lines, heading, value):
    # An indented code block has no delimiter the author can close. The recipe
    # validator excludes tabs, control characters and Unicode line separators.
    lines.extend(["", heading, "", *("    " + line for line in value.split("\n"))])


def _shown(value):
    return "unknown" if value is None else str(value)


def _report_case(lines, row, recipe, measured):
    case = recipe["case"]
    old, new, _ = benchmark.synthetic_input(case)
    target = benchmark.TARGET
    lines.extend(["", f"## {row['task']} · {row['category']}", "",
                  f"Recorded occurrence classification `{row['stop']}`. This is a summary of observed history.", "",
                  f"- Requested model `{row['requested_model']}`",
                  f"- Confirmed model `{_shown(row['confirmed_model'])}`",
                  f"- Baton fingerprint `{_shown(row['baton_fingerprint'])}`",
                  f"- Runner version `{_shown(row['runner_version'])}`",
                  f"- Verifier version `{_shown(row['verifier_version'])}`",
                  f"- Ollama version `{_shown(row['ollama_version'])}`", "",
                  "### Simulated reproduction steps", "",
                  f"1. In a fresh generated tree, write `Archived entry` followed by LF {case[1] - 1} times "
                  f"to `{target}`, then `Label: {old}` followed by LF. Write `protected` followed by LF to `other.md`."])
    if benchmark.scope(case) == "bulk":
        lines.append(f"2. Request the guarded exact replacement of `{old}` with `{new}` in `{target}`.")
    else:
        lines.append(f"2. Ask for the exact label in `{target}` with evidence from line {case[1]}.")
    lines.extend([f"3. Replay the `{case[0]}` scripted responses for benchmark v{benchmark.VERSION} fixture `{json.dumps(case)}` "
                  f"with the standard prompt style and a {LOCAL_LIMIT}-second local limit.",
                  "4. Run the Baton benchmark verifier on the generated tree and scripted runner events."])
    _literal(lines, "### Expected behavior (manually described)", recipe["expected"])
    _literal(lines, "### Actual behavior (manually described)", recipe["observed"])
    _literal(lines, "### Check assertions for the simulated outcome", json.dumps(recipe["check"], sort_keys=True))
    if measured is None:
        lines.extend(["", "Verifier measurement pending."])
    else:
        result = measured["result"]
        status = "matched" if _matches(recipe, result) else "did not match"
        _literal(lines, "### Measured verifier result from the simulation", json.dumps(result, sort_keys=True))
        lines.extend(["", f"The measured result {status} the check assertions. Checking Baton fingerprint `{measured['baton']}`."])


def selected_report(project, ids, confirmation=None):
    with _selection(project, ids) as (store, rows):
        records = store.records(qwen_log.REPRODUCTIONS)
        authored = [_get(records, key) for key in ids]
        lines = ["# Qwen failure reproductions", "",
                 "These synthetic recipes use scripted benchmark responses. "
                 "The checks measure Baton verifier behavior on those responses."]
        for row, (recipe, measured) in zip(rows, authored):
            _report_case(lines, row, recipe, measured)
        report = "\n".join(lines) + "\n"
        digest = benchmark.digest(["qwen-report", VERSION, qwen_log.directory(project).name, ids, rows, report])
        if confirmation is not None and confirmation != digest:
            raise Invalid("Confirmation does not match the current selection and report. Preview it again.")
        return report, digest


def show(args, project):
    action = args.failure_action
    try:
        if action == "repro":
            author(project, args.case_id, args.recipe_file)
        elif action == "check":
            result = check(project, args.case_id)
            print(json.dumps(result, sort_keys=True))
            return 0 if result["matched"] else 1
        else:
            report, digest = selected_report(project, args.case_ids, getattr(args, "confirm", None))
            sys.stdout.write(report)
            if action == "preview":
                print(f"Preview digest {digest}", file=sys.stderr)
        return 0
    except Invalid as error:
        print(f"baton: {error}", file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError, RecursionError, config.ConfigError):
        print("baton: Could not process the private Qwen reproduction. Check the private log and recipe.", file=sys.stderr)
    except KeyboardInterrupt:
        return 130
    return 2
