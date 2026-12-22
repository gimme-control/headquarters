# HQ

`hq` runs coding agents as jobs on your own machines and keeps what they report.
You assign work from a Git checkout. HQ queues it against that exact commit, a
worker on Oracle or your laptop runs Claude Code, Codex, OpenCode or any other
program, and you read one memo per job. It is a personal, single-user tool shared
under the [MIT license](LICENSE).

The C++ source, scripts and tests live in [hq-cli/](hq-cli/). Read the
[operator guide](hq-cli/CLI.md) for projects, Oracle and laptop workers, and the
[technical README](hq-cli/README.md) for deployment, SSH and recovery.

## What it looks like

`hq` on its own, inside a project:

```text
$ hq
headquarters · coordinator hq-headquarters-human · healthy

Needs you (1)
  41  blocked  claude  oracle        2h ago   May I change the public parser API?

Running (2)
  44  running  claude  oracle        4m ago   Add tests for the config loader
  43  running  codex   laptop-codex  12m ago  Review error handling in transport …

Waiting (1)
  45  queued   claude  laptop        1m ago   Run the GPU smoke test

Machines
  oracle         full       0/2  claude,codex            just now
  laptop-claude  available  3/3  claude        gpu,cuda  5s ago
  laptop-codex   available  2/3  codex         gpu,cuda  5s ago

Finished: 38 completed, 3 failed, 1 stopped

Common commands
  hq assign "PROMPT"    start a job
  hq inbox              memos, what needs you first
  hq list               recent jobs
  hq show ID            one job in detail
  hq logs ID --follow   watch a job's output
  hq help               every command
```

These examples follow the formatting code. They were not captured from a run.

One job:

```text
$ hq show 41
#41  Make the parser accept trailing commas
  Status   blocked, waiting for your answer
  Agent    claude
  Machine  oracle
  Time     running for 2h 4m
  Branch   hq/hq-41-52-9f1c2a7b3d4e5f60a1b2

Question
  May I change the public parser API? The trailing comma fix needs a new
  option on parse(), and two callers in tools/ would need updating.

Next
  hq resume 41 "answer"  answer and let it continue
  hq send 41 "text"      add a note, it stays paused
  hq stop 41             stop it instead
  hq show 41 --prompt    read the whole prompt
```

Colour is used sparingly and only on a terminal. It is off with `NO_COLOR=1`,
`TERM=dumb` or when output is piped. Status words are always printed, so colour is
never the only signal.

## Install

Linux or WSL with GCC (C++20), CMake 3.20+, SQLite 3.37+ development files, Git,
OpenSSH and tmux. Python 3.9+ is only needed for the tests and the MCP plugin.

```sh
cd hq-cli
cmake -S . -B /tmp/hq-release -DCMAKE_BUILD_TYPE=Release
cmake --build /tmp/hq-release -j
ctest --test-dir /tmp/hq-release --output-on-failure
cmake --install /tmp/hq-release --prefix "$HOME/.local"
hq version
```

This installs `hq` and a symlink `hq-cli -> hq` in `~/.local/bin`. Installed
workers, systemd units, SSH forced commands, the `hq-cli serve` request a client
sends to its coordinator, and the desktop plugin all call `hq-cli`, so keep the
symlink. Both names behave identically. Data stays in `~/.local/state/hq-cli`.

Upgrade the coordinator first, then workers and clients. The wire protocol has
not changed, so a new client works with an older coordinator. `hq status` notes
when the two builds differ.

## Everyday commands

```text
Start work   hq assign PROMPT, hq retry ID
Watch        hq status, hq list, hq inbox, hq show ID, hq logs ID [--follow],
             hq thread ID, hq runs ID, hq events ID, hq attach ID
Respond      hq resume ID TEXT, hq send ID TEXT, hq resolve ID TEXT,
             hq block ID TEXT, hq stop ID
Manage       hq workers, hq doctor, hq context, hq version
Setup        hq init --project NAME, hq worker ... -- PROGRAM, hq serve
Inside a job "$HQ_BIN" reply TEXT, "$HQ_BIN" memo TEXT, "$HQ_BIN" block TEXT
```

`hq help` lists them with one line each, and `hq help COMMAND` gives the usage and
an example. A mistyped command suggests the closest one. Errors say what went
wrong in one sentence and print the command that fixes it.

