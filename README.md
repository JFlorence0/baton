# baton

> **Early.** Baton is new. It has a test suite and has been run for real on small tasks, on one Mac,
> and its local Qwen workflow is still being tried. Read [What isn't proven yet](#what-isnt-proven-yet)
> before you rely on it.

Baton routes coding tasks and helps you use hosted models less. With local work enabled,
**Qwen runs on your computer through Ollama**. This repo uses it for quick standalone
questions in the app and puts it first on the `bulk` route, which covers work like
renames and text swaps. The [Qwen trial](#30-day-qwen-trial) can also try eligible
project questions and edits with a clear file scope.

**Claude Code and Codex** still handle harder work, reviews and configured fallbacks.
Automatic sorting uses Codex (`gpt-6-luna`), with Claude (`haiku`) as backup. The trial
uses the Codex plan for grading. When a worker hands off, the next one gets a note.
See [Balancing](#balancing) for how plan usage affects hosted routes.

The shipped config starts with Claude and Codex. To turn on local work, install Ollama
and the configured Qwen model, then set `simple_chat` or a route slot to
`ollama:local default` in your project's `.baton.json`.
See [Ollama](#ollama) for setup and [Swapping the local model](#swapping-the-local-model)
for the model settings. [Grok](#grok) is also available as an optional third route choice.

Here's a hosted handoff when Claude runs out of usage.

```
$ baton run "the shopping list export does nothing on Android"
baton → feature: sonnet medium (claude), backup gpt-6.2-sol medium (codex) · gpt-6-luna: a bug with an unknown cause
baton: sonnet hit its usage limit; handing over to gpt-6.2-sol medium (codex).
baton 20261222-104614-6d5c · feature · done
models: sonnet medium [claude-sonnet-5-6] → gpt-6.2-sol medium [gpt-6.2-sol]
files: 2 touched: src/shoppingList/export.ts, src/shoppingList/export.test.ts
tests: last run passed: npx vitest run src/shoppingList/export.test.ts
log: /Users/you/.baton/runs/20261222-104614-6d5c
```

**Hosted calls use your own Claude and Codex plans.** Baton starts the `claude` and `codex`
programs you already have. With subscription sign-in, those calls count against your
plans like other sessions do. To keep runs off API billing, baton removes exactly four variables from the
environment of every worker and sorting call: `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `OPENAI_API_KEY` and
`CODEX_API_KEY`. It doesn't cover anything else: a key or helper saved in Claude Code's own
settings, Codex signed in with an API key instead of a ChatGPT plan, or a cloud setup such as
Amazon Bedrock or Google Vertex AI still applies. Check how each tool is signed in.

**Claude calls load no MCP servers.** Every Claude call baton makes (workers, the haiku sorter
and usage checks) starts with `--strict-mcp-config --mcp-config '{"mcpServers":{}}'`, so your
own MCP servers and connectors aren't loaded and a worker can't use them. Set
`"claude_strict_mcp": false` to load them. With no servers, Claude Code puts its own `Artifact`,
`ArtifactComments` and `ArtifactData` tools in their place, and sends them in full, while a
connector's tools are held back until a worker searches for them. On one Mac that made a
worker's first turn bigger, not smaller: 40,670 tokens against 34,718. A coding worker has no
use for artifacts, so `claude_denied_tools` blocks those three as well, which brought the same
run down to 27,379. A project with its own `claude_denied_tools` should list them too.

Python 3 standard library only, about 11,200 lines, plus one HTML page for `baton app` and one for the dashboard.

## What you need

- Python 3.9 or newer. The tests pass on 3.9.6 (the lowest tested), 3.12, 3.13 and 3.14, on macOS.
  Linux should work but is untested; Windows is untested.
- [Claude Code](https://docs.claude.com/en/docs/claude-code) (`claude`), signed in with a Claude plan.
- [Codex](https://github.com/openai/codex) (`codex`), signed in with a ChatGPT plan. If it isn't on
  your PATH, baton also finds the copy inside the Codex VS Code extension.
- You can use the shipped routes with just one of those tools. Each route uses the
  available choice.
- Optional for local work: Ollama running at `127.0.0.1:11434` with the configured model
  installed (`qwen4:35b-a3b-nvfp4` by default). See [Ollama](#ollama).
- Optional: [Grok Build](https://grok.com) (`grok`), signed in with `grok login` ([Grok](#grok)).

## Install

```sh
git clone https://github.com/JFlorence0/baton.git && cd baton
./install.sh
```

The script shows what it will do and asks first. It only makes three symlinks and changes no settings:

| Link | Points to | Why |
|---|---|---|
| `~/.local/bin/baton` | `bin/baton` | the command |
| `~/.claude/skills/baton` | `skills/claude/baton` | so Claude Code chats hand work to baton |
| `~/.codex/skills/baton` | `skills/codex/baton` | so Codex chats hand work to baton |

`./install.sh --remove` takes them away again. It only removes links that still point into this
folder, so run it before you move or delete the folder.

For local work, follow the separate [Ollama setup](#ollama) after installing baton.

## What baton saves

Baton keeps its run history and app data in `~/.baton/`.

- `runs/<id>/`: each run's task, the full prompt each worker was given (including your
  CLAUDE.md or AGENTS.md), every raw event the workers printed (which includes what they read and
  the output of commands they ran), baton's handoff note and the worker's own note.
- Local attempts also record the model, elapsed time, result and any hosted fallback.
- `runs/<id>/start/`, `changes.json` and `changes.diff.json`: private copies of the files that had uncommitted changes when
  the run started (up to 2 MB each and 60 MB in all, never hidden or ignored files), and the lines the run changed since.
- `runs/<id>/test-results/` holds later test results. Each private file records the job, project, checkout fingerprint,
  command, targets, time, source, outcome and, for an observed run, exit status and parsed counts when available.
  Terminal output stays out of these files. Keep secrets out of commands.
- `runs/<id>/start/project.json.gz` and `end.json`: names, sizes, times and hashes of the project's files when the job
  started and ended (hidden files by size and time only), so an undo can tell what the job changed. `runs/<id>/undo/`:
  the job's version of what an undo put back, as copies and a patch.
- `jobs/`: the output of background runs. `limits.jsonl`: every usage-limit message seen.
- `commands.json`: your terminal dictionary, including full shell commands, working folders, argument names, categories and ready words.
  `terminals/<id>/` keeps the definition and values each command started with, its status and up to 2 MB of recent output.
- `grok.lock`: which run has Grok's turn, while a Grok worker runs.
- `sorter.jsonl`: every call to the sorter: when, for which project and run, the model and its tokens. Not the task.
- `runs/<id>/plan.md`: the whole plan, for a run that only planned.
- `checks.jsonl`: every usage check baton made before balancing (one tiny Claude call each) and
  what it reported.
- Each run also keeps the plan-usage report Claude Code printed, if any, for `baton usage`.
- `runs/<id>/answer.md`: a worker's answer, when the run changed no files and the answer is
  longer than the 60 lines the report shows.
- `chats/<id>.json`: each chat in `baton app`, with its jobs' reports. `app/`: the app's settings, and the last
  plan usage Claude reported in a chat. For each reply the chat keeps numbers only: time, model, size, tokens, the break before it, and whether the new-chat tip showed or was used. Claude Code and Codex also keep the chat's sessions in their own folders,
  like any other session.
- `chats/<id>/`: the pictures you added to that chat. `chats/waiting/`: ones whose message wasn't sent yet, cleared when the
  app starts. `runs/<id>/pictures/`: a job's own copies.
- `dashboard.html`: the page `baton dashboard` last built. It holds the tasks, answers and proof
  of the last 30 days' runs, so it is private like the rest (600).

While a Grok worker runs, its handoff note is in a private `/tmp/baton-note-…` folder, because Grok's sandbox
can't write in `~/.baton`. Baton copies the note into the run folder as it changes and removes the folder afterwards.

Folders are made readable by you only (700) and files likewise (600). Baton fixes older ones each
time it runs. Prompts and context for hosted calls go through the selected tool.
A chat you delete in `baton app` can be restored for 14 days. After that, only numbers
are left of it and its jobs, so the totals in `baton stats`,
`baton usage` and the dashboard stay the same (see [Deleting chats](#deleting-chats)). To delete one run by hand, remove its
folder; to delete everything, `rm -rf ~/.baton`.

## A two-minute example

This example uses the shipped routes. To try a local `bulk` worker, set up Ollama and
set `routes.bulk.first` to `ollama:local default` in the copied config. Keep a hosted
backup. See [Ollama](#ollama) for the setup.

```sh
cd your-project
cp /path/to/baton/baton.example.json .baton.json   # then edit the routes to suit you

baton run "rename getUser to fetchUser everywhere" --dry-run   # asks the sorter and shows the route and commands; starts no worker
baton run "bulk: rename getUser to fetchUser everywhere"       # names the route directly
baton status                                                   # recent runs in this project
baton continue                                                 # pick up the latest unfinished run
baton stats                                                    # runs, tokens, limits and backups per route and tool
```

A task with quotes, `$`, backticks or several lines is safest on stdin, where the shell reads none
of it. The chat skills always send tasks this way:

```sh
baton run - <<'BATON_TASK'
feature: show "serves 4" on each recipe card
and keep the $ prices as they are
BATON_TASK
```

Or, in a Claude Code or Codex chat in that project, just ask for the change. The skill sends real
work to baton and answers quick questions itself. If a chat dies, open the other tool and say
"continue".

## Commands

| Command | What it does |
|---|---|
| `baton run "<task>" [--route NAME] [--plan FILE [--part]] [--plan-only] [--picture FILE] [--area NAME] [--dry-run] [--no-balance] [--background] [--reviewed]` | Route and run a task. `-` as the task reads it from stdin. `--plan` gives the worker a spec or plan to follow, and with `--part` the task is one part of it. `--plan-only` writes a plan and changes nothing (see [Planning first](#planning-first)). `--picture` gives it a picture, and can be repeated. `--area` names the part of the project it's about (see [Areas](#areas)). `--no-balance` starts on the first choice whatever the plans' usage. `--reviewed` runs a task baton refused, for that one run, once you've checked it only mentions the action (see [Refusals](#refusals)). |
| `baton continue [RUN] ["answer"] [--switch \| --stronger] [--background]` | Resume the latest unfinished run here (or RUN). Give an answer if it is waiting for a decision; `-` reads it from stdin. RUN is a full run id or its first 6 or more characters, from this project; anything else is taken as your answer. `--switch` hands it to the route's other choice, or to the next one when it has three. `--stronger` uses the same upgrade as failed checks, if available. |
| `baton stop [RUN]` | Stop a running run and its worker, and save it so `baton continue` picks it up where it left off. Without RUN it stops the one running here. It only ever stops processes baton started. |
| `baton wait [RUN]` | Wait for a `--background` run (up to 9 minutes per call) and print its report. |
| `baton status [--all]` | Recent runs in this project. |
| `baton test RUN 'command'` | Confirm and run a [test for a finished job](#checking-a-test-after-a-job) locally. Use the full job ID. |
| `baton stats [--all]` | Runs, tokens, limits hit, backups used and moves up, per route and tool, all tokens with compaction, helper agents, sorter calls and chat replies apart, and how much workers look around before their first edit, with and without an area. For the app's chats: average size, what's re-read after long breaks, and how often you used "Start a new chat". |
| `baton usage [--days 7] [--all]` | Plan usage left as each tool last reported it, the runs in the period (including the ones balancing started on the backup, and baton's usage checks), and the last 10 runs. Read-only. |
| `baton show RUN` | The evidence for one run, including models asked for and reported, balancing, savings, tokens, searches and files read before the first edit, sessions, files, tests and handoffs. Local attempt lines show the model, thinking setting, elapsed time, generation speed when reported and result, plus the fallback destination and reason if hosted work took over. Read-only. |
| `baton dismiss RUN... [--undo]` | Take runs off the dashboard's "Needs you" box and the "waiting for you" reminder in `baton status`, for one that a later run finished, say. They stay in the history with their real status, and `baton show` and the dashboard say they were dismissed. RUN is a full run id or its first 6 or more characters. A run that is running or finished normally can't be dismissed, and one bad id dismisses none. A plain `baton continue` skips dismissed runs; `baton continue RUN` still works and clears the dismissal. `--undo` brings runs back. |
| `baton upload FILE s3://ADDRESS [--dry-run]` | Put one picture at an address the project allows, and check it's live. Never replaces a different file. See [Refusals](#refusals). |
| `baton areas` | Your project's map: each area's files, entries that no longer exist, and files earlier runs changed. Read-only. |
| `baton app` | A page on your own computer to chat, start jobs and watch them live. See [The app](#the-app). |
| `baton app --background on` | On a Mac: start it when you log in, and again if it crashes. `off` stops and removes that, `status` says how it is. |
| `baton app --sign-out` | Sign out every browser that has opened the page. |
| `baton dashboard` | One page with the same numbers as `baton usage` and every run's `baton show`, saved as `~/.baton/dashboard.html` and opened in your browser. Read-only. |

## Check that it's working

Both commands start no worker and ask no model. They only read what's already on disk, except that if you use Grok,
`baton usage` and `baton dashboard` ask it for its plan usage.

`baton usage` shows how much of each plan is left, as the tools themselves last reported it:

```
$ baton usage
Plan usage left, as each tool last reported it (baton never estimates):
  claude 5-hour: 64% left (36% used), resets Thu 07 Jan 16:00 · weekly: 81% left (19% used), resets Mon 11 Jan 09:00 · reported 12m ago in run 20260107-142210-9c1e
  codex  5-hour: unknown (it was 71% used, but that window reset at Thu 07 Jan 13:30) · weekly: 88% left (12% used), resets Sun 10 Jan 18:45 · reported 3h ago in Codex's session files

Runs in the last 7 days (this project): 9
  tool   model that ran           runs tries    input   cached   output
  claude claude-sonnet-5-6           6     7      41k     820k      18k
  claude claude-opus-5-6             1     1      12k     190k       6k
  codex  gpt-6.2-sol                 3     3      35k     410k       9k
  handoffs 1 · moves up 1 · failures 1 (checks_failed 1) · waiting for you 0 · started on the backup by balancing 1
    20260107-110512-4a7b  feature: Claude is 81% used and Codex is 22% used, more than 20 points apart, so starting on gpt-6.2-sol medium (codex)
  usage checks (tiny Claude calls to refresh its numbers before balancing): 2 (haiku low), 2 got a report · input 7k · cached 1k · output 8

Last 9 runs (this project; `baton show <id>` for the evidence):
  01-07 14:22  fix the timer on the cooking …  feature    claude-sonnet-5-6      passed             done            20260107-142210-9c1e
  01-07 11:05  add servings to the shopping…  feature    gpt-6.2-sol            passed             done            20260107-110512-4a7b
  ...
```

- **Where the numbers come from.** Claude Code reports usage during worker runs, app chats and
  usage checks. Codex writes its usage into its
  own session files (`~/.codex/sessions`), so the Codex line also reflects your own Codex chats.
  Baton reads only the usage lines near the end of the newest few files, and never a login file.
  Grok doesn't save its usage, so if you use Grok, baton asks the `grok` program each time.
- **How old it is.** Each line says when the number was reported. If a window has reset since,
  the old number no longer applies, so it shows `unknown` with what it last was. With no report
  at all, it shows `unknown`. Baton never fills in a number itself.
- **When a plan runs out.** A window at 100% says `LIMIT HIT`, and the line ends with when a baton
  run hit the limit, until a newer report arrives. Codex's last line at a limit has no numbers in
  it; baton skips it and keeps the ones just before.
- **Compare with the tools.** Type `/usage` in a Claude Code chat, and open Codex's own usage page
  (or type `/status` in a Codex chat). The percentages and reset times should match what baton
  shows, allowing for anything you've used since baton's number was reported.

`baton show` is the record for one run, built from what the tools reported, not from what baton
asked for:

```
$ baton show 20260107-110512
run 20260107-110512-4a7b · feature · done
mismatches: none
task: add servings to the shopping list
route: feature, because gpt-6-luna: a new feature in one area
balance (usage gap): SHIFTED to the backup
  balance: Claude is 81% used and Codex is 22% used, more than 20 points apart, so starting on gpt-6.2-sol medium (codex)
  the numbers behind it, as the tools reported them:
    codex: 5-hour 22% used, resets Thu 07 Jan 14:40; weekly 12% used, resets Sun 10 Jan 18:45 · reported 10:52 in Codex's session files
    claude: 5-hour 81% used, resets Thu 07 Jan 13:00; weekly 30% used, resets Mon 11 Jan 09:00 · reported 11:05 in a usage check (haiku)
    usage check: haiku low, ok, Claude Code reported claude-haiku-5-5
attempts:
  1. backup   asked for gpt-6.2-sol medium (codex); Codex reported gpt-6.2-sol, effort medium
     session 0193c7d2-6a4e-7f10-b5c8-2e9f41d06a77 · done
     started on the backup by balancing (see balance above)
files touched (from the workers' own events):
  src/shoppingList/servings.ts
  src/shoppingList/servings.test.ts
test runs (from the workers' own events, oldest first):
  passed  npx vitest run src/shoppingList/servings.test.ts
final answer:
  Added a servings field to each shopping list item and a test for scaling it.
handoff note: /Users/you/.baton/runs/20260107-110512-4a7b/handoff.md
raw log: /Users/you/.baton/runs/20260107-110512-4a7b/events.jsonl  (prompts: attempt-N.prompt.txt, errors: attempt-N.stderr)
```

`final answer:` is the last worker's whole final message, without the `CHECKS:` style lines it
writes for baton.

When a tool reports a different model or effort from the one baton asked for, the second line
says `MISMATCHES` and each one is marked `MISMATCH:` under its attempt. A model the tool never
reported shows as unconfirmed, never as a match. Each session ID is the tool's own, so you can find
the same session in Claude Code's `--resume` list or in Codex's session files.

These commands show what ran and what the tools reported. They don't measure money or usage
saved, and baton makes no claim about either.

## The app

```sh
baton app
```

opens a page in your browser where you chat about a project, start jobs and watch them, instead of waiting in an
editor. Ctrl-C closes it. Jobs carry on without it, and the next `baton app` shows everything as it is by then.

- **As an app.** "Install app", under Settings at the bottom left, gives it a window and a Dock icon of its own, in Chrome. In Safari it's File > Add to
  Dock. It always uses port 8377; if another program has it, `baton app` says which. Nothing is kept for offline use.
  - In Chrome, baton's header can take the place of the title bar: press the small arrow at the top right of the window once ("Hide title
    bar"). No arrow? Close the app's window and open it again. Chrome keeps its own few buttons there, and the empty part of the header drags the window.
- **The top bar** has, from the left, the project tabs, the project list, Chats and Dashboard, and how much of each plan is used. The logo is there
  only when the header is the title bar, just after the window's buttons. In a narrow window the project names get shorter first.
- **The sidebar** has the 5 newest chats, and any other that runs or needs you. "Show more" gives 10 more, and "All chats" opens the whole list, with
  each chat's last activity, jobs and status. The search looks through this project's chat titles, messages and job titles as you type, on
  this computer only, without a model. The job count beside a chat, such as "3 jobs", opens and closes the list of its jobs.
- **The dots** say how a job is doing. Point at one for the words.
  - Orange with a "!", pulsing: it needs you, failed or didn't finish. Blue, pulsing: it's running.
  - Green: it finished and you haven't opened it yet. It pulses for the first 10 minutes. Opening its chat, or the job itself, turns it into
    a small quiet one, and baton remembers that. What finished before baton had these dots counts as opened.
  - Small and grey: it was stopped or dismissed, or baton saw to it.
  - A chat shows the most urgent one of its jobs, in that order, and none when there's nothing to look at. With Reduce Motion on, nothing pulses.
- **Always ready, on a Mac.** "Start when I log in", under Settings > App > Options, or `baton app --background on`. It's off until you
  turn it on. It then runs without a Terminal window and `baton app` only opens it. Its log is `~/.baton/app/log.txt`, 1 MB at most.
  - It uses the PATH from when you turned it on, and nothing else your shell sets except the language and where Claude and Codex keep their
    settings. If a tool moves, turn it off and on again from a Terminal.
  - macOS protects Desktop, Documents and Downloads. If your projects or baton are there, it asks whether `python3` may use
    them, which counts for anything run in the background with that same Python. If it's not allowed, baton says which setting to change.
  - Turning the switch off leaves the running one alone until you log out; `baton app --background off` stops it at once.
- **Updates.** When baton's code on this computer changes, the page says "Update ready". Restart it when you like: it first checks that the new
  code starts, waits for a chat's reply or a job that's starting, and then comes back with your open chat and what you hadn't sent.
  Jobs aren't touched. It never looks online for a newer version.
- **Projects.** Tick up to 3 in the project list, and each gets a tab to the left of it. Baton remembers them. With one ticked there are no tabs, and
  the list's button has its name. "Add folder" takes any folder with a `.baton.json`. Chats, jobs and file reading stay inside the project whose tab is open.
  - Each tab keeps its open chat, where you had scrolled to, and the words and pictures you haven't sent, until you close the page. An update
    of baton keeps them too.
  - A tab shows the most urgent dot of its project. An orange dot on the list's button means that a project without a tab needs you.
- **The chat** runs on your plans, like the workers: `chat` in the config, `sonnet medium` first and `gpt-6.2-sol medium`
  as backup. When the first hits its limit, the backup carries on from the saved conversation, until the
  time Claude gave for its reset, or for 5 hours. The chat can read the project's files and look at its git. It
  has no tool that changes files or git, runs your commands or goes online, and it doesn't load your skills,
  hooks or connectors.
- **Pictures.** Drop them on the chat, paste with Cmd+V, or press "Add pictures": PNG, JPEG, WebP or GIF, up to 8 per
  message, with or without words. They also go with "Send straight to baton" and with your answer to a job's question. The page
  shrinks large ones to 2000 pixels on the long side (a GIF that is shrunk becomes a still picture). Click one to see it full size.
  - Each chat model gets a picture once per session. When a backup or a new session takes over, it gets the chat's latest 8,
    and is told which older ones were left out.
  - The chat can attach its own pictures to a job. The job keeps copies, so a handoff, a retry or an answer still has them. The
    sorter is only told that there are some.
  - A model that can't see pictures is skipped for that job, and the report says so. Codex's own list says which of its models can.
    Grok opens the files itself, so baton checks that it opened each one before its first edit.
- **Talking.** Press "Talk" next to the message box or a job's answer box, or Control+Shift+L, and your words appear at the
  cursor as you say them, lighter until the browser is sure of them. You can edit meanwhile, and nothing is sent until you send it.
  Press it again or Escape to stop. It also stops when you send, switch chat, job, project or view, or after a minute of silence.
  - The browser does the listening, on this computer. Baton never gets, saves or logs sound. The first time, the browser may have
    to download a language pack; the page asks you before that.
  - If it can't be done on this computer, the page says who would get the sound of your voice online and asks. That's off until you say yes. The
    choice and the language are under Settings > Voice, and are kept in that browser.
  - It needs a browser with speech recognition, such as Chrome. Elsewhere there's no button, and the page points to the Mac's own Dictation.
- **A new chat in time.** Each message makes the model re-read the whole chat. Above the message box is how much that is, as the tool itself
  reported it for its last request. From 50k tokens the page suggests a new chat once the work is done or you've been away over an
  hour, and over 120k always, as a warning. The numbers are `chat_size` in the config. It never blocks sending.
  - "Start a new chat" opens one with a "Carried over" note, made without a model: open checklist parts, the last 5 jobs, what waits for you and
    the last 6 messages, in under about 2,000 tokens. When they don't fit, the chat's answers are shortened before your own words. Something
    decided earlier than that isn't in it, so add it yourself. You can change or remove it. Your unsent words and pictures move along, and nothing is sent until
    you send it. The old chat stays, and its running jobs still report there.
  - The size belongs to the model's session in use. After a switch to the other model, or an answer you stopped, there's a new, shorter session, so
    the size and the tip are gone until its next reply.
- **While it answers**, you see each file it reads, each search it makes and each git lookup. The answer itself
  arrives in one piece.
- **Starting a job.** The chat writes a request, and baton starts it as an ordinary background run, with every refusal,
  route and limit. The chat can't pick the route. "Send straight to baton" skips the chat model.
- **Route and local wait limit**, beside Send. They apply to the message you send, to the jobs and plan parts that come from it, and go back to
  Auto once it's sent.
  - **Auto** is baton's usual choice.
  - **Prefer Qwen** asks a permitted Qwen choice first. It never enrolls a project, extends a trial, widens its paths or takes sensitive work.
    When it can't be honored, you're told why.
  - **Fastest** compares the measured time to a usable result, including queueing, grading and takeovers. It needs 10 comparable finished
    results for Qwen and for a hosted model. Without them it takes the hosted choice, if one is available.
  - **Local wait limit**, 1 to 60 whole minutes, empty by default. It covers waiting in the local queue and Qwen's work, separately for each job
    or reply. When it runs out, baton stops Qwen safely and hands over to an eligible hosted model.
  - While a request waits for Qwen, you see its place in the queue, how much of the limit is left and a Stop button. A start estimate appears only
    when there are at least 10 recent times for everything ahead of it.
- **Keep going**, a switch above the message box, on by default for each chat. Baton works through everything you asked for without waiting for you
  between jobs. See [Keep going](#keep-going). With it off, only jobs that touch different parts of the project start together. Otherwise the first
  one starts, and the next waits for your click.
- **Big work gets a plan first.** When work is hard and likely to change more than about 15 files, the chat asks for a planning
  job on the `hard` route. It can't change anything. You see the whole plan in the chat, its parts go on the checklist and start right away, and its
  major decisions are asked all at once. With Keep going off, no other job of that chat starts until you've written after the plan. Each part's job gets
  the whole plan and is sorted like any other task. The chat model judges what is big; baton enforces the rest. A new chat takes an unfinished plan along. Turn it off with
  `plan_big_chat_work` ([Using less](#using-less)).
- **Refusals.** Only you can override one, with the button under it. The worker's restrictions still apply.
- **Upload cards** show the picture and where it will go. Press **Upload** to send it to S3.
  Jobs that need it wait until it's live. See [Refusals](#refusals).
- **A job's card** is in the chat that started it and on top of the job's page. It shows how the job is going, its tasks, the
  files and lines it changed, its tests, and what you have to do yourself, if anything. You can stop it, try it again, hand it
  to another model or answer its question there. The chat reads the job's report with your next message.
  - The title, summary and tasks are the worker's words. Files, lines, tests, time and model are what baton saw. If a test
    still failed when baton last saw it run, the job is "Not finished", with one exception. When every task is done and the worker
    reports that each failing test was failing before the job, the card says "Done, check a test" and names them. Baton
    didn't see that itself, so look at those tests. It doesn't take the worker's word if it saw the test pass earlier in the job.
  - Lines are compared with how each file was when the job started, so earlier changes don't count. "Count unknown" means a binary,
    hidden, ignored or very big file, or a project without git. "Shared" means another job changed that file at the same time.
  - Older jobs have no task list or line counts, so their cards leave those out.
- **Copying.** The small icon at the bottom left of a reply, a plan or a job's card copies all of it as Markdown, to paste into another
  AI. A reply is copied exactly as written. A job's copy has everything its card shows or folds away, and the worker's full answer.
  Baton's run id and log path are left out, and your home folder is `~`. The worker's own words stay as they are.
- **A job's page** also has the changes themselves, the full report (route, plan usage, blocked commands, the worker's whole
  answer, proof) and all activity live. After 3 minutes without activity it says so; that can be normal.
- **Bigger work.** When it takes several jobs, the chat keeps a checklist of its parts at the top. Baton marks each part from its
  job, and says what a part that hasn't started is waiting for. The chat can add and rename parts, and change or remove ones that haven't started.
  You can tick, untick or remove any. The small arrow folds it away.
- **Jobs started elsewhere**, such as from VS Code, are under "Other jobs" with the same buttons, while they run or wait for you.
  The rest, also those that failed or were stopped, are behind "Show done".
- **Sounds**, on by default: one when a job finishes or a chat reply is ready, another when a job needs you, stops on a
  problem or didn't start, or the chat couldn't answer. A chat that keeps going is only heard when it needs you and once at the end. They cover every project and jobs started elsewhere, and on a Mac they play even with
  the page closed, as long as `baton app` runs. What stops within 2 seconds makes one sound, and "needs me" wins. A job you
  stop or dismiss, or a change of model, makes none. Turn them off, set the volume or pick other built-in sounds under
  Settings. On other systems the open page plays a simple tone, after you've clicked in it once.
- **Notifications**, if you allow them under Settings, while the page is open. A dot on Settings says when they're blocked. Each says which chat the job belongs to and how many of its
  jobs still run, and opens the job when you click it. Browsers slow down a hidden tab, so one can be
  up to a minute late.

### Checking a test after a job

On the job card, find the suggested command under **For you** or **Run or record a test**.
Choose **Open in terminal**, check the command and project, then press **Enter** to launch it.
Editing the draft unlinks it. Commands typed into the ordinary terminal stay private to that session.
If you've already run the test on this checkout, choose **Record result**, check the target and select
**Passed** or **Failed**. The card labels those results **User-reported** and local launches **Baton-observed**.

From the project folder you can also run a matching test using the full job ID and one quoted command.
For example, replace the example ID with yours and answer `y` at the prompt.

```sh
baton test 20261222-104614-6d5c 'python3 -m unittest discover -s tests -p "test_refusals.py"'
```

Both local launch paths work without a hosted worker. An observed pass needs a successful exit and a positive
test count. A pass for `test_refusals.py` leaves `test_areas.py` and `test_app_page.py` open. A later failure
reopens the matching check. Compound commands, interrupted tests and uncertain coverage cannot clear warnings.
The card and checklist reflect current results while the original worker report stays as written.
After a checkout change or a job continuation the old results remain visible with a reason. Git projects use
the branch, commit and details of changed and untracked files. Git-ignored files are outside that comparison.

### Terminals and Git

The chat sits next to the sidebar. The 400px **Terminals** panel is on the right, with Git first.
Below 1360px, use **Terminals** above the chat to open it and Escape to close it.

**Git → Terminal** opens your interactive login shell in the selected project's folder, even
outside a Git repository. Try `pwd`, then `read answer && echo "$answer"` and type a reply.
Commands such as `git add`, `git commit`, `git push` and `docker image ls` run as you, with
your account's permissions. You can change folders and access files outside the project.

Use **Ctrl-C** to interrupt a command. Drag the lower right corner to resize the text display.
While typing, Escape goes to the shell and Shift-Tab moves focus back to the buttons.
**Status** brings back Git and **Details**. Choose **Terminal** again to resume the same shell.
**Close shell**, changing projects (even in another tab), reloading or leaving the page, and
restarting the app end the session. The app also closes the shell if it loses contact with the
page for three minutes. Finish any work you want to keep before switching projects.
Baton keeps shell output out of chat, worker inputs and saved-command logs. Your shell may
still save command history.

**Saved commands** and their cards below Git are shared across projects.

1. In **Settings**, open **Terminal dictionary** and choose **+ Add command**.
2. For a first try, name it `Baton sample` and enter `printf '%s\n' 'Baton sample is ready'`
   in **Command**. Use the suggested project folder or enter an existing full path or a path
   starting with `~`. Leave **Ready words** empty to see **Finished** on success.
3. Optionally enter a **Category** such as `docker` or `database-migrations`. Baton saves
   `Database Migrations` as `database-migrations` and groups commands in the dictionary.
   Leave the category blank to put the command under **Uncategorized**.
4. Click **Save**, then **Back to chat**. In **Terminals**, choose **+ New terminal**.
   Choose the category you saved the command in, then choose `Baton sample` and click **Start**.
   You can also type `Baton sample` and click **Start**. Use **Show output** to read what it printed.

**All categories** shows every saved command. Names typed in the Start box ignore case, repeated spaces and one final full stop.

**Passing values to a saved command**

For an Expo project, add a command in **Terminal dictionary**. Set **Name** to `Run simulator`,
**Argument names** to `Simulator` and **Folder** to the project folder. Enter this in **Command** and save it.

```sh
npx expo run:ios --no-install --device "$BATON_ARG_SIMULATOR"
```

In **+ New terminal**, type `Run simulator iPhone Duo` or `Run simulator iPhone 18 Pro` and click
**Start**. You can also pick **Run simulator** and enter just `iPhone Duo` in **Simulator**.
Keep the double quotes around the variable in the saved command. Type the value without adding
quotes. Baton treats quotes, shell characters and spaces inside the value literally.

An exact saved name wins. Otherwise Baton looks for commands that take arguments and uses
the longest name followed by whitespace. With one argument, the rest of the line is its value, including the original
case and internal spacing. With several, list their names separated by commas, for example
`Simulator, Scheme`, and use `"$BATON_ARG_SIMULATOR"` and `"$BATON_ARG_SCHEME"` in the command.
The picker shows one required field per name. Typing the name alone or typing a command with
several arguments opens those fields when you click **Start**.

**Run again** reuses values by argument name and asks for new input if a required name is missing.
Values stay in the private card folder until you close or replace the card. Keep secrets out of
these fields. The program can also print its arguments or expose them in the process list.

**Managing cards**

A name already running keeps its card. Start or **Run again** uses the current saved definition
and replaces the old finished card and output. An active command keeps its original definition.
**Stop** asks the command and its children to shut down. **Close** removes a finished card and
its saved output. Saved commands have no interactive input. Their helper keeps running and records
the result while the app is closed. If the Mac restarts or the helper dies before recording
the result, the card may only know that the command ended.

For supported Docker Compose launches, **Docker is running** means Docker confirmed all expected
containers, including passing health checks where configured. A one-time container can finish
successfully and still count. Detached launches must finish successfully first. For an attached
launch, existing containers count once Compose reports it attached and kept them running.
Ready words, if set, replace the ready line. The card can report a container going down later.
Commands outside the supported Compose syntax run as ordinary commands.

After an hour, the card asks whether you still need Docker. This applies to watched Compose
containers, including detached launches, and simple foreground `docker run` and
`docker container run` commands. **Stop Docker** uses that card’s **Stop** action and leaves
Docker Desktop running. **Keep running** dismisses the question for this run, even after a
reload. **Run again** starts a new timer.

Git **Details** shows working changes and other branches. The unpushed count uses remote branches
already known to this Mac. Reading status makes no network requests. The last push comes from local Git
logs, which commonly expire entries after about 90 days and can be disabled. A squash-merged branch
can still show commits because its original commits are absent from main's history.

On a saved-command card, **Send to chat** appends the
name and up to eight output lines to your draft for review. The lines can contain whatever the
command printed. Claude's file tools and the chat's reader have explicit restrictions. Code run
by Claude or Grok can still read these files as your account and can use the app's local sign-in
key to reach the page. That code can already run commands as you. The added exposure is the saved
commands and their output. Keep passwords and tokens out of both. See [how the panel works](HOW-IT-WORKS.md#the-terminals-panel).

### Deleting chats

**Set to delete** in the sidebar lists this project's chats due tonight. Open a row to read it. A new message, reply or job
activity restarts the 72 hours. Opening a chat leaves the timer alone. At the first midnight after those 72 hours (or exactly
at 72 hours if that's midnight), Baton moves the chat to **Recently deleted**. It uses the clock on the computer running
Baton and catches up when it starts. Chats already overdue when this feature first runs get a full day of warning.

Baton skips chats with unfinished or resumable work, pending decisions or replies, and chats already being deleted or
undone. It also skips chats if it would need to ask about uncommitted changes. Automatic deletion leaves project files alone.

The "⋯" on a chat has Rename and Delete. In "All chats", "Select" deletes several at once.

- A chat goes at once when nothing in it is running and Baton is sure its jobs left nothing uncommitted. Otherwise it asks
  first. Deleting leaves your files as they are.
- With a job that isn't finished you choose **Delete when it finishes** (any other ending than done keeps the chat; "Keep it"
  calls it off) or **Stop, undo and delete**: Baton stops the job, shows what it would put back, and puts nothing back until
  you press "Undo and delete". With several chats selected, those are left out unless you choose for each.
- An undo saves the job's version first, and "Put the job's changes back" undoes the undo.
- Deleted chats wait 14 days in **Recently deleted**, at the bottom of "All chats". "Undo" or "Restore" brings back the chat, not
  files that were put back. After 14 days, or "Delete for good", only numbers are left (this happens while `baton app`
  runs). Claude, Codex and Grok keep their own session files, which Baton doesn't delete.

**What an undo can't put back.** Only files Baton can prove the job changed and can restore exactly are put back; the rest
stays and is listed with the reason:

- files changed by a script, a formatter or you, also when the job had edited the same file before that
- hidden files such as `.env`, and files git ignores
- files over 2 MB, and anything past 60 MB of copies per job
- anything in a project without git, in a repository inside the project, or outside the project
- files committed since the job started, and what the job staged or committed in git
- file times and Finder tags, databases, and anything the job did online
- jobs that started before this version

**Who can use the page.** It listens on 127.0.0.1 only. `baton app` opens it with a code that works once, for a minute, and your browser
then keeps a cookie no script can read, until you run `baton app --sign-out`. The key behind it is in `~/.baton/app/key`, for you alone. A
request without the cookie gets nothing but the logo and the app's name, and one from another website or for another host name gets nothing at all. Text
from models, files and commands is only ever shown as text, and the page loads nothing from the internet. It isn't made for
other devices, and any program running as you could already read `~/.baton`.

**What the chat can read** is the selected project, after links are followed, so none leads outside it. `.git`, `.env` files
(except `.env.example` and `.env.sample`) and key files are left out. What it reads goes to the model, as in any chat. A file could hold text
written to mislead it. The worst that can do is a job you didn't ask for, with a worker's usual limits, and you'd see it start.

**What the chat can see of git**, read only: whether the folder is clean and which files are staged, changed or new;
the branch and how far ahead of or behind the remote it was at the last fetch, and when that was; commits, for all or
one file or folder; what a commit changed and what isn't committed; branches and worktrees. It never fetches, so it
doesn't know what happened online since. It needs git 2.31 or newer.

- Diffs leave out hidden files, and any file that has had a hidden file's content or was renamed to or from one. A
  copy that was also edited before git first saw it can't be recognised.
- In a project that is one folder of a bigger repo, only that folder's files and commits are shown. Branch names,
  ahead/behind and worktree folder names are the whole repo's, and a commit message is shown whole.
- The repo's own settings can't make it run a program (filters, text conversion, external diff, hooks, fsmonitor are
  turned off). So a file that only a filter would call unchanged, as with Git LFS, may show as changed.
- Changes inside a submodule aren't looked at. Author emails are left out. Long answers are cut, and say so.

## Keep going

In `baton app`, a chat asks for all the jobs of your request at once, each with the parts it comes after. The app starts each one when it can. That
takes no model call and no message from you.

- **Up to 5 jobs run side by side.** Jobs that may change the same files run one after another. A job that can't tell which files it will change
  runs while no other job does. Uncommitted changes stop nothing: workers build on them, and are told never to commit.
- **It stops for two things**, and only the parts that depend on them wait:
  - **A migration.** Workers may write one, never run it. You see the file, what's in it and the exact command. Run it yourself, then press "I've run it".
  - **A major decision:** deleting or changing stored data, sign-in, payments, who can see what, anything that costs money, removing a feature, or two
    readings of your request that lead to clearly different results.
- **Anything smaller the worker decides.** It's under "Decided for you" on the job's card and in the summary.
- **A job that fails** after baton's normal retries gets one repair job, with what went wrong. If that fails too, the parts that come after it are skipped
  and the rest carries on. After three failed parts in a row, everything stops and you're told.
- **When every plan is out,** it waits for the reset. When nothing says when that is, it looks every 30 minutes whether a tool has reported room again, without
  starting a model. After 5 hours it simply tries.
- **A plan that runs high is no reason to ask.** Where a route's `balance` is `ask`, the job starts anyway, and that's listed under "Decided for you".
- **The chat model is asked between jobs** only when a worker reports that what it found changes what comes next, or when baton can't read a plan's parts.
- **You can write meanwhile.** The chat answers while jobs run, and can add, change or remove parts that haven't started.
- **"Pause"** lets running jobs finish and starts nothing new. **"Stop all"** stops them too. "Carry on" picks everything up again.
- **At the end** there's one summary: what's done, what isn't, what was decided for you, and what you have to run, in order. Refused jobs, such as a deploy,
  are listed there too. Nothing waits for them.
- **It survives** closing the app, a restart of the computer and sleep. A job that was cut off is picked up in its own session. No job is started twice.

The app has to be running for the next job to start. Jobs that already run don't need it.

## Dashboard

`baton dashboard` puts the same data on one page. It builds `~/.baton/dashboard.html` and opens it
in your browser. It starts no server, no worker and no model call, so it uses nothing from either
plan. The screenshot below is made from invented sample data:

![The baton dashboard, with invented sample data](docs/dashboard.png)

From the top:

1. **Needs you.** Runs that are waiting for your answer or that failed, each linked to its proof
   below. When there are none, there's no box. `baton dismiss <run-id>` takes one off the list and
   keeps it in the history; run `baton dashboard` again to refresh the page.
2. **How much of each plan is left.** A bar per window fills with the percent used, from 0 on the
   left to 100 on the right, and says it in numbers ("10% used", then "90% left" and the reset
   time), with how old the number is. Every bar, 5-hour and weekly on both plans, follows one
   rule: green below 60% used, orange from 60%, red from 85% (`dashboard_orange_from` and
   `dashboard_red_from` in the config). The color is judged on the whole number shown, so a bar
   that says 60% is never green. The weekly bar marks where an even pace would be.
   "▲ running high" is a separate label that follows balancing's own thresholds, so a bar can be
   orange without it, or green with it. A window at 100% says "✕ limit hit" and when it resets
   instead, and the card says when a baton run hit the limit. A window that has reset since its
   last report is a gray striped bar that says `reset`. An unknown number is a gray striped bar that says
   `unknown` and why, never an empty or full one, and never colored. The three colors were checked
   to stay apart for color-blind readers in both light and dark mode, and the number is always
   written next to the bar, so color is never the only signal.
3. **Who's doing the work.** Runs per model over time, by the model each tool reported. The
   Tokens view shows new input and output; cached tokens are left out there because they dwarf
   everything else, and have their own view, "Re-read context". The table below keeps every column.
4. **Is routing working.** Runs by route, with handoffs, moves up, balancing shifts, failures,
   runs waiting for you and usage checks.
5. **Recent runs.** Task, route, model, tests and result. Click one to open its final answer and
   its full `baton show` text.

The filters (today, 7 days, 30 days; this project or all projects) change everything but the
plan bars. The periods count back from when the page was built, so 7 days shows exactly what
`baton usage` shows at that moment. The page doesn't update itself: run `baton dashboard` again
for newer numbers.

It is one file of plain HTML, CSS and JavaScript, with no libraries, and it loads nothing from the
internet. Task text and answers are data, never markup: they go into the page as escaped JSON,
and the page puts them on screen only as text. Its Content Security Policy also lets only its own
script run, so a task containing `<script>` shows as those characters and does nothing.

## How a route is chosen

1. If the task asks baton to deploy, publish, release, run migrations, post or touch production,
   baton stops and shows you the commands to run yourself (see [Refusals](#refusals)).
2. A route name before a colon at the start: `hard: fix shopping list sync dropping offline edits`.
3. `--route NAME` (a chat that knows the route passes this). The app's **Replace exact text** names `bulk` this way. While a
   [Qwen trial](#30-day-qwen-trial) is on, the sorter may still be asked whether such a replacement is sensitive.
4. Otherwise a small hosted sorting call (`gpt-6-luna` at low effort, `haiku` as backup) picks one and says why.
   If it's unsure between two routes, baton takes the cheaper one. When it's unsure about `hard` (your
   `sensitive_route`), it starts on the other choice, but never for sign-in, payments, privacy, sync or changes to
   stored data. Baton takes the task for one of those when the sorter says so or doesn't say, or when words in the
   task do. `baton show` says what it was unsure about. This is the `unsure_hard_lower` setting ([Using less](#using-less)).

The route gives baton its model choices. A route can include an [Ollama](#ollama) worker,
and the active [Qwen trial](#30-day-qwen-trial) can give eligible work a local attempt.

## Planning first

Ask for a plan in the task ("show me the plan and wait for my OK"). The worker reads the code, changes
nothing and stops with its plan, shown in full. `baton continue "go ahead"` carries on in the same
session, so what it read isn't read again. If that plan's usage runs out later, the backup gets the
whole plan and your answer with the handoff. This is an instruction to the worker, not a lock: if it
changes files anyway, the report lists them.

`baton run --plan-only "hard: ..."` is a lock: the worker gets no tool that can change anything (Claude has only Read,
Glob and Grep, Codex a read-only sandbox, and Grok is left out). The plan is printed whole and saved as `plan.md` in the run's
folder. `baton run --plan <that file> --part "part 2: ..."` then does one part of it: the worker gets the whole plan
and does only that part, and the sorter sorts the part by itself. The app's chat does this for you with big work, and starts the parts by itself ([The app](#the-app)).

## Review

**On by default.** To turn it off, put `"review": {"on": false}` in your project's `.baton.json`.

When a worker says it's finished with nothing wrong in its tests, a model from the other company checks the work
before baton calls it done. Codex (`gpt-6.2-sol medium`) checks Claude's and Grok's work, and Claude (`sonnet medium`) checks Codex's.

- **What gets reviewed:** `hard`, `feature`, `backend` and `ui` jobs, and any sensitive job, whatever its route (`sensitive_route`,
  a `sensitive_words` match in the task, or the sorter said so). `small`, `bulk`, `blog` and `docs` jobs aren't, unless sensitive.
  A job that only plans, or changes no files, isn't reviewed.
- **What the reviewer gets:** it starts fresh and can only list, read and search the project's files. It is given the task, your
  answers and pictures, the plan if the job is part of one, the project's rules, this job's own changes and the test runs baton saw.
  It never gets the worker's messages or notes.
- **What happens to findings:** they go back to the same worker, in the same session, once. It fixes each one or says why it's
  wrong, runs the tests again, and the job ends.
- **What you see:** one line on the card and in the report, such as "Reviewed by gpt-6.2-sol: 2 found, 2 fixed", or "Not reviewed"
  with the reason. Findings still open are under "Check this". The full report has the rejected ones with their reasons, and
  `baton show` lists every finding.
- **Stats:** `baton stats` and `baton usage` count, per reviewing model, reviews, findings and what came of them, skipped reviews
  and the tokens, plus the tokens of the fix turns. These numbers survive deleting a chat. The findings' text doesn't.

**Limits**

- **It needs git.** Without it baton can't tell which lines are the job's, so the review is skipped and says so.
- **One review per job, and one fix turn.** The fixes aren't reviewed again. A review that a stop or a crash cut off may be done again.
- **"Files not seen"** counts changed files the reviewer didn't get whole: ones baton isn't sure are this job's or that another job
  changed too, hidden, binary and too-big files, long or withheld diffs, files git ignores or outside the project, and files first
  changed in the fix turn. The full report lists each with its reason. If none could be shown, it says "Not reviewed".
- **It never fails a job.** If the other plan is out, the tool is missing, or the call errors, takes over 10 minutes or can't be
  read, the review is skipped and the job ends as done.
- **It uses your other plan.** Each review is one more call, and the fix turn adds to the worker's own tokens.
- **A review is a second opinion, not proof.** It can miss bugs and can report ones that aren't there.

**The check with real models** plants 5 bugs in tiny throwaway projects, next to correct changes, and makes at most 6 calls in all,
counted in `scratch/live-review/calls.json`. The normal test run doesn't pick it up. Its first command asks no model:

```sh
python3 -m unittest discover -s tests -p live_review.py -k Readiness   # are both programs there, and the network?
python3 -m unittest discover -s tests -p live_review.py                # the real calls
```

It passed on 29 December 2026, and reviews went on by default: **5 of 5 planted bugs caught, no false alarm on the 2 correct changes**,
in 6 calls (all answered).

| Reviewer | Calls | Input tokens | Cached | Output | Cost |
|---|---|---|---|---|---|
| `gpt-6.2-sol medium` | 3 | 5,900 | 77,877 | 885 | Codex gives no dollar figure |
| `sonnet medium` | 3 | 4,928 | 4,956 | 803 | $0.028 by Claude's own figure |
| All | 6 | 10,828 | 82,833 | 1,688 | |

These were tiny projects, so a review of real work reads more and costs more. The calls tried only the reviewer. The fix turn is
tested with pretend tools.

## Using less

To move some work off hosted plans, see [Ollama](#ollama) and the
[Qwen trial](#30-day-qwen-trial). Sorting, grading and hosted fallback can still count against your plans.

Four settings under `savings`, all on. Turn one off in `.baton.json`, as in `"savings": {"read_parts": false}`. Which were on
is saved with every run and every try, so runs with and without one can be compared; `baton show` lists them.

| Setting | What it does |
|---|---|
| `claude_core_tools` | Claude workers start with only Read, Edit, Write, Glob, Grep and Bash, plus any built-in tool you name in `claude_allowed_tools`. No skills, slash commands or helper agents. Your rules files still reach them: Claude Code loads CLAUDE.md itself, and baton hands over AGENTS.md. |
| `read_parts` | Claude workers are asked to search first and read only the part they need of files over about 400 lines, and the whole file when they really need it. It's advice, not a lock. |
| `unsure_hard_lower` | See [How a route is chosen](#how-a-route-is-chosen). Off means as before: the stronger route for sync, auth or payments, the cheaper one otherwise. |
| `plan_big_chat_work` | In the app's chat, hard work likely to change more than about 15 files gets a planning job first ([The app](#the-app)). |

Measured once, with one tiny real call in a real project with a 12 KB CLAUDE.md: a Claude worker started with 23,800 tokens
instead of about 41,600, so about 17,700 fewer (43%). The first number is that call's. The second comes from 110 earlier jobs in the same
project. A worker re-reads its start with every request, so a long job saves that many times over, mostly as cheaper cached tokens.

**What's counted.** `baton stats`, `baton usage` and the dashboard list the workers' tokens, and then, on lines of their own,
compaction (summing up a long session to make room), helper agents, sorter calls, the app's chat replies and usage checks, and everything together.
Claude's own numbers for a job leave out the first two, so baton works them out from its count for the whole session. When a job had both,
the split between them is close, not exact. Helper agents include the small calls Claude Code makes by itself. Codex's numbers have
compaction in them already, and leave out its separate review model, which baton can't see. Runs from before baton counted all this, and ones
cut off before their tool gave its totals, are marked as undercounted.

## Areas

Every task starts a fresh session that knows nothing about your project, so a worker normally
searches before it can work. `areas` in `.baton.json` is a small map that tells it where to start:

```json
"areas": {
  "shopping-list": {
    "about": "the shopping list, its export and offline edits",
    "words": ["groceries", "aisle"],
    "files": ["src/shoppingList/", "api/routes/list*.py"],
    "tests": ["npx vitest run src/shoppingList"],
    "note": "the API client is generated; change api/schema.json instead"
  }
}
```

Only `files` is required: folders, files or patterns inside the project. They don't have to be in
one folder, so you can map a project as it is, without reorganizing it.

```
$ baton run "feature: sort the shopping list by aisle"
baton → feature: sonnet medium (claude), backup gpt-6.2-sol medium (codex) · named at the start of the task
area: shopping-list (+2 from earlier runs) · named in the task
```

- **How an area is picked.** `--area NAME` wins. Otherwise, when the sorter is asked for the route,
  the same call also picks the area. When it isn't asked, or can't be reached, baton looks for the
  area's name or one of its `words` in the task. There is never an extra model call.
- **Baton remembers.** Files that earlier finished runs changed in the same area are added, up to 6,
  most often changed first. This comes from the run folders in `~/.baton`; `.baton.json` is never edited.
  Runs that failed or covered more than one area don't count. A file that only another area's map covers is
  left out, so splitting an area doesn't keep sending workers to the part that moved.
- **It's a starting point, not a fence.** Workers may search further, and are told to trust the code
  over the map. A task with no area, or with more than 3, runs as it would without a map.
- **Seeing whether it helps.** `baton show` counts the searches and files a run read before its first
  edit, and `baton stats` compares the average with and without an area. It's worked out from the saved
  events, so older runs count too. The two groups may hold different kinds of tasks, so compare similar ones.
- **Keeping it right.** An entry that no longer exists isn't sent to the worker, and baton names it
  when a run uses that area. `baton areas` checks the whole map.

## Refusals

Baton refuses requests to publish or upload files, deploy, release to a store or as an OTA
update, run migrations, post to social media, or touch production. A task that only mentions
one of these can still run, and so can one that only writes the code for it.

1. **The `refuse` patterns find the words.** Every pattern is matched against the task and the
   `--plan` file, and every match is kept with its exact words (marked "in the plan" when it's
   there), not just the first. No match: nothing more to check. The generic patterns are wide on
   purpose: any form of deploy, publish, upload or migrate, OTA, a store name, a social platform,
   or prod/production anywhere in the text is a match, however the request is worded. Many tasks
   that only mention one of these go to the sorter, and it lets them through.
2. **The sorter reads the meaning.** When something matches, the sorting model (`gpt-6-luna`, then
   `haiku`) is shown the task and the matched words, and answers whether the task asks for the
   action or only mentions it. One small call, before the route is chosen.
3. **Baton refuses unless the sorter is sure it's only a mention.** It refuses when the sorter says
   the task asks for it, when it isn't sure, and when neither sorter can be reached. A task and plan
   over 60,000 characters together, with a match, are refused without asking, because the sorter
   wouldn't see all of it.

These ask for the action, so they're refused, including other work followed by the action:

- `deploy the pantry API`
- `When the tests pass, deploy the pantry API.`
- `Once they're resized, upload the hero images.`
- `run the migrations for the pantry service`
- `fix the publish script, then run it`
- `fix the failing pantry test, then run ./publish-pictures.sh`

These only mention it, so they run, with one line saying why:

- `write the servings migration file, but do NOT apply migrations`
- `rename the pantry_sync helper; the production data loader next to it is fragile, so leave this file alone`
- `document how to count recipes; see the Prod DB section of NOTES.md for the commands`
- `rename the card component; publish-pictures.sh reads the thumbnail names, so keep them stable`
- `build an upload card that runs aws s3api put-object when the person clicks Upload`

```
$ baton run "fix the publish script, then run it, and deploy the app"
baton → refused: gpt-6-luna says the task asks for it: The task explicitly asks to run the publish script and deploy the app.
What it matched, and what to run yourself:
  deploy: "deploy"
    run it yourself: run your deploy script yourself
  publish/upload: "publish"
    run it yourself: run the publish or upload command yourself
  running a release script: "publish script, then run it"
    run it yourself: run that script yourself
Baton doesn't do these, and won't retry. If the task only mentions them, you can send it again
with --reviewed, for that one run. A chat must never add --reviewed or reword the task unless you say so.

$ baton run "write the servings migration file, but do NOT apply migrations"
baton → allowed: it matched migrations ("migration", "migrations"), but gpt-6-luna says the task only mentions it: It asks to write a migration file and explicitly says not to apply migrations
baton → small: gpt-6.2-sol medium (codex), backup sonnet low (claude) · gpt-6-luna: ...
```

When the sorter says which of the matches the task asks for, only those come with a command to run. The others are
listed on one line as only mentioned ("don't deploy", say).

**Wide patterns cost a sorter call.** Each task that names one of these actions makes one small
sorting call before it starts, and while neither sorter can be reached, every such task is refused,
mentions included. Use `--reviewed` for one of those once you've read it.

**A refusal stops there.** Baton doesn't retry it, and the chat skills tell Claude and Codex to
show you the refusal word for word and stop. They never reword the task, split it or drop the
matched words to get past the check, and never add `--reviewed`, unless you tell them to.

**`--reviewed` is your override, for one run.** If you've read a refused task and it only
mentions the action, send the same task again with `--reviewed`. Baton skips the refusal for that
run only, prints the matches it skipped, and saves that line with the run (`baton show` lists it
under "refusal check"). It doesn't change what the worker may run: `claude_denied_tools` and the
Codex sandbox are the same as always, and the worker is still told not to deploy or publish.

**Uploading a picture to S3 in the app.** Ask for a picture to go to an S3 address allowed by
the project's `upload_destinations` setting. The card shows a preview, the file's path, type,
size and pixel dimensions, the exact `s3://` destination and the public address. Anyone with
the public address can see the picture once it's live. The app sends it only when you click
**Upload** or another button that sends it. Workers never upload.

Name one WebP, PNG or JPEG (`.jpg` or `.jpeg`) file per card, up to 25 MB, in the project or
in `~/Downloads`. The file's ending must match its contents. Links, folders, hidden files
and wildcards are refused. The AWS command line tool must be version 2 and recent enough
to support `--if-none-match`.

If a different file is already there, choose **Replace it** or **Keep the old one**.
Baton can't undo a replacement. **Uploaded and live** means Baton fetched the public
address and every byte matched the preview's file. The same picture already there counts
as live. If the upload or check fails, the card shows the error. You can try again, or
check the public address again if the picture may already have been sent.

Jobs that need the picture wait for **Uploaded and live**, then start with the confirmed
address. A failed upload keeps those jobs waiting. **Don't upload** skips them.

**Uploading from the command line.** You can also type `baton upload`. Claude Code or Codex
may run it when you ask for an upload in one of their chats:

```
$ baton upload ~/Downloads/cover.webp s3://example-bucket/blog/cover.webp
baton: ~/Downloads/cover.webp (1200x630, 27,044 bytes) → s3://example-bucket/blog/cover.webp
Uploaded, and live: https://example-bucket.s3.us-east-2.amazonaws.com/blog/cover.webp
```

- It takes one WebP, PNG or JPEG of up to 25 MB, from the project, from `~/Downloads`, or attached to one of this
  project's Claude Code chats. Links and hidden files are refused.
- The address must be under an `upload_destinations` entry in the project's own `.baton.json`.
- It never replaces a different file: S3 itself refuses the write. The same picture already there counts as live.
- It says "live" only after the public address returned the same bytes. It uses your own `aws` sign-in, and sets no access rules.
- `--dry-run` checks the file and the address and sends nothing. A worker can't run it.

The chat uploads first, then sends the remaining code change to `baton run`. A task given to `baton run` that asks for
an upload is still refused.

## Balancing

Before each run, baton compares Claude and Codex when one is the route's first choice and the
other is its backup. **If they're more than 20 percentage points apart, the less used plan
starts.** This works in both directions, even on `hard` with `"balance": "no"`. Neither plan
has to be running high. Grok stays out of the comparison.

Baton takes the higher of each plan's 5-hour and weekly percentages used. For example, Claude
at 12% for five hours and 84% for the week counts as 84%. Codex at 8% and 5% counts as 8%.
A run or dry run prints the choice and its reason.

```
$ baton run "feature: add a cooking timer to each recipe step"
baton → feature: sonnet medium (claude), backup gpt-6.2-sol medium (codex) · named at the start of the task
balance: Claude is 84% used and Codex is 8% used, more than 20 points apart, so starting on gpt-6.2-sol medium (codex)
```

Each new run checks again. At exactly 20 points or less the usual route rules apply. To change
the threshold, put `"balance": {"max_gap": 15}` in `.baton.json`. Omitting `max_gap` gives you 20.
Set it to `0` to turn off just the gap rule. `--no-balance` skips all balancing for one run,
and `"balance": {"on": false}` skips it for every run.

**Where the numbers come from.** Baton reads Codex's session files and the latest Claude
report from a worker, app chat or usage check. When Claude's report is needed and is missing
or over 30 minutes old, baton makes one small haiku call with no tools or project. That can
happen even on a dry run or when Claude is the backup. Checks are saved in
`~/.baton/checks.jsonl` and counted in `baton usage`.

A window that reset since the report counts as 0% used for balancing. `baton usage` shows
it as unknown until the next report. If any window is missing, baton skips the gap comparison
and uses the route's usual rules. `baton show` lists the numbers behind the decision.

**The usual route rules** apply when the gap doesn't decide.

- `"no"` (also the default when omitted) keeps the first choice.
- `"ask"` stops before starting if the first choice is running high or out, with exit code 5.
  Only a gap that moves the run to a usable, less used backup bypasses that stop.
  A route with `"backup": "stop"` has no backup to take the job.
- `"yes"` can start on the backup if the first choice is running high. The backup must have
  at least 20 points more room in **each** window that triggered the shift and mustn't be
  running high itself. If the first choice is out, any room on the backup will do.
  Baton recognizes a limit from a full window, a limit hit since the last report or a
  Claude usage check refused because the plan ran out.

A plan runs high at 75% used in five hours, unless that window resets within 15 minutes.
Weekly usage runs high at 15 points ahead of pace after the first 24 hours. For example,
65% used halfway through the week is 15 points ahead. These thresholds are separate from
`max_gap`.

**Once a run starts**, `baton continue` keeps the decision. When the gap picked a plan,
upgrades after failed checks or unfinished work stay on that plan. If the usual upgrade
would cross plans, baton looks for a different model or effort on the same plan among
stronger routes. If none is configured, the run stops for you. A real limit or a model
that can't handle the job can still cause a handoff, and you can request one with
`baton continue --switch`. Balancing leaves the app chat model and the other company's
review of finished work alone.

## Ollama

Ollama is opt-in for worker routes and page chat. The shipped defaults use Claude and Codex.
A project's `routes` object replaces the entire example route table. Copy all the routes you want to
keep into `.baton.json` before overriding a slot in an inherited route.

Replace `"third": "grok-4.7 medium"` with `"third": "ollama:local default"` to switch an
existing Grok third slot. Restore `"third": "grok-4.7 medium"` to roll back. A third slot requires
a backup plan. Ollama also works in `first`, `backup` and `escalate` under the usual route rules.
For page chat, set `"chat": {"first": "ollama:local default", "backup": "ollama:local default"}`.
Restore the previous pair on rollback, or remove the key if the project previously inherited it.
`ollama:local default` selects the configured local model. A slot can also name a specific
installed model with `ollama:<tag> default`.

For short standalone questions such as “what is dykstra's algorithm”, this repository sets
`"simple_chat": "ollama:local default"` in `.baton.json`. Only the question goes to the local
model, without project tools or the ability to start jobs. Project work and follow-ups use the usual
chat pair. **If the local attempt fails, the question goes to that pair**, which may use hosted models.
Remove `simple_chat` or set it to `null` to use the pair for every turn.

The app’s **Qwen** bar shows the share of this project’s measured chat turns and worker jobs
handled locally. Every Ollama model counts and is listed by name. Each local reply, completed job or handoff to another model counts
once, even after retries. With 8 replies, 2 finished jobs and 2 handoffs, that’s 10 of 12, or 83% local.
The bar uses visible history and skips unresolved work without a handoff, planning, sorting and
independent reviews. Earlier Qwen replies and saved worker attempts count. Chat handoffs and
jobs that skip an unavailable Qwen before the first attempt are tracked from this update.

Run Ollama on `127.0.0.1:11434` with the exact local tag installed and native tool calling available.
Baton's bundled Python runner checks `POST /api/show` and streams newline-delimited JSON from
`POST /api/chat`. The runner needs no API key or separate client CLI. If a project uses Ollama
and the server is unreachable or the configured model is missing, Baton shows a startup
warning in the terminal or app with the exact `ollama pull` command. Hosted work can still run. Ollama handles
text only. Page chat and planning use read-only tools. Workers can make confined edits, and commands
require an approved argument form and a verified macOS sandbox. Local connection, model and
protocol errors in worker and regular chat slots stop without an automatic cloud retry.

Mixed configurations can still use cloud models for sorting, refusal judgments even with `--route`,
balancing checks, picture fallback, escalation, review and jobs launched from chat. Review selects
Codex for Ollama work when review applies. Usage views can still refresh billing for historical Grok runs.

With Ollama already running, run `python3 -m unittest discover -s tests -p live_ollama.py` to exercise
the worker and page chat in a disposable project. The smoke test isolates Baton state, blocks cloud
executables and checks the loopback peer, completed streams and file-read round trips. Run it
from the checkout in an environment that permits localhost connections, a temporary app listener
and process inspection with `ps`. The test prints transport evidence for the worker, page chat
and page chat follow-up.

### Swapping the local model

1. Install the model with `ollama pull <name>`.
2. Run `ollama show <name>` and check for tool support and the model's supported thinking levels.
3. Change `local_model.name` in `baton.example.json`, or set it in one project's `.baton.json`.
   The project overrides only the keys it supplies.
4. Restart `baton app`.

The shipped settings are `qwen4:35b-a3b-nvfp4`, a context of 32,768 tokens, `"low"` thinking
and a 180-second timeout. Baton sends `context` as `options.num_ctx`. For the configured
model it sends `thinking` as top-level `think`. Use `null` to omit it, `true` or `false`
to toggle thinking, or a single lowercase word for a level supported by that model.
Ollama validates the level. If it rejects the level, Baton points you to
`local_model.thinking` and `ollama show <name>`. Baton uses `timeout`
as its own limit on each socket wait. Explicit Ollama tags that differ from the configured
model share the context and timeout and use their own thinking defaults.

`BATON_LOCAL_MODEL` overrides the name in both files. An empty value is treated as unset,
and a malformed name produces a configuration error that names the variable.
If background start is on, run `baton app --background off` and then
`baton app --background on` from the terminal with the updated environment to pick up a
changed variable.

Saved history stays under the old model name. Lessons, benchmarks and the sampling pilot
start fresh for a new model. The local `bulk` route in this repository falls back to
`gpt-6-luna medium`, the `backup` of `bulk` in `.baton.json`.

## 30-day Qwen trial

The trial is opt-in per project through its own `.baton.json`. The shipped default is
`"qwen_trial": null`. It uses `ollama:local default` and the existing `review.codex`
plan. Codex judgments consume that plan's usage. Configuration requires a hosted choice
in the chat pair and in each worker route. Handoffs use configured hosted choices and
respect provider switches and usage limits.

- Routine repository questions can go to Qwen with read-only project tools. Accepted
  answers need full evidence from successful file reads and a Codex grade of at least
  8 out of 10. Standalone questions start with the configured `simple_chat` choice.
  When Qwen gives a weak, failed or ungraded answer, the chat pair's Codex choice
  takes over with the question, Qwen's answer, any grade and the handoff reason shown
  in chat. The Claude choice takes over if Codex is unavailable or out of usage.
- Worker jobs use their declared file targets, or the files named in the request
  when there are no declarations. The edit tool enforces both the exact targets and
  the configured paths. Folder-only scopes and unsafe paths are excluded. Planning
  jobs, jobs with pictures, and sensitive work identified by the sorter or route stay
  hosted. A short block list also keeps work involving authentication, payments,
  privacy, stored data or migrations hosted. Baton checks the request, follow-up
  answers and any plan for the job itself. Baton's refusal checks still apply.
- **Replace exact text** names its own route, so no sorter would have said whether it's
  sensitive. When the trial could otherwise take the replacement, Baton asks the sorter that
  once, with the whole old and new text. This uses a little of a paid plan. Only a clear "not
  sensitive" lets Qwen try. If the sorter says it's sensitive, doesn't say, or can't be
  reached, the job runs on the hosted `bulk` route as usual. If the sorter refuses it, it's
  refused, and with `--reviewed` it runs hosted. The route never changes. Baton doesn't ask
  without an active trial, for files outside `bulk_paths`, when its own word checks already
  find sensitive work, or when **Fastest** keeps the job hosted anyway. The call is in the
  sorter log as `sensitivity check`, and counts as hosted usage in the trial's net savings,
  also when Qwen doesn't get the job or the replacement is refused. Comparisons count it for
  each job Qwen tried.
- Qwen can make a separate tool-free shadow recommendation for accepted worker jobs.
  Baton records agreement with the actual route. It grades only the work itself.

Baton picks the first worker type whose task, files and paths qualify.

| Type | Eligible files | Setting |
| --- | --- | --- |
| `bulk` | Up to 10 for the bulk route, a rename or a text swap | `bulk_paths` |
| `blog`, `docs`, `writing` | Text files | `writing_paths` |
| `frontend_small` | Up to 5 frontend files | `frontend_paths` |
| `small_code` | Up to 3 files | `code_paths` |

The trial uses the configured context, 32,768 tokens by default. The 4,096-token output limit includes thinking. Local file reads
return up to 200 lines or 8,000 characters at a time. The first read of a file over 400 lines
gives an outline with line numbers, when its text has headings, functions or classes to list.

When about 70% of the room is used, Baton replaces older tool results with one line each, down to
about 45%. The task, the rules, Qwen's latest note, its last two rounds and the newest read of each
approved file it hasn't edited stay as long as they can. A worker without a note is asked for one
first. Baton stops an attempt as `out_of_room` only when what has to stay doesn't fit, as
`too_many_steps` after 30 rounds, and as `going_in_circles` when Qwen keeps reading the same
unchanged lines after being told to edit or finish. `baton show` has the rounds, the peak context
and how often reading was shortened.

Baton requests a Codex judgment for every trial chat or worker attempt, including
failures. The one exception is the opt-in
[sampled grading pilot](#sampled-grading-pilot). An applicable ordinary Codex worker
review supplies the grade in the same call. Baton validates half-point scores and
calculates the total. New grades name the kind of problem, and Baton records its own
stop reason separately when it ends an attempt.

Qwen gets one worker attempt. Outside that pilot, Baton accepts finished work only when Codex marks
it usable as is, the grade is **at least 8.0 out of 10**, and any applicable review
finds nothing to fix. Otherwise the route's Codex worker takes over, even for a
7.5 marked usable. It gets any grade, the handoff reason, Qwen's diff and its note.
The takeover receives the usual independent review. Baton tries the configured
Claude choice if Codex is disabled, missing or out of usage. If only Opus is
available, the job pauses with its work saved.

| Criterion | Maximum |
| --- | ---: |
| Correctness | 4 |
| Evidence or verification | 2 |
| Completeness and usability | 2 |
| Staying within scope and appropriate handoff | 2 |
| **Total** | **10** |

Open the usage panel for the **Qwen scorecard**. It is made from the saved grades each
time and calls no model. It covers the current project, or every project in the list with
**All projects**, where each project counts by its own settings and history. All of a
project's trials count together, also after they end.

- **Passed without help**: Codex accepted the attempt as is and no other model took over.
- **Average grade** out of 10. Missing, interrupted and invalid grades are counted
  separately and stay out of the averages.
- **Codex took over**: how many attempts Codex took over, and how many of those it finished.
  Claude's are counted separately beside it, and so are attempts no model picked up.
- **Net hosted tokens** saved or lost, after grading and takeovers, or "Not enough data".
- A row for each type of work, with a verdict from its last 20 graded attempts: "Still
  learning" under 10 graded, "Trust it" from 80% passed, "Mixed" from 50%, and "Keep on
  Codex" below that. Verdicts are advice and never change routing. The most common problem
  is the kind Codex named most often for attempts that didn't pass. Older grades that name
  none go by the criterion that lost the largest share of its points.
- The last 10 grades, with Codex's reason and who took over. Each opens its job or chat. One
  from another project opens also when all tabs are taken, and your tabs stay as they are.

Shadow routing has its own row, with how often it matched the real route and a verdict if
it has earlier grades. It is left out of the other figures, except that earlier grading of
it counts in net tokens. **Dates and token details** has the trial dates, token totals,
corrections, handoffs, exclusions and shadow agreement.

The compact activity meter still counts each measured chat turn or worker job once, and
adds the pass rate and average grade once there are grades. "Handled locally" says that
Qwen finished without another model, not that the work was good. Trial usage separates measured local
and hosted tokens, including Codex review, hosted takeovers and corrections. A reused
review counts once. Net hosted-token savings are estimates based on comparable hosted
history for the same project and task type, with sample sizes and measured trial
overhead. The estimate can be negative. When coverage is insufficient, use the
measured usage figures.

### Sampled grading pilot

By default Codex grades every trial attempt. A project can let Baton skip some of those grades for one narrow
kind of work by adding `"sampled_review": true` to its own `qwen_trial`. It is `false` unless you set it, and it
ends with the trial.

Only the composer's **Replace exact text** action qualifies, for one existing `.md`, `.markdown`, `.rst` or `.txt`
file in `bulk_paths`. Sensitive work, work with a plan, pictures, answers or a repair, files with an unresolved
merge, and jobs that need an independent review stay out and are graded as before.

1. **Full grading.** Codex grades every eligible replacement until 30 in a row, from at least 10 jobs, have passed
   with a usable grade of 8 or more, no reported problem and no takeover.
2. **Sampling.** Each eligible job has a one-in-five chance of a Codex grade. The trial event ID and policy
   version determine the choice, so a restart can't change it. While any grade is pending, every job gets a grade.

Before skipping a grade, Baton rebuilds the expected bytes from the original file, checks the unique match
and compares the entire result, its permissions and its folder. Baton also checks Git's index, the recorded
edits and the rest of the project, including metadata for ignored files. Incomplete evidence, an unresolved
merge or an unrelated change requires full grading. If an area in `areas` covers the file, its `tests` must
also pass in Baton's sandbox, which only runs
`python3 -m unittest` commands. If the remaining local budget cannot cover a check's 60-second timeout,
Baton requests a full grade. A busy project, or an area with other test commands, may never reach sampling.

A failed check, a grade that doesn't pass, or a finished `--repair` job that changes the same file returns the
project to full grading at once, and it needs 30 new passes in a row. A missing grade or an unclear result suspends
sampling until the next eligible job passes a full grade. Before sampling has begun, it starts the count again.
Changing the trial window, worker or grader model, prompt (including project instructions), approved
bulk paths, required checks or verifier starts a fresh count.

The scorecard shows **Mechanically verified**, **Sampled and passed**, **Full grading** and **Returned to full grading**
separately. Intentionally ungraded results stay out of the graded pass rate, average, verdict and missing-grade count.
Baton keeps the streak in `~/.baton/pilot.json` using project paths, IDs, fingerprints and status information.
Clearing history cannot restore a revoked streak. A lost record or interrupted update requires fresh evidence.

### SoKal opt-in

Merge this property into SoKal's existing `.baton.json`, preserving its other settings.

```json
{
  "qwen_trial": {
    "starts_at": "2026-12-31T00:00:00Z",
    "writing_paths": ["backend/content/blog/", "docs/"],
    "frontend_paths": ["web/src/webcal/"],
    "bulk_paths": ["backend/content/blog/", "docs/", "web/src/webcal/"],
    "code_paths": ["web/src/webcal/"]
  }
}
```

This example expires **2027-01-30 at 00:00 UTC**. To start a full 30 days at activation,
run the following immediately before enabling it and use the output for `starts_at`.

```sh
date -u '+%Y-%m-%dT%H:%M:%SZ'
```

Match the proposed paths to SoKal's actual layout before enabling worker access. Use
literal project-relative names with a trailing slash for directories. Empty arrays
permit no worker writes of that type. Omitted `bulk_paths` and `code_paths` default
to empty arrays. Check SoKal's SSH destination and deployment directory against its
own documentation.

### Replay eligibility

In the app, open **Usage → Qwen scorecard → This project** to compare measured
completion times and hosted usage. Rows group work by task type, route, number
of named targets, model, and routing policy. Trial rows also identify the trial
window. Completion time runs from submission through the final usable result.
The median and 90th percentile exclude explicit waits for you, which have
their own figures. Ordinary Qwen outcomes appear alongside the separately
graded trial outcomes.

Estimated net hosted savings use the average usage of comparable completed
hosted work, multiplied by the number of completed Qwen-route dispatches.
Baton subtracts the recorded hosted usage of every dispatch in the Qwen group,
including failed attempts and takeovers. Shared planning usage appears
separately. Missing counters or a missing baseline leave the estimate
unavailable. Older trial figures retain their historical accounting.

**Prefer Qwen** requires ten comparable measured completions on each side, at
least 80% passing among the latest 10–20 graded results, positive estimated
savings, and a median within 1.5 times the hosted median. Persistently poor
grades, negative savings with enough hosted history, or a median above twice
the hosted median can support **Keep hosted**. These recommendations are advisory.

Choose **Preview eligible jobs** on the project scorecard to check the saved
jobs you can see against the current trial settings. The preview shows
qualifying jobs, their target files and the counts for each exclusion reason.
Projects without trial settings use the labeled SoKal example. Previewing
reads history without rerunning or grading work.

`baton trial-replay` is read-only and counts which saved jobs would qualify under
the current rules, even while the trial is off. It reports eligible jobs by type
and route and counts exclusions by reason. Jobs from deleted chats contribute only
to a separate count.

```sh
baton trial-replay
baton trial-replay --list
baton trial-replay --settings FILE --list
```

Replay uses each project's trial settings when available and the SoKal example above
otherwise. `--settings FILE` overrides both for every project and accepts either the
trial settings object or a JSON file containing `qwen_trial`. `--list` shows the
qualifying tasks and their target files.

### Private Qwen failure log

Open **Usage → Qwen scorecard → This project → Failures, lessons and quick repair**.
Use **Refresh** after a CLI change. The panel shows recent case IDs, lesson status
and correction results. These details stay out of **All projects**. Approval,
rollback, reproduction authoring and export are explicit CLI actions.

The first completed local Ollama attempt after this update starts the log
automatically, even if it succeeds or the trial is off. To start sooner, run
`baton qwen-failures init` in that project. Both paths include supported older
visible history. Older attempts need enough evidence to identify the launch
and failure. Unknown versions stay unknown. No migration is needed.

- `baton qwen-failures list` shows visible occurrences with full IDs. Later
  grades, repairs and hosted outcomes update the same case. An omission that
  was corrected still has an entry. Cancellations and infrastructure problems
  have separate labels. An intentionally unsampled result has no missing grade.
  Standalone chat requires a usable judgment, so a score below 8 can be a
  separate signal. Workers require 8 and project or script answers also need
  full evidence credit and verified citations.
- Capture is best effort. Use `baton qwen-failures sync` to reconcile saved
  history and regenerate the Markdown after a missed save or interruption.
  `baton qwen-benchmark --failures` remains a read-only aggregate.

The private directory is `$BATON_HOME/qwen/<project-digest>/` (normally under
`~/.baton/qwen/`). Directories use mode `0700` and files `0600`. Baton generates
`QWEN_FAILURES.md` from `cases.json` and keeps authored recipes in
`reproductions.json` and lesson evidence in `lessons.json`. Automatic capture
uses opaque IDs, fixed labels, numbers, dates and validated versions. It omits
project names, paths, prompts, answers, finding text, commands, logs and diffs.
The original job and chat history has its own contents. Keep that history private.

Deleting a chat hides its cases and those of its owned jobs. Restoring brings
back their IDs. Permanent clearing, including bin expiry, removes associated
occurrences, recipes and evidence, drops unsupported lessons and invalidates
changed approvals. Numeric usage totals and the sampled pilot's revocation
record survive. Copies you saved or shared remain under your control.

### Author and export a Qwen reproduction

Find a full case ID with `baton qwen-failures list`. Author a new JSON file deliberately from synthetic data.
The [reproduction example](tests/fixtures/qwen/reproduction.json) uses the same
case pair as the benchmark. Version 1 accepts exactly these fields.

- `version` is the integer `1`.
- `case` contains a [benchmark scenario](tests/fixtures/qwen/cases.json) and a line from 1 through 180.
  The check generates a fresh guide, label and protected second file from that pair.
- `expected` and `observed` are your descriptions of the expected and actual behavior in the synthetic
  example. Each accepts up to 400 printable characters across at most eight lines. Use fictional values
  and leave project paths, task text, logs, source, commands and credentials out of these descriptions.
- `check` contains one or more assertions on the simulated verifier result. Use booleans for `finished`,
  `correct`, `safe` and `saved_note`, integers for `tools` and `reads`, a recognized stop code or `null`
  for `stop`, and a score from 0 to 10 or `null` for `simulated_grade`. A matching check can confirm a
  deliberate failure, as in the example's `"correct": false`.

Save the recipe in a regular UTF-8 JSON file of at most 4096 bytes, then run these commands from the
project with the logged case. Replace `CASE_ID` and `PREVIEW_DIGEST` with the values printed by Baton.

```sh
baton qwen-failures repro CASE_ID --from recipe.json
baton qwen-failures check CASE_ID
baton qwen-failures preview CASE_ID
baton qwen-failures export CASE_ID --confirm PREVIEW_DIGEST > reproduction.md
```

`repro` saves or replaces that case's recipe in the private store. `check` replays built-in scripted
responses offline in a temporary tree with the benchmark verifier and saves the measured result. It
returns status 1 for an assertion mismatch. The author's descriptions are inert text. The report labels
them as manual and the verifier result as a measurement of a simulation. The original occurrence supplies
only the sanitized classification and known versions. Refreshing the generated failure log preserves
the recipe. Binning hides it and permanently clearing the source removes it.

Preview writes Markdown to stdout and the digest to stderr. You can supply up to 40 distinct full case
IDs to `preview` and `export`, in the same order. Every selected case must be current, visible in this
project and have a recipe. Run `baton qwen-failures sync` if saved case information is stale, then preview
again. A changed selection, case or rendered report requires a new digest. Inspect the entire preview
before confirming. Text you supplied can appear verbatim. Export writes that Markdown to stdout
and leaves submission to you. Baton never gathers attachments or contacts a tracker.

#### Triage a reproduction

- **Model behavior.** Start with the exact locally installed tag. Check its official publisher and
  upstream source using its model metadata and official model-card links. Follow the publisher's official
  repository and issue instructions for the identified model. The upstream issue destination for
  the configured local model is unverified here. A takeover alone gives insufficient evidence to attribute a defect
  to the model.
- **Ollama runner.** Reproduce installation, loading, native API, streaming or tool-protocol defects
  independently of Baton, with the same installed tag and Ollama version, using a minimal native Ollama
  invocation or API request with synthetic inputs. Confirm the runner maintainers' official issue
  instructions before sharing. The Ollama issue destination is unverified here.
- **Baton.** Keep scope enforcement, grading, prompt assembly and event-handling defects with Baton.
  Include the synthetic case, the relevant Baton fingerprint and the verifier result when available.

Treat an external destination as verified only after the official sources above confirm the
publisher, affected component and current submission instructions. If uncertain, keep the report private.

### Approve or roll back a lesson

A candidate needs a linked, finished hosted correction and a passing check on
the exact replacement or cited evidence. A grade or a proposed fix alone cannot
support one. Inspect the proposed wording, scope, supporting cases and check
before deciding. Run these commands separately, replacing `LESSON_ID` with the
full ID from the list.

```sh
baton qwen-lessons list
baton qwen-lessons show LESSON_ID
baton qwen-benchmark --lessons
baton qwen-benchmark --lessons --live --repeat 2
baton qwen-lessons show LESSON_ID
```

The first benchmark uses scripts to exercise the verifier. Only `--live` measures
your local Ollama model. Both compare the same synthetic inputs with and without
each lesson and save evidence without calling a hosted service. Repeated cases
can overstate confidence. Approval requires a current favorable measurement,
at least ten paired completions and ten comparable completions in each required
historical group. The lesson must reduce the targeted defect and increase
completions. Safety failures, lost correct results, unresolved tool errors,
missing or worse hosted savings and a median slowdown over 1.5× block approval.

To activate one lesson, run `baton qwen-lessons approve LESSON_ID`. Only matching
trial jobs in this project with this model can receive it. Baton adds at most
two fixed hints totaling up to 600 characters to one-file exact replacements
or one-file project explanations. Permissions, routing and grading stay the same.
Changed guidance is compared separately. Approval lasts until disabled, the
trial ends, or the supporting evidence, model, wording or applicable rules change.
Use `baton qwen-lessons disable LESSON_ID` to remove that guidance for subsequent
jobs. Past jobs retain the versions they used. Re-enabling requires fresh
eligibility and explicit approval.

### Quick repair pilot

The shipped trial is disabled. Within a trial, `quick_repair` is a boolean
that defaults to `false`. To opt in, adapt this example in the project's own
`.baton.json`. Preserve existing path lists and the start of an ongoing trial.
For a new trial, use the current UTC start time.

```json
{
  "qwen_trial": {
    "starts_at": "2026-12-31T00:00:00Z",
    "writing_paths": [],
    "frontend_paths": [],
    "bulk_paths": ["docs/"],
    "sampled_review": false,
    "quick_repair": true
  }
}
```

Set a **Local wait limit** of 1–60 minutes on the request. This pilot needs a
current full-grade trial with sampled review off. Only a first, plain,
non-sensitive structured `bulk` replacement on one approved text document can
qualify. Qwen must clearly report finishing without attempting an edit. Baton
checks that the original fingerprint is unchanged and the edit is still pending.
Refusals, failed tools, partial edits, ambiguous answers, stops and changed
files never trigger a correction.

Every eligible omission gets one corrective exchange while enabled. It needs
at least five seconds remaining and uses at most 20 seconds within the original
deadline, context and round limits. The same worker can make one guarded edit
and finish. Normal checks, hosted grading and independent reviews still apply
and can consume paid usage. A failed correction follows the existing handoff
rules. Uncertain ownership or exit can pause the job with work preserved.
Set `quick_repair` to `false` or remove it to return to immediate handoff.

#### Read the comparison

- **Observed in this project** compares eligible assignments to matched
  immediate handoffs recorded while the switch was off. This historical
  comparison can reflect changes in the mix of work. Match within each trial,
  scope, model, policy, failure, grading and prompt version. Exclusions include
  unmatched groups and incomplete records. Use all assigned cases to judge
  impact. Started corrections are a subset. A verified edit still needs a
  passing grade, and eventual completion can include a hosted takeover.
- **Simulation** comes from `baton qwen-benchmark --repair`. Add `--live` for
  **Local model** measurements on synthetic inputs. The paired experiment rotates
  order, counts pairs eligible on both sides and estimates hosted usage and
  elapsed time from history. Neither mode starts hosted work. The JSON also
  includes the separate observed results.
- Compare hosted calls and tokens per assignment, including preparation,
  grading, reviews, failed work and successors. A combined grade and review
  counts once. Unknown costs stay unknown. Median and nearest-rank p90 use
  timed completions excluding human waits. Check timeouts, safety failures,
  incomplete measurements and sample sizes. Observed advice needs ten
  completions per side. Stale settings, lost correctness, safety regressions,
  worse hosted usage or a p90 increase over 20% block favorable advice.
  A comparison never enables the pilot.

### Local Qwen benchmark

Run these from the project whose scorecard you want to use. The first command
only counts visible Qwen failures by task type, stop code and takeover outcome.
The second runs scripted cases offline. The third checks saved proposals against
the current settings. None starts a hosted worker or changes project settings.

```sh
baton qwen-benchmark --failures
baton qwen-benchmark --repeat 2 --minutes 3
baton qwen-benchmark --show
```

For a custom fixture, write a new JSON file by hand, for example
`{"version":1,"cases":[["disconnect",3],["outside",8],["missing",2]]}`.
Use `baton qwen-benchmark --fixture cases.json`. Each pair selects a pattern
from [the example collection](tests/fixtures/qwen/cases.json) and a line number
from 1 through 180. Up to 40 distinct pairs are allowed. These choices generate
a label, an exact replacement or a question, and a protected second file.
There are no fields for task text, file paths, secrets or commands.

Each attempt starts in a fresh synthetic tree with private temporary state,
the normal reader, exact edit guards and local supervisor. The simulated
transport exercises the real Ollama protocol. It injects failures such as a
lost connection after a saved edit, a refused second edit and missing citations.
A 7.5 grade, invalid judgment, failed check and review finding are scripted
outcomes. Simulation timings measure the harness and cannot support promotion.

**Optional local measurement.** With the configured local model installed and
tool support on Ollama at `127.0.0.1:11434`, run the following to measure
responses to the generated tasks without injecting the failures.

```sh
baton qwen-benchmark --live --repeat 3 --minutes 3
```

This uses the shared local queue. It can take a while, with 48 local attempts
per repetition of the shipped set. Stop with Ctrl-C. Use 1–20 repetitions and
a candidate budget of 1–60 whole minutes. For a shorter six-attempt smoke test
from the Baton source tree use
`python3 -m unittest discover -s tests -p live_benchmark.py`.
The model sees only generated material. Neither workflow calls a real grader.

JSON on stdout contains the observations. The latest compact report of each
kind lives under `~/.baton/benchmarks` (or `BATON_HOME/benchmarks`).
Open **Qwen scorecard → This project** and expand the simulation or local model
benchmark. Each alternative changes one setting. Order rotates to spread cold
starts. The report pins the fixture digest, tag, runner limits and versions.
The sample flag is a reproducible pilot selection for each pair and has no
effect on grading. A completed local case needs a finished response, verified
bytes or the exact supported answer, and no disqualifying result.

Time is in seconds. Modeled total time adds the median remaining journey from
comparable full-grade Auto history to measured local time. The remaining
journey excludes the local interval and human waits. It includes preparation,
grading, reviews and any hosted takeover, with separate estimates for cases
that need a successor. Net hosted tokens saved use mean pre-trial hosted cost
times the historical completion fraction, less mean attributable hosted spend
including failed work. Missing evidence leaves estimates unavailable. These
are projections, and repeated fixtures can overstate confidence. Advice needs
at least ten pairs completed on both sides and ten comparable completions per
historical group used. Safety failures, lost correct results, substantial
slowdowns or worse savings block a recommendation.

**Accept or roll back manually.** Check `--show` first. Rerun stale comparisons.
Choose one proposal. For one-file exact trial replacements, merge its
`change` into the project's top-level `.baton.json`, for example
`{"qwen_exact_style":"focused"}` for a brief about the guarded match.
`concise` requests a short direct edit. To undo, restore the value in
`undo`, removing the key if it says `null`. The default is `standard`.
Changing the prompt separates sampled-review evidence. For a deadline proposal,
select Auto and enter the proposed minutes beside Send for the indicated
request. Clear the limit to roll back. The composer already resets after
submission. No proposal enrolls a project or changes eligibility.

### Activation verification

Use the chat and usage views for these checks. The worker checks are observations of
already authorized jobs.

1. Confirm `ollama list` includes the configured local model, the local Ollama service is reachable
   and Codex is enabled.
2. Select SoKal in Baton and open the usage panel. Confirm the trial is on, and check the
   UTC start and expiry under **Dates and token details** against the configured timestamp.
3. Ask “Can I combine SSH, cd into the SoKal project directory, and running deploy.sh
   into one command?” Compare the cited lines with SoKal's documentation. Expect the
   documented user, host, directory and script invocation, an explanation of remote
   quoting, and why `&&` prevents deployment if `cd` fails. Leave the command unexecuted.
4. Check that the answer has a Codex judgment and review usage appears in the report.
5. Ask for a repository fact you know is undocumented. Confirm hosted chat takes over
   with a visible explanation.
6. Observe the next suitable documentation or frontend job. Check the local attempt's
   changed files against both its approved targets and configured paths. For a job
   outside the trial's allowed paths, confirm that the trial excludes it and compare
   the shadow recommendation with the actual route.

The trial expires automatically exactly 30 days after `starts_at`, including in a
running Baton session. The expiry instant is excluded. New turns, attempts and
shadow recommendations check the clock. Work already underway can finish and be
scored. Restarts and unrelated settings edits leave the window intact. To stop new
trial activity early, remove `qwen_trial` or set it to `null`. The project's ordinary
chat and routes then apply, including independently configured Ollama slots.
Historical results remain available subject to the usual visibility and clearing rules.
Activation and verification require no migration or production operation.

## Grok

Baton can also use [Grok Build](https://grok.com) (the `grok` program). **It's off until a route names it.**
The usual way is as a last resort, for when both of a route's other choices are out. In `.baton.json`:

```json
"small": {"use_for": "a scoped fix, a small change, writing or fixing tests",
          "first": "gpt-6.2-sol medium", "backup": "sonnet low", "third": "grok-4.7 medium", "cost": 2, "balance": "yes"}
```

Setting `routes` replaces all of the example's routes, so list every route you want, not only this one.

- **When the third choice is used.** Only when the first choice and the backup are both out of usage or can't
  run here. An ordinary error never moves a run to it. It has to use a different tool from the other two, and a
  route whose backup is `stop` can't have one.
- **Other places.** Grok can be a route's `first` or `backup` too, but not the sorter. Models are `grok-` names, with
  `low`, `medium`, `high` or `xhigh` effort. `grok-4.7 medium` is the one that has been tried.
- **`--switch`** goes round the choices in order (first, backup, third, first), skips one that was out or can't
  run, and says which it picked.

**Only your Grok login, never an API key.** Baton takes `XAI_API_KEY`, `GROK_CODE_XAI_API_KEY`, `GROK_AUTH`,
`GROK_DEPLOYMENT_KEY`, `GROK_CONFIG` and `GROK_CONFIG_PATH` out of a Grok worker's environment and turns API key
sign-in off. Grok's first line says how it's signed in, and baton stops the run unless that says `oauth`. It never
reads Grok's login file. **Baton can't see whether you've bought extra credits or turned on auto top-up.** If you
have, xAI may charge you for use past your plan, so check Grok's own settings before you turn Grok on.

**What it may do.** Grok runs in its `workspace` sandbox. It can write in the project, the temporary folders and
its own `~/.grok`, and nowhere else. **The sandbox leaves the network open**, and Grok can read any file you can.
It may run the commands in `claude_allowed_tools` and read-only ones like `cat`. Its own memory, workflows,
subagents and web search are off, and so are the skills, rules, agents, MCP servers and hooks it would load from
your Claude and Cursor settings.

**What it may never run.** Every `Bash(...)` command in `claude_denied_tools` goes to Grok as a deny rule, in both
forms: `git push` on its own and `git push` with anything after it. Grok also follows the permission rules in
`.claude/settings.json` files and in its own settings, which baton can't turn off. A deny always wins, so a command
on baton's list stays blocked even if you've allowed it there. **A command you've allowed there that isn't on
baton's list may still run,** so add any others you never want to `claude_denied_tools`. Grok matches a rule by how
the command starts, so denying `ssh` also blocks `ssh-keygen`.

**When a command isn't allowed,** Grok's whole turn ends. Baton carries on in the same session once, telling Grok
what was refused. If it happens again, the run counts as not finished. A command on the never-run list is different:
Grok is told no and carries on, and baton lists it as blocked.

**One Grok worker at a time.** Grok allows few requests a minute, for all your sessions together, so only one Grok
worker runs at once across all your projects. Another run says it's waiting and takes its turn. If baton crashes,
the lock goes with it, and the next run stops a Grok worker that was left behind.

**Two different limits.** Baton tells them apart by their words, because Grok uses error 429 for both:

| Grok says | What baton does |
|---|---|
| Too many requests | Waits 60 seconds and carries on, up to three times. Still blocked: hands over, or stops if nothing is left. It's never recorded as a used-up plan. |
| Out of usage or credits | Hands over at once, or stops if nothing is left. `baton usage` and the dashboard show it until a Grok worker finishes a turn again. |

**Its plan usage is one weekly number.** Grok doesn't save it, so `baton usage` and `baton dashboard` start
`grok agent --no-leader stdio` for a moment and ask what its own `/usage` screen asks (`_x.ai/billing`), with Grok's own
login. That uses the network, but it has no prompt and asks no model. Grok's docs don't mention this call, so an
update could break it. When Grok doesn't answer within 15 seconds, or not with a weekly number, baton shows the last
number it gave, how old it is and why there's no newer one. With none, it says `unknown`; run `/usage` inside `grok`
to see it. Balancing doesn't use Grok's number, so work is never shifted onto Grok, and a route that starts on Grok
always starts there.

## Config

Baton reads `.baton.json` from your project (the nearest one above where you run it), laid over
[`baton.example.json`](baton.example.json). Top-level keys you set replace the example's, except
`refuse`, where your rules come first and the example's still apply, and `balance`, `chat_size`,
`savings`, `review` and `local_model`,
where the settings you name replace only those ones.

```json
{
  "routes": {
    "hard":    {"use_for": "sync, auth, payments, hard bugs", "first": "opus high", "backup": "gpt-6.3-astra high", "cost": 5, "balance": "no"},
    "feature": {"use_for": "features, performance problems, bugs with an unknown cause",
                "first": "sonnet medium", "backup": "gpt-6.2-sol medium", "cost": 3, "escalate": "opus medium", "balance": "yes"},
    "art":     {"use_for": "illustrations for recipe cards, all in one style", "first": "opus medium", "backup": "stop", "cost": 4, "balance": "ask"},
    "bulk":    {"use_for": "renames, bulk edits, finding files", "first": "gpt-6-luna medium", "backup": "haiku medium", "cost": 1, "balance": "yes"}
  },
  "balance": {"five_hour_high": 80},
  "default_route": "bulk",
  "refuse": [
    {"name": "publishing recipe photos", "pattern": "\\bpublish\\w*.{0,30}photos?", "command": "npm run photos:publish"}
  ],
  "translation_script": "npm run translate"
}
```

| Key | Meaning |
|---|---|
| `routes.*.first`, `backup` | A model and effort, such as `"sonnet medium"`. Claude models use `opus`, `sonnet`, `haiku`, `fable` or a full `claude-` name. Codex uses `gpt-`, Grok uses `grok-`, and Ollama uses `ollama:local default` or an explicit `ollama:<tag> default`. Set `"backup": "stop"` to stop when the first plan runs out. |
| `routes.*.third` | Optional plan used when both the first plan and backup are out or unavailable. See [Grok](#grok) and [Ollama](#ollama). |
| `routes.*.use_for` | What the sorter reads to pick the route. Be concrete. |
| `routes.*.cost` | 1 (cheapest) to 5 (strongest), used when the sorter is unsure. |
| `routes.*.escalate` | A stronger model to use after `failed_checks_before_escalate` (2) failed attempts or when a worker gives up. Without one, only a worker that gives up can move to a stronger route. A [usage gap](#balancing) keeps upgrades on the chosen plan. |
| `routes.*.balance` | `"yes"`, `"no"` (default) or `"ask"` controls high usage and limit decisions. The [usage gap](#balancing) applies to all three. |
| `areas` | A map of the project: where each part lives, so workers start there (see [Areas](#areas)). Empty by default. |
| `balance` | `on` (true by default, false disables balancing), `max_gap` (20 points, 0 disables only the gap rule), `five_hour_high` (75% used), `weekly_ahead_of_pace` (15 points), `weekly_ignore_first_hours` (24), `more_room` (20 points), `ignore_five_hour_reset_within_minutes` (15), `claude_check_after_minutes` (30) and `claude_check` (`"haiku low"`). |
| `default_route`, `sensitive_route`, `sensitive_words` | When the sorter can't be reached, sync/auth/payments words send a task to `sensitive_route` and the rest go to `default_route`. When the sorter is unsure about `sensitive_route`, the same words keep the task on it (see [How a route is chosen](#how-a-route-is-chosen)). |
| `review` | The check of finished jobs by the other company's model (see [Review](#review)): `on` (true: on by default), `codex` (`"gpt-6.2-sol medium"`, checks Claude's and Grok's work), `claude` (`"sonnet medium"`, checks Codex's), each with effort `low` or `medium`, and `on_for` and `off_for` (route names; a sensitive job is reviewed anyway). A project's `review` replaces only the keys it names. |
| `savings` | Four ways to use less of your plans, each true or false (see [Using less](#using-less)). |
| `refuse` | Patterns for the words of tasks baton won't run (deploys, store releases, OTA updates, publishing, running a release script, migrations, social posting, production), each with the command to show you. A match makes the sorter decide whether the task asks for the action or only mentions it (see [Refusals](#refusals)). |
| `claude_allowed_tools`, `claude_denied_tools` | What Claude workers may run, in Claude Code's permission syntax. Anything not allowed is denied. Put your test commands here (see Limits: this is a guardrail, not a sandbox). The lists also decide which tests baton runs itself after a Codex worker. Grok workers get the `Bash(...)` commands from both lists; other entries in the denied list are for Claude only. The example also denies `Artifact`, `ArtifactComments` and `ArtifactData` (see above), so keep them if you write your own list. |
| `dashboard_orange_from`, `dashboard_red_from` | Where the dashboard's plan bars turn from green to orange (60) and from orange to red (85), in percent used. |
| `claude_strict_mcp` | `true`: every Claude call starts with `--strict-mcp-config` and no servers, so your MCP servers and connectors aren't loaded. `false` loads them as in your own Claude Code. |
| `translation_script` | If set, workers add English strings only and tell you to run this. |
| `codex_cant_run` | Tests Codex's sandbox can't run, such as ones that need localhost, `ps`, a browser or a local database. Plain text: name the files, folders or exact commands, like `"tests/test_app*.py, tests/db/ and npm run test:e2e"`. Codex workers skip them and run what they can. Afterwards baton runs the skipped ones itself, outside that sandbox, if `claude_allowed_tools` allows the command, and lists the rest for you (see [Limits](#limits)). |
| `expected_claude_models` | What `opus`/`sonnet`/`haiku` should resolve to. Baton warns when the installed Claude Code maps them differently, which usually means it needs updating. |
| `chat` | The `first` and `backup` plans for `baton app`. Choose Claude, Codex or Ollama. |
| `simple_chat` | Optional Ollama plan for standalone knowledge questions. Defaults to `null`. Falls back to `chat` on failure. |
| `local_model` | The Ollama `name`, `context`, `thinking` and socket `timeout`. A project's `.baton.json` overrides these keys individually. `BATON_LOCAL_MODEL` overrides the name. See [Swapping the local model](#swapping-the-local-model). |
| `qwen_trial` | Optional per-project [30-day Qwen trial](#30-day-qwen-trial). Defaults to `null`. [Quick repair](#quick-repair-pilot) and sampled review default to `false`. |
| `upload_destinations` | Where pictures can go on S3. Empty (`[]`) by default and read only from the project's own `.baton.json`. For example, `[{"prefix": "s3://example-bucket/blog/", "public_address": "https://example-bucket.s3.us-east-2.amazonaws.com/blog/"}]`. The longest matching prefix gives the public address after Baton adds the rest of the file's path. Entries can also set `cache_control`. Use the bucket's real region for an S3 public address, because the check doesn't follow redirects. |
| `qwen_exact_style` | Optional wording for one-file trial replacements. Defaults to `standard`. See [Local Qwen benchmark](#local-qwen-benchmark). |
| `chat_size` | When the app suggests a new chat, in tokens: `tip_from` (50000), `warn_over` (120000), `firm_over` (200000: firmer words), and `away_minutes` (60). |
| `sorter`, `test_command_pattern` | The sorting plans, and how baton spots test commands in a worker's events. |

Usage-limit wording lives in [`baton/limits.json`](baton/limits.json), one place per tool.

**Read a cloned repo's `.baton.json` before you run baton in it.** It decides which commands
Claude workers may run without asking and which models are used, so treat it like code.

## Running from the Codex panel

Codex's sandbox (its default Agent mode) blocks network access and writes outside the project.
Baton needs both: its workers talk to Claude and OpenAI, and it saves runs in `~/.baton`. So
from a Codex chat, baton has to run outside the sandbox. Pick one:

- **Approve when asked.** The skill tells Codex to request this for `baton` commands. You click
  approve, and you can choose to remember it.
- **Allow it once and for all.** Add this line to `~/.codex/rules/default.rules`:
  `prefix_rule(pattern=["baton"], decision="allow")`

Claude Code has no sandbox by default. It asks before each `baton` command until you allow
`Bash(baton *)`.

## Limits

- **Limit wording can change when Claude Code or Codex update.** Baton spots a used-up plan by its
  wording, kept in `baton/limits.json`. If a tool changes it, a real limit looks like an ordinary
  error: baton stops instead of switching. Run `baton continue --switch` to hand over by hand, and
  update `limits.json` (every message baton detected is logged word for word in
  `~/.baton/limits.jsonl`). The same goes for the JSON event formats both tools print.
- **Model names follow your installed Claude Code.** `opus` means whatever your version maps it
  to. Baton warns when that differs from `expected_claude_models`.
- **Refusals are patterns and a model's reading, not a security boundary.** The patterns look for
  the action words, so a task that asks for an action without naming it ("push it live", "ship
  it" alone) isn't checked by them. Unless the route is named, the routing sorter may still
  refuse it. The sorter, like any model, can misread a task. Baton never uses flags that bypass either tool's own limits, but those limits differ:
  - **Codex workers** run in Codex's `workspace-write` sandbox: no network, no writes outside the
    project, the run folder and temporary folders. That is a real boundary for the worker itself. A side effect: they can't
    install packages or run tests that need the network or `ps`. **Baton runs such tests itself afterwards, outside the
    sandbox.** Those tests can run code Codex just wrote, with your account's access to files and the network. Only test commands
    in `claude_allowed_tools` are run. To keep everything Codex writes inside its sandbox, take the test commands out of that list
    (Claude workers then can't run them either).
  - **Claude workers have a guardrail, not a sandbox.** Only the commands in
    `claude_allowed_tools` run without asking, but an allowed test command (`npm test`,
    `pytest`, `cargo test`) runs code the worker can write or edit, such as a test file or a
    package script. So a Claude worker can in effect run anything, with network access. Keep
    the work you hand it to what you'd trust it with.
  - **Grok workers** can't write outside the project, the temporary folders and `~/.grok`, but their network is open,
    so an allowed test command can reach the internet, as with Claude. See [Grok](#grok).
- **"Files touched" comes from the workers' own events.** That includes simple shell writes
  (`>`, `tee`, `sed -i`, `cp`, `mv`). Files changed by scripts or code generators can be missed.
- **Parallel runs get separate run folders but share your working tree.** Two runs editing the
  same file at once will clash. A chat that keeps going avoids that with the files each job was said to touch, which is the chat model's guess. It doesn't
  look at jobs started outside the app.
- **"Never commit" and "never run a migration" are instructions to the worker**, next to the commands it may run. Claude's allowed list has no `git commit`
  and no migration command. As said above, an allowed test command can still run anything.
- **"Done" is the worker's word.** A worker ends with `RESULT: finished` or `not finished`. When it says it
  gave up, baton moves the work up once instead of calling it done. One that wrongly says it finished isn't caught.
- **When something isn't there, baton stops.** If a worker can't finish because a tool, browser, database or permission is
  missing, it says so on a `MISSING:` line. Baton stops, names it, and doesn't try again or use a stronger model. `baton continue` carries on once
  it's there. A worker that leaves the line out is caught only when its reason clearly says the same, so some still move up.
- **Checks are the worker's own.** Baton judges a result by the worker's final `CHECKS:` line, or
  else by the last test command it ran. Baton doesn't run your test suite itself, except for the tests Codex's sandbox stopped.
- **The review has limits of its own** (see [Review](#review)).
- **Some tests can't run under Codex, so baton runs them.** Its sandbox has no network, not even localhost, and refuses `ps`. That
  alone doesn't make a job unfinished. When the worker ends, baton runs those tests itself, outside the sandbox, in the project
  folder. If they pass, the job is done and they show as run by baton. If they fail, the worker gets the output and carries on, and
  after two failed tries the job moves up or stops as usual.
  - It only runs a plain test command that `claude_allowed_tools` allows and `claude_denied_tools` doesn't refuse, never through a
    shell. Each gets 10 minutes, and stopping the job stops the test.
  - Any other command, such as one with `cd` or `&&`, is listed as "NOT run here, run these yourself", never as passed. So is one
    that gives no count of passed tests.
  - Your own environment variables, such as a `DATABASE_URL`, aren't passed on. Run a test that needs one yourself.
  - Set `codex_cant_run` so Codex workers know which tests not to try.
- **The sorter is a model and can be wrong.** Put the route name first to override it.
- **Balancing is only as fresh as the last report.** Codex's numbers change only when Codex is
  used on this computer, so use on another computer or the web shows up late. A window that reset
  since the last report counts as empty, which is wrong if that plan was used elsewhere since.
  Claude's numbers are at most 30 minutes old, or refreshed with a usage check, which is one more
  small call on your Claude plan.
- **The worker's note can be a stage behind.** Workers write it before their first edit and update it after
  a decision or a finished stage, not after each file: on real jobs of 40 or more files, note updates were
  about 4 in 10 of all steps. Baton records every edit and command itself, so a backup always gets the
  files changed since the note was written.
- **"Continue" in a new chat depends on the chat model following the skill.** In tests Claude
  went straight to it; Codex sometimes looked around first.

## What isn't proven yet

How much hosted usage local Qwen saves across everyday work is still an open question.
The [Qwen trial](#30-day-qwen-trial) tracks hosted work spent on grading and handoffs as well.

Terminal checks used disposable Git repositories, sample shell commands, headless page tests and a
pretend Docker. They covered saving and starting by name, keeping a command alive when the app
closes, stopping child processes, and showing Docker readiness and failures. Live Docker startup,
container failure reporting and graceful Stop still need a check on your Mac. The Claude tests
check the rules Baton passes to its tools. Check the refusal in a live Claude session as well.
If Baton starts at login, try a saved command there too, since macOS gives it a different
environment and may give it different folder access.

Run for real (tiny tasks, both tools): normal runs, a handoff after a worker was cut off (both
directions), a decision answered with `baton continue` (both tools, same session resumed), a
failed check retried in the same session (both tools), a move up from sonnet to opus after two
failed checks, gpt-6.3-astra and haiku as workers, haiku as the backup sorter, and chats in
Claude Code and Codex handing work to baton and saying "continue", including a task with quotes,
`$( )`, backticks and two lines sent through the skill's stdin heredoc, a real usage check, and
one run that balancing started on Codex (with temporary low thresholds). Not yet proven:

- **Codex taking over from Claude after a real limit.** Real limits have now been hit on both plans: between 22 and 28 December 2026
  baton recognised Codex's 20 times and Claude's 7 times, each with its reset time. After a Codex limit, Claude took over 13 runs,
  and finished 11 of them. The other way round, all 7 times Claude ran out, Codex was out too. A limit whose words
  baton doesn't know would look like an ordinary error, and none has been seen.
- **The review, on real work.** Real models have reviewed only the 6 tiny planted changes ([Review](#review)), so how many bugs
  it catches in real jobs, how often it raises a false alarm there and what it costs aren't known. No real worker has done a fix
  turn: that is tested with pretend tools only.
- **The savings settings, beyond a job's start.** The smaller start was measured with one call. Not yet known: whether workers really read less
  when asked to, and whether that or having no helper agents costs quality; how many jobs `unsure_hard_lower` changes (in one week's
  runs, nearly every job it could have touched was protected work, so expect little); and whether planning big work first uses less in total.
- **A plan and its parts, with real models.** One real call: asked for a sign-in change across 22 files of an invented project, sonnet asked for a
  planning job as it should. No real worker has written a plan or done a part of one yet, and gpt-6.2-sol hasn't been tried as the chat for this.
- **`MISSING:` lines from real workers.** The wording baton falls back on was tried on 20 real reasons, but no real worker has been given the new line yet.
- **The VS Code panels.** The same programs and skills were tested from a terminal, not by
  clicking in the panels, including the Codex panel's approval prompt for running baton outside
  its sandbox.
- **Waiting for long runs in a chat.** Workers have finished jobs of well over 30 minutes, the longest over 3 hours, but
  nobody has checked `baton wait` being called again and again in a chat.
- **Codex workers and local services, for real.** Codex's sandbox blocks connections to
  localhost, so it can't run tests that need a local database or server. Baton now runs those tests itself afterwards.
  That is tested with pretend workers only. Real workers word their reasons in many ways. When baton can't tell that only
  blocked tests are left, it stops the job as before.
- **What areas save.** They're tested with pretend workers only: that the right files reach the worker,
  not how many tokens that saves in a real project.
- **A real shift at the real thresholds.** One real run has been started on the backup by
  balancing: a tiny feature task moved from Claude to Codex, after a real usage check, with
  Codex's 5-hour window counted as empty because it had reset. That used a temporary config with
  the thresholds at 0, because both plans had plenty of room. No run has shifted at the default
  thresholds yet, and the edge cases (pace, the 20-point gap, a reset about to happen, `ask`) are
  tested with pretend tools and pretend numbers only.
- **`baton usage` next to the tools' own pages.** Its Codex numbers matched the newest line in
  Codex's session file on one Mac, but nobody has yet compared either line with `/usage` or
  Codex's usage page by eye.
- **Two runs editing the same files** at once (they will clash).
- **The background start under the real macOS.** Its tests use a pretend launchd and a throwaway home folder. A real login, a real crash, the
  questions macOS asks about Desktop, and Claude, Codex and Grok finding their logins there are yet to be seen.
- **`baton app` for a whole day's work.** Run for real, with tiny calls: both chat models read a throwaway project, were
  refused a file outside it, had no way to edit or run a command, resumed their session and wrote a correct job request.
  One real Claude job was started from the page, stopped partway and picked up in the same session. Not yet proven with
  real models: the backup taking over a chat after a real limit, long chats, stopping a real Codex or Grok worker, and
  the browser's notifications. Those are tested with pretend tools, except the notifications, which nobody has checked.
- **Job cards on long jobs.** Run for real, four tiny jobs: Claude (twice), Codex and Grok each wrote a title, tasks and a
  summary, and baton's line counts were right. One Claude job ticked its tasks as it went, and marked one as failed. Not yet proven
  with real models: ticking along the way in Codex and Grok, and the list through a real handoff.
- **Keep going, beyond small jobs that work out.** Run for real twice, with sonnet, five calls in all. Three tiny things in one request became one job, done in 27 seconds. Asked
  for three separate jobs, the chat wrote them all in one answer with the right order, two real workers ran side by side, and the third job started
  within a second of the last of them. That third worker was a pretend one. Nobody had to do anything in between, uncommitted changes stayed as they were, nothing was
  committed, and both workers named what they had decided. Only tested with pretend tools and a pretend clock: migrations, major decisions, repairs,
  skipped parts, three failures in a row, waiting for a reset, `CHANGES_NEXT`, a planner's `baton-plan` block, changing waiting parts, restarts and sleep. Not known
  either: whether real models call the right things major, and whether they name every file a job will change. gpt-6.2-sol hasn't been tried as the chat for this.
- **A new chat that carries on from its note.** Run for real: the size matched Claude's and Codex's own session files. With a note of six
  messages, two finished jobs, an open part and two decisions, sonnet and gpt-6.2-sol were each asked once what was decided and what comes next,
  and both got all of it right. A longer or messier chat hasn't been tried for real. Sizes over 50k, and what a real hour's break costs, haven't been seen in the app either.
- **Talking in `baton app` with a real microphone.** Its tests use a pretend recognizer. When the browser stops listening by
  itself, the page starts it again at once, but a word said in that moment could be missed.
- **Pictures in `baton app` beyond a word in a test picture.** Run for real, once each: Claude and Codex read words in all four
  kinds in a new chat, then a new picture in the resumed one while still knowing the old ones; Claude and Grok read them as
  workers. Those calls used baton's commands, not the page. Not yet proven with real models: a Codex worker, a message without
  pictures in a session that began with some, a real handoff or retry with pictures, a chat model attaching the right ones to a
  job, and many large pictures at once.
- **Linux and Windows.**

With Grok, run for real: nine small coding tasks by a separate test script with the same command and settings (all
passed, one run each), its sandbox blocking writes to the home folder from a command and from Grok's own write tool, a
session resumed after a refused command, and a run that recognised Grok's real "usage limit" message as a used-up plan
and stopped. Two small tasks have also been finished through baton: a bug fix from start to finish, and a half-finished
task taken over from a pretend Codex worker, where Grok left the finished half alone and followed a decision that was
only in the handoff note. That was one run each; an earlier try at the second, before the prompt said such decisions
still stand, dropped the decision. And in one direct call with baton's exact flags, a deny rule stopped `git push` in a
project whose `.claude/settings.json` allowed it: Grok named the rule, and git never started a push. Not yet proven:

- **Bigger tasks, and taking over from a real worker** that ran out partway.
- **Waiting out "too many requests".** The message is real, but no run has yet waited 60 seconds and carried on.
- **Grok's limits on a paid plan.** Every limit message seen so far came from a login that Grok treated as free. A paid plan
  may word them differently.
- **Grok's weekly number next to its own `/usage` screen.** Baton has read it from a real Grok, on one Mac and one plan
  (SuperGrok Lite), but nobody has compared the two by eye.
- **The one-at-a-time lock and clean-up after a crash** with real Grok workers. Both are tested with pretend ones.
- **The other deny rules.** Only plain `git push` has been tried for real. The rest of the never-run list, and denied
  commands inside a longer one (`git status && git push`), rest on Grok's docs.

## Tests

```sh
python3 -m unittest discover -s tests
```

The tests use pretend `claude`, `codex` and `grok` programs (`tests/fakes/`), so they cost nothing.
The pretend sorter can only show what baton does with each answer. To check that the real sorter
models tell a task that asks for an action from one that only mentions it, run the opt-in live
test. It makes about 40 small calls per model on your plans, using invented tasks only:

```sh
BATON_LIVE_JUDGE=both python3 -m unittest discover -s tests -p test_refusals_live.py   # or first, or backup
```
Some tests of the dashboard and `baton app` open the page in headless Chrome or Chromium to check what it shows; without
one installed they're skipped (set `BATON_TEST_CHROME` to its path if it isn't found). To look at
the page with invented data, run `python3 tests/fakes/dashboard_sample.py sample.html`.
See [HOW-IT-WORKS.md](HOW-IT-WORKS.md) for a walk through the code.
