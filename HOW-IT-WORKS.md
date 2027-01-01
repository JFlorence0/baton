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
   why and saves it with the run. `--reviewed` skips only the routing refusal for one run. The chat skills
   never add it, or reword a refused task, unless you say so.

3. **Choosing a route.** A route name before a colon wins (`hard: ...`), then `--route`. Otherwise
   baton asks a cheap model (`gpt-6-luna`, with `haiku` as backup) to pick one. It runs in an
   empty temporary folder: Claude with its tools turned off, Codex in its read-only sandbox (it
   still has a shell that can read files, and is told not to use it). It answers in JSON: a route, a runner-up, whether it's
   sure, and a short reason. If it isn't sure, the route's `cost` settles it, and the cheaper
   one wins. Between `sensitive_route` and another, the other one wins, unless the work is on sign-in, payments, privacy, sync or
   stored data. That's so when the sorter's `sensitive` is true or missing, or when the `sensitive_words` or `PROTECTED_WORDS`
   (`router.py`) are in the task; "don't apply migrations" isn't counted. What it hesitated between is saved as `unsure` in `state.json`, and
   each sorter call with its tokens in `~/.baton/sorter.jsonl`. With `unsure_hard_lower` off, the stronger route wins for sync, auth or payments
   and the cheaper one otherwise. Baton prints the choice and the reason
   in one line.

   **Area** (`areas.py`), if the project has a map: the sorter's answer also names the area, or
   the words in the task do when it wasn't asked. The area's files, plus files earlier finished runs
   changed there, are fixed in `state.json` when the run starts, so a backup gets the same ones.

4. **Balancing** (`balance.py`) happens once, before the run exists. `--no-balance` and
   `"balance": {"on": false}` skip it. For a Claude/Codex pair, baton reads Codex's session files
   and Claude's latest report from a worker, chat or usage check. It refreshes Claude with
   one small haiku call only when needed and missing or older than `claude_check_after_minutes`
   (30 by default). It reuses that result throughout the decision.

   For each plan, take the higher of 5-hour and weekly usage, counting a window that reset
   since the report as 0%. A difference **greater than** `max_gap` (20 points by default)
   selects the less used plan, even on a route with `"balance": "no"`. Grok never enters this
   comparison. A missing window, a difference within the threshold or `"max_gap": 0` leaves
   the choice to the route's usual rules.

   - `"no"` keeps the first choice.
   - `"ask"` holds if the first choice runs high or is out, unless the gap sends the job to
     a usable backup. A `stop` backup can never take the job.
   - `"yes"` can switch when the first choice runs high (75% used in five hours with more
     than 15 minutes left, or 15 points ahead of weekly pace after the first day). The backup
     needs 20 points more room in each affected window and mustn't run high. If the first
     choice is out, the backup just needs room.

   Baton prints why and saves the decision and numbers in `state.json`. A gap decision saves
   `gap_tool` even when the first choice wins. Only a start on the backup counts as `shifted`
   in the run's proof, usage totals, dashboard and app.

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
     `claude_strict_mcp` is false. With `claude_core_tools`, `--tools Read,Edit,Write,Glob,Grep,Bash` and `--disable-slash-commands` leave out
     every other built-in tool, skills and helper agents; CLAUDE.md still loads. Anything not allowed is denied, never asked.
   - Codex: `codex exec --json --model … --effort … --sandbox workspace-write`.
   - A run with `--plan-only` gets a prompt of its own (`PLANNER`), and can only read: Claude with `--tools Read,Glob,Grep`, Codex with
     `--sandbox read-only`, never Grok.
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
     (`CHECKS:`, `ALREADY_FAILING:`, `RUN_YOURSELF:`, `NOT_RUN:`, `MISSING:`). Each tool reads its own project rules file
     (Claude reads CLAUDE.md, Codex reads AGENTS.md); baton hands it the other one, and hands Grok both.

7. **Watching.** Baton reads the worker's events as they arrive and saves after every one: the
   session ID, the files it edits, the commands it runs and whether they failed, its messages and
   its token counts. Claude's count for a try leaves out compaction and helper agents. They're the difference with `modelUsage`, its count for the whole
   session, and are kept as the try's `extra` (`counting.py` adds everything up). `handoff.md` is rewritten each time from what baton saw. Baton writes it,
   because a model that has run out of usage can't write anything.

