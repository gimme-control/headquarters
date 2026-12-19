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

Click the model under the prompt or press **Ctrl+T** to change HQ's
chat model across projects. Search the OpenCode list, choose with ↑/↓ and Enter, or
type a full `provider/model#variant` (variant optional). The same shortcut works
in HQ settings and task forms. A task choice applies only to that task and its retries.
Leave the task model blank for automatic routing.

You can stay in one chat and say “Use `provider/model` for the test run and
use your usual model to review the results.” Substitute an ID from the picker.
Receipts show explicit requests or the planned complexity. At first dispatch HQ
queries `opencode models --standalone` in the task directory. It uses name hints
(e.g. fast/mini for simple, opus/astra for complex, otherwise standard) to rank
listed models, falling back to another tier or the OpenCode default if discovery fails.
These are heuristics, not benchmarks. Explicit requests are never substituted:
a missing base ID blocks the task; if discovery fails, OpenCode checks the exact ID.
Listing does not validate variant support, credentials or quota. Operations shows the
selected model, reason, dependency state and live evidence. Retries reuse the selection.

Try “Let's think through the unit economics. Just discuss for now.” Then “Analyze
GPU usage at 20 and 40 hours independently, then combine both results into a report.”
The conversation runs through OpenCode's plan agent. It can respond normally or include
structured assignments. Headquarters validates and queues them after a successful reply;
look for **↳ #number** as the actual receipt. Execution uses the current directory, the
selected task model and a separate session. Chat receives recent task results and
objectives on the next turn. Task runs cannot recursively enqueue work through chat.

## Background coordination

Try “Compare the two latency measurements independently. Check whether the
samples support our launch criterion and flag any assumptions.” Completed,
blocked and review outcomes wake HQ even with the UI closed. Chat labels the
reply **Worker update**. A two-second delay groups nearby results for the same
request. Each request has its own review session. Workers cannot delegate.

- Ordinary chat can assign edits directly. Automatic follow-ups default to
  read-only checks and questions. To authorize follow-up edits, start a new main
  chat message with `/run <goal>`. Follow-up edits use a separate Git
  checkout and do not inherit the worker's automatic approval flag.
- HQ can request an independent reviewer with `verify: true` on an assignment.
  Downstream assignments wait for the reviewer too. A review is a model check,
  not a guarantee. Ask for concrete test output. For stronger isolation configure
  permissions on the underlying CLIs. Worktrees are not security sandboxes.
- To run independent writers concurrently, ask for isolated worktrees. Start
  from a clean committed project. Inspect the path in Operations, check the
  diff, commit the desired changes there and integrate the branch `hq/task-ID`
  into your checkout before accepting the task. HQ doesn't commit, merge or
  remove these checkouts. Non-isolated work still uses one writer per repo.
- Each run ends with one report the agent writes like a short email (see
  *Reports* below). Inbox shows it exactly as written.
- Each request allows five automatic reviews and three extra assignments.
  `HQ_FOLLOWUP_TOKENS` defaults to 150000 reported tokens for these extra
  calls. This is a soft limit checked between batches. Already queued work,
  initial assignments and missing usage reports can exceed it. Set
  `HQ_COORDINATE=0` on the worker to suppress new reassessments.
  A newer main-chat message prevents expansion of earlier requests. Clearing
  chat retires unclaimed reports. Neither action cancels existing tasks.
  Stop those individually in Operations. Retry a failed latest review with `/retry`.

## OpenCode or Claude Code

Tasks run through OpenCode by default. To run one through the Claude Code CLI
directly, give it a `claude-code/<model>` ID: `claude-code/opus`, `claude-code/sonnet`,
`claude-code/haiku`, `claude-code/fable`, or a full model name, with an optional effort
variant such as `claude-code/opus#high`. The model picker lists these when `claude` is on
PATH (override with `HQ_CLAUDE`). In chat, say e.g. “Use `claude-code/opus` for the
refactor”. Setting HQ's chat model to one also runs chat through Claude Code (plan mode).

Claude Code runs headless: `claude -p --output-format stream-json --permission-prompts none`.
Its permission mode is `acceptEdits` (or `auto` with `--auto`). Read-only work and chat use
`plan`. Automatic reviews and read-only Learn discussions use Read, Glob and Grep.
Linked Learn messages to an unpaused editing worker can edit. Override the modes with `HQ_CLAUDE_MODE` and
`HQ_CLAUDE_AUTO_MODE`. Your `~/.claude` and project settings, including `permissions.allow`,
apply. Automatic routing only picks OpenCode models; Claude Code runs only when you name it.

