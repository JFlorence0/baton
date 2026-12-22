# baton

> **Early.** Baton is new. It has a test suite and has been run for real on small tasks, on one Mac,
> and it depends on the output of two fast-moving tools. Read [What isn't proven yet](#what-isnt-proven-yet)
> before you rely on it.

You describe a coding task. Baton picks a route for it, runs it in **Claude Code** or **Codex**
with the right model and effort, and if that plan's usage runs out partway through, it hands
the work to a backup with a handoff note. You never pick a model.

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

**It uses your own Claude and Codex plans.** It starts the `claude` and `codex` programs you
already have, signed in to your own subscriptions. Every run uses up your plans like any other
session would. To keep runs off API billing, baton removes exactly four variables from the
environment of every worker and sorting call: `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `OPENAI_API_KEY` and
`CODEX_API_KEY`. It doesn't cover anything else: a key or helper saved in Claude Code's own
settings, Codex signed in with an API key instead of a ChatGPT plan, or a cloud setup such as
Amazon Bedrock or Google Vertex AI still applies. Check how each tool is signed in.

Python 3 standard library only, about 1,500 lines.

## What you need

- Python 3.9 or newer. The tests pass on 3.9.6 (the lowest tested), 3.12, 3.13 and 3.14, on macOS.
  Linux should work but is untested; Windows is untested.
- [Claude Code](https://docs.claude.com/en/docs/claude-code) (`claude`), signed in with a Claude plan.
- [Codex](https://github.com/openai/codex) (`codex`), signed in with a ChatGPT plan. If it isn't on
  your PATH, baton also finds the copy inside the Codex VS Code extension.
- You can use baton with only one of the two. Each route then runs on whichever of its two
  choices uses the tool you have, with no backup. A route whose choices both need the missing
  tool stops with a message before anything starts.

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

## What baton saves

Everything baton saves goes in `~/.baton/`, never in your project:

- `runs/<id>/`: each run's task, the full prompt each worker was given (including your
  CLAUDE.md or AGENTS.md), every raw event the workers printed (which includes what they read and
  the output of commands they ran), baton's handoff note and the worker's own note.
- `jobs/`: the output of background runs. `limits.jsonl`: every usage-limit message seen.

Folders are made readable by you only (700) and files likewise (600); baton fixes older ones each
time it runs. Nothing is uploaded anywhere and nothing is deleted for you: it's kept until you
delete it. To delete one run, remove its folder; to delete everything, `rm -rf ~/.baton`.

## A two-minute example

```sh
cd your-project
cp /path/to/baton/baton.example.json .baton.json   # then edit the routes to suit you

baton run "rename getUser to fetchUser everywhere" --dry-run   # asks the sorter and shows the route and commands; starts no worker
baton run "bulk: rename getUser to fetchUser everywhere"       # a route name before a colon skips sorting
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
| `baton run "<task>" [--route NAME] [--plan FILE] [--dry-run] [--background]` | Route and run a task. `-` as the task reads it from stdin. `--plan` gives the worker a spec or plan to follow. |
| `baton continue [RUN] ["answer"] [--switch] [--background]` | Resume the latest unfinished run here (or RUN). Give an answer if it is waiting for a decision; `-` reads it from stdin. RUN is a full run id or its first 6 or more characters, from this project; anything else is taken as your answer. `--switch` hands it to the other plan. |
| `baton wait [RUN]` | Wait for a `--background` run (up to 9 minutes per call) and print its report. |
| `baton status [--all]` | Recent runs in this project. |
| `baton stats [--all]` | Runs, tokens, limits hit, backups used and moves up, per route and tool. |

## How a route is chosen

1. If the task is refused (see `refuse` below), baton stops and shows you the command to run yourself.
2. A route name before a colon at the start: `hard: fix shopping list sync dropping offline edits`.
3. `--route NAME` (a chat that knows the route passes this).
4. Otherwise a cheap sorting call (`gpt-6-luna` at low effort, `haiku` as backup) picks one and says why.
   If it's unsure between two routes, baton takes the stronger one for sync, auth or payments and
   the cheaper one otherwise.

## Config

Baton reads `.baton.json` from your project (the nearest one above where you run it), laid over
[`baton.example.json`](baton.example.json). Top-level keys you set replace the example's, except
`refuse`, where your rules come first and the example's still apply.

```json
{
  "routes": {
    "hard":    {"use_for": "sync, auth, payments, hard bugs", "first": "opus high", "backup": "gpt-6.3-astra high", "cost": 5},
    "feature": {"use_for": "features, performance problems, bugs with an unknown cause",
                "first": "sonnet medium", "backup": "gpt-6.2-sol medium", "cost": 3, "escalate": "opus medium"},
    "art":     {"use_for": "illustrations for recipe cards, all in one style", "first": "opus medium", "backup": "stop", "cost": 4},
    "bulk":    {"use_for": "renames, bulk edits, finding files", "first": "gpt-6-luna medium", "backup": "haiku medium", "cost": 1}
  },
  "default_route": "bulk",
  "refuse": [
    {"name": "publishing recipe photos", "pattern": "\\bpublish\\w*.{0,30}photos?", "command": "npm run photos:publish"}
  ],
  "translation_script": "npm run translate"
}
```

| Key | Meaning |
|---|---|
| `routes.*.first`, `backup` | A plan: a model and an effort, like `"sonnet medium"`. Claude models are the aliases `opus`, `sonnet`, `haiku` and `fable`, or a full `claude-` name; Codex models are `gpt-` names. Anything else is rejected, with the closest name suggested. `"backup": "stop"` means never switch models mid-task: stop and tell you. |
| `routes.*.use_for` | What the sorter reads to pick the route. Be concrete. |
| `routes.*.cost` | 1 (cheapest) to 5 (strongest), used when the sorter is unsure. |
| `routes.*.escalate` | A stronger plan to move up to after `failed_checks_before_escalate` (2) failed attempts. |
| `default_route`, `sensitive_route`, `sensitive_words` | When the sorter can't be reached, sync/auth/payments words send a task to `sensitive_route` and the rest go to `default_route`. When the sorter is unsure between two routes, the same words make it take the stronger one. |
| `refuse` | Patterns for tasks baton won't run (deploys, store releases, OTA updates, publishing, migrations, social posting, production), each with the command to show you. |
| `claude_allowed_tools`, `claude_denied_tools` | What Claude workers may run, in Claude Code's permission syntax. Anything not allowed is denied. Put your test commands here (see Limits: this is a guardrail, not a sandbox). |
| `translation_script` | If set, workers add English strings only and tell you to run this. |
| `codex_cant_run` | Tests Codex's sandbox can't run, such as ones that need a local database. Codex workers skip them, run what they can, and baton lists the skipped ones for you to run. |
| `expected_claude_models` | What `opus`/`sonnet`/`haiku` should resolve to. Baton warns when the installed Claude Code maps them differently, which usually means it needs updating. |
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
- **Refusals are pattern matching, not a security boundary.** Baton never uses flags that bypass
  either tool's own limits, but those limits differ:
  - **Codex workers** run in Codex's `workspace-write` sandbox: no network, no writes outside the
    project, the run folder and temporary folders. That is a real boundary. A side effect: they can't install
    packages or run tests that need the network.
  - **Claude workers have a guardrail, not a sandbox.** Only the commands in
    `claude_allowed_tools` run without asking, but an allowed test command (`npm test`,
    `pytest`, `cargo test`) runs code the worker can write or edit, such as a test file or a
    package script. So a Claude worker can in effect run anything, with network access. Keep
    the work you hand it to what you'd trust it with.
- **"Files touched" comes from the workers' own events.** That includes simple shell writes
  (`>`, `tee`, `sed -i`, `cp`, `mv`). Files changed by scripts or code generators can be missed.
- **Parallel runs get separate run folders but share your working tree.** Two runs editing the
  same file at once will clash.
- **Checks are the worker's own.** Baton judges a result by the worker's final `CHECKS:` line, or
  else by the last test command it ran. Baton doesn't run your test suite itself.
- **Some tests can't run under Codex.** Its sandbox has no network, not even localhost. A test it
  stops is listed as "NOT run here, run these yourself", never as passed. Set `codex_cant_run`
  so Codex workers know which tests not to try, or route that work to Claude first.
- **The sorter is a model and can be wrong.** Put the route name first to override it.
- **The handoff note is written as the worker goes.** If a worker is cut off between an edit and
  its next note update, baton marks the note as behind and lists the files changed since.
- **"Continue" in a new chat depends on the chat model following the skill.** In tests Claude
  went straight to it; Codex sometimes looked around first.

## What isn't proven yet

Run for real (tiny tasks, both tools): normal runs, a handoff after a worker was cut off (both
directions), a decision answered with `baton continue` (both tools, same session resumed), a
failed check retried in the same session (both tools), a move up from sonnet to opus after two
failed checks, gpt-6.3-astra and haiku as workers, haiku as the backup sorter, and chats in
Claude Code and Codex handing work to baton and saying "continue", including a task with quotes,
`$( )`, backticks and two lines sent through the skill's stdin heredoc. Not yet proven:

- **A real usage limit.** None has been hit for real. Detection is built from the wording inside
  the installed tools and tested with pretend ones.
- **Reset times** read from real limit messages.
- **The VS Code panels.** The same programs and skills were tested from a terminal, not by
  clicking in the panels, including the Codex panel's approval prompt for running baton outside
  its sandbox.
- **Long runs.** Nothing longer than a few minutes, so `baton wait` hasn't been called repeatedly
  in a chat.
- **Codex workers and local services, for real.** Codex's sandbox blocks connections to
  localhost, so it can't run tests that need a local database or server. Baton lists those tests
  as not run, with the exact command, and never counts them as passed or failed. That is tested
  with pretend workers; no real Codex worker has met a database test yet.
- **Two runs editing the same files** at once (they will clash).
- **Linux and Windows.**

## Tests

```sh
python3 -m unittest discover -s tests
```

The tests use pretend `claude` and `codex` programs (`tests/fakes/`), so they cost nothing.
See [HOW-IT-WORKS.md](HOW-IT-WORKS.md) for a walk through the code.
