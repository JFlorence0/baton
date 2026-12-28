# How baton works

A plain walk through one run, then where each part lives.

## One run, start to finish

1. **You type** `baton run "fix shopping list sync dropping offline edits"` (or `baton run -` with the task
   on stdin, which is how the chat skills send it, so the shell never reads it). Baton finds your
   project: the nearest folder with a `.baton.json`, or else the nearest git root. It loads
   `baton.example.json`, then your `.baton.json` on top, and checks every setting, so a mistake
   is one line naming the setting rather than a crash later.

2. **Refusal check.** The task and the `--plan` file are matched against the `refuse` patterns,
   and every match is kept with its exact words. The generic patterns match the action words
   anywhere (any form of deploy, publish, upload or migrate, OTA, store names, social platforms,
   prod/production), so "When the tests pass, deploy the pantry API." is caught however it's
   worded. A pattern only finds words, so when anything matches, baton asks the
   sorter (step 3's model, in the same empty folder) one question: does the task ask for the
   action, or only mention it? "Deploy the pantry API" and "fix the publish script, then run it"
   ask; "write the migration file, but do NOT apply migrations" and "see the Prod DB section of
   NOTES.md" only mention. Baton refuses when the sorter says it asks, when it isn't sure, and
   when neither sorter answers, and without asking when the task and plan together are over
   60,000 characters. A refusal prints every match and each rule's command for you to
   run yourself, and nothing starts. When a match is let through, baton prints one line saying
   why and saves it with the run. `--reviewed` skips the refusal for one run; the chat skills
   never add it, or reword a refused task, unless you say so.

3. **Choosing a route.** A route name before a colon wins (`hard: ...`), then `--route`. Otherwise
   baton asks a cheap model (`gpt-6-luna`, with `haiku` as backup) to pick one. It runs in an
   empty temporary folder: Claude with its tools turned off, Codex in its read-only sandbox (it
   still has a shell that can read files, and is told not to use it). It answers in JSON: a route, a runner-up, whether it's
   sure, and a short reason. If it isn't sure, the route's `cost` settles it: the stronger route
   for sync, auth or payments, the cheaper one otherwise. Baton prints the choice and the reason
   in one line.

   **Area** (`areas.py`), if the project has a map: the sorter's answer also names the area, or
   the words in the task do when it wasn't asked. The area's files, plus files earlier finished runs
   changed there, are fixed in `state.json` when the run starts, so a backup gets the same ones.

4. **Balancing** (`balance.py`), only on a route with `"balance": "yes"` or `"ask"`, and only now,
   before the run exists. Baton reads the first choice's plan usage: Codex's from its session
   files, Claude's from the last report a Claude worker printed, refreshed with one tiny haiku
   call (no tools, no project) when it's over 30 minutes old. A window that has reset since its
   report has room, so it counts as 0% used (the line says "reset since last report, treated as
   empty"), and the other window is still checked. A plan that has never reported is unknown, and
   work is never shifted onto it. If the first choice isn't running
   high (5-hour at 75% or more, or weekly 15 points ahead of the week's pace after its first day,
   and not about to reset), it starts there. If it is, baton reads the backup's numbers the same
   way and starts on the backup only if the backup isn't running high and has 20 points more left
   in each window that triggered it. If the first choice has hit its limit, the backup only needs
   not to have hit its own. Anything unknown means the first choice. An `"ask"` route
   doesn't start at all while its plan is running high. Baton prints one line saying why, and
   saves the decision and the numbers behind it in the run's `state.json` for `baton show` and
   `baton usage`.

5. **A run folder** is made in `~/.baton/runs/<id>/`, outside your project, so parallel runs never
   share files there. Baton keeps everything under `~/.baton` private to you (folders 700, files
   600). Workers get your normal permissions, so files they create in your project look like
   any others. Before the folder is made, baton checks that the route's first choice can run.
   If its tool isn't installed, it uses the backup when that runs on the other tool, then the third
   choice if the route has one, and otherwise stops with a message, so no run is left half-started. If balancing chose the backup,
   the run starts there.

6. **The worker starts.** The route's first plan (or its backup, when balancing or a missing tool
   chose it) says which tool, model and effort.
   - Claude: `claude -p --output-format stream-json --model … --effort … --permission-mode acceptEdits`,
     plus your allow and deny lists, and `--strict-mcp-config` with no servers unless
     `claude_strict_mcp` is false. Anything not allowed is denied, never asked.
   - Codex: `codex exec --json --model … --effort … --sandbox workspace-write`.
   - Grok, on routes that name it: `grok -p - --output-format streaming-messages-json -m … --effort … --permission-mode
     dontAsk --sandbox workspace`, with an `--allow` rule for each allowed command and a `--deny` rule for each denied
     one (twice, because Grok's `Bash(x *)` doesn't cover a plain `x`). A deny beats an allow from anywhere, including
     `.claude/settings.json`, which Grok reads too. Its own key variables go too, and so does what it would load from Claude's and Cursor's
     settings. It first waits its turn (`GrokTurn` in `runs.py`, a lock the system drops if baton dies). It must say
     `oauth` in its first event, or baton stops it. It works only in the project folder, so its note is in a temp folder
     that baton copies back after every event.
   - All: the API keys are removed from the environment, and `BATON_WORKER=1` is set so a worker
     can't start baton itself. The prompt goes in on stdin. It holds the task, the rules (no
     deploys or publishing, only the tests that cover the change, `NEEDS_DECISION` instead of
     questions), where to keep the handoff note, and the closing lines to end with
     (`CHECKS:`, `ALREADY_FAILING:`, `RUN_YOURSELF:`, `NOT_RUN:`). Each tool reads its own project rules file
     (Claude reads CLAUDE.md, Codex reads AGENTS.md); baton hands it the other one, and hands Grok both.