8. **The worker's own note.** The worker keeps `note.md` (goal, approach, decisions, next step,
   tests to run). It writes it before the first edit and updates it after a decision or a finished
   stage. Baton's handoff marks the note as behind and lists the files changed since.

   It keeps `tasks.md` too, for the job's card in the app: a title and 2 to 7 tasks, ticked as they finish. Baton copies what it
   says into `state.json`, and writes it again if a worker loses it, so it lasts through handoffs, retries and answers.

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
     session once and says what was refused. The second time, it stops as for something missing. A command stopped by a `--deny`
     rule is an error result inside a turn that goes on: it's listed as blocked, never as a command or test that ran.
   - **A Grok turn without a successful result** is never done, whatever its exit code. A command inside it is
     judged by the `exit_code` in its result, because Grok calls a failing test run a success.
   - **Ordinary error or overload:** stop. These never switch models.
   - **NEEDS_DECISION:** stop and show the worker's whole message, including any plan. Your answer is saved for a later handoff. `baton continue "answer"` resumes the same
     session with your answer.
   - **Not finished:** the worker says so on its `RESULT:` line. Baton moves the work up once, with the
     handoff: to the route's `escalate` plan, or else to a stronger route's first choice. A route whose
     backup is `stop` and has no `escalate` stops instead, and `baton continue` can pick it up.
   - **Something isn't there:** the worker names a tool, browser, database or permission on a `MISSING:` line, or its reason for not
     finishing clearly says so (`isnt_there` in `workers.py`). The run ends as not finished, with `missing` in `state.json`. No retry and no
     stronger model. `baton continue` carries on in the same session and tells the worker to look again. Tests that only Codex's sandbox
     stops aren't this (see below).
   - **"Finished", but it isn't:** if a test that baton saw fail wasn't seen to pass since, or the worker marked a task as failed,
     the run ends as not finished, with exit code 1. Baton doesn't retry it by itself. Failures seen before the first edit don't count
     (`testruns.py` decides which commands are tests, and which later run covers which earlier one). If every task is done and the
     worker's `ALREADY_FAILING:` lines account for every failure, the run is done and the report says which tests to check. That
     needs the failing test or file to be known, and baton not to have seen it pass earlier in the run.
   - **Checks failed:** judged on the worker's final `CHECKS:` line, or else its last test run. A
     test that failed midway and later passed is fine; a test that already failed before any edit
     is reported separately and not counted; `CAUSE_NOT_FOUND` counts as a failure. The first
     failure is retried in the same session. After two, the route moves up to its `escalate`
     plan, or stops.
   - **Tests Codex's sandbox stopped** (`blocked.py`, before all of the above). The sandbox has no network, not even localhost, and
     refuses `ps`. Giving it network access wouldn't help with `ps`, which is setuid root, so its settings stay as they are. A test it
     stopped counts as neither passed nor failed, and goes on the "NOT run here" list with the worker's `NOT_RUN:` lines.
     - When those tests are all that's left, the job isn't missing anything and isn't unfinished, also if the worker wrote `MISSING:`
       or `not finished`. Every reason it gave has to be about the sandbox stopping tests, and every open task on its list about running
       them. If any isn't clearly that, the job stops as for something that isn't there.
     - Baton then runs the tests itself, in the project folder and **outside the sandbox**: the ones it saw the sandbox stop, the ones
       `codex_cant_run` names, and when the worker says the sandbox was in the way, the rest of its `NOT_RUN:` lines. That runs code
       Codex wrote with your account's access to files and the network.
     - The commands are a worker's text, so `permitted` in `test_commands.py` takes only one plain test command that `claude_allowed_tools`
       allows, `claude_denied_tools` doesn't refuse and no `refuse` pattern matches. It never goes through a shell. Chaining, pipes, redirects,
       substitutions, wildcards, settings in front and paths outside the project are refused. Each test gets 10 minutes and a small
       environment without your keys. `baton stop` ends it too, with what it started.
     - A pass needs exit code 0 and a count of passed tests. It's saved with the attempt as run by baton. A failure counts as failed
       checks: the worker gets the output and carries on, within the same two tries. Failures seen before the first edit still don't
       count. After later edits, baton runs its tests again. What it may not run, or what shows no result, stays on the list for you.

   **When the usage gap picked the plan**, both kinds of upgrade stay on that tool.
   If the usual upgrade uses the other tool, `plan_for` checks the first and backup of
   stronger routes, preferring `default_route` if stronger, then going up in cost.
   It skips the same model at the same effort. With no eligible upgrade the run stops.
   If an upgraded worker hits a limit, the other plan can take over with the handoff.

   **The review** (`review.py`, on by default) comes just before "done". When `engine.unfinished()` finds nothing wrong
   and the job is due one (`review.on`, its route or a sensitive task, not plan-only, changed files), a model from the other
   company than the one that finished it gets this job's own diff (from `footprint.py`), the task, the rules and the test runs,
   never the worker's words. It runs like the app's chat, in an empty folder, with `reader.py --files-only` as its only tools.
   Findings go back to the same worker's session once; its `REVIEW n: fixed` or `rejected` lines say what came of each, and a
   finding without one stays open. There is no second review, retry, move up or handover in that turn. A review that can't be
   done is noted as skipped, and the job still ends.

