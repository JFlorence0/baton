"""baton: describe a task, baton picks the route, runs it, and hands off to the backup when a plan runs out."""
import argparse
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import app, areas, balance, config, dashboard, engine, jobs, launch, measurements, ollama, overview, pictures, preferences, proof, reader, replay, router, runs, s3, shortcuts, tools, trial, usage
from .config import ConfigError, describe, plan
from . import posttests, watch


def main(argv=None):
    if os.environ.get("BATON_WORKER"):
        print("baton: workers can't start baton. Finish your step, or stop with NEEDS_DECISION.")
        return 2
    argv = sys.argv[1:] if argv is None else argv
    args = parser().parse_args(argv)
    if args.command == "qwen-failures":
        if args.failure_action in ("repro", "check", "preview", "export"):
            from . import qwen_reports
            return qwen_reports.show(args, config.find_project())
        from . import qwen_log
        return qwen_log.show(args, config.find_project())
    if args.command == "qwen-lessons":
        from . import qwen_lessons
        return qwen_lessons.show(args, config.find_project())
    if args.command == "qwen-benchmark":
        from . import benchmark
        try:
            return benchmark.show(args, config.load(config.find_project()))
        except (ConfigError, OSError) as e:
            print(f"baton: {e}", file=sys.stderr)
            return 2
        except KeyboardInterrupt:
            return 130
    if args.command in ("run", "continue"):
        raw = os.environ.pop("BATON_TIMING", None)
        incoming = measurements.dispatched(raw) if raw and os.environ.get("BATON_JOB") else None
        args.timing = incoming or measurements.submission()
    if args.command == "trial-replay":  # it only reads, so it goes before anything here that changes a file or a permission
        try:
            return replay.show(args.settings, args.list)
        except ConfigError as e:
            print(f"baton: {e}")
            return 2
    keep_files_private()
    try:
        project = config.find_project()
        cfg = config.load(project)
        read_stdin(args)
        if args.command == "run" and args.background:
            return background(run_argv(args), runs.new_id(), args.timing)
        if args.command in ("run", "continue"):
            jobs.listen_for_stop()
            if not args.background and not getattr(args, "dry_run", False):  # one started in the background checks for itself
                warn_local(cfg)
        code = COMMANDS[args.command](args, project, cfg)
    except (ConfigError, tools.ToolMissing, pictures.NotAPicture) as e:
        print(f"baton: {e}")
        code = 2
    except KeyboardInterrupt:
        print("baton: stopped.")
        code = 130
    if os.environ.get("BATON_JOB"):
        (jobs.folder() / f"{os.environ['BATON_JOB']}.exit").write_text(str(code))
    return code


def warn_local(cfg):
    """Say what's wrong with the local model, if this project uses it. Only advice: the run goes on, and falls back as always."""
    problem = ollama.problem(config.local_model(cfg)["name"]) if config.uses_local(cfg) else None
    if problem:
        print(f"baton: {problem}", file=sys.stderr, flush=True)


def keep_files_private():
    """Everything baton writes is yours alone; workers still get the umask you started with."""
    started_with = os.umask(0o077)
    inherited = os.environ.get("BATON_USER_UMASK")  # a background baton was started with 077 already
    tools.USER_UMASK = int(inherited, 8) if inherited else started_with
    os.environ["BATON_USER_UMASK"] = oct(tools.USER_UMASK)
    runs.make_private()


def read_stdin(args):
    """`-` in place of the task or the answer means: read it from stdin, so it never meets a shell."""
    if args.command == "run" and args.task == "-":
        args.task = stdin_text("task")
    elif args.command == "continue" and args.answer == "-":
        args.answer = stdin_text("answer")
    elif args.command == "continue" and args.run_id == "-" and not args.answer:
        args.run_id, args.answer = None, stdin_text("answer")


def stdin_text(what):
    text = sys.stdin.read().strip()
    if not text:
        raise ConfigError(f"the {what} on stdin was empty.")
    return text


def touches(value):
    if value == "unknown":
        return None
    try:
        paths = json.loads(value)
    except (ValueError, RecursionError):
        paths = None
    if not trial.valid_touches(paths):
        raise argparse.ArgumentTypeError("expected a list of literal project-relative paths")
    return paths