7. **Watching.** Baton reads the worker's events as they arrive and saves after every one: the
   session ID, the files it edits, the commands it runs and whether they failed, its messages and
   its token counts. `handoff.md` is rewritten each time from what baton saw. Baton writes it,
   because a model that has run out of usage can't write anything.

8. **The worker's own note.** The worker keeps `note.md` (goal, approach, decisions, next step,
   tests to run). It writes it before the first edit and updates it after a decision or a finished
   stage. Baton's handoff marks the note as behind and lists the files changed since.

9. **When the worker stops, baton decides what happens next** (`engine.py`):
   - **Done:** report.
   - **Usage limit** (recognised from `limits.json`, only in error output): note it, then start
     the backup with the handoff and an instruction to check the current files before editing.
     A route whose backup is `stop` (one style across a batch, for example) stops and tells you
     instead. A run that balancing started on the backup hands over to the first choice. If both plans are out, the run goes to the route's `third` choice if it has one. With nothing left,
     everything is saved and the reset times are shown.
   - **Too many requests** (Grok only, and checked before the usage limit): wait 60 seconds and carry on, up to three
     times, keeping Grok's turn. After that it goes where a usage limit would send it, but nothing is recorded as used up.
   - **A refused command** (Grok only): Grok's turn ends as `cancelled`, with exit code 0. Baton resumes the
     session once and says what was refused. The second time, the run is not finished. A command stopped by a `--deny`
     rule is an error result inside a turn that goes on: it's listed as blocked, never as a command or test that ran.
   - **A Grok turn without a successful result** is never done, whatever its exit code. A command inside it is
     judged by the `exit_code` in its result, because Grok calls a failing test run a success.
   - **Ordinary error or overload:** stop. These never switch models.
   - **NEEDS_DECISION:** stop and show the worker's whole message, including any plan. Your answer is saved for a later handoff. `baton continue "answer"` resumes the same
     session with your answer.
   - **Not finished:** the worker says so on its `RESULT:` line. Baton moves the work up once, with the
     handoff: to the route's `escalate` plan, or else to a stronger route's first choice. A route whose
     backup is `stop` and has no `escalate` stops instead, and `baton continue` can pick it up.
   - **Checks failed:** judged on the worker's final `CHECKS:` line, or else its last test run. A
     test that failed midway and later passed is fine; a test that already failed before any edit
     is reported separately and not counted; `CAUSE_NOT_FOUND` counts as a failure. A test that
     Codex's sandbox stopped (no network, not even localhost) didn't run: it counts as neither,
     and goes on the "NOT run here" list with the worker's `NOT_RUN:` lines, until a later worker
     runs the same command and it passes. The first
     failure is retried in the same session. After two, the route moves up to its `escalate`
     plan, or stops.

