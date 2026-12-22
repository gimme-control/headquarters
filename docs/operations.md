# Operating orc

How to run agents on more machines, connect apps, and look after the data.
Daily use is in the [README](../README.md).

## Add a project on Oracle

Start in a trusted clone with a commit and a GitHub `origin`. Replace the path,
name and example IP with your own. Use a unique project name, up to 80 characters
from letters, digits, underscore, dot and hyphen, starting with a letter, digit
or underscore. Choose a simple checkout path without spaces for PC workers.

```bash
cd /path/to/my-app
git rev-parse --verify HEAD
git remote get-url origin
ORACLE=192.0.2.1  # replace with your Oracle server address
orc-register my-app --oracle "$ORACLE"
```

This is an offline preview. It checks the checkout and local registry. It does
not test GitHub access or make changes on Oracle. Pick **one** of these commands.

```bash
# Public repo, review branches kept on Oracle, no new GitHub write key
orc-register my-app --oracle "$ORACLE" --apply

# Private repo, read-only deploy key, review branches kept on Oracle
orc-register my-app --oracle "$ORACLE" --private --apply

# GitHub review branches and optional PC workers, like this
orc-register my-app --oracle "$ORACLE" --write --laptop --apply
```

Remove `--laptop` to skip installing PC workers. It won't disable existing services.
Remove `--apply` from either command to preview it first. The remote setup expects
the existing Ubuntu Orc host with trusted SSH access, sudo, systemd user services,
Orc CLI and the setup scripts in `~/orc/scripts`. Write mode also needs the
Oracle account's GitHub CLI to be authorized to inspect protection and manage
deploy keys. It checks classic protection on the default branch `main` for
mandatory pull requests including admins, blocked force pushes and blocked
deletion. It does not change branch rules or require an approving reviewer.
A deploy key has repository write access, so keep these rules enabled.

On apply, Orc prepares a separate queue, on-demand worker, recovery timer,
daily snapshots and weekly archival. It then creates restricted SSH access,
pins the checkout and, with `--laptop`, installs a WSL worker service for each of
Claude, Codex and OpenCode that this PC has.
In public review mode the review remote is
`~/.local/state/orc-projects/my-app/state/review.git` on Oracle.
A failure after provisioning begins can leave partial setup. Inspect the error
and rerun the same command after fixing it. Use the same publication mode.
Never reuse a name for a different repository.

```bash
orc-register --list
orc context
orc doctor
orc workers
```

Ask the desktop plugin to list projects. No plugin rebuild is needed.

### Existing coordinator or local experiments

```bash
# In the intended clone, using an already provisioned human SSH alias
orc init --project my-app --connect my-existing-human-alias
# In a different, disposable repository for local-only experimentation
orc init --local --project my-local-test
```

`init` writes the Git project name and records the current checkout for the
plugin. Repeating it in another clone can replace that mapping. It does not
create an Oracle worker, deploy key or backups. A saved remote route still wins
on later calls without `--local`. Use distinct names for local projects.
Explicit `--connect` overrides `ORC_CONNECT`, then Orc checks the saved route and
finally the repository's `orc.connect` when inferring the project from Git.
An unreachable pinned route fails instead of silently starting local work.

## Oracle starts its own workers

Run this on Oracle as the Orc database owner. Each additional project has a
private queue under ~/.local/state/orc-projects/PROJECT/state, a dedicated worker
timer and project-scoped SSH aliases. All workers share the machine limits.
For public repositories append --local-review, or --private-review for a private one with a read-only key, to keep review branches on Oracle
in state/review.git without creating a GitHub write key. From a registered WSL clone,
run bash /path/to/orc/scripts/connect-oracle.sh ORACLE_IP --services to pin
the route and enable optional laptop workers. Omit --machine for Oracle jobs.
Use --machine laptop to request PC execution explicitly.

```sh
bash scripts/setup-oracle.sh OWNER/REPO PROJECT
# For a separate project queue under orc-projects/PROJECT/state
bash scripts/backup-timer.sh PROJECT
bash scripts/archive-timer.sh PROJECT
```

Then sign in the agents' own user. Repeat this only if a job says it is not logged in.