For scripts, use `--json`. Its output is unchanged from earlier releases and the
MCP plugin depends on it. Piped output without `--json` is plain text with a fixed
width of 100 columns (or `COLUMNS`). Piped `hq logs` prints the exact bytes the job
wrote. On a terminal, `hq logs` replays tmux screen recordings into a readable
transcript, `--raw` shows the exact bytes, and `--follow` keeps printing until the
run ends. Text written by jobs, agents and prompts is stripped of terminal control
sequences before it is shown, so it cannot move the cursor, retitle the window or
hide text.

## An old Python `hq` on your PATH

The Python Headquarters app below is retired. If it is still installed, its `hq`
script can shadow the new binary. HQ does not remove it for you.

```sh
type -a hq        # every hq on PATH, the first one wins
hq version        # the C++ hq prints "hq 0.3.0"
```

If the first `hq` is the Python one:

1. Stop its service if you used one: `systemctl --user status hq`. If that unit runs
   the Python worker (`ExecStart` mentions `.venv/bin/hq` or `bottleneck-hq`),
   run `systemctl --user disable --now hq hq-update.timer`.
2. Remove the script:
   * a virtualenv install (`pip install -e .` in `.venv`): run `deactivate`, and
     remove that `.venv/bin` from PATH in your shell profile;
   * pipx: `pipx uninstall headquarters`;
   * `pip install --user`: `python3 -m pip uninstall headquarters`.
     Do this **before** `cmake --install`. pip removes `~/.local/bin/hq` by name, and
     would delete the new binary if it was installed there afterwards. If that
     happened, run `cmake --install` again.
3. Run `hash -r` (bash) or `rehash` (zsh), then `type -a hq` again.

`cmake --install` prints a warning when it replaces a script at `bin/hq`.

<details>
<summary>Retired: the Python Headquarters app (no longer used)</summary>

The Python HQ is no longer used or maintained. It was a Textual terminal UI with a
SQLite queue and an asyncio worker around OpenCode and Claude Code. It was run from
a checkout with `python3 -m venv .venv && .venv/bin/pip install -e .`, then
`hq init`, `hq start` and `hq` inside a project, or as the `deploy/hq.service`
systemd unit on a VPS. Its code is still in `hq/`, `tests/`, `deploy/` and
`pyproject.toml` and is meant to move to `archive/python-hq/`. Its original
documentation follows unchanged.

# Headquarters

**Headquarters is a personal, vibe-coded internal tool I built and used to manage
OpenCode agents from my terminal.** I’m sharing it under the [MIT license](LICENSE)
so you can fork it, change it, and use the parts that fit your workflow.

I wanted to talk through an idea without turning every thought into a ticket.
In `hq`, I can discuss a problem, delegate jobs, then close the terminal and
come back to the results and the decisions that need me.

This is an early, single-user tool with rough edges. OpenCode handles model access
and tool execution. Headquarters adds a Textual UI, a SQLite queue, and a Python
worker. Agents run with your account's permissions in the directory you choose.

[Keyboard shortcuts](#keyboard) · [VPS setup](#vps-same-app-persistent-service) · [Tests](#verify)

## Run locally (Linux / WSL)

You'll need Python 3.11+ and [OpenCode V2](https://opencode.ai/v2/docs/) on your PATH.

```bash
git clone https://github.com/gimme-control/headquarters.git
cd headquarters
python3 -m venv .venv
.venv/bin/pip install -e .
source .venv/bin/activate
opencode
# In OpenCode: /connect, then /models. Exit once connected.
hq init
hq start
# Change into the project you want the agents to work in before launching.
hq
```

`hq start` launches a detached worker; `hq` opens the UI. Closing the terminal or UI
does not stop that worker. It cannot work while your computer is asleep or off.
Use the VPS service below for reboot recovery and continuous operation.
Nobody is there to answer permission prompts, so runs never wait for one. Without
`--auto`, anything your permission settings would *ask* about is denied at once and
the agent continues without it. HQ records every denial: the run shows
`! Permission denied: …` live, adds a "Needs permission" note to Inbox, and holds a run that reports
`done` in `review`. To allow an action, add it to the agent's permission rules
(OpenCode `permission` config, or Claude Code `permissions.allow` in settings), then retry.
`--auto` approves whatever isn't explicitly denied (OpenCode `--auto`, Claude Code
`--permission-mode auto`).