10. **The report** is under 10 lines when the run changed files, and ends with the useful lines of
   the worker's answer, never on a line that only introduces a list. When the run changed no
   files, the answer is the result, so the report prints all of it, without the worker's
   `CHECKS:`, `ALREADY_FAILING:`, `RUN_YOURSELF:` and `NOT_RUN:` lines. An answer over 60 lines is
   saved as `answer.md` in the run folder; the report prints the first 60 and gives the path.
   `baton show` always prints the whole answer. Everything else stays in the run folder.

## Picking a run back up

`baton continue` finds the newest unfinished run for the project you're in, including runs whose
baton process died, which show as "interrupted". You can also name a run by its full id or its
first 6 or more characters; runs in other projects are never picked. Any other argument is your
answer, so a short answer like `2` can't be mistaken for a run. It resumes the same session where
it can.
It never balances again: a run stays on the tool it's on.
`--switch` hands the run to the other plan with a full handoff, or to the next of three choices, skipping one that was
out or can't run. That's for when a worker was cut
off, or when a real limit wasn't recognised because the wording changed.

`baton dismiss <run-id>` notes `dismissed` in the run's `state.json` and changes nothing else: the
status, `updated` time and history stay. The dashboard leaves dismissed runs out of "Needs you",
`baton status` leaves them out of its "waiting for you" reminder (they stay in its list),
and `baton continue` with no run id passes over them. Continuing one by id removes the note.
`--undo` removes it too.

`baton stop` (`jobs.py`) notes in the run folder that you asked, then sends the run's baton a polite request to end.
That baton stops its worker and everything the worker started, saves, and ends with the status "stopped". If it's stuck
or already gone, `baton stop` does that work itself. Each process is known by its number and the time it started,
and both must match before a signal is sent, so another program that later got the same number is safe.

`--background` starts baton detached and returns at once; `baton wait` prints the report. The
chat skills use this so a long run can't be cut off by a chat's command timeout.

## The app

`baton app` is one small web server (`app.py`) and one page (`app.html`), which asks it for news every 1.5 seconds.

- **Every request** is checked before anything else: its Host must be the server's own `127.0.0.1:port`, a POST must name
  the page itself as its Origin, and the cookie must hold this launch's secret. The secret is never written to a
  file. A second `baton app` asks the first to open its page again.
- **Watching** (`watch.py`) only reads run folders, so a job shows up the same way wherever it was started. It reads a
  `state.json` again only when it changed.
- **A chat** (`chats.py`) is one file, `~/.baton/chats/<id>.json`. Your message goes to `claude -p` or `codex exec`
  with every built-in tool turned off and one small server of baton's own (`reader.py`), which lists, reads and
  searches files in that one project. `BATON_WORKER=1` is set as for workers. If a tool ever reports that it has
  or used anything else, baton stops it. That the real programs obey this was checked with real calls to both.
- **Sessions.** Each model resumes its own session, and gets only what it hasn't seen: reports, refusals, and what the other
  model said. A lost or broken session, or the backup's first message, gets the conversation so far (the newest 60,000 characters).