10. **The report** is under 10 lines when the run changed files, and ends with the useful lines of
   the worker's answer, never on a line that only introduces a list. When the run changed no
   files, the answer is the result, so the report prints all of it, without the worker's
   `CHECKS:`, `ALREADY_FAILING:`, `RUN_YOURSELF:` and `NOT_RUN:` lines. An answer over 60 lines is
   saved as `answer.md` in the run folder; the report prints the first 60 and gives the path.
   `baton show` always prints the whole answer. Everything else stays in the run folder.

### Ollama subprocesses

`ollama:local default` resolves to the configured tag. Baton runs its bundled Python subprocess
with one JSON settings argument immediately before the model name and uses the usual cleaned
Ollama environment. The runner sends context as `options.num_ctx` and the configured model's
non-null thinking setting as top-level `think`. The timeout controls each socket wait.
Other tags share the context and timeout and use their own thinking defaults. The runner
connects directly to `127.0.0.1:11434`, checks the installed tag and tool capability with
`POST /api/show`, and
consumes native NDJSON from `POST /api/chat`. Each tool round sends the assistant's tool calls
back with the named tool results. The runner bounds waits, response sizes and tool rounds, and
requires a successfully terminated stream and final answer. It keeps reasoning separate from
the displayed answer. Worker attempts record the actual socket peer, path, returned model and
completed stream count. Ollama has no subscription balance or remote session to resume.

When a project uses Ollama, startup checks the configured local model with `POST /api/show`
using a short socket timeout. The check sends no prompt and starts no model. If Ollama is
unreachable or the tag is missing, Baton reports the problem and the install command without
blocking hosted work.

Completed streams can provide Ollama's generated token count (`eval_count`) and generation
time in nanoseconds (`eval_duration`). When every completed stream provides these figures
and total generation time is positive, Baton divides the total tokens by that time in seconds
to report tokens per second.
The saved attempt also records the model, thinking setting, elapsed time, result and whether
hosted work took over. The job log and `baton show` display the figures and any fallback
destination and reason.

Page chat rebuilds the prompt from saved messages and uses the project reader. Planning has
read-only tools. Worker edits are confined to the project, and approved commands run only if
the read-only macOS sandbox can be applied. An unsupported picture takes the visible capability
path. The local model connection runs outside the command sandbox.