## Talk first, delegate when useful

Run `hq` in your project. Press **i**, type a message and press **Enter**.
The composer wraps long lines and grows to six rows, then scrolls vertically.
Use **Ctrl+J** or **Shift+Enter** (if supported by your terminal) for a new line.
There's one HQ conversation per working directory. Existing installations keep
the original primary chat session and instructions. If offline,
sending starts the worker with default permissions, including any previously queued work.

Click the model under the prompt or press **Ctrl+T** to change HQ's chat model across
projects. The picker lists what `opencode models` reports right now; for Claude Code type
`claude-code/<name>` with any model name or alias Claude Code accepts. Add `#<effort>`
(e.g. `#high`) only if you want one: HQ passes `--effort` to Claude Code, or the variant to
OpenCode, only then. The same shortcut works in HQ settings.

**Which model a task runs on:**
- Tasks HQ chat creates: chat picks a model for each one from the live OpenCode list (plus
  Claude Code when it is installed), or uses exactly the one you name.
- Start all new work in primary HQ chat. Retry continues existing work.

HQ never renames models: before a run it shows what was chosen, then exactly what the
session reports. An OpenCode model missing from the live list blocks the task with a clear
message; Claude Code checks its own model names. Retries reuse the same model.


## OpenCode or Claude Code

Tasks run through OpenCode by default. To run one through the Claude Code CLI, give it
a `claude-code/<model>` ID: an alias such as `claude-code/opus` (Claude Code's latest of that
family) or a full model name, optionally with `#<effort>`. HQ passes the name straight to
`claude --model`. In chat, say e.g. “Use `claude-code/opus` for the refactor”. Setting HQ's
chat model to one also runs chat through Claude Code. HQ uses the normal backend mode
for interactive chat and delegates assignments through its queue.

Claude Code runs headless: `claude -p --output-format stream-json --permission-prompts none`.
Its permission mode is `acceptEdits` (or `auto` with `--auto`). Read-only work and automatic
reviews use `plan`. Automatic reviews use Read, Glob and Grep.
Override the modes with `HQ_CLAUDE_MODE` and
`HQ_CLAUDE_AUTO_MODE`. Your `~/.claude` and project settings, including `permissions.allow`,
apply.

HQ checks explicit model choices on chat, automatic reviews and task
attempts, including retries. OpenCode inventories are cached for up to five
minutes. When discovery fails, the CLI validates the choice. Claude Code checks
its own aliases. A provider rejection for an unavailable model puts that name
and its effort variants on cooldown for `HQ_MODEL_COOLDOWN` seconds (default 1800).
HQ also skips names in `HQ_EXCLUDE_MODELS` (comma or space separated). Use
`/model` to switch the chat model. A task keeps its assigned model on retry.

In chat, the requested model ID no longer has to appear in your message (the `provider/model`
format is still validated). Each `HQ_TASK`, `HQ_RETRY`, `HQ_CONTEXT` and `HQ_DECISION` line is saved or
rejected on its own: valid lines are kept, a rejected line shows a `✗ Rejected …` receipt with
the error, and assignments depending on a rejected key are rejected too.

HQ can retry an existing task with `HQ_RETRY {"task": 12, "guidance": "..."}`. It uses the
same code path as **Retry** in work details (guidance is saved as task Context and the
Claude Code session is resumed). It only works for tasks in this project that are not deleted
and are in review, blocked or done; running, queued, stopping, deleted or unknown tasks give a
`✗ Rejected retry …` receipt, and success shows `↻ #12 retried`. A task with unanswered
Required decisions stays paused and is rejected.
Retries resume the same Claude Code session, and **Session** in work details opens it with
`claude --resume`. On a VPS, run `claude auth login` as the service user.

### Chat commands

Type `/` in the prompt to see the commands; **Tab** completes one.

| Command | What it does |
| --- | --- |
| `/run <goal>` | Allow bounded, isolated follow-up edits for this request. |
| `/clear` | Start fresh: hides the thread and HQ starts a new session. Nothing is deleted. |
| `/stop` (or **Ctrl+X**) | Stop the reply in progress. |
| `/retry` | Resend your last message if it failed. |
| `/model`, `/inbox`, `/help` | Model picker, Inbox, shortcut sheet. |
| `/recall [words or #ID]` | Search completed tasks in this project without calling a model. |
| `/usage` | Recorded tokens and cost by period, project, model and task. |

