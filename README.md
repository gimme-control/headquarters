# Headquarters

**Headquarters is a personal, vibe-coded internal tool I built and used to manage
OpenCode agents from my terminal.** I’m sharing it under the [MIT license](LICENSE)
so you can fork it, change it, and use the parts that fit your workflow.

I wanted to talk through an idea without turning every thought into a ticket.
In `hq`, I can ask my Chief of Staff a question, hand a specific job to the CTO,
then close the terminal and come back to the result. The roles are just names
and instructions. You can replace them with your own.

![Headquarters chat with an example task delegation](previews/chat.png)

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
`--auto` passes OpenCode's own flag to approve permissions not explicitly denied.
Omit it to use your existing permission settings; interactive permission requests
can leave unattended runs waiting until the task timeout (default one hour).

## Talk first, delegate when useful

Run `hq` in your project. Press **i**, type a message and press **Enter**.
The default conversation is with your Chief of Staff. **Tab** in the prompt switches
agents; each agent has a separate OpenCode session per working directory. If offline,
sending starts the worker with default permissions, including any previously queued work.

Try “Let's think through the unit economics. Just discuss for now.” Then “Have the
CTO model GPU usage at 20 and 40 hours per month and report the break-even rate.”
The conversation runs through OpenCode's plan agent. It can respond normally or include
structured assignments. Headquarters validates and queues them after a successful reply;
look for **↳ #number** as the actual receipt. Execution uses the current directory, the
assigned agent's model and a separate session. Chat receives recent task results and
objectives on the next turn. Task runs cannot recursively enqueue work through chat.

Task updates trigger a toast and terminal bell in the UI. Press **m** for the persistent
inbox and Enter on an update to inspect evidence. When disconnected, read updates on
return or run `hq inbox`. There is no external push service. **Ready for review** means
the agent finished its run. Accept the result to mark it done.

## The five views

![Briefing with example tasks and recent activity](previews/briefing.png)

- **Chat:** conversations and delegation. Press **b** for the briefing with priority-ranked work awaiting review or blocked, worker heartbeat,
  pending decision count and recent activity. Press Enter on a row to inspect it.
- **Decisions:** record questions, competing recommendations, and your answer.
  Linking a task holds it; answer all its questions, then use **Guide / retry**.
- **Bottlenecks:** priority-ranked tasks, live logs, stop, retry with guidance,
  acceptance review, OpenCode session entry, and `$EDITOR` (default `nvim`).
- **Agents:** add/edit any role and its instructions; optionally choose a
  `provider/model#variant`. Chief of Staff, CTO, and Researcher are prefilled.
- **Objectives:** outcomes, measurable success criteria, and manually recorded evidence.

### Keyboard

Press **?** for the shortcut sheet. The status bar shows NORMAL, INSERT or the current search.

| Keys | Action |
| --- | --- |
| `h` / `l`, `1`–`5` | Previous / next view, or jump directly |
| `j` / `k`, `gg` / `G` | Down / up, first / last row or log line |
| `Ctrl-D` / `Ctrl-U` | Half page down / up |
| `/`, `n` / `N` | Find text in the list, next / previous match; Esc clears |
| `Enter`, `q` | Open selected row, back from details or quit the UI |
| `i`, `Tab`, `Enter` | Compose chat from any view, cycle agents, send |
| `b`, `m` | Toggle briefing, open inbox |
| `Ctrl-Z`, `fg` | Suspend UI, then resume from a job-control shell |
| `o`, `a`, `n` | Create in current view, add agent, new task when not searching |
| `Ctrl-J` / `Ctrl-K`, `Ctrl-S` | Next / previous form field, save |
| `Esc` | Leave the prompt, cancel a form, or return from details |

On an empty briefing `/` also starts a chat. Assign an existing local directory to
each task. The worker uses that directory's OpenCode configuration and your account's
connections. Role instructions are prompt context; roles do not create separate accounts.

Flow: `queued → running → review → done`. Errors/timeouts/interruption become `blocked`.
Exit code zero means **review**, not proven completion. Inspect logs before accepting.
Use **Stop**, wait for `blocked`, then **OpenCode** to intervene in the saved session,
or **Guide / retry** to continue with a new instruction. The linked goal, measurement and
decision answers go into the prompt. Use **Running task** on Agents to inspect live work.
The detail panel shows readable output from the latest attempt, refreshed every two seconds.
Sessions are captured from OpenCode JSON events. Full raw logs stay on disk.

Multiple agents run concurrently (three by default), but tasks with the same canonical
working directory run sequentially. For parallel code edits, create your own worktrees
and assign their paths:

```bash
git -C ~/my-project worktree add -b agent/research ~/worktrees/research
```

Avoid assigning overlapping directories or different subdirectories of the same checkout
to concurrent tasks; the simple directory lock only compares exact resolved paths.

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

The worker uses paths on **its own machine**. SSH only carries terminal input/output.
For example, start HQ from `~/projects/game` on the VPS to delegate work there.
The service's installation directory is not the target repo. Local and VPS installations
have independent SQLite queues and OpenCode sign-ins. Run `hq` over SSH for the VPS queue.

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

For a one-command SSH launcher, copy `deploy/hq-cloud` into `~/.local/bin/` on your
laptop, make it executable and set `HQ_HOST` to the SSH destination. Create
`~/projects/workspace` on the VPS. Run `hq-cloud` to open HQ there, `hq-cloud login`
for OpenCode provider setup, or `hq-cloud inbox` to see updates.

```bash
ssh -t your-vps 'cd ~/projects/game && ~/bottleneck-hq/.venv/bin/hq'
systemctl --user status hq
journalctl --user -u hq -f
systemctl --user stop hq
```

No public HTTP port is needed. SSH is your remote UI. Local Linux with systemd can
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
objectives, decisions, and activity. `logs/task-N.log` holds per-task output, and
`worker.log` holds detached-worker diagnostics. Set `HQ_OPENCODE` for a different
OpenCode executable. `hq stop` gracefully stops the worker for this `HQ_HOME`.
Active runs become blocked for review; queued work stays queued. Check with `hq doctor`.
Back up the data directory with the worker stopped. OpenCode owns its own session data.

Code map: `store.py` persistence; `worker.py` execution; `chat.py` delegation; `ui.py` views/forms;
`cli.py` startup; `deploy/hq.service` hosting.

## Verify

```bash
.venv/bin/python -m unittest discover -s tests -v
```

Tests use a fake OpenCode executable and isolated data directories, so they do not
spend model credits.

## License

[MIT](LICENSE) © 2026 Harisai Karthikeyan.