```sh
sudo -iu orc-agent claude auth login
sudo -iu orc-agent codex login --device-auth
```

* Each `assign` or `retry` makes systemd start a worker, which exits when nothing is queued. At most two jobs run at once. Jobs keep going after SSH disconnects. A timer picks up queued jobs every minute, which covers reboots. A job that was running during a reboot ends as stopped or lost and needs `retry`.
* `--agent` is `claude` (default) or `codex`. `--machine laptop` sends the job to a polling worker named `laptop` or `laptop-AGENT` instead. It waits if that machine is off.
* Oracle uses the latest default branch unless you specify --base submitted or a full SHA available on origin. Each run records the actual commit.
* The agent runs as `orc-agent` on a private copy of the repo, without access to the Orc database, keys or tokens. Up to the last 60,000 bytes of the final message become the memo. Orc applies its changes as a patch and pushes them to the job's own `orc/*` branch, never forced. If the push fails, the job says so and keeps the work on Oracle. The deploy key itself can write to any branch, so protect `main` on GitHub too.
* Jobs can't use the mailbox commands (`block`, `reply`) on Oracle. The log shows what the agent says and runs as it happens.
* `orc attach ID` reopens a job's Claude or Codex conversation in its copy under `/var/lib/orc-agent/jobs`, through your own SSH login. See [Watch or reopen](#watch-or-reopen-an-oracle-job). `runs/LABEL/resume.env` records the session.
* A copy stays `ORACLE_RESUME_HOURS` (default 72) after its last use. Set it with a systemd drop-in for the worker unit. The next job then removes the copy with the same checks as `maintenance.py clean`: its files must equal a commit on the job's branch, and it must hold no other commits, stashes, nested repositories or ignored files that are not caches. Otherwise it stays, whatever its age.

The MCP server can run there too, with `--repo ~/.local/state/orc/repos/PROJECT --pull`. Give it its own SSH key with that command forced in `authorized_keys`, and have the desktop app run `ssh`.

## Watch or reopen an Oracle job

```bash
orc watch 42          # follow it live without touching it
orc attach 42         # reopen the same conversation, with its files
orc attach 42 --yes   # do not ask before stopping a running job
```

`watch` works for every job. It shows a laptop terminal read-only and follows the
log of anything else. An Oracle job's log lists what the agent says and runs while
it works.

`attach` on a running Oracle job asks first, stops the unattended run, then opens
the conversation as `orc-agent` with the job's restrictions. Finished, failed and
stopped jobs open directly. When you leave, Orc commits the changes to the job's
`orc/*` branch, pushes it and adds a note to the thread. A dropped connection does
the same. If saving fails, Orc says why and the files stay where they are.

It uses your own SSH login to Oracle, never Orc's restricted keys. Set it once per
checkout. Oracle needs this version of `orc` in `~/.local/bin`.

```bash
ssh oracle-login true    # a host in your ~/.ssh/config
git config --local orc.oracleLogin oracle-login
```

A job's files stay on Oracle for 72 hours after they were last used. After that the
next job removes them, but only if everything is on the job's branch. A stopped
job's files are not on a branch until you attach, so they stay until then.

## One coordinator

Use a dedicated account on Oracle. Keep its SQLite database and WAL on local Linux storage. The default directory is `~/.local/state/orc`. If setting `ORC_HOME`, use a private absolute directory outside all repositories. Use the same path for all coordinator invocations including forced commands. Each worker has its own local artifact directory.

In a committed clone on Oracle, configure Git author identity and choose a unique, stable project name. Orc saves it in local Git config shared by linked worktrees. Other clones must opt into the same name. Use a distinct worker name per command and machine.

```sh
unset ORC_CONNECT ORC_PROJECT
orc init --project my-app
orc worker --name oracle-cpu --tags cpu --concurrency 2 -- python3 -c 'import sys; print(sys.argv[1])' '{prompt}'
```

In another Oracle terminal in the same repo, set H as above. The CPU job can finish while the GPU worker is offline. Replace sample IDs below with the IDs returned by assign.