- **A job request** is a fenced block marked `baton-job` holding JSON with `task` and `touches`, and nothing else. A
  request with any other key is dropped, and the page says so. A route name in front of the task is removed. Baton then compares `touches` with the jobs
  this project's chats have running; not knowing counts as overlapping. The job is started with
  `baton run -- <task>` in its own session, so nothing that ends the app ends it.
- **Reports.** Once a second the app looks at the jobs its chats started. One that ended gets its report posted once, also
  if it ended while the app was closed. One that never became a run is shown as refused, held back or
  failed, from baton's exit code and words. `--reviewed` is added only by your button, and only to a task baton refused in that chat.
- **Answer, retry and hand over** are `baton continue` in the background, and the page waits until it's going or says why not.

## The files

| File | What's in it |
|---|---|
| `bin/baton` | The launcher you symlink onto your PATH. |
| `baton/cli.py` | Commands and flags, and `wait`. |
| `baton/config.py` | Finding the project, loading and checking config, reading `"model effort"` plans. |
| `baton/router.py` | Refusals (every pattern match, then the sorter's "asks or only mentions" check, and `--reviewed`), route prefix, `--route`, the sorting call and the unsure rule. |
| `baton/finding.py` | How many searches and files a run needed before its first edit, for `baton show` and `baton stats`. |
| `baton/areas.py` | Areas: which part of the project a task is about, the worker's "where to look" section, and files earlier runs changed there. |
| `baton/balance.py` | Balancing: whether a run starts on the first choice or the backup, from the plans' reported usage. |
| `baton/tools.py` | Finding `claude`, `codex` and `grok`, the clean environment, the exact commands, the sorter's one-shot call, the usage check, asking Grok for its plan usage. |
| `baton/workers.py` | One attempt: start the worker, read each tool's events into the same few facts, judge how it ended. |
| `baton/engine.py` | What happens after each attempt: switch, retry, move up, stop. The short report. |
| `baton/prompts.py` | Everything baton tells workers, and the app's chat. |
| `baton/runs.py` | Run folders, `state.json`, `handoff.md`, the limits log, the usage-check log, and Grok's lock and temp-folder note. |
| `baton/overview.py` | `status` and `stats`, and finding a run by id. |
| `baton/usage.py` | `baton usage`: plan usage as each tool reported it (Grok's last answer is kept in `~/.baton/grok-usage.json`), runs in the period, the last 10 runs. |
| `baton/proof.py` | `baton show`: one run's models asked for and reported, sessions, files, tests and handoffs. |
| `baton/dashboard.py`, `baton/dashboard.html` | `baton dashboard`: the same data as `baton usage` and `baton show` in one page, saved as `~/.baton/dashboard.html` (600). |
| `baton/app.py`, `baton/app.html` | `baton app`: the local server, who may ask, the project picker, the buttons, and its page. |
| `baton/chats.py` | The app's chats: asking the model, job requests, the backup, reports. |
| `baton/reader.py` | The chat's only tool: list, read and search one project's files. |
| `baton/watch.py` | What the app shows about runs: the list, one job's timeline, what you can do to it. |
| `baton/jobs.py` | Background jobs: starting one detached, and stopping a run with its worker. |
| `baton/limits.json`, `limits.py` | The usage-limit wording for each tool, Grok's "too many requests" wording, and the code that matches them. |
| `skills/` | The Claude Code and Codex skills that make chats hand work to baton. |
| `tests/` | Tests, and the pretend `claude`, `codex` and `grok` they run against. `test_refusals_live.py` is the one exception: when you set `BATON_LIVE_JUDGE`, it asks the real sorter models about invented tasks. |

## A run folder

```
~/.baton/runs/20261222-104614-6d5c/
  state.json             everything baton knows, rewritten as events arrive
  handoff.md             what a backup model is given
  note.md                the worker's own note
  events.jsonl           every raw event from every attempt
  attempt-1.prompt.txt   exactly what each attempt was told
  attempt-1.stderr
```