Automatic routing skips unavailable OpenCode models. A task that fails with “Model is
unavailable” records that model (ignoring `#variant`) and routing avoids it for
`HQ_MODEL_COOLDOWN` seconds (default 1800); a retried task is routed again. List models to
always avoid in `HQ_EXCLUDE_MODELS` (comma or space separated, e.g. `opencode/tidepool-alpha-free`).
If every listed OpenCode model is excluded, the task blocks with a clear message instead of
using the OpenCode default. Explicit task models are never filtered.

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
| `/clear` | Start fresh: hides the thread and HQ starts a new session. Nothing is deleted. In a Learn thread it resets that discussion. |
| `/stop` (or **Ctrl+X**) | Stop the reply in progress. |
| `/retry` | Resend your last message if it failed. |
| `/model`, `/task`, `/inbox`, `/help` | Model picker, new task form, Inbox, shortcut sheet. |

HQ can read, but not change, your Inbox and Operations state. Each chat turn includes a
compact snapshot labelled as reference data (not instructions): active Inbox items (id,
kind such as Required/Proposed question, blocked, review, report or pinned, linked task or
decision, title), a count plus the latest few archived items, and every non-archived task in
the project with status, note, model and dependencies, with archived tasks listed separately.
It is bounded (25 Inbox items, 40 tasks, 10 archived); omitted items are reported as counts.
To change Inbox or Operations, use the UI; chat has no write path to them.

**Up / Down** in an empty prompt recall your earlier messages in that thread. Each reply
shows the model that answered.

## The views

Use the top bar or press **1–4** to switch views.

1. **Chat:** press **b** for the active inbox and recent activity. Updates are
   silent. Press **u** to see recent notifications.
2. **Inbox:** agents' reports and anything else that needs you, under three
   headings: **Needs you**, **Working** and **Done**. Press **x** to archive an item without acting on it. A **Required**
   question still pauses linked work after archiving. A **Proposed** question
   never pauses work.
   Press **m** to open the active inbox or run `hq inbox` from the shell.
3. **Operations:** see every assignment, state and latest activity or result. Enter opens
   work details: the summary and live log (**f** switches between them). The summary distinguishes the model sent to the CLI
   from model metadata reported by OpenCode. When no metadata is emitted, the
   reported model is unknown. Changing HQ settings does not relabel a run.
   **l** (or **Watch**) opens a read-only, live view of the agent's full session while it
   runs or afterwards: assistant text, thinking where the backend emits it, tool calls with
   their inputs, tool results and errors, in Claude Code's terminal style. Tool results and
   long inputs are collapsed to a few lines; **x** expands or collapses them all, and
   **j/k**, **gg/G**, **Ctrl-D/U** scroll. The view follows new events until you scroll up;
   **G** resumes following. **q**, **Esc** or **l** go back.
   Press **v** for decision history. Enter inspects or overrides a recorded choice;
   an override changes future guidance, not past actions. **a** edits HQ settings.
4. **Archive:** everything you archived from Inbox or Operations, grouped as work,
   decisions and reports. **r** restores the selected item to where it came from.
   Nothing in the Archive is deleted.
**Context** (no tab): company facts, objectives, instructions, preferences, your
   decisions and optional **Knowledge** entries for Learn are managed through HQ chat.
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

Shared context applies across directories in the same `HQ_HOME` on the next chat
turn or worker run. Linked answers and retry guidance default to that task only;
choose the shared option to make them apply more broadly. Archiving removes an
entry from active context, not historical conversations, logs or the decision ledger.

### Reading Inbox, Operations and Archive

Select an item with **j/k**, arrows or a click. Its full text appears beside
the list, or below it in terminals narrower than 94 columns. Use **J/K** or the
mouse wheel to scroll the reading pane. The line under the list shows only the keys
the selected item accepts; click one to use it. **Enter** still opens the original discussion or work
### Reports

Each run ends with one report from the agent, written like a short email:

```
HQ_REPORT done
Subject: Login bug fixed: session cookie expired too early
The cookie lifetime was 5 minutes in auth/config.py. I changed it to 7 days
and ran the auth tests (14 passed).
HQ_END
```

HQ stores and shows it exactly as written: the subject is the Inbox title and the
rest is the reading pane. Nothing is filtered or rewritten. The status word is the
only part HQ reads: `done` finishes the task, `blocked` and `needs-you` stop it
under **Needs you**. Agents may recommend an option when they ask you something.
To follow up, open the task's session yourself (Enter, then the **Session** button),
then retry or accept the task in Operations. A run that ends without a report gets
a plain note saying so, and a refused action gets a "Needs permission" note naming it.
Inside Learn, **w** opens the linked work.

### Manage work and your inbox

In Operations, press **p** on a task or historical decision to add it to Inbox.
It remains in Operations. Adding the same item twice won't duplicate it.
If a required question is holding up a task, adding the task brings its questions
back. Archived inbox items stay archived across reconnects; a new blocker or review
can surface again.