New conversations include open work, decisions and relevant Inbox items.
HQ sends changes on subsequent turns and periodically refreshes the snapshot.
Completed task notes, their reports and previous automatic review replies stay
out of the snapshot. Existing provider sessions can still remember earlier turns.
Use `/clear` to start a fresh session.

Run `/recall parser` to find up to ten completed, unarchived tasks by title,
criteria or result. Use `/recall` for recent completions. To include a result
in the next prompt, write “Use task #42 to explain the parser fix.” HQ includes
up to three explicitly referenced completed tasks from this project.

### Automatic reviews

After tasks report back, HQ batches the reports and asks the original chat
model in a separate session to compare the results with your request. It can
summarize, flag missing evidence or assign a read-only follow-up. Only `/run`
allows automatic editing follow-ups. Set `HQ_COORDINATE=0` on the worker to
disable these model calls. The Git integration tests run independently.

**Up / Down** in an empty prompt recall your earlier messages in that thread. Each reply
shows the model that answered.

## The views

Use the top bar or press **1–4** to switch views.

1. **Chat:** press **b** for the active inbox and recent activity. Updates are
   silent. Press **u** to see recent notifications.
2. **Inbox** lists agent memos newest first. Each row shows the sender and subject.
   Press **Enter** to read the full message, **w** to select the agent or **x**
   to archive the memo. **d** answers a linked open question when available.
   Press **m** to open Inbox or run `hq inbox` from the shell.
3. **Agents:** see every assignment, state and latest activity or result. Enter opens
   work details: the summary and live log (**f** switches between them). The summary distinguishes the model sent to the CLI
   from model metadata reported by OpenCode. When no metadata is emitted, the
   reported model is unknown. Changing HQ settings does not relabel a run.
   **l** (or **Watch**) opens a read-only, live view of the agent's full session while it
   runs or afterwards: assistant text, thinking where the backend emits it, tool calls with
   their inputs, tool results and errors, in Claude Code's terminal style. Tool results and
   long inputs are collapsed to a few lines; **x** expands or collapses them all, and
   **j/k**, **gg/G**, **Ctrl-D/U** scroll. The view follows new events until you scroll up;
   **G** resumes following. **q**, **Esc** or **l** go back.
   **a** edits HQ settings.
4. **Archive** shows archived tasks and memos, open questions and decision history
   in one labelled list. Press **Enter** on a question to answer it. Required
   questions pause linked work until answered. Proposed questions leave it running.

**Context** (no tab): company facts, objectives, instructions, preferences and your
   decisions are managed through HQ chat.
   The editor (add, edit, history, archive, restore) is still available through the
   unadvertised `/context` chat command. **Ctrl+S** saves a form.

Try “Keep me informed about customer objections, but involve me before changing
pricing.” Look for a **Context #** receipt to see what the model saved. Chat updates
must cite your message. Correct any interpretation by telling HQ in chat. **Handle it** delegates
routine choices, **Keep me informed** asks for updates and **Involve me** asks the
worker to consult you before significant choices. These are model instructions;
HQ stops the worker process group when it reports a Required decision. A linked
question raised in chat can also hold an assignment before dispatch. Answer the
last required question to resume with current Context, or choose to keep it paused.

Primary chat sees shared Context across directories in one `HQ_HOME`. When
assigning work it selects applicable entries with `context_ids`. The assignment
receipt lists them. Workers receive the selected entries, task-specific guidance,
linked decisions, the assigned objective and prerequisite results. Edits and
archives to selected entries apply on retry. Shared guidance and answers stay
linked to the originating task. Put essential constraints in the assignment
itself or link a Required decision when progress must wait for a choice.

### Reading Inbox, Agents and Archive

Select an item with **j/k**, arrows or a click. Its full text appears beside
the list, or below it in terminals narrower than 94 columns. Use **J/K** or the
mouse wheel to scroll the reading pane. The line under the list shows only the keys
the selected item accepts. Click one to use it. **Enter** opens the selected memo, decision form or task.

### Investigating an archived item