```sh
orc assign "Run five seeds" --agent sim --requires gpu,cuda
orc assign "CPU smoke test" --requires cpu
orc list --json
orc workers
orc show 1
orc send 1 "Use smaller batches"
orc thread 1
orc logs 2
orc inbox
orc inbox --all
orc runs 2
```

Workers poll for the oldest compatible job matching project, agent (default `default`) and every required tag. `--once` polls once per slot and waits for claimed jobs. A successful worker command can report a failed assignment. Check show or runs. Arguments after `--` go directly to the program. An entire `{prompt}` argument is replaced literally. Use `orc assign -- '--json'` for text resembling options. Never use prompt text as program source.

## Laptop and SSH

Use separate SSH keys for the human, worker and mailbox. On Oracle place the following forced commands on their respective lines in the coordinator account's authorized_keys. Substitute the installation path and real public keys. The human key grants full coordinator authority. Keep it off worker accounts.

```text
restrict,command="/home/orc/.local/bin/orc serve" ssh-ed25519 HUMAN_PUBLIC_KEY
restrict,command="/home/orc/.local/bin/orc serve --worker laptop --project my-app" ssh-ed25519 WORKER_PUBLIC_KEY
restrict,command="/home/orc/.local/bin/orc serve --mailbox --project my-app" ssh-ed25519 MAIL_PUBLIC_KEY
```

Configure SSH aliases with pinned host keys and the matching private key files. Only configure the human alias on trusted human clients. For example, use these entries in ~/.ssh/config with your Oracle hostname.

```text
Host oracle-human
    IdentityFile ~/.ssh/orc-human
Host oracle-worker
    IdentityFile ~/.ssh/orc-worker
Host oracle-mail
    IdentityFile ~/.ssh/orc-mail
Host oracle-human oracle-worker oracle-mail
    HostName oracle.example.org
    User orc
    IdentitiesOnly yes
    BatchMode yes
```

A remote human runs `export ORC_CONNECT=oracle-human` and `orc init --project my-app` in their clone. Commands can override defaults with `--connect` and `--project`. The client requests `orc serve` over SSH. The forced command runs the absolute binary, reads versioned newline JSON on stdin and exits on EOF. No Orc daemon or shared network database is needed.

On the laptop, in a separate clone containing experiment.py and the exact submitted commit, run

```sh
git config --local orc.project my-app
git fetch origin
orc worker --connect oracle-worker --mailbox oracle-mail --name laptop \
  --tags gpu,cuda --concurrency 1 --agent sim -- python3 experiment.py '{prompt}'
```

The submitting clone pins HEAD. Uncommitted changes, local-only commits, datasets, dependencies and CUDA installations stay on their machines. Transfer missing commits via an authorized Git remote or bundle, verify with `git cat-file -e COMMIT^{commit}` on the worker and retry explicitly.

## Live interaction and correspondence

For a local terminal, start this worker in one shell and assign from another. Use an actual interactive harness in place of Python as needed.

```sh
orc worker --name console --agent repl --interactive -- python3 -i
# From another shell
orc assign "Inspect the data" --agent repl
orc attach 3
# In Python, try import os followed by print(os.environ["ORC_PROMPT"])
# Press Ctrl-b then d
orc attach 3
# Detach again
orc stop 3
orc logs 3
```

Each interactive run has a dedicated tmux server and PTY from startup. For remote access add `--host laptop-shell` to the interactive worker and use `ORC_ATTACH=console=laptop-shell orc attach 3` with the actual worker name and an owner-configured SSH alias. It needs inbound SSH with PTY access to that worker account. If the laptop can only poll out, use a trusted human client on the laptop with `ORC_ATTACH=local` and coordinator access. Attach requires a running interactive session. Headless jobs have no terminal.

Send appends to the thread. It never injects keystrokes. A harness can poll and use the following commands from its fresh worktree. Orc provides ORC_BIN, ORC_ID, ORC_RUN, ORC_PROJECT and ORC_PROMPT. Keep the run-scoped ORC_MAIL capability private.