See [Ollama in the README](README.md#ollama) for activation, rollback and the cloud paths that
still apply to mixed configurations. The opt-in smoke test checks native transport events and
outgoing tool results for a normal worker run and two page chat turns.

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

`--stronger` uses the same upgrade as failed checks, including the usage gap decision, if it can run now.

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
  the page itself as its Origin, and the cookie must be the one made from the key in `~/.baton/app/key` (`signin.py`). Only the manifest and the
  logo's files, by exact name, are given without it.
- **Signing in.** `baton app` leaves the hash of a random code as an empty file and opens the page with that code. Using it deletes the file, so it works once.
- **Only one** (`launch.py`): the running app holds a lock and notes its port there. Another `baton app` finds that and only opens the page.
- **In the background** (`background.py`) launchd starts `~/.baton/app/start.py`, a copy of `starter.py`, which starts baton. It's outside baton's
  folder so that it can still say so when macOS doesn't let it into that folder. The app then tries reading and writing the selected project from a process of its own, as a worker would.
- **Updating** (`update.py`): the page's look at the app also compares baton's files with those it started with. "Restart" starts the new code
  once with an empty home folder. If that works and nothing is in progress, the app replaces itself in the same process (`exec`), keeping the lock,
  so its jobs and launchd notice nothing. The page sees another version answer, keeps the unsent words and pictures in the browser, and reloads.
- **Watching** (`watch.py`) only reads run folders, so a job shows up the same way wherever it was started. It reads a
  `state.json` again only when it changed.
- **The sidebar.** The page gets every chat with its jobs, and of the jobs started elsewhere only those that run or wait for you, with a count of
  the rest. It asks for those (`/api/done`) while "Show done" is open. What you've unfolded, typed or scrolled to is the page's own, and news is drawn
  into it. All chats has its own place in the browser's history, so Back returns to it.
- **The project tabs.** `picked` in the app's `settings.json` has up to 3 projects, in the order you ticked them, and `project` the open one. The server
  still knows only that one: a request that names another is refused. What you leave behind in a tab is the page's own (`bags`, `drafts`, `pics`), by
  project where a chat has no id yet. A switch waits until a message that's being sent has arrived, and answers to what was asked before it are
  dropped, so nothing lands in the wrong project. When another window switches, this page follows the same way.
- **The dots** (`dots.py`). The server works out one for each job, each chat of the selected project and every project, and `/api/state` gives it as
  `dot`: its kind and when it finished. The page only draws it, with `statusDot()`. What you've opened is `seen` in the app's `settings.json`: for each
  job, when it had finished, so one that's picked up again and finishes again is new again. `since` is when baton first kept this; nothing older is new. The page
  tells `/api/seen` which finished jobs are on screen, in their chat or on their own page, and not while it's hidden.
- **The search** (`search.py`) goes through the chats the app holds in memory, for the selected project, and the titles on their jobs' cards. It
  only looks at what the page shows, and gives the matching words as plain pieces of text.
- **The title bar.** The manifest asks for `window-controls-overlay`. The page's rules for it count only while Chrome gives it that space, and read
  from `env(titlebar-area-*)` what the window's own buttons take. Only then is the logo shown. The tabs count as their narrowest when the browser breaks
  the header into lines, and then grow to what they need, so names get shorter before anything moves to a line below.
- **A job's card** (`card.py`) is made from `state.json` and `changes.json`, and made again only when one of them changed. The page's
  server never runs git for it. The run's own baton counts (`changes.py`), on a thread of its own, a few seconds after an edit and once at the
  end: it compares each file its workers touched with the commit noted at the start, or with the copy it made of a file that
  already had changes. Files the chat's reader would hide are neither copied nor compared.
- **The checklist** (`checklist.py`) is saved in the chat. The model writes a `baton-parts` block, and names the part in a job
  request. A part's state is worked out from its jobs each time it's shown: a job that began after another ended replaces it, and jobs that
  ran side by side all count. The model gets the list as it stands with every message.
- **A chat** (`chats.py`) is one file, `~/.baton/chats/<id>.json`. Your message goes to `claude -p` or `codex exec`
  with every built-in tool turned off and one small server of baton's own (`reader.py`), which lists, reads and
  searches files in that one project, and looks at its git. `BATON_WORKER=1` is set as for workers. If a tool ever
  reports that it has or used anything else, baton stops it. That the real programs obey this was checked with real
  calls to both, when the reader only had its file tools.
- **Git in the chat** is five fixed tools. No command or option comes from the model: a commit is checked and turned
  into its hash, and a path goes after `--` as a literal. Git runs without optional locks, with every transport
  blocked, and with hooks, fsmonitor, filters, pager, external diff and text conversion off. Diffs come from
  `diff-tree`, `diff-index` and `diff-files`, which don't rewrite the index. Before showing one, the history, index
  and hidden files on disk are checked for content or renames that tie a file to a hidden name; if that check can't
  finish, no diff is shown.
- **Sessions.** Each model resumes its own session, and gets only what it hasn't seen: reports, refusals, and what the other
  model said. A lost or broken session, or the backup's first message, gets the conversation so far (the newest 60,000 characters).
- **Size, and a new chat** (`chatsize.py`, `carry.py`). Claude's events give the usage of every request, and Codex's session file does
  (`last_token_usage`); the last one of a reply is the chat's size. Codex's own totals are the whole session's, so the part before the reply is taken off. The size
  and whether the tip has shown are kept with the session, and each reply's numbers under `replies` in the chat. The server decides on the tip, and
  the page only shows it. The note is made from the chat, its checklist and its jobs' cards, and shortened until it fits: the chat's
  answers first, then the person's words, then the rest. It's saved with
  the new chat's first message, so each model session gets it once.
- **Pictures** (`pictures.py`). The page shrinks them and uploads each to `/api/picture`, the one route with a limit of its own
  (2.5 MB; everything else keeps 1 MB) and the same checks as the rest. The server reads the bytes to see what they are, names the file, and gives
  the page a ticket that only works for that chat or job. Claude gets image blocks with `--input-format stream-json`, Codex gets
  `--image`. Without new pictures both commands are what they always were. A job is started with `--picture <file>`, and its run
  copies them. `state.json` notes which attempt was given which, and which models couldn't see them (`blind`). A worker
  that can't see one ends with `CANT_SEE_PICTURES`. For Grok, baton looks for the picture itself in the answer to its `read_file`,
  and stops it if it edits first. Either way the attempt counts for nothing and the route's next model starts over.
- **Talking** is all in `app.html`, on the browser's own `SpeechRecognition`, so the server has no part in it. It's set to `processLocally`
  unless you allowed online and this computer can't do it. Each time the browser ends a session the page starts another, and takes
  words only from the current one. Words that may still change are in the box itself, and are replaced where they stand.
- **A job request** is a fenced block marked `baton-job` holding JSON with `task`, `touches` and maybe `pictures`, `part` or `plan_first`, and nothing else
  (with Keep going on also `after`, `needs` and `needs_migration`). A
  request with any other key is dropped, and the page says so. A route name in front of the task is removed. Baton then compares `touches` with the jobs
  this project's chats have running; not knowing counts as overlapping. The job is started with
  `baton run -- <task>` in its own session, so nothing that ends the app ends it.
- **A plan first** (`planning.py`). With `plan_big_chat_work` on, a request may have `"plan_first": true`. Baton starts that as
  `baton run --route <sensitive_route> --plan-only`, alone. When it's done, the whole plan is posted as a message. Until then, and until you've written
  after it, no other job of that chat starts, whatever the model asks. Parts written on the checklist after that remember the plan's run, and
  their jobs start with `--plan <run>/plan.md --part`, also when you start a held or refused one yourself.
  That's with Keep going off. With it on, see the next points.
- **Keep going** (`onward.py`). Every request becomes a step, saved in the chat's file with the parts it comes after and the decisions it needs. Once a second
  baton takes in what ended and starts what can start, in the order asked for. A step that can't start says why, and the checklist shows that. No model is involved.
  - The chat model has two more blocks: `baton-ask` for a major decision, and `baton-change` to change, remove or answer something that's still waiting.
    A planner ends with a `baton-plan` block, which baton turns into the checklist, the steps and the decisions by itself. An answer is taken in and saved whole.
  - Workers of such a chat (`baton run --keep-going`) have three more closing lines. `DECIDED:` goes on the card and in the summary. `MIGRATION:` makes the box with "I've
    run it", and every part after that one waits for it, unless its request said `"needs_migration": false`. If the line is missing, new files in a migrations folder count.
    `CHANGES_NEXT:` makes baton ask the chat model, and what comes after that part waits for the answer.
  - A failed job's step starts once more with `--repair <run>`, which gives the worker the failure and that run's handoff.
  - **Never twice.** A job's number is made and saved before the job is sent off, and a run folder can only be made once. After a crash, what the job left behind
    says whether it began. If it didn't, it's sent off again under the same number. A job whose baton died is picked up with `baton continue`, up to 3 times.
- **When plans come back** (`resets.py`). The time comes from Claude's own report of its plan, or else from the words of the limit message (`moment` in `limits.py`), plus a
  minute. Without one, baton reads every 30 minutes the usage reports the tools have saved, and goes on when one that's newer than the limit shows room.
  After 5 hours it tries. A run goes on with the model whose plan is back (`baton continue --on first|backup|third`).
- **Reports.** Once a second the app looks at the jobs its chats started. One that ended gets its report posted once, also
  if it ended while the app was closed. One that never became a run is shown as refused, held back or
  failed, from baton's exit code and words. `--reviewed` is added only by your button, and only to a task baton refused in that chat.
- **S3 uploads** (`uploads.py`, `s3.py`). Baton keeps a private copy in the chat's folder for the preview, the upload and the
  check. If the picture or public address changed before your click, the card is refreshed for you to look at again.
  Baton saves the click as a change to the card, with a terminal ID, before starting `aws s3api put-object`. The terminal
  runner starts your login shell and passes the command as separate arguments. The shell runs `exec "$@"`, so it doesn't
  parse the file name as shell text. The literal `--if-none-match *` makes S3 itself refuse to overwrite. Only **Replace it**
  leaves it out. After a send, or if S3 says there's already a file, Baton fetches the public address over HTTPS and compares
  every byte with the kept copy. Only a match makes the card live and lets waiting jobs go ahead. After a restart, Baton
  follows the saved terminal or resumes checking the public address, without starting another upload. If it lost track of
  the terminal, the card lets you check again. Models get the card's state and never see the AWS output.
- **Sounds and notifications** (`sounds.py`). Once a second the server compares every run, and every background job that never
  became one, with how it was a second before. How things were when the app started is the starting point, so nothing older is heard.
  What stopped is held for 2 seconds, then told together. The server plays it with `afplay`; without that, the page makes a tone.
  A run whose baton seems gone is looked at twice, as it may just be saving its end. The page can only send a sound's name from a fixed list.
- **Answer, retry and hand over** are `baton continue` in the background, and the page waits until it's going or says why not.
- **Deleting** (`deleting.py`). One save in the chat's file deletes or restores a chat. Before it, the finding says what finished jobs
  left uncommitted (`footprint.py` compares how the project was at each job's start and end) and what isn't finished, and the answer
  carries that finding's mark, so a change since then asks again. "Stop, undo and delete" stops every process of the job, lists what
  `undo.py` would put back, and waits for you. A file is put back only when the job has a recorded edit of it, it is still as that edit
  left it, no other job that overlapped touched it, its starting copy matches, and it wasn't committed since. The job's version is saved
  and a journal written before a file is touched, so an undo cut off by a restart is finished. Git is only read. After 14 days
  `cleared.py` turns the chat and its runs into numbers.

### The Terminals panel

The page polls Git and terminals separately from chat. Git refreshes about every five seconds
while visible and backs off after a slow read. `GET api/git` serves the selected project only.
`gitcard.py` uses the reader's read-only Git calls without locks, hooks or network. Working changes
are scoped to the project folder, even inside a larger repository. Branch history is repository-wide.
The unpushed count is the commits reachable from HEAD that are absent from all known remote branches.
Missing remote information yields an unknown count with a reason. Main comes from `origin/HEAD`,
then local `main` or `master`. Other branches count commits absent from both the local and remote
main tips when available, so squash merges can leave a count. The most recent recorded push comes
from an `update by push` entry in a shared remote-branch reflog, including reftable repositories.
Git can expire these entries or keep none.

Choosing **Terminal** in the Git card starts a login shell on a pseudo-terminal with the
account environment from `keeper.py` and the selected project as its working directory.
The page uses the usual signed-in, same-origin JSON POST routes under `api/shell/`.
`open` takes the project and screen size. Each `exchange` carries the project and a random
session ID, any new input and size change, and returns a chunk of output. The page keeps
one exchange in flight and draws plain text with basic VT100 cursor and editing controls.
Ctrl-C goes through the terminal to its foreground program. The display keeps about 1,000
lines of scrollback in memory. Shell traffic stays out of app state, chats and worker prompts.

Status leaves the shell running. `close` hangs up the terminal and reaps the shell. Project
selection and shell requests take the same lock, so switching closes all shells for the old
project before input can reach the new one. The page discards late replies and asks to close
on departure. The app also cleans up on shutdown, restart or three minutes without a poll.

`commands.py` saves the versioned dictionary at `~/.baton/commands.json` with mode 600.
The optional `category` field uses lowercase names with hyphens between words. Version 1 entries
without a category appear under **Uncategorized**. The same saved-command list supplies the
dictionary groups and the category filter in **New terminal**.
Names share one comparison rule for lookup, duplicates and running cards. It normalizes Unicode,
folds case, collapses whitespace and drops one trailing full stop. The limits are 80 characters for
the name, 20,000 for the command and 100 for optional ready words. The working folder must exist.
A damaged dictionary is reported and left on disk. The dictionary view covers the chat, keeps its
unsent text, and restores an unfinished form across the app's own page reload.

Version 1 commands can also have an `arguments` list of up to 16 required names. Each starts with
an ASCII letter and contains up to 64 ASCII letters, digits or underscores. Names must be unique
after uppercasing. Omitting the list leaves an existing declaration intact on edit. An empty list clears it.

Dictionary and saved-command requests use the app's normal sign-in, Host and POST Origin checks.
These requests are shared across projects. Start accepts `name`, the usual `project` field and an
optional `values` object keyed by declared names. The server rejects extra fields, including a raw
command. With just a name, it tries an exact match first, then the longest argument-taking name
ending at a whitespace boundary. It takes a single value from the original text. Multiple or missing
values prompt for separate fields. A request with `values` always uses an exact name. Each value
must be nonblank text of at most 4,096 characters without a null character.

One card per normalized name stores the definition and values for that run in `about.json`.
Run again looks up that exact name in the current dictionary and reuses values by uppercase name.
A newly required name opens the form and leaves the finished card intact. The helper adds only
declared `BATON_ARG_<UPPERCASE_NAME>` variables to the saved command's environment. It never
inserts values into shell source. Quote variable expansions and avoid evaluating their contents as code.
Status comes from the server.
Show output displays the command and up to 64 KB of recent output as plain text with terminal
control characters removed. Failure cards can show the last eight lines. Send to chat fetches
recent output and inserts the name and up to eight shortened lines in the draft. You send it yourself.

`keeper.py` runs once per command, detached from the app. It uses the account shell with a small
environment and its own startup files. zsh runs with `-ilc`, most other shells use `-lc`, and
csh and tcsh use `-c`. Input comes from `/dev/null`. The helper saves the exit status itself.
Each run's `about.json`, `state.json`, `output.log` and rotated `output.old.log` sit under
`~/.baton/terminals/<id>/` in a mode-700 directory with mode-600 files. The two log files hold
up to 2 MB together. The helper tracks descendants, including ones it finds outside the original
group, and checks process numbers and start times before signaling. It sends Ctrl+C, gives the
command 15 seconds to finish (90 for commands mentioning Docker), then asks it to terminate before
using force. If the helper goes away, the app can still stop processes it can safely identify.
An exit result the helper missed can be lost after a crash or reboot.

#### Compose status and Stop

`compose.py` recognizes a final `docker compose … up` or `docker-compose … up`, optionally
preceded by plain directory changes or environment assignments. It accepts a limited set of
options and shell syntax. Pipes, redirects, substitutions other than `$HOME`, unknown options
and Docker shell aliases or functions leave the command on ordinary status. For a recognized
command, checks use the captured shell environment, folder and Compose options. Compose
configuration stays in memory because it can contain secrets.

The helper takes a baseline of container IDs and start times before launch. If it can't take that
baseline, it can't confirm readiness. It expects the full container count for each service and
requires running containers to pass any configured health checks. Recognized one-time containers
can complete with exit code zero. Attached runs count unchanged containers once Compose reports
both attachment and their running state. Detached runs wait for a successful `up` exit.
An all-completed one-time run can finish without a Docker-running line. Status checks continue
after readiness, about every ten seconds, and can name a failed container. If Docker stops
answering, status falls back to **Running** while the run is being watched. A successful detached
launch that Baton couldn't verify can say **Finished. Baton couldn't check the containers.**

Stop first asks Docker to stop this run's containers before interrupting the shell. It uses Compose
stop for services whose running containers all belong to this run and individual Docker stops for
services with a mix of new and kept containers. The Docker wait budget is 60 seconds plus the
longest configured stop grace period, capped at ten minutes. After `up -d` the helper can still
watch and stop the containers started by that run. Stop leaves containers and volumes in place.
If Docker can't confirm the stop, the card can say that some containers may still be running.

#### Worker access and verification

The dictionary and terminal data stay outside `api/state`, automatic chat and worker prompts,
reports, search, copying and carry-over. Claude workers, including planning workers, get file-tool
deny rules for the dictionary, terminal files and app state. Their own run folder stays readable.
When the chat's project overlaps Baton's home, its reader refuses listing, reading, search and Git
access to that home. The Baton CLI and terminal helper refuse ordinary starts marked
`BATON_WORKER`.

These checks prevent incidental access through Baton's tools. Code a Claude worker runs can still
read files owned by your account. Grok can read them too and has network access. Either could read
the dictionary, logs and local sign-in key, and start a saved command or a new interactive shell
through the page. Codex may
also be able to read the files. Its worker sandbox normally blocks access to the local app over the
network. An OS sandbox with file and network restrictions would be needed to isolate worker code.
The practical reason to limit access is to keep private command text and output out of worker
sessions. Workers already have their own ways to run code.

Focused checks covered disposable Git repositories, the dictionary and its guards, command
lifetime and Stop, and the panel in headless Chrome. Compose tests used a pretend Docker to
exercise startup, repeated launches, health, one-time containers, lost Docker contact and Stop
ordering. A live Docker run, a live Claude refusal and a command launched by Baton at login are
still unverified.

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
| `baton/tools.py` | Finding `claude`, `codex` and `grok`, building subprocess commands including the bundled Ollama runner, cleaning the environment, and calling the sorter and usage checks. |
| `baton/ollama.py`, `ollama_worker.py` | Native loopback streaming, bounded tool rounds and confined worker tools. |
| `baton/workers.py` | One attempt: start the worker, read each tool's events into the same few facts, judge how it ended. |
| `baton/engine.py` | What happens after each attempt: switch, retry, move up, stop. The short report. |
| `baton/prompts.py` | Everything baton tells workers, the reviewer and the app's chat. |
| `baton/review.py` | The review of a finished job: when it's due, what the reviewer gets, the call, reading its answer, and what came of each finding. |
| `baton/reviewed.py` | What was saved of a review, as words and numbers. It imports only `runs.py`, so the stats can use it. |
| `baton/runs.py` | Run folders, `state.json`, `handoff.md`, the limits log, the usage-check log, the log of sorter calls, and Grok's lock and temp-folder note. |
| `baton/counting.py` | Every token used, with compaction, helper agents, sorter calls and chat replies apart, and which runs are undercounted. |
| `baton/overview.py` | `status` and `stats`, and finding a run by id. |
| `baton/usage.py` | `baton usage`: plan usage as each tool reported it (Grok's last answer is kept in `~/.baton/grok-usage.json`), runs in the period, the last 10 runs. |
| `baton/proof.py` | `baton show`: one run's models asked for and reported, sessions, files, tests and handoffs. |
| `baton/dashboard.py`, `baton/dashboard.html` | `baton dashboard`: the same data as `baton usage` and `baton show` in one page, saved as `~/.baton/dashboard.html` (600). |
| `baton/app.py`, `baton/app.html` | `baton app`: the local server, who may ask, the project picker, the buttons, and its page. |
| `baton/gitcard.py` | Read-only Git card data and its cache. |
| `baton/shells.py` | Interactive project shells and pseudo-terminal cleanup. |
| `baton/commands.py` | Saved terminal commands and normalized name lookup. |
| `baton/terminals.py`, `baton/keeper.py` | Terminal cards, command startup, output and the detached helper. |
| `baton/compose.py` | Compose recognition, container checks and Docker Stop. |
| `baton/card.py` | What a job's card says: the worker's title, summary and tasks, and baton's own facts. |
| `baton/copied.py` | What the copy icon copies: a job, a plan or an old report as Markdown, made from what is saved. |
| `baton/changes.py` | The lines a run changed, compared with how the project was when it started. |
| `baton/footprint.py` | How the whole project was at the start and end of a job, and what the job changed. |
| `baton/undo.py` | Putting a job's files back, and putting its changes back again. |
| `baton/deleting.py` | What a delete has to ask, deleting, restoring and clearing chats away. |
| `baton/cleared.py` | Turning a run or a chat into numbers only. |
| `baton/testruns.py` | Which commands ran tests, what came of them, and which failures are still open. |
| `baton/checklist.py` | The checklist of bigger work on top of a chat. |
| `baton/planning.py` | A plan first for big work in a chat: when jobs may start, and which parts carry which plan. |
| `baton/onward.py` | Keep going: what each part waits for, starting the next, repairs, migrations, decisions, pausing, and the summary. |
| `baton/resets.py` | When a used-up plan is back, and which model a run goes on with. |
| `baton/chats.py` | The app's chats: asking the model, job requests, the backup, reports. |
| `baton/dots.py` | The status dot of a job, a chat and a project, and which finished jobs you've opened. |
| `baton/search.py` | The app's search in saved chats: what matches, and the words around it. |
| `baton/chatsize.py` | How much a chat re-reads, when to suggest a new one and why, and the averages in `baton stats`. |
| `baton/carry.py` | The "Carried over" note a new chat starts with. |
| `baton/pictures.py` | Pictures: what counts as one, their names, and uploads waiting for their message. |
| `baton/s3.py` | Which pictures and destinations are allowed, the AWS arguments, and checking the public copy. |
| `baton/uploads.py` | The app's upload cards, what their buttons do, following uploads across restarts, and jobs waiting for pictures. |
| `baton/reader.py` | The chat's only tool: list, read and search one project's files, and look at its git. |
| `baton/launch.py`, `baton/signin.py` | Only one app at a time and opening its page; the key, the cookie and the codes. |
| `baton/background.py`, `baton/starter.py`, `baton/update.py` | Starting at login on a Mac, what macOS allows, and restarting with new code. |
| `baton/sounds.py` | The app's sounds, and what its notifications say. |
| `baton/watch.py` | What the app shows about runs: the list, one job's timeline, what you can do to it. |
| `baton/blocked.py` | Tests Codex's sandbox stopped: whether they're all that's left of a job, and which ones baton runs itself. |
| `baton/test_commands.py` | Which test commands baton may run itself, and running one without a shell. |
| `baton/jobs.py` | Background jobs: starting one detached, and stopping a run with its worker. |
| `baton/limits.json`, `limits.py` | The usage-limit wording for each tool, Grok's "too many requests" wording, and the code that matches them. |
| `docs/logo/` | The logo in four colors. The app uses slate: the logo with no background, for light and dark, as the tab icon and in the header when that's the title bar, and `baton-icon.png` for the Dock, with two smaller sizes made from it. |
| `skills/` | The Claude Code and Codex skills that make chats hand work to baton. |
| `tests/` | Tests, and the pretend `claude`, `codex` and `grok` they run against. Two ask real models, and only when you say so: `test_refusals_live.py`, when you set `BATON_LIVE_JUDGE`, asks the sorter models about invented tasks, and `live_review.py`, which the normal run doesn't pick up, has the reviewers look at planted bugs, in at most 6 calls. |

## A run folder

```
~/.baton/runs/20261222-104614-6d5c/
  state.json             everything baton knows, rewritten as events arrive
  handoff.md             what a backup model is given
  note.md                the worker's own note
  tasks.md               the worker's task list, for the job's card
  plan.md                the whole plan, if it only planned
  start/                 the commit it started from, copies of files that already had changes, and project.json.gz
  end.json               how the project was when it ended
  undo/                  if it was undone: the job's version of those files, a patch and a journal
  changes.json           the files it changed, with line counts (the lines are in changes.diff.json)
  pictures/              the pictures that came with the task or an answer, if any
  events.jsonl           every raw event from every attempt
  attempt-1.prompt.txt   exactly what each attempt was told
  attempt-1.stderr
  at-review.json         if it was reviewed: the files that had changed by then
```

`reviews` in `state.json` is a list apart from `attempts`: each review's state (`running`, `fixing`, `done`, `skipped` or `cut off`)
and skip reason, model, times, process, tokens, findings with what came of them, and the files it didn't see (`unseen`). One that
was cut off stays, with its tokens, and may be followed by another. The fix turn is an attempt marked `fixes`. Once a chat is
cleared, only the numbers of a review are left.