Press **/** to search across titles, answers, reasons, memo bodies and linked
task names. Use **n** and **N** to move between matches.

Select a decision to read the answer and available context. **w** opens linked
work. **Enter** lets you change an answer for future work. Saving a change
doesn't undo earlier actions. Decisions linked to archived tasks are read-only
until you restore the task. Required questions still pause active work.

Open archived work with **Enter** to inspect the task and its logs without
restoring it. **r** restores manually archived items when the action is shown.
Decisions stay in Archive.

### Reports

Each run ends with one report from the agent, written like a short email:

```
HQ_REPORT done
Subject: Login bug fixed: session cookie expired too early
The cookie lifetime was 5 minutes in auth/config.py. I changed it to 7 days
and ran the auth tests (14 passed).
HQ_END
```

Agents are asked for a subject of up to 80 characters and a body of about 3–6 sentences.
HQ stores and shows it exactly as written. The subject is the Inbox title and the
rest is the reading pane. Nothing is filtered or rewritten. The status word is the
only part HQ reads: `done` finishes the task, `blocked` and `needs-you` stop it
under **Needs you**. Agents may recommend an option when they ask you something.
From a memo, press **w** to select its agent, then **Enter** and **Session** to follow up,
then retry or accept the task in Agents. A run that ends without a report gets
a plain note saying so, and a refused action gets a "Needs permission" note naming it.

### Manage work and your inbox

Tasks stay in Agents, including blocked tasks and tasks awaiting review. A memo
can be archived independently of its task. A later report arrives as a new memo.
Use **d** in Agents to answer a linked question, or open the question in Archive.

Use **s** to stop queued or running work. **x** (or **Delete**) archives an inactive
or queued task, including its linked inbox items. For running work, stop it first
and wait for the worker to finish stopping. If unfinished tasks depend on the
one you want to archive, archive those dependents first. In **Archive**, **r**
restores a task without restarting it. Archiving preserves logs, files and saved
Context.

### Keyboard

Press **?** for the shortcut sheet. The status bar shows Normal, Insert or the current search.

| Keys | Action |
| --- | --- |
| `h` / `l`, `1`–`4` | Previous / next view, or jump directly |
| `j` / `k`, `gg` / `G` | Down / up, first / last row or log line |
| `Ctrl-D` / `Ctrl-U` | Half page down / up |
| `/`, `n` / `N` | Find text in the list, next / previous match; Esc clears |
| `Enter`, `q` | Open selected row, back from details or quit the UI |
| `w` on a decision in Archive | Inspect the linked task |
| `d`, `s`, `x` in Agents | Decide, stop, archive |
| Enter, `w`, `d`, `x` in Inbox | Read memo, go to agent, decide, archive |
| `r` in Archive | Restore to Inbox or Agents |
| `y` | Copy the latest reply (Chat) or the summary / log (work details) |
| `Up` / `Down`, `Tab`, `Ctrl-X` in chat | Recall messages, complete a `/command`, stop the reply |
| Mouse | Click tabs, key hints and status counts; double-click opens a row; Shift+drag selects text |
| `f` in work details | Switch scrolling between the summary and live log |
| `l` in work details | Watch the agent's full session live, read only (`x` expand results, `G` follow, `q` back) |
| `s`, `r`, `d` in work details | Stop, guide / retry, answer a linked Required decision |
| `i`, `Enter` | Compose chat from any view, send |
| `Ctrl-J` or `Shift-Enter` | Insert a line break in chat |
| `?` | Open this shortcut sheet. The Chat view has no hint row under the composer; the status bar keeps `? Keys` and the connection visible, with clickable counts when space allows |
| `Ctrl-T` | Choose a model in chat or HQ settings |
| `b`, `m`, `u` | Toggle briefing, open Inbox, show notifications |
| `Ctrl-C` | Copy selected text, or do nothing when nothing is selected. Use Esc then q to quit. |
| `Ctrl-Z`, `fg` | Suspend UI, then resume from a job-control shell |
| `o`, `a` | Add a decision in Archive or an entry in Context, open HQ settings |
| `b` in isolated work details | Review the branch and diff, commit, merge or accept |
| `Ctrl-J` / `Ctrl-K`, `Ctrl-S` | Next / previous form field, save |
| `Esc` | Leave the prompt, cancel a form, or return from details |

On an empty briefing `/` also starts a chat. Start HQ in the project directory. The worker uses that directory's OpenCode configuration and your account's
connections. Each assignment has its own execution session.

Flow: `queued → running → done` when the worker reports completion with an evidence
summary. This is the worker's assessment. A successful exit without a structured
result falls back to `review`. Errors, timeouts and interruptions become `blocked`.
Use **Stop**, wait for `blocked`, then **Session** to intervene in the saved OpenCode or Claude Code session,
or **Guide / retry** to continue with a new instruction. The linked goal, measurement and
decision answers go into the prompt.
The detail panel shows readable output from the latest attempt, refreshed every two seconds.
**Watch** (`l`) shows the whole conversation from captured events and is strictly read only:
it reads files HQ already writes and never attaches to, resumes or writes to the running
session. Taking over is still **Stop**, wait for `blocked`, then **Session**.
Claude Code tasks are watched from `logs/task-N.session.jsonl`, a verbatim copy of the
`claude -p --output-format stream-json` lines the worker reads (written alongside, not
instead of, the summary log; task behaviour is unchanged). OpenCode tasks are watched from
`logs/task-N.log`, which already holds OpenCode's raw `--format json` events. Gaps are noted in
the view: OpenCode reports a tool call only after it finishes, so a tool in progress is not
shown, and neither backend's event stream includes the prompt HQ sent. Claude Code runs from
before this capture existed show only tool names with a one-line title and no results.
In the VPS-backed local UI, the view reads the same files over the SSH bridge.

Multiple agents run concurrently (three by default). HQ can queue independent
read-only inspections together using OpenCode plan mode without `--auto`.
Other assignments take exclusive access to overlapping paths and the same Git checkout.
Dependent assignments wait until all prerequisites are done and receive their summaries.
Blocked or review items hold dependents until resolved.

### Review isolated work in Agents

In primary chat, try “Fix the parser and update the docs as two independent
tasks in separate worktrees.” Look for `isolated hq/task-N` on each receipt.
Chat is instructed to prefer isolation for independent Git edits. A task without
that label runs in the project directory. Repeating a task with different isolation
or verification settings gives an error. Give distinct assignments distinct titles.

The worker needs a clean project on a named branch, Git 2.38+ for divergent merges,
and a Git identity for commits. It creates `$HQ_HOME/worktrees/N` from the current
commit at dispatch. The original branch is the integration target.

1. Open the task in **Agents** and press **b**. Check the branch, destination,
   files and diff. **Include new files** marks all listed untracked files for diff
   review. Move or ignore unwanted files first. Nothing is committed by this step.
2. **Commit changes** commits tracked changes and staged files in the task checkout.
   **Test and merge** runs the project checks in a temporary detached worktree
   containing the proposed commit. If they pass and neither branch changed, HQ
   fast-forwards the target to that exact commit. Divergent histories get a
   two-parent commit. HQ never pushes. On conflict, merge the target into the
   task branch in its checkout, resolve, commit and refresh.
3. **Accept integrated work** checks that both checkouts are clean, the target
   contains the task commit and the current revision passed. Use **Run tests**
   after a manual merge or a change to the target or test command. Squash
   merges and cherry-picks alone cannot satisfy this ancestry check. Requested
   independent verification still holds downstream work until the reviewer finishes.
4. Once verification finishes, **Remove worktree** frees the clean checkout and
   retains its branch. Reopen Git review to restore it. HQ refuses cleanup when ignored files are present.

On SSH these operations run on the server. A changed preview needs a refresh.
For older isolated tasks, confirm the target branch in Git review first.

These locks coordinate one HQ queue. Plan permissions are not an OS sandbox;
avoid granting write access to plan or directing agents outside their assigned paths.

### Integration tests

HQ looks for a root package test script, Cargo workspace, Go module and Python
tests under `tests/`. It runs the detected suites in sequence with a shared
10-minute timeout. For a monorepo, custom setup or a different runner, set one
command in the project's local Git configuration on the machine running HQ.

```bash
git config --local hq.testCommand 'bash scripts/ci.sh'
```

The override replaces detection. HQ passes arguments directly, so put multi-step
setup and test commands in the script. To restore detection, run
`git config --local --unset hq.testCommand`. Python checks use the project's
`.venv/bin/python` if present. HQ does not install dependencies or copy ignored
files into the checkout. Only test code you trust. Commands run with your
permissions and can access external services and shared Git metadata.

Missing suites, failing commands, timeouts and changes to tracked files stop the
merge. Git review shows the failure and the end of the test output when available.
Fix the issue and refresh the review to try again. Acceptance remains a separate
decision even when the tests pass.

### Reading usage

Open `/usage` and press **t**, **w**, **m** or **a** for today, seven days,
30 days or all time. **p** switches between all projects and this directory
including its subdirectories. **r** refreshes totals and retries pending writes.

The source table separates HQ chat, automatic reviews, task agents and historical
Learn calls. Project rows use the recorded directory. Isolated tasks count toward
their original project. The agent table lists the ten highest reported costs.

Token totals include cache reads and writes. Reasoning is separate when reported
separately. Claude Code includes it in output. Provider costs can differ from
subscription charges. Incomplete reports may undercount output and omit cost.
The pending write count covers all projects, regardless of the selected period.

### Usage recovery

HQ stores reported usage in SQLite and keeps pending writes in
`$HQ_HOME/pending-usage`. The worker and `/usage` retry them. A pending warning
means totals are incomplete. Preserve this folder alongside the database in backups.
Stable OpenCode step IDs and Claude result IDs prevent duplicate charges in the
local totals. Identical events without IDs can represent separate model calls.
Interactive sessions outside the worker and unreported usage are excluded.

## Subscription or API key?

This app calls your installed OpenCode. It never handles provider credentials itself.
According to the [OpenCode V2 provider docs](https://opencode.ai/v2/docs/providers):

- **ChatGPT Plus/Pro:** `/connect` → OpenAI → **Sign in with ChatGPT**.
  Usage counts against your subscription limits.
- **Claude plan:** install a supported Claude Code version, run `claude auth login`,
  then `/connect` → **Claude Agent** in OpenCode.
- Other supported provider connections or separately billed API keys also work.

You don't need a separate OpenCode integration permission to run this local wrapper.
Subscription eligibility, automation allowances, and usage limits remain governed by
your provider/account terms. A subscription is not unlimited API access, and multiple
agents share its allowance. Sign in on the VPS under the same Unix user that runs HQ;
follow the sign-in flow there rather than putting credentials in this repository.
Local and cloud installations have separate queues and files; use SSH to operate the
cloud queue from your laptop.

## VPS: same app, persistent service

The worker uses paths on **its own machine**. `hq-cloud` renders locally, using
one persistent SSH connection to the VPS for state and commands.
For example, start HQ from `~/projects/game` on the VPS to delegate work there.
The service's installation directory is not the target repo. Local and VPS installations
have independent SQLite queues and OpenCode sign-ins. Use `hq-cloud` for the VPS queue.

For a laptop-off workflow, push your project to a private Git remote first. On the VPS,
after setting up the service below, clone the project and create a working branch:

```bash
mkdir -p ~/projects
git clone 'YOUR_REPO_URL' ~/projects/game
cd ~/projects/game
git switch -c hq/work
~/bottleneck-hq/.venv/bin/hq
```

Install the project's dependencies and provide any needed local configuration on the VPS.
The clone only contains committed, pushed files. Review changes with `git diff` and
`git status`, then commit and push the branch when ready. HQ does not automatically
sync, commit or push. On your laptop use `git fetch origin` and review `origin/hq/work`.

Copy this folder to `~/bottleneck-hq` on a Linux VPS, install Python 3.11+ and OpenCode
V2, and repeat the virtualenv/install/sign-in steps above **on the VPS**. Clone your
working repositories there too. Then:

```bash
mkdir -p ~/.config/systemd/user
cp deploy/hq.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now hq
sudo loginctl enable-linger "$USER"
```

The service assumes `~/bottleneck-hq` and an OpenCode binary under `~/.opencode/bin`,
`~/.local/bin`, or a standard system path. Edit the unit if your paths differ. Claude
Agent also needs its Claude Code executable on the service PATH. The supplied service
runs two task slots and respects your OpenCode permission settings. Do not additionally
run `hq start` for this same installation.

### Optional automatic updates

For an editable Git clone in `~/bottleneck-hq` with `origin` pointing to GitHub,
install the user timer on the VPS:

```bash
cd ~/bottleneck-hq
cp deploy/hq-update.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now hq-update.timer
```

Every five minutes the timer checks `origin/main`. It only fast-forwards a clean
`main`, checks startup in a temporary directory, and defers updates while chat
or work is running. The worker records the commit it started on in
`$HQ_HOME/running-commit`; whenever `HEAD` differs from it (fetched changes, or
local commits that are unpushed or ahead of origin) the updater restarts the
worker once idle. A diverged `main` is not merged; the local `HEAD` is used.
It refreshes the editable install if `pyproject.toml` changed,
then restarts the worker if active. The local UI uses the laptop checkout; pull
updates there and reopen `hq-cloud` to refresh both ends of the connection.
This only updates the HQ checkout, not your working repositories.

```bash
systemctl --user start hq-update.service       # check now
journalctl --user -u hq-update.service -n 30  # inspect last updates
systemctl --user disable --now hq-update.timer
```

### Local interface with VPS workers

Install HQ on both machines. Put the local `hq` executable on PATH, copy
`deploy/hq-cloud` into `~/.local/bin/` and set `HQ_HOST` to your SSH destination.
Create `~/projects/workspace` on the VPS and configure noninteractive SSH access.
Run `hq-cloud` (or `hq cloud user@host`) from the laptop. The VPS must have
`hq.service` running to process the queue.

Typing, scrolling, navigation and cached reads run locally. SSH carries changes
and responses, not keystrokes. The local read cache lives only in memory; the
VPS owns database writes, model discovery, logs and execution. If disconnected,
the interface keeps showing cached data and retries the connection. Writes with
uncertain delivery are never replayed automatically. Check before resending.

Use `hq-cloud login` for OpenCode setup, `hq-cloud inbox` to list active inbox items, or
`hq-cloud ssh` for the original remote terminal UI.

```bash
ssh -t your-vps 'cd ~/projects/game && ~/bottleneck-hq/.venv/bin/hq'
systemctl --user status hq
journalctl --user -u hq -f
systemctl --user stop hq
```

No public HTTP port is needed. Local Linux with systemd can
use the same service; WSL requires systemd enabled for this option.

## Operations and small architecture

```text
Textual UI ── SQLite queue ── independent asyncio worker
                                  └─ opencode run --standalone --format json
```

Each running task has a private OpenCode server/process group, so stopping a task can
stop its processes. Completed session history remains in OpenCode. One worker per
data directory is enforced using a file lock. Interrupted tasks are held for inspection
on restart instead of blindly repeating side effects.

```bash
hq doctor
hq worker --concurrency 2 --timeout 1800 --auto  # foreground alternative
```

Data: `~/.local/share/bottleneck-hq/` (override `HQ_HOME`). SQLite stores roles, tasks,
objectives, decisions, findings, context, revisions, conversations and activity. `logs/task-N.log` holds per-task output
(raw OpenCode events, or translated Claude Code events), `logs/task-N.session.jsonl` the raw Claude Code stream, and
`worker.log` holds detached-worker diagnostics. Set `HQ_OPENCODE` for a different
OpenCode executable. `hq stop` gracefully stops the worker for this `HQ_HOME`.
Active runs become blocked for review; queued work stays queued. Check with `hq doctor`.
Back up the data directory with the worker stopped. OpenCode owns its own session data.

Code map: `store.py` persistence; `memory.py` context and decisions; `worker.py` execution;
`backends.py` OpenCode / Claude Code commands and event translation; `chat.py` delegation; `ui.py` views/forms;
`cloud.py` and `bridge.py` SSH transport;
`cli.py` startup; `deploy/hq.service` hosting.

## Verify

```bash
.venv/bin/python -m unittest discover -s tests -v
```

Tests use a fake OpenCode executable and isolated data directories, so they do not
spend model credits.

Run the paired audit benchmark with `python -m hq.benchmark`. The default
uses scripted responses and a temporary database. For a paid comparison on
the same three synthetic documents, add `--live provider/model`. Review the
answers for unsupported conclusions, missing evidence, and whether the launch
criterion is actually met. Keyword presence alone is not a quality score.
Simulated timings and empty usage counters do not predict live performance.

</details>

## License

[MIT](LICENSE) © 2026 Harisai Karthikeyan.
