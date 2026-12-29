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
     stronger model. `baton continue` carries on in the same session and tells the worker to look again.
   - **"Finished", but it isn't:** if a test that baton saw fail wasn't seen to pass since, or the worker marked a task as failed,
     the run ends as not finished, with exit code 1. Baton doesn't retry it by itself. Failures seen before the first edit don't count
     (`testruns.py` decides which commands are tests, and which later run covers which earlier one). If every task is done and the
     worker's `ALREADY_FAILING:` lines account for every failure, the run is done and the report says which tests to check. That
     needs the failing test or file to be known, and baton not to have seen it pass earlier in the run.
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

`--stronger` hands it to the route's `escalate` plan instead, if there is one that can run now.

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
- **Sounds and notifications** (`sounds.py`). Once a second the server compares every run, and every background job that never
  became one, with how it was a second before. How things were when the app started is the starting point, so nothing older is heard.
  What stopped is held for 2 seconds, then told together. The server plays it with `afplay`; without that, the page makes a tone.
  A run whose baton seems gone is looked at twice, as it may just be saving its end. The page can only send a sound's name from a fixed list.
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
| `baton/runs.py` | Run folders, `state.json`, `handoff.md`, the limits log, the usage-check log, the log of sorter calls, and Grok's lock and temp-folder note. |
| `baton/counting.py` | Every token used, with compaction, helper agents, sorter calls and chat replies apart, and which runs are undercounted. |
| `baton/overview.py` | `status` and `stats`, and finding a run by id. |
| `baton/usage.py` | `baton usage`: plan usage as each tool reported it (Grok's last answer is kept in `~/.baton/grok-usage.json`), runs in the period, the last 10 runs. |
| `baton/proof.py` | `baton show`: one run's models asked for and reported, sessions, files, tests and handoffs. |
| `baton/dashboard.py`, `baton/dashboard.html` | `baton dashboard`: the same data as `baton usage` and `baton show` in one page, saved as `~/.baton/dashboard.html` (600). |
| `baton/app.py`, `baton/app.html` | `baton app`: the local server, who may ask, the project picker, the buttons, and its page. |
| `baton/card.py` | What a job's card says: the worker's title, summary and tasks, and baton's own facts. |
| `baton/copied.py` | What the copy icon copies: a job, a plan or an old report as Markdown, made from what is saved. |
| `baton/changes.py` | The lines a run changed, compared with how the project was when it started. |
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
| `baton/reader.py` | The chat's only tool: list, read and search one project's files, and look at its git. |
| `baton/launch.py`, `baton/signin.py` | Only one app at a time and opening its page; the key, the cookie and the codes. |
| `baton/background.py`, `baton/starter.py`, `baton/update.py` | Starting at login on a Mac, what macOS allows, and restarting with new code. |
| `baton/sounds.py` | The app's sounds, and what its notifications say. |
| `baton/watch.py` | What the app shows about runs: the list, one job's timeline, what you can do to it. |
| `baton/jobs.py` | Background jobs: starting one detached, and stopping a run with its worker. |
| `baton/limits.json`, `limits.py` | The usage-limit wording for each tool, Grok's "too many requests" wording, and the code that matches them. |
| `docs/logo/` | The logo in four colors. The app uses slate: the logo with no background, for light and dark, as the tab icon and in the header when that's the title bar, and `baton-icon.png` for the Dock, with two smaller sizes made from it. |
| `skills/` | The Claude Code and Codex skills that make chats hand work to baton. |
| `tests/` | Tests, and the pretend `claude`, `codex` and `grok` they run against. `test_refusals_live.py` is the one exception: when you set `BATON_LIVE_JUDGE`, it asks the real sorter models about invented tasks. |

## A run folder

```
~/.baton/runs/20261222-104614-6d5c/
  state.json             everything baton knows, rewritten as events arrive
  handoff.md             what a backup model is given
  note.md                the worker's own note
  tasks.md               the worker's task list, for the job's card
  plan.md                the whole plan, if it only planned
  start/                 the commit it started from, and copies of files that already had changes
  changes.json           the files it changed, with line counts (the lines are in changes.diff.json)
  pictures/              the pictures that came with the task or an answer, if any
  events.jsonl           every raw event from every attempt
  attempt-1.prompt.txt   exactly what each attempt was told
  attempt-1.stderr
```