```sh
"$ORC_BIN" thread --json
"$ORC_BIN" reply "I reproduced the issue"
"$ORC_BIN" list
"$ORC_BIN" inbox
"$ORC_BIN" show 2
"$ORC_BIN" reply 2 "Evidence from my run"
"$ORC_BIN" memo "Conclusion, evidence, rationale, next step and open question"
"$ORC_BIN" block "May I change the public interface?"
```

Use `assign --private` to disable discovery in both directions. Only humans can delegate or read across projects. Inbox shows one current memo per assignment with blocked questions first, then reviews. Prior questions, answers and authored memos remain in the thread. Retry starts a fresh preview. Without a new memo, completion shows the operational result.

### Human decisions

```sh
orc block 3 "Hold off on editing the public interface"
orc send 3 "Here is another constraint"   # keeps it paused
orc resume 3 "Keep the current interface and proceed"
```

Have the harness invoke block synchronously before a consequential action. The agent-side command waits for a human resume and the harness should check the decision in the thread before proceeding. Stop on command failure. A human can also initiate a pause. The worker checks for decisions on heartbeats at one-second intervals locally and four-second intervals over SSH. A healthy connection normally adds up to one interval plus round-trip time and scheduling delay. The headless supervisor sends SIGSTOP and SIGCONT to the command's process group. For interactive jobs a live pane supervisor controls a separate foreground group on the original PTY. This avoids tmux automatically continuing a stopped pane leader. The supervisor polls the local hold every 30 ms. The worker continues to renew the lease while paused. A hold during Git checkout gates command startup after checkout completes. The database records the request first. This is not an instantaneous interlock. External operations, independent process groups and remote services can continue. Restrict irreversible permissions separately.

Only resume a live run. If the process has exited, send guidance and retry after inspection. A stopped terminal can still buffer input. Use the thread for decisions.

### Transport

Upgrade the coordinator before workers. Worker slots reuse an ordered SSH session across claims, uploads and results. A separate monitor connection handles heartbeats for long runs. Log records carry up to 128 KiB of raw output each. Each exchange has a 25-second deadline. A timeout, malformed reply or disconnect closes the stream. A fresh request opens a new session. Orc never repeats a claim, assignment or message after losing its acknowledgment. Heartbeats, log chunks and results are safe to repeat, so workers do.

A lost connection does not stop a running job. The agent keeps working while its worker tries to reconnect every few seconds, for as long as it takes. A new job waits for the connection before its agent starts. After 60 seconds without contact the coordinator shows the job as `lost`. When the worker comes back, the same attempt continues, including an open question or a stop that was requested meanwhile. A job that ends during an outage commits its work first, keeps its result in `runs/SESSION/result`, and delivers it when the connection returns, or after the worker restarts. `stop ID` on a lost job gives up on it, and `retry ID` replaces it: the old agent then stops as soon as its worker reconnects, and its work stays on its own branch. If the connection drops at the moment a job is claimed, the job is not started and shows as `lost` until you retry it.

Single CLI invocations still start their own SSH process.

Data commands accept `--json` and emit arrays of objects with string values. Empty strings represent missing values. Diagnostics go to stderr and command errors return nonzero. Text fields are limited to 64 KiB. Piped logs stream raw bytes, and `--json` logs carry hex chunks, ordered by log ID. The coordinator checks contiguous 64-bit byte offsets and rejects conflicting duplicates. Treat output as untrusted terminal data. Keep secrets out of prompts, output and terminal sessions.

## How interactive jobs finish

Claude, Codex and OpenCode wait for more input when their turn ends. For an `--interactive` worker Orc learns from the agent itself that it has finished, asks it to exit, saves its last message as the memo (unless the agent wrote one), commits and moves the job to review or completed.

| Agent | Finish signal, for this session only |
| --- | --- |
| Claude | Stop, StopFailure, UserPromptSubmit, PreToolUse and idle Notification hooks in a generated file passed with `--settings`. Your own hooks still run. |
| Codex | `-c notify=...`, which replaces a `notify` program of your own in these jobs. The thread's file in `~/.codex/sessions` is read for errors and later turns. Runs with `--no-daemon`. |
| OpenCode | A generated plugin passed with `OPENCODE_CONFIG_CONTENT`. Runs with `--standalone`. |