def parser():
    p = argparse.ArgumentParser(prog="baton", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    test = sub.add_parser("test", help="confirm and run a suggested test for a job in this project")
    test.add_argument("run_id", help="the full job ID")
    test.add_argument("line", help="the test command, quoted as one argument")
    run = sub.add_parser("run", help="route a task and run it")
    run.add_argument("task", help="the task, or - to read it from stdin")
    run.add_argument("--route", help="use this route instead of sorting")
    run.add_argument("--plan", help="a file with a detailed plan or spec for the worker to follow")
    run.add_argument("--plan-only", action="store_true", help="write a plan and change nothing; `--plan` then gives that plan to other runs")
    run.add_argument("--part", action="store_true", help="the task is one part of the --plan file: sort it by itself, and do only that part")
    run.add_argument("--area", action="append", help="the area of the project it's about, instead of baton finding it (repeatable)")
    run.add_argument("--picture", action="append", help="a PNG, JPEG, WebP or GIF file for the worker to look at (repeatable)")
    run.add_argument("--dry-run", action="store_true", help="show the route and commands, start nothing")
    run.add_argument("--no-balance", action="store_true", help="start on the first choice whatever the plans' usage")
    run.add_argument("--background", action="store_true", help="start and return at once; `baton wait` shows the result")
    run.add_argument("--keep-going", action="store_true", help=argparse.SUPPRESS)  # these two are for a chat in the app that keeps going
    run.add_argument("--repair", help=argparse.SUPPRESS)
    run.add_argument("--touches", type=touches, default=[], help=argparse.SUPPRESS)
    run.add_argument("--exact-replacement", type=shortcuts.decode, help=argparse.SUPPRESS)
    run.add_argument("--routing-policy", type=preferences.decode, help=argparse.SUPPRESS)
    run.add_argument("--reviewed", action="store_true",
                     help="you checked a refused task and it only mentions the action: run it anyway, this once")
    cont = sub.add_parser("continue", help="pick up the latest unfinished run here, or a given one")
    cont.add_argument("run_id", nargs="?", help="a run id, or the first 6 or more characters of one; otherwise your answer")
    cont.add_argument("answer", nargs="?", help="your answer, if the run is waiting for a decision (- reads it from stdin)")
    cont.add_argument("--picture", action="append", help="a picture that goes with your answer (repeatable)")
    cont.add_argument("--switch", action="store_true", help="hand the run to the route's next choice instead")
    cont.add_argument("--stronger", action="store_true", help="hand the run to the route's stronger model ('escalate') instead")
    cont.add_argument("--on", choices=("first", "backup", "third"), help=argparse.SUPPRESS)  # its plan is back, says the app
    cont.add_argument("--background", action="store_true", help="start and return at once; `baton wait` shows the result")
    end = sub.add_parser("stop", help="stop a running run and its worker; `baton continue` picks it up again")
    end.add_argument("run_id", nargs="?", help="a run id, or the first 6 or more characters of one; not needed when only one is running here")
    wait = sub.add_parser("wait", help="wait for a background run and print its report")
    wait.add_argument("run_id", nargs="?", help="defaults to the latest background run")
    wait.add_argument("--timeout", type=int, default=540, help="seconds to wait before giving up for now (default 540)")
    for name, text in (("status", "recent runs in this project"), ("stats", "runs, tokens, limits and backups per route and tool")):
        view = sub.add_parser(name, help=text)
        view.add_argument("--all", action="store_true", help="every project, not just this one")
    used = sub.add_parser("usage", help="plan usage left as each tool reported it, recent runs, and the last 10")
    used.add_argument("--days", type=int, default=7, help="the period for the run counts (default 7)")
    used.add_argument("--all", action="store_true", help="every project, not just this one")
    proof_of = sub.add_parser("show", help="the evidence for one run: models asked for and reported, files, tests, handoffs")
    proof_of.add_argument("run_id", help="a run id, or the first 6 or more characters of one")
    hide = sub.add_parser("dismiss", help="take runs off the dashboard's \"Needs you\" box; they stay in the history")
    hide.add_argument("run_ids", nargs="+", metavar="run_id", help="run ids, or the first 6 or more characters of each")
    hide.add_argument("--undo", action="store_true", help="bring dismissed runs back")
    again = sub.add_parser("trial-replay", help="how many past jobs the Qwen trial would have taken; it only reads, and starts nothing")
    again.add_argument("--settings", metavar="FILE", help="a JSON file with trial settings to use for every project, instead of each project's own")
    again.add_argument("--list", action="store_true", help="also print the jobs that would qualify")
    failures = sub.add_parser("qwen-failures", help="manage this project's private Qwen failure history",
                              description="Baton starts the private log on the first completed Qwen attempt or at init, "
                                          "including supported visible history. Binning hides cases. Clearing removes "
                                          "their evidence and recipes while retaining numeric usage.",
                              epilog="Use synthetic data only. Inspect preview before export. Nothing is submitted.")
    failure_actions = failures.add_subparsers(dest="failure_action", required=True)
    failure_actions.add_parser("init", help="start now and include supported visible history")
    failure_actions.add_parser("list", help="show current visible cases")
    failure_actions.add_parser("sync", help="reconcile visible history and regenerate QWEN_FAILURES.md")
    repro = failure_actions.add_parser("repro", help="save or replace a synthetic recipe for a case",
                                       description="Use a full case ID and a version 1 synthetic JSON recipe. "
                                                   "Descriptions appear in the report. Leave private details out.")
    repro.add_argument("case_id", metavar="CASE_ID")
    repro.add_argument("--from", dest="recipe_file", type=Path, required=True, metavar="FILE")
    check = failure_actions.add_parser("check", help="run the offline verifier on a synthetic reproduction")
    check.add_argument("case_id", metavar="CASE_ID")
    preview = failure_actions.add_parser("preview", help="preview selected cases and get a confirmation digest",
                                         description="Select 1 to 40 distinct full case IDs. Read Markdown on stdout "
                                                     "and the confirmation digest on stderr.")
    preview.add_argument("case_ids", nargs="+", metavar="CASE_ID")
    export = failure_actions.add_parser("export", help="write the confirmed report to stdout",
                                        description="Repeat the same full IDs in preview order and confirm its digest. "
                                                    "Export writes only to stdout. Verify the tracker before sharing.")
    export.add_argument("case_ids", nargs="+", metavar="CASE_ID")
    export.add_argument("--confirm", required=True, metavar="PREVIEW_DIGEST")
    lessons = sub.add_parser("qwen-lessons", help="manage lessons for Qwen from this project's confirmed corrections",
                             description="Inspect checked hosted corrections with show. Approval needs favorable local "
                                         "measurements from qwen-benchmark --lessons --live and current hosted evidence.")
    lesson_actions = lessons.add_subparsers(dest="lesson_action", required=True)
    lesson_actions.add_parser("list", help="show current lessons and which of them are in use")
    for name, text in (("show", "show one lesson and its evidence"),
                       ("approve", "apply to matching jobs until disabled, the trial ends or evidence goes stale"),
                       ("disable", "remove guidance for subsequent jobs and keep the history")):
        lesson_actions.add_parser(name, help=text, description=text).add_argument("lesson_id", metavar="LESSON_ID")
    bench = sub.add_parser("qwen-benchmark", help="compare synthetic Qwen cases offline or with a local Ollama model",
                           epilog="Simulations cannot establish improvement. No hosted calls or automatic activation. "
                                  "With quick_repair enabled, every eligible omission gets one correction. "
                                  "Observed controls come from matching jobs while it was off.")
    mode = bench.add_mutually_exclusive_group()
    mode.add_argument("--failures", action="store_true", help="only summarize visible failures in this project")
    mode.add_argument("--show", action="store_true", help="only inspect previous proposals and check for stale settings")
    mode.add_argument("--live", action="store_true", help="use local Ollama instead of scripted responses")
    experiment = bench.add_mutually_exclusive_group()
    experiment.add_argument("--lessons", action="store_true", help="pair each lesson with its control and save proof (approval needs --live)")
    experiment.add_argument("--repair", action="store_true",
                            help="compare immediate handoff with one correction, and show recorded results")
    bench.add_argument("--fixture", type=Path, help="a sanitized JSON case list")
    bench.add_argument("--repeat", type=int, default=2, help="paired repetitions, 1 to 20")
    bench.add_argument("--minutes", type=int, default=3, help="candidate local budget, 1 to 60 whole minutes")
    upload = sub.add_parser("upload", help="put one picture at an allowed S3 address and check it's live, never over a different file",
                            description="Only for a picture the person asked to have uploaded. The address must be under "
                                        "the project's upload_destinations. A different file already there is never replaced.")
    upload.add_argument("file", help="a picture in the project, in ~/Downloads, or attached to this project's Claude Code chat")
    upload.add_argument("to", help="s3://bucket/folder/name.webp, or a folder ending in / to keep the file's name")
    upload.add_argument("--dry-run", action="store_true", help="check the file and the address, and send nothing")
    sub.add_parser("areas",help="the project's map: where each area lives, and entries that no longer exist")
    page = sub.add_parser("app", help="a page on this computer to chat, start jobs and watch them live")
    one = page.add_mutually_exclusive_group()
    one.add_argument("--background", choices=("on", "off", "status"), help="on a Mac: start it when you log in and again if it crashes, or stop doing that")
    one.add_argument("--sign-out", action="store_true", help="sign out every browser that has opened the page")
    one.add_argument("--in-background", action="store_true", help=argparse.SUPPRESS)  # how launchd starts it
    sub.add_parser("dashboard", help="one page with plan usage, runs and their proof, saved in ~/.baton and opened in your browser")
    return p


def cmd_run(args, project, cfg):
    exact = getattr(args, "exact_replacement", None)
    if exact:
        if (args.route != "bulk" or args.touches != list(exact["files"]) or args.plan_only
                or args.picture or args.repair or args.task != shortcuts.task(exact)):
            raise ConfigError("Exact replacement needs the bulk route, matching file targets, and its literal task.")
    plan_text = ""
    if args.plan:
        try:
            plan_text = Path(args.plan).read_text()
        except (OSError, UnicodeDecodeError) as e:
            raise ConfigError(f"can't read the plan file '{args.plan}': {getattr(e, 'strerror', None) or e}")
    if args.part and not plan_text.strip():
        raise ConfigError("--part needs the plan it's a part of, with --plan")
    repairs = overview.find(args.repair, project) if args.repair else None
    if args.repair and not repairs:
        raise ConfigError(f"there's no run '{args.repair}' in this project to repair.")
    if repairs and repairs.state.get("cleared"):
        raise ConfigError(f"run {repairs.id} belongs to a deleted chat, so there's nothing left to repair it from.")
    areas.named(args.area or [], cfg)  # a typo stops here, before any model is asked
    loaded = pictures.load(args.picture or [])  # so does one that isn't a picture
    choice = router.choose(args.task, cfg, args.route, context=PART if args.part else plan_text[:2000], reviewed=args.reviewed, plan=plan_text, pictures=len(loaded), part=args.part)
    choice["timing"].update(getattr(args, "timing", {}))
    if choice["refuse"]:
        print(refusal_text(choice))
        return 3
    choice["routing_policy"] = getattr(args, "routing_policy", None) or preferences.validate(None)
    if exact:
        try:
            shortcuts.pending(reader.Project(project, tools.baton_home()), exact)
        except (reader.No, OSError, UnicodeError) as e:
            raise ConfigError(f"Exact replacement cannot start: {e}") from e
        choice["exact_replacement"] = exact
        if choice["sensitive"] or any(trial._blocked(text) for text in [*exact["files"], exact["old"], exact["new"], plan_text]):
            choice["sensitive"] = choice["sorter_sensitive"] = True
        elif trial.could_take(cfg, dict(choice, project=str(project), touches=args.touches, plan_text=plan_text, part_of_plan=args.part)):
            # Naming the route skipped the sorter, and the trial needs its word that the job isn't sensitive.
            # Not when Fastest keeps the job hosted whatever the sorter says.
            choice["kept_hosted"] = preferences.kept_hosted(cfg, project, dict(choice, touches=args.touches), plan_text, args.part)
            if not choice["kept_hosted"]:
                choice, said = router.clear(choice, cfg, PART if args.part else plan_text, args.reviewed)
                choice["timing"]["routing_ended"] = measurements.now()
                if choice["refuse"]:
                    print(refusal_text(choice))
                    return 3
                print(said)
    for note in choice["notes"]:
        print(note)
    route = cfg["routes"][choice["route"]]
    first, backup, third = (plan(route.get(key), cfg) for key in ("first", "backup", "third"))
    line = (f"baton → {choice['route']}: {describe(first)}, backup {describe(backup)}"
            + (f", third {describe(third)}" if third else "") + f" · {choice['reason']}")
    print(line)
    names, how = areas.pick(choice["task"], cfg, args.area, choice.get("sorter_areas"))
    if not names and not args.area and args.touches:
        names = [name for name, area in cfg["areas"].items()
                 if any(areas.covered(path, area["files"], project) for path in args.touches)]
        names, how = (names, "matched the named files") if len(names) <= areas.MOST else ([], "")
    choice["areas"] = areas.look_up(names, cfg, project)
    for text in areas.lines(choice["areas"], how):
        print(text)
    balanced = balance.decide(cfg, choice["route"], project, args.no_balance, pictures=bool(loaded))
    if balanced["line"]:
        print(balanced["line"])
    elif args.dry_run:
        print(f"balance: off, because {balanced['off']}.")
    if balanced["hold"] and not args.dry_run:
        return 5
    if args.dry_run:
        asked = [what for what, made in (("the sorter", choice["sorted"]),
                                          (f"{len(balanced['checks'])} usage check", balanced["checks"])) if made]
        asked = f"only {' and '.join(asked)} {'was' if len(asked) == 1 else 'were'} asked; no worker started" if asked else "nothing started"
        print(f"dry run: {asked}. Project {project}, config {Path(cfg['source']).name}")
        run_dir = runs.home() / "runs" / "<run-id>"
        for label, p in (("first", first), ("backup", backup), ("third", third)):
            why = p and (tools.missing(p["tool"]) or engine.blind(p, {"plan_only": args.plan_only, "pictures": loaded,
                       "exact_replacement": exact, "sensitive": choice.get("sensitive")}))
            if why:
                print(f"{label + ':':8}{describe(p)}: not available ({why})")
            elif p:
                print(f"{label + ':':8}{show(tools.worker_command(p, project, run_dir, cfg, plan_only=args.plan_only, **({'exact': exact} if exact else {})))}")
        if choice["areas"]:
            print("the worker is told:" + areas.prompt(choice["areas"]).rstrip())
        if "escalate" in route:
            up = engine.plan_for(cfg, choice["route"], "escalate", balanced)
            print(f"after {cfg['failed_checks_before_escalate']} failed checks: {describe(up) if up else 'stop'}")
        return 0
    choice["touches"] = args.touches
    return engine.start(cfg, project, choice, plan_text, balanced, loaded, args.plan_only, planned_by(args.plan) if args.part else None,
                        args.keep_going, repairs)


PART = "(This is one part of a bigger piece of work that has a plan. Sort only this part, by itself.)"


def planned_by(path):
    """The run that wrote this plan file, or "a file"."""
    path = Path(path).resolve()
    return path.parent.name if path.parent.parent == (runs.home() / "runs").resolve() else "a file"


def refusal_text(choice):
    """Every match with its exact words, and the command once for each rule the task asks for. Nothing is retried or reworded."""
    lines = [f"baton → refused: {choice['reason'].rstrip('.')}.", "What it matched, and what to run yourself:"]
    found = choice["refuse"]
    for name in dict.fromkeys(f["rule"]["name"] for f in found):
        same = [f for f in found if f["rule"]["name"] == name]
        words = [router.quoted(f["words"], f.get("where")) for f in same if f["words"] is not None]
        lines.append(f"  {name}" + (f": {', '.join(words)}" if words else ""))
        lines.append(f"    run it yourself: {same[0]['rule']['command']}")
    if choice.get("mentioned"):
        lines.append(f"It also matched these, which the task only mentions: {router.listing(choice['mentioned'])}")
    lines.append("Baton doesn't do these, and won't retry. If the task only mentions them, you can send it again\n"
                 "with --reviewed, for that one run. A chat must never add --reviewed or reword the task unless you say so.")
    return "\n".join(lines)


def cmd_continue(args, project, cfg):
    run, answer, loaded = None, args.answer, pictures.load(args.picture or [])
    if args.run_id:
        run = overview.find(args.run_id, project)
        if not run and args.answer:
            print(f"baton: no run '{args.run_id}' in this project. Give a full run id, or its first 6 or more characters.")
            return 2
        if not run:
            answer = args.run_id  # one argument that isn't a run id here is your answer
    if not run:
        left = overview.unfinished(project)
        waiting = [r for r in left if not r.state.get("dismissed")]
        if not waiting:
            skipped = " Dismissed runs are skipped; `baton continue <run-id>` still picks one up." if left else ""
            print(f"baton: nothing unfinished in {project}. `baton status --all` lists every run.{skipped}")
            return 1
        run = waiting[0]
    if run.state.get("cleared"):
        print(f"baton: run {run.id} belongs to a deleted chat, so there's nothing left to continue.")
        return 1
    state = overview.status_of(run)
    if state == "running":
        print(f"baton: run {run.id} is still running (pid {run.state['pid']}).")
        return 1
    if state == "done":
        print(f"baton: run {run.id} already finished.")
        return 1
    if loaded and (state != "needs_decision" or not answer or args.switch or args.stronger):
        print("baton: --picture goes with an answer to a run that is waiting for one.")
        return 2
    if args.background:
        again = ["continue"] + (["--switch"] if args.switch else []) + (["--stronger"] if args.stronger else []) + (["--on", args.on] if args.on else []) + picture_flags(args) + ["--", run.id] + ([answer] if answer else [])
        return background(again, run.id, args.timing)
    run.resumption = getattr(args, "timing", None)
    return engine.resume(cfg, run, answer, args.switch, loaded, args.stronger, args.on)


def cmd_stop(args, project, cfg):
    going = [r for r in runs.all_runs() if r.state["project"] == str(project) and overview.status_of(r) == "running"]
    if args.run_id:
        run = overview.find(args.run_id, project)
        if not run and jobs.who(args.run_id).get("project") == str(project) and jobs.stop_starting(args.run_id):
            print(f"baton: stopped {args.run_id} before its worker started, so there's nothing to continue.")
            return 0
        if not run:
            print(f"baton: no run '{args.run_id}' in this project. Give a full run id, or its first 6 or more characters.")
            return 2
    elif len(going) != 1:
        print("baton: nothing is running in this project." if not going else
              "baton: more than one is running here. Say which: baton stop <run-id>")
        for r in going:
            print(f"  {r.id}  {' '.join(r.state['task'].split())[:60]}")
        return 1 if not going else 2
    else:
        run = going[0]
    done, said = jobs.stop(run)
    print(f"baton: {said}")
    return 0 if done else 1


def cmd_dismiss(args, project, cfg):
    """Hide runs from the dashboard's "Needs you" box, or show them again. Every id is checked first,
    so one bad id changes nothing."""
    chosen, problems, code = {}, [], 0
    for given in args.run_ids:
        run = overview.find(given, project) or overview.find(given)
        if not run:
            several = len(given) >= 6 and sum(r.id.startswith(given) for r in runs.all_runs()) > 1
            problems.append(f"'{given}' matches more than one run. Give more of the id." if several else
                            f"no run '{given}'. Give a full run id, or its first 6 or more characters "
                            "(`baton status --all` lists them).")
            code = 2
            continue
        state = overview.status_of(run)
        if not args.undo and state in ("running", "done"):
            why = "is still running" if state == "running" else "finished normally, so there's nothing to dismiss"
            problems.append(f"run {run.id} {why}.")
            code = code or 1
        chosen[run.id] = run
    if problems:
        for problem in problems:
            print(f"baton: {problem}")
        print(f"baton: nothing was {'brought back' if args.undo else 'dismissed'}.")
        return code
    changed = False
    for run in chosen.values():
        what = f"{run.id} ({overview.status_of(run)}): {' '.join(runs.task_of(run.state).split())[:60]}"
        if bool(run.state.get("dismissed")) != args.undo:  # already the way you asked
            print(f"{'not dismissed, so nothing to undo' if args.undo else 'already dismissed'}: {what}")
            continue
        if args.undo:
            del run.state["dismissed"]
        else:
            run.state["dismissed"] = runs.now()
        run.write_state()
        changed = True
        print(f"{'brought back' if args.undo else 'dismissed'}: {what}")
    if changed:
        print("Run `baton dashboard` again to refresh the page.")
    return 0


def run_argv(args):
    """The same run for a background baton, built from the parsed arguments: no shell, no re-parsing of the task."""
    flags = (["--route", args.route] if args.route else []) + (["--plan", str(Path(args.plan).resolve())] if args.plan else [])
    flags += (["--dry-run"] if args.dry_run else []) + (["--no-balance"] if args.no_balance else [])
    flags += [x for name in args.area or [] for x in ("--area", name)]
    flags += (["--plan-only"] if args.plan_only else []) + (["--part"] if args.part else [])
    flags += (["--keep-going"] if args.keep_going else []) + (["--repair", args.repair] if args.repair else [])
    if args.touches != []:
        flags.append(trial.touches_arg(args.touches))
    if getattr(args, "exact_replacement", None):
        flags.append(shortcuts.argument(args.exact_replacement))
    flags += preferences.flags(getattr(args, "routing_policy", None))
    flags += (["--reviewed"] if args.reviewed else []) + picture_flags(args)
    return ["run"] + flags + ["--", args.task]


def picture_flags(args):
    return [x for path in args.picture or [] for x in ("--picture", str(Path(path).resolve()))]


def background(argv, job, timing):
    """Start this same command detached, so a chat's shell timeout can't cut it off."""
    jobs.spawn(argv, job, timing=timing)
    print(f"baton: started {job} in the background. `baton wait {job}` shows the result.")
    return 0


def cmd_wait(args, project, cfg):
    folder = jobs.folder()
    job = args.run_id
    if not job:
        started = sorted(folder.glob("*.pid"), key=lambda p: p.stat().st_mtime)
        if not started:
            print("baton: no background runs.")
            return 1
        job = started[-1].stem
    matches = [p.stem for p in folder.glob("*.pid") if p.stem == job or p.stem.endswith(job)]
    if len(matches) != 1:
        print(f"baton: no background run called '{job}'.")
        return 2
    job = matches[0]
    pid = int((folder / f"{job}.pid").read_text())
    deadline = time.monotonic() + args.timeout
    while not (folder / f"{job}.exit").exists() and runs.pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(1)
    if not (folder / f"{job}.exit").exists() and runs.pid_alive(pid):
        print(f"baton: {job} is still running. Run `baton wait {job}` again.")
        return 4
    print((folder / f"{job}.log").read_text().rstrip())
    exit_file = folder / f"{job}.exit"
    return int(exit_file.read_text()) if exit_file.exists() else 1


def cmd_test(args, project, cfg):
    """Stream the command locally. Confirmation is separate from the test process's stdin."""
    try:
        run = watch.Watch().run(args.run_id, str(project))
        if not run or runs.gone(run.state):
            raise ValueError("Choose a job in this project.")
        if not args.line.strip() or not args.line.isprintable() or len(args.line.encode()) > 16000:
            raise ValueError("Give one line of text for the test command.")
        observation = posttests.Observation(run, args.line, cfg["test_command_pattern"], cli=True)
        print(f"Job {run.id} in {project}\n{args.line}")
        if input("Run this test here? [y/N] ").strip().lower() not in ("y", "yes"):
            return 130
        with subprocess.Popen(args.line, cwd=project, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              umask=tools.USER_UMASK) as proc:
            try:
                while chunk := proc.stdout.read1(32768):
                    text = chunk.decode(errors="replace")
                    observation.feed(text)
                    print(text, end="", flush=True)
                code = proc.wait()
            except KeyboardInterrupt:
                proc.kill()
                proc.wait()
                observation.cancelled = True
                code = 130
        outcome = observation.finish(code)
        print(f"\n{run.id} · {outcome}" + (f" · {observation.data['reason']}" if observation.data.get("reason") else ""))
        return code if code >= 0 else 128 - code
    except (EOFError, OSError, ValueError) as e:
        print(f"baton: {e}")
        return 2


def cmd_status(args, project, cfg):
    print(overview.status(project, args.all))
    return 0


def cmd_stats(args, project, cfg):
    print(overview.stats(project, args.all, cfg["chat_size"]["away_minutes"]))
    return 0


def cmd_usage(args, project, cfg):
    if args.days < 1:
        raise ConfigError("--days should be 1 or more")
    print(usage.view(project, args.all, args.days, cfg=cfg))
    return 0


def cmd_areas(args, project, cfg):
    print(areas.view(cfg, project))
    return 0


def cmd_dashboard(args, project, cfg):
    path = dashboard.build(project, cfg)
    opened = dashboard.open_in_browser(path)
    print(f"dashboard: {path}" + ("" if opened else " (couldn't open a browser; open this file yourself)"))
    return 0


def cmd_app(args, project, cfg):
    if args.background:
        return launch.switch(args.background)
    if args.sign_out:
        return launch.sign_out()
    return app.serve(project, behind=True) if args.in_background else launch.start(project)


def cmd_show(args, project, cfg):
    run = overview.find(args.run_id, project) or overview.find(args.run_id)
    if not run:
        print(f"baton: no run '{args.run_id}'. Give a full run id, or its first 6 or more characters (`baton status --all` lists them).")
        return 2
    try:
        run_cfg = config.load(run.state["project"])
    except ConfigError:
        run_cfg = cfg  # that run's project config is gone or broken, so compare against this one
    print(proof.show(run, run_cfg))
    return 0


def show(cmd):
    """A command for display: program name only, long tool lists shortened to a count."""
    if "--worker" in cmd and cmd[2] == str(tools.READER.with_name("ollama.py")):
        cmd = cmd[:-1] + ["<command rules from config>"]
    for flag in ("--allow", "--deny"):  # Grok takes one flag per rule
        at = [i for i, part in enumerate(cmd) if part == flag]
        if at:
            cmd = cmd[:at[0]] + [flag, f"<{len(at)} from config>"] + cmd[at[-1] + 2:]
    out, counting = [Path(cmd[0]).name], None
    for part in cmd[1:] + ["--end"]:
        if counting and not part.startswith("--"):
            counting[1] += 1
            continue
        if counting:
            out += [counting[0], f"<{counting[1]} from config>"]
            counting = None
        if part in ("--allowedTools", "--disallowedTools"):
            counting = [part, 0]
        elif part != "--end":
            out.append(part)
    return shlex.join(out)


def cmd_upload(args, project, cfg):
    """One picture to S3, for a person who asked for it in a chat or types it. 0 only when its public address shows it."""
    try:
        file = s3.take(args.file, project, attached=True)
        place = s3.destination(cfg, args.to, file["name"], file["type"])
    except s3.Problem as e:
        print(f"baton: {e}")
        return 2
    print(f"baton: {file['file']} ({file['width']}x{file['height']}, {file['size']:,} bytes) → {place['to']}", flush=True)
    if args.dry_run:
        print(f"dry run: nothing was sent. Its public address would be {place['public']}")
        return 0
    with tempfile.TemporaryDirectory(prefix="baton-upload-") as folder:
        body = Path(folder) / "picture"  # the bytes that were checked, whatever happens to the file meanwhile
        body.write_bytes(file["data"])
        ended = s3.outcome(s3.send(s3.command(place["bucket"], place["key"], body, file["type"], cache_control=place["cache_control"])))
    if ended not in ("sent", "exists"):
        print(f"baton: the upload failed.\n{ended[1]}")
        return 1
    why = s3.same(place["public"], file["data"])
    if why and ended == "exists":
        print(f"baton: not uploaded. Something is already at {place['to']}, and it isn't confirmed to be this picture: {why}\n"
              "baton upload never replaces a file. Use another name, or replace it yourself.")
        return 1
    if why:
        print(f"baton: it was sent, but {place['public']} doesn't show it yet: {why}")
        return 1
    print(f"{'Already there, the same picture' if ended == 'exists' else 'Uploaded'}, and live: {place['public']}")
    return 0


COMMANDS = {"run": cmd_run, "test": cmd_test, "continue": cmd_continue, "status": cmd_status, "stats": cmd_stats, "wait": cmd_wait, "stop": cmd_stop,
            "usage": cmd_usage, "show": cmd_show, "dismiss": cmd_dismiss, "dashboard": cmd_dashboard, "app": cmd_app, "areas": cmd_areas, "upload": cmd_upload}

if __name__ == "__main__":
    sys.exit(main())