Use **s** to stop queued or running work. **x** (or **Delete**) archives an inactive
or queued task, including its linked inbox items. For running work, stop it first
and wait for the worker to finish stopping. If unfinished tasks depend on the
one you want to archive, archive those dependents first. In **Archive**, **r**
restores a task without restarting it. Archiving preserves logs, files and saved
Context.

### Learn: chat about one task

From **Inbox**, press Enter on a question, or press **e** on any item in Inbox or
Operations, including completed work. Learn opens in the **Chat** tab as a chat about
that item (a task, or a finding or decision linked to one): its evidence at the top,
the conversation below, and the same prompt box. **Esc** (or click **× HQ**) returns to
the main HQ chat; each thread keeps its own draft.

For work that already has a session, Learn talks directly to that worker. A message
waits for a running task to finish. Instructions can modify the checkout and the
worker can update its result. For work that hasn't started, messages become
instructions for the first run. A required question instead opens a separate,
read-only discussion. Only Decide can release the hold. Standalone decisions
also use a read-only conversation.

Press **w** to inspect the linked work and its log, **d** to answer the open decision
(only the decision form records a choice), and **K** to add learning background
(**Knowledge** notes, managed through HQ chat, used only by Learn). Learn replies are
shown as returned; `HQ_TASK`, `HQ_DECISION` and `HQ_CONTEXT` lines in them have no effect.

### Keyboard

Press **?** for the shortcut sheet. The status bar shows NORMAL, INSERT or the current search.

| Keys | Action |
| --- | --- |
| `h` / `l`, `1`–`4` | Previous / next view, or jump directly |
| `j` / `k`, `gg` / `G` | Down / up, first / last row or log line |
| `Ctrl-D` / `Ctrl-U` | Half page down / up |
| `/`, `n` / `N` | Find text in the list, next / previous match; Esc clears |
| `Enter`, `q` | Open selected row, back from details or quit the UI |
| `e` | Learn about selected work, a report or a decision |
| `v` in Operations | Toggle work / decision history |
| `p`, `s`, `x` in Operations | Add to Inbox, stop, archive |
| `d`, `x` in Inbox | Decide, archive |
| `r` in Archive | Restore to Inbox or Operations |
| `i` in a Learn thread | Ask a question, or tell the task's agent what to do (relayed) |
| `w`, `d`, `K`, `Esc` in a Learn thread | Inspect linked work, decision form, learning background, back to HQ |
| `y` | Copy the latest reply (Chat) or the summary / log (work details) |
| `Up` / `Down`, `Tab`, `Ctrl-X` in chat | Recall messages, complete a `/command`, stop the reply |
| Mouse | Click tabs, key hints and status counts; double-click opens a row; Shift+drag selects text |
| `f` in work details | Switch scrolling between the summary and live log |
| `l` in work details | Watch the agent's full session live, read only (`x` expand results, `G` follow, `q` back) |
| `s`, `r`, `d`, `c` in work details | Stop, guide / retry, answer a linked Required decision, cancel instructions pending from Learn |
| `i`, `Enter` | Compose chat from any view, send |
| `Ctrl-J` or `Shift-Enter` | Insert a line break in chat |
| `?` | Open this shortcut sheet. The Chat view has no hint row under the composer; a dim `? keys` sits in the status bar after the Inbox, running and queued counts (clickable) |
| `Ctrl-T` | Choose model in chat, HQ settings or new task form |
| `b`, `m`, `u` | Toggle briefing, open Inbox, show notifications |
| `Ctrl-C` | Copy selected text, or do nothing when nothing is selected. Use Esc then q to quit. |
| `Ctrl-Z`, `fg` | Suspend UI, then resume from a job-control shell |
| `o`, `a`, `n` | Create in current view, worker settings, new task when not searching |
| `Ctrl-J` / `Ctrl-K`, `Ctrl-S` | Next / previous form field, save |
| `Esc` | Leave the prompt, cancel a form, or return from details |

On an empty briefing `/` also starts a chat. Assign an existing local directory to
each task. The worker uses that directory's OpenCode configuration and your account's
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
Blocked or review items hold dependents until resolved. For parallel code edits, create your own worktrees
and assign their paths:

```bash
git -C ~/my-project worktree add -b agent/research ~/worktrees/research
```

These locks coordinate one HQ queue. Plan permissions are not an OS sandbox;
avoid granting write access to plan or directing agents outside their assigned paths.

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
`learning.py` and `study.py` Learn chat, instruction relay and its UI; `cloud.py` and `bridge.py` SSH transport;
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

## License

[MIT](LICENSE) © 2026 Harisai Karthikeyan.