A session stays open while someone is attached, while the job is blocked, while the agent waits for an answer or permission, and while its background agents, commands or scheduled wakeups are active. A background server that never exits therefore keeps the job open until you stop it.

* `--detach-grace SECONDS` or `ORC_DETACH_GRACE`, default 120: how long a finished session stays open after the last person detaches. `laptop-service.sh` writes the variable into the services.
* `--finish auto|off|claude|codex|opencode`, default auto: auto goes by the program's file name. Name the agent if the file is called something else. The program must be the agent itself, not a wrapper that rejects extra arguments.
* A last message that ends in a question mark puts the job in review with "ended with a question", never in completed, and blocks `--auto-merge`. This is a guess from the text. It misses questions followed by more text.
* A job that is stopped, interrupted, timed out or failed has its nonignored changes committed to the job branch with "INCOMPLETE work" in the commit message and the job detail. Repository hooks and signing are skipped for that commit. If it cannot be made, the detail says so and the worktree keeps the files.
* The job detail has the command that reopens the closed conversation. Run it in the job's `work` folder.
* Claude with `disableAllHooks` or `allowManagedHooksOnly` sends no signal. Such jobs still need `/exit`.

## Results and recovery

* Each attempt creates a unique branch and `$ORC_HOME/runs/SESSION/work` on the worker. The adjacent output and check files hold process and check logs. A successful command snapshots all nonignored changes in this initially clean worktree, including new files. Keep unrelated files, generated artifacts and secrets elsewhere. Failures retain the worktree. Use `runs ID` and `logs ID --run RUN` for history.
* Only enable `--auto-merge --check PROGRAM --check-arg ARG` on an explicitly authorized local worker. Repeat --check-arg as needed. Use a dedicated, exclusively managed target checkout. Orc checks the candidate in its worktree, verifies cleanliness and commit identities, renews the lease and allows only a fast-forward from the pinned base. A missing or failed check, conflict, changed candidate or moved target leaves work for review. Consider deployment triggers before enabling integration. Orc never deploys, and pushes only `orc/*` branches from workers started with `--github`.
* For a remote result, inspect the branch on the worker. For example, use `git bundle create /tmp/result.bundle refs/heads/BRANCH`, transfer securely and run `git fetch /path/to/result.bundle refs/heads/BRANCH` in the target clone. Inspect FETCH_HEAD and test the exact intended result. Uncommitted work and ignored artifacts need separate transfer. After human review or manual integration, record the decision with `resolve ID TEXT`. Resolve only updates the coordinator.
* Stop requests end the supervised process group or dedicated tmux server. SIGINT and SIGTERM stop the worker. A crash can leave execution ambiguous. Leases expire after 60 seconds of coordinator time, reflected on the next request. A lost job whose worker is still alive resumes by itself, see Transport. Otherwise inspect the owning machine, logs, checkout and refs before `retry ID`. For an orphaned terminal verify the exact session with `tmux -L SESSION list-sessions` before joining or stopping it manually. Retry retains the base policy, thread and run history. The latest policy can fetch a newer base. There is no automatic replay. Git and SQLite cannot commit atomically, so verify the actual target after an interruption during integration.
* Check storage and archive completed work using the maintenance tool.

## Desktop apps (MCP)

`mcp/server.py` lets Claude, ChatGPT or any other MCP client use Orc over stdio. It needs only Python 3.9+ and offers projects in registered mode plus assign, list, show, logs, inbox, thread, send, resume, stop, workers, status, doctor, events, runs, retry and resolve. There is no shell tool. Log output is cut to its last 3000 characters by default, stripped of control characters and marked as untrusted.

For local headless jobs only, start these workers in a separate terminal. Skip this step for Oracle.

```sh
bash scripts/headless-workers.sh /path/to/repo
```

It serves two agents, `claude-headless` and `codex-headless`. Jobs run in worktrees and end with a memo.

* The headless wrapper saves the last 60,000 bytes of the final answer as a memo. It withholds the real mailbox capability from both programs. The Codex invocation no longer grants the entire Orc state directory as a writable workspace.
* Use only mutually trusted jobs. Same-user processes may still reach files outside their checkout. Use separate identities for projects with different trust requirements. The private flag filters mailbox visibility only.

### Generic Orc plugin

Build it with `python3 scripts/package-mcp.py` and import `orc.zip` in the desktop plugin manager.
The package uses your default WSL user and distro.
Ask Orc to list projects, then specify the project for each operation, for example
"Show workers for my-app" or "List jobs for my-app".

The server discovers names from the local project table and saved routes on each
call. A saved remote route takes priority over a local project of the same name.
No repository path, account name or SSH alias is bundled. If the same project
exists on both coordinators, use the CLI with --local for its local history.
Each `orc init --project NAME` records the current checkout in ORC_HOME/checkouts.
For a remote registration use `orc init --project NAME --connect ALIAS`.
Register existing clones once to enable assignments. A missing or mismatched
checkout prevents assignment. Rebuild with `python3 scripts/package-mcp.py`
after adapter changes. Adding a project does not require rebuilding the plugin.

For manually configured clients replace Ubuntu and the server path below.

Claude desktop, in claude_desktop_config.json:

```json
{
  "mcpServers": {
    "orc": {
      "command": "C:\\Windows\\System32\\wsl.exe",
      "args": ["-d", "Ubuntu", "--exec", "python3", "/path/to/orc/mcp/server.py", "--registered"]
    }
  }
}
```

For the Codex client on Windows, in `%USERPROFILE%\.codex\config.toml`:

```toml
[mcp_servers.orc]
command = 'C:\Windows\System32\wsl.exe'
args = ["-d", "Ubuntu", "--exec", "python3", "/path/to/orc/mcp/server.py", "--registered"]
```

For single-project installations use `--repo /path/to/repo` instead of
`--registered`. Only that mode supports `--connect ALIAS` and `--pull`.
Tool input cannot select arbitrary paths or hosts.

## Deployment and recovery

Back up the coordinator and drain v2 workers. The first v3 connection migrates
the database transactionally, preserving hexadecimal logs. New chunks use binary
storage. Old binaries cannot open v3. Upgrade the coordinator before polling
workers, clients and the MCP package. Verify routing and builds with doctor.
For rollback, quiesce workers and use the previous binary with a restored backup.
Reconcile refs, tasks and orphaned processes before resuming. Restore launchers,
routes, Git repositories, SSH and services separately.

```sh
python3 scripts/maintenance.py storage
python3 scripts/maintenance.py backup "$HOME/orc-before.sqlite3"
python3 scripts/maintenance.py --home "$HOME/orc-restore" restore "$HOME/orc-before.sqlite3"
bash scripts/backup-timer.sh
# Optional weekly cleanup on the coordinator after 30 days
bash scripts/archive-timer.sh
python3 scripts/maintenance.py gc --days 30 --worktrees
python3 scripts/maintenance.py gc --days 30 --worktrees --archive "$HOME/old-runs.sqlite3"
```

Restore requires a fresh directory and expires old leases. Never run a restored
queue alongside production. The timer keeps 14 daily snapshots on the same host.
Keep a separate off-host copy for disaster recovery. GC previews completed runs.
Adding --archive takes a verified database backup before discarding eligible log
rows. With --worktrees it also runs `clean`, which removes finished checkouts with
nothing unsaved and branches already merged into the default branch. Jobs in review
stay. Weekly archives are kept in ~/.local/state/orc-archives until an operator moves
them to longer-term storage. Backup and archive timers belong on the coordinator
only. `orc doctor` shows the age of the last backup.

On configured WSL hosts run `bash scripts/laptop-service.sh /absolute/repo PROJECT SSH_PREFIX`
to enable supervised polling. Retire previous pollers only after verifying they
are idle. WSL must be running. It installs a service for each agent this PC has. The services share nine reservations in
ORC_HOME. --gpu-slots controls jobs tagged gpu or cuda. NVIDIA detection occurs
at installation. Check CUDA dependencies separately. Configure ORC_MIN_FREE_MIB,
ORC_MIN_DISK_MIB, ORC_MAX_LOAD and ORC_JOB_TIMEOUT per machine. Zero disables a
limit. The heartbeat monitor checks deadlines including pauses. Supervised Git
commands also stop on cancellation. Recognized authentication and rate-limit
failures suspend new claims by that provider on that worker for five minutes and
one minute respectively. The failed assignment needs an explicit retry. Interactive laptop jobs have no default deadline. Oracle defaults to two hours, with limits on
memory, CPU, tasks, temporary storage and individual files. Total checkout
size remains subject to available disk.

Uploaded logs mask Orc run and mailbox credentials. Protect local raw output and
other credentials printed by applications. Oracle masks sibling job directories
during copy, execution, patch generation and cleanup. Only the provider phase
requests write access to the shared account home. Provider configuration and
credentials can still persist across runs on that account.

## Storage

Run from the Orc source directory as the coordinator owner. Set `ORC_HOME`
to the specific project's state directory before maintenance. For example, on
Oracle, a separate project uses `~/.local/state/orc-projects/my-app/state`.
The first project uses `~/.local/state/orc`. A WSL worker has
its own files. Its local database does not contain the remote queue.

Finished checkouts take the most space. `clean` lists the ones that can go, on any
machine, and removes them with `--apply`.

```bash
python3 scripts/maintenance.py clean
python3 scripts/maintenance.py clean --days 7 --apply
```

It keeps active jobs, jobs waiting for your review, uncommitted files, ignored files
that are not caches, commits that are on no branch, and branches that are not merged
into the default branch. It says why it kept each one. It does not recognise squash
merges, so those branches stay.

```bash
python3 scripts/maintenance.py storage
python3 scripts/maintenance.py gc --days 30 --worktrees --outputs
python3 scripts/maintenance.py gc --days 30 --unresolved-logs
```

These are reports. Storage shows database log bytes, run IDs, worker files and
unmatched worker directories by session. Compare the session labels with the
coordinator's `show` output. File sizes are logical bytes and exclude symlink
targets. GC reports eligible records without deleting them until you pass
`--archive /new/path.sqlite3` or `--archive-dir /path`. Archive files contain
private project data. Keep them outside the checkout with restricted access.

The completed-run policy also runs `clean` and removes byte-identical copies
of verified, archived log output. Edited or redacted copies are retained.
`--unresolved-logs` includes old inactive failed, stopped, lost and review logs
in the database archive. It does not remove unresolved checkouts or their files.
The scheduled policy omits this flag.

For a worker, `--log-bytes 16777216` or `ORC_LOG_BYTES=16777216` keeps the first
16 MiB of combined output plus a truncation marker. Additional output is drained
so the child can finish. This applies separately to the main command and check.
Zero disables the limit. A cap can hide later diagnostics. This is not a quota
on worktrees, patches, bundles, provider caches or output created by job code.

If startup reports a mixed schema, stop writes, preserve the original and
choose a new backup path and an unused recovery directory. Example commands
assume the affected ORC_HOME is already set and the current binary is on PATH.

```bash
python3 scripts/maintenance.py backup "$HOME/orc-before-repair.sqlite3"
python3 scripts/maintenance.py --home "$HOME/orc-recovered" repair-copy "$HOME/orc-before-repair.sqlite3"
ORC_HOME="$HOME/orc-recovered" orc --local doctor --project my-app
```

Repair validates integrity, foreign keys and the version 3 schema against a
fresh database, including columns, indexes and triggers. It only corrects the
version on a new copy, expires restored leases and refuses unknown layouts.
Inspect the copy before any cutover. Separate routes, SSH keys, launch scripts
and worktrees are outside the SQLite backup.

## Trust boundary

Run only trusted harnesses, repositories, hooks and checks under the worker account. The coordinator restricts authenticated worker keys by name and project, and validates distinct live mailbox and lease credentials. The child receives mailbox access and no lease credential. A same-user process can still remove environment restrictions, read files, access SSH identities, edit shared Git metadata or escape a process group. Use separate OS accounts or containers with restricted mounts, keys and network access for untrusted code. Keep coordinator files, worker credentials, merge and deployment rights outside such environments. Worktrees isolate edits and provide no security boundary.
