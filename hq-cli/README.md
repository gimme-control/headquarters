# hq

Start with the [operator guide](CLI.md) for Oracle registration with `hq-register`, task examples and troubleshooting.

Run independent processes against pinned Git commits. A human assigns work, reads one current memo per assignment and can join a live terminal. A worker supplies the command and capacity. HQ needs no model account.

The command is `hq`. Installation also creates `hq-cli` as a symlink to it, because installed workers, systemd units, SSH forced commands, the `hq-cli serve` request each client sends to its coordinator, and the plugin use that name. Both behave identically. The state directory remains `~/.local/state/hq-cli`.

## Operations

```sh
hq version
hq context --project emergence
hq status --project emergence
hq doctor --project emergence
hq events 42
hq runs 42
hq logs 42 --tail 12000
```

## Reading output

On a terminal, every command prints aligned, width-fitted text with restrained colour. `hq` on its own shows the status summary and common commands. `hq help` lists commands by task and `hq help COMMAND` gives usage and an example. Hashes, sessions and internal fields appear only with `--verbose`. `hq show ID --prompt` prints a whole prompt. Elsewhere a prompt is cut to its first line.

* `NO_COLOR=1`, `TERM=dumb` or piped output turn colour off. Status words are always printed.
* Piped output is plain text 100 columns wide, or `COLUMNS` wide. On a terminal `list` shows the newest 20 and `inbox` the first 15. Piped output and `--json` list everything unless `--limit` is given.
* `--json` output has not changed. Scripts and the MCP plugin should use it.
* `hq logs` on a terminal replays the recording through a 120×40 screen like the tmux pane. Cursor movement, redraws and spinners collapse into the text that stayed on screen. A cleared screen that is reprinted from the start (Ink, which Claude Code uses, does this) is not repeated, and the last view of a full-screen program is kept. Runs of an identical line are folded. `--raw` prints the exact bytes and piped `hq logs` always does. `--follow` (`-f`) keeps printing until the run ends.
* Text from jobs, agents and prompts is cleaned before display. Escape sequences, other control characters and bidirectional overrides are removed or shown as `^X`, so they cannot control your terminal. `--raw` and piped logs are the exception.
* Errors are one sentence plus the command that fixes it. A mistyped command suggests the closest one.

Version includes a C++ source fingerprint. Context displays the destination offline.
Status shows the server build, task counts and worker capacity. Doctor also checks
database integrity, journal mode and disk space. To compare the live deployment
and plugin with your current checkout, run the following in WSL.

```sh
python3 scripts/verify-deployment.py --project emergence --expect YOUR_HUMAN_ALIAS --laptop --package hq.zip
```

The MCP adapter requires a client with bounded history support. Registered
mode checks the client at startup. Check each remote build with doctor as well.
Upgrade coordinators first, then clients, then the desktop adapter.
The source revision covers the C++ binary. Check script hashes and the plugin
archive independently when rolling out a release.
Free slots count registered capacity. Resources, credentials or machine availability
can still limit execution. An on-demand Oracle worker may be idle with an old heartbeat.

Remote init pins the human alias in `$HQ_HOME/routes/PROJECT`. Explicit --connect or
HQ_CONNECT takes precedence. When the project comes from Git, local hq.connect is
a fallback. An unreachable pinned host fails the command. Use --local for the local
database. Projects without a route run locally. Never give a human alias to a job.

Use a stable --request-id on assign and repeat the exact submission after a lost
response. Reuse with identical inputs returns the saved task with replayed=1.
A conflicting submission fails. Without a key inspect the queue first.

Run `bash scripts/check-release.sh` for a full Linux build, tests, benchmarks and
hashes. It requires sshd and GNU time. Pass a build directory before CMake options.
The workflow at `.github/workflows/hq-cli-ci.yml` runs the checks for HQ CLI pushes
and pull requests when published to GitHub. It uses read-only repository access.
On provisioned Oracle hosts `bash tests/oracle-smoke.sh` exercises systemd, a
stand-in agent, patch transfer, memo and a local bare remote. Its disposable test
directory is retained for inspection.

## Build and verify

Use Linux with glibc 2.35+, GCC with C++20, CMake 3.20+, SQLite 3.37+ development files with JSON, Git, coreutils, OpenSSH, tmux and Python 3.9+ for tests. Build from this directory on each machine.

```sh
cmake -S . -B /tmp/hq-release -DCMAKE_CXX_COMPILER=g++ -DCMAKE_BUILD_TYPE=Release
cmake --build /tmp/hq-release -j
ctest --test-dir /tmp/hq-release --output-on-failure
python3 tests/bench.py /tmp/hq-release/hq
python3 -B tests/bench_remote.py /tmp/hq-release/hq --sshd=/usr/sbin/sshd
cmake --install /tmp/hq-release --prefix "$HOME/.local"
H="$HOME/.local/bin/hq"
```

The build produces `hq`. Installation puts `hq` and the `hq-cli -> hq` symlink in `bin`. If an older Python HQ script is at `bin/hq`, the install warns before replacing it. See [the root README](../README.md#an-old-python-hq-on-your-path) to remove it from PATH. The tests use absolute binary paths and disposable repositories. They require PTYs and Unix sockets. To include real OpenSSH tests, set `HQ_TEST_SSHD=/usr/sbin/sshd` before CTest. They run an unprivileged sshd over pipes with temporary keys, without a network listener. The lost-response, malformed stream and deadline tests use simulated SSH commands. Use verbose CTest output to see the individual cases and skips. The timeout test deliberately waits 25 seconds. For ASan and UBSan, use a fresh Debug build with `-DCMAKE_CXX_FLAGS="-fsanitize=address,undefined -fno-omit-frame-pointer -no-pie"`.

The remote benchmark requires GNU time at /usr/bin/time. Omit --sshd to run the simulated transport alone. The OpenSSH mode runs a disposable local sshd over pipes. Both modes count newline JSON bytes in each direction before SSH framing and encryption. Timings include worker startup, claim, checkout, process execution, uploads and finish. The benchmark reads the logs back separately and compares every byte. Peak RSS is GNU time's maximum for the command and its children. Pause and resume timings run from the human command launch until Linux reports the corresponding process state.

## One coordinator

Use a dedicated account on Oracle. Keep its SQLite database and WAL on local Linux storage. The default directory is `~/.local/state/hq-cli`. If setting `HQ_HOME`, use a private absolute directory outside all repositories, separate from Python HQ. Use the same path for all coordinator invocations including forced commands. Each worker has its own local artifact directory.

In a committed clone on Oracle, configure Git author identity and choose a unique, stable project name. HQ saves it in local Git config shared by linked worktrees. Other clones must opt into the same name. Use a distinct worker name per command and machine.

```sh
H="$HOME/.local/bin/hq"
unset HQ_CONNECT HQ_PROJECT
"$H" init --project emergence
"$H" worker --name oracle-cpu --tags cpu --concurrency 2 -- python3 -c 'import sys; print(sys.argv[1])' '{prompt}'
```

In another Oracle terminal in the same repo, set H as above. The CPU job can finish while the GPU worker is offline. Replace sample IDs below with the IDs returned by assign.

```sh
"$H" assign "Run five seeds" --agent sim --requires gpu,cuda
"$H" assign "CPU smoke test" --requires cpu
"$H" list --json
"$H" workers
"$H" show 1
"$H" send 1 "Use smaller batches"
"$H" thread 1
"$H" logs 2
"$H" inbox
"$H" inbox --all
"$H" runs 2
```

Workers poll for the oldest compatible job matching project, agent (default `default`) and every required tag. `--once` polls once per slot and waits for claimed jobs. A successful worker command can report a failed assignment. Check show or runs. Arguments after `--` go directly to the program. An entire `{prompt}` argument is replaced literally. Use `"$H" assign -- '--json'` for text resembling options. Never use prompt text as program source.

## Desktop apps (MCP)

`mcp/server.py` lets Claude, ChatGPT or any other MCP client use HQ over stdio. It needs only Python 3.9+ and offers projects in registered mode plus assign, list, show, logs, inbox, thread, send, resume, stop, workers, status, doctor, events, runs, retry and resolve. There is no shell tool. Log output is cut to its last 3000 characters by default, stripped of control characters and marked as untrusted.

For local headless jobs only, start these workers in a separate terminal. Skip this step for Oracle.

```sh
bash scripts/headless-workers.sh /path/to/repo
```

It serves two agents, `claude-headless` and `codex-headless`. Jobs run in worktrees and end with a memo.

* The headless wrapper saves the last 60,000 bytes of the final answer as a memo. It withholds the real mailbox capability from both programs. The Codex invocation no longer grants the entire HQ state directory as a writable workspace.
* Use only mutually trusted jobs. Same-user processes may still reach files outside their checkout. Use separate identities for projects with different trust requirements. The private flag filters mailbox visibility only.

### Generic HQ plugin

Import `hq.zip` in the desktop plugin manager. Disable the old HQ Emergence plugin
to avoid duplicate tools. The package uses your default WSL user and distro.
Ask HQ to list projects, then specify the project for each operation, for example
"Show workers for emergence" or "List assignments for headquarters".

The server discovers names from the local project table and saved routes on each
call. A saved remote route takes priority over a local project of the same name.
No repository path, account name or SSH alias is bundled. If the same project
exists on both coordinators, use the CLI with --local for its local history.
Each `hq init --project NAME` records the current checkout in HQ_HOME/checkouts.
For a remote registration use `hq init --project NAME --connect ALIAS`.
Register existing clones once to enable assignments. A missing or mismatched
checkout prevents assignment. Rebuild with `python3 scripts/package-mcp.py`
after adapter changes. Adding a project does not require rebuilding the plugin.

For manually configured clients replace Ubuntu and the server path below.

Claude desktop, in claude_desktop_config.json:

```json
{
  "mcpServers": {
    "hq": {
      "command": "C:\\Windows\\System32\\wsl.exe",
      "args": ["-d", "Ubuntu", "--exec", "python3", "/path/to/hq-cli/mcp/server.py", "--registered"]
    }
  }
}
```

For the Codex client on Windows, in `%USERPROFILE%\.codex\config.toml`:

```toml
[mcp_servers.hq]
command = 'C:\Windows\System32\wsl.exe'
args = ["-d", "Ubuntu", "--exec", "python3", "/path/to/hq-cli/mcp/server.py", "--registered"]
```

For single-project installations use `--repo /path/to/repo` instead of
`--registered`. Only that mode supports `--connect ALIAS` and `--pull`.
Tool input cannot select arbitrary paths or hosts.

## Oracle starts its own workers

Run this on Oracle as the HQ database owner. Each additional project has a
private queue under ~/.local/state/hq-projects/PROJECT/state, a dedicated worker
timer and project-scoped SSH aliases. All workers share the machine limits.
For public repositories append --local-review, or --private-review for a private one with a read-only key, to keep review branches on Oracle
in state/review.git without creating a GitHub write key. From a registered WSL clone,
run bash /path/to/hq-cli/scripts/connect-oracle.sh ORACLE_IP --services to pin
the route and enable optional laptop workers. Omit --machine for Oracle jobs.
Use --machine laptop to request PC execution explicitly.

```sh
bash scripts/setup-oracle.sh OWNER/REPO PROJECT
# For a separate project queue under hq-projects/PROJECT/state
bash scripts/backup-timer.sh PROJECT
bash scripts/archive-timer.sh PROJECT
```

Then sign in the agents' own user. Repeat this only if a job says it is not logged in.

```sh
sudo -iu hq-agent claude auth login
sudo -iu hq-agent codex login --device-auth
```

* Each `assign` or `retry` makes systemd start a worker, which exits when nothing is queued. At most two jobs run at once. Jobs keep going after SSH disconnects. A timer picks up queued jobs every minute, which covers reboots. A job that was running during a reboot ends as stopped or lost and needs `retry`.
* `--agent` is `claude` (default) or `codex`. `--machine laptop` sends the job to a polling worker named `laptop` or `laptop-AGENT` instead. It waits if that machine is off.
* Oracle uses the latest default branch unless you specify --base submitted or a full SHA available on origin. Each run records the actual commit.
* The agent runs as `hq-agent` on a private copy of the repo, without access to the HQ database, keys or tokens. Up to the last 60,000 bytes of the final message become the memo. HQ applies its changes as a patch and pushes them to the job's own `hq/*` branch, never forced. If the push fails, the job says so and keeps the work on Oracle. The deploy key itself can write to any branch, so protect `main` on GitHub too.
* Jobs can't use the mailbox commands (`block`, `reply`) on Oracle. The log shows what the agent says and runs as it happens.
* `hq attach ID` reopens a job's Claude or Codex conversation in its copy under `/var/lib/hq-agent/jobs`, through your own SSH login. See [the operator guide](CLI.md#watch-or-reopen-an-oracle-job). `runs/LABEL/resume.env` records the session.
* A copy stays `ORACLE_RESUME_HOURS` (default 72) after its last use. Set it with a systemd drop-in for the worker unit. The next job then removes the copy with the same checks as `maintenance.py clean`: its files must equal a commit on the job's branch, and it must hold no other commits, stashes, nested repositories or ignored files that are not caches. Otherwise it stays, whatever its age.

The MCP server can run there too, with `--repo ~/.local/state/hq-cli/repos/PROJECT --pull`. Give it its own SSH key with that command forced in `authorized_keys`, and have the desktop app run `ssh`.

## Laptop and SSH

Use separate SSH keys for the human, worker and mailbox. On Oracle place the following forced commands on their respective lines in the coordinator account's authorized_keys. Substitute the installation path and real public keys. The human key grants full coordinator authority. Keep it off worker accounts. These lines use `hq-cli`, the symlink to `hq`, so existing keys keep working after an upgrade.

```text
restrict,command="/home/hq/.local/bin/hq-cli serve" ssh-ed25519 HUMAN_PUBLIC_KEY
restrict,command="/home/hq/.local/bin/hq-cli serve --worker laptop --project emergence" ssh-ed25519 WORKER_PUBLIC_KEY
restrict,command="/home/hq/.local/bin/hq-cli serve --mailbox --project emergence" ssh-ed25519 MAIL_PUBLIC_KEY
```

Configure SSH aliases with pinned host keys and the matching private key files. Only configure the human alias on trusted human clients. For example, use these entries in ~/.ssh/config with your Oracle hostname.

```text
Host oracle-human
    IdentityFile ~/.ssh/hq-human
Host oracle-worker
    IdentityFile ~/.ssh/hq-worker
Host oracle-mail
    IdentityFile ~/.ssh/hq-mail
Host oracle-human oracle-worker oracle-mail
    HostName oracle.example.org
    User hq
    IdentitiesOnly yes
    BatchMode yes
```

A remote human runs `export HQ_CONNECT=oracle-human` and `"$H" init --project emergence` in their clone. Commands can override defaults with `--connect` and `--project`. The client requests `hq-cli serve` over SSH, so an upgraded client still reaches a coordinator that only has the old binary. The forced command runs the absolute binary, reads versioned newline JSON on stdin and exits on EOF. No HQ daemon or shared network database is needed.

On the laptop, in a separate clone containing experiment.py and the exact submitted commit, run

```sh
H="$HOME/.local/bin/hq"
git config --local hq.project emergence
git fetch origin
"$H" worker --connect oracle-worker --mailbox oracle-mail --name laptop \
  --tags gpu,cuda --concurrency 1 --agent sim -- python3 experiment.py '{prompt}'
```

The submitting clone pins HEAD. Uncommitted changes, local-only commits, datasets, dependencies and CUDA installations stay on their machines. Transfer missing commits via an authorized Git remote or bundle, verify with `git cat-file -e COMMIT^{commit}` on the worker and retry explicitly.

## Live interaction and correspondence

For a local terminal, start this worker in one shell and assign from another. Use an actual interactive harness in place of Python as needed.

```sh
"$H" worker --name console --agent repl --interactive -- python3 -i
# From another shell
"$H" assign "Inspect the data" --agent repl
"$H" attach 3
# In Python, try import os followed by print(os.environ["HQ_PROMPT"])
# Press Ctrl-b then d
"$H" attach 3
# Detach again
"$H" stop 3
"$H" logs 3
```

Each interactive run has a dedicated tmux server and PTY from startup. For remote access add `--host laptop-shell` to the interactive worker and use `HQ_ATTACH=console=laptop-shell "$H" attach 3` with the actual worker name and an owner-configured SSH alias. It needs inbound SSH with PTY access to that worker account. If the laptop can only poll out, use a trusted human client on the laptop with `HQ_ATTACH=local` and coordinator access. Attach requires a running interactive session. Headless jobs have no terminal.

Send appends to the thread. It never injects keystrokes. A harness can poll and use the following commands from its fresh worktree. HQ provides HQ_BIN, HQ_ID, HQ_RUN, HQ_PROJECT and HQ_PROMPT. Keep the run-scoped HQ_MAIL capability private.

```sh
"$HQ_BIN" thread --json
"$HQ_BIN" reply "I reproduced the issue"
"$HQ_BIN" list
"$HQ_BIN" inbox
"$HQ_BIN" show 2
"$HQ_BIN" reply 2 "Evidence from my run"
"$HQ_BIN" memo "Conclusion, evidence, rationale, next step and open question"
"$HQ_BIN" block "May I change the public interface?"
```

Use `assign --private` to disable discovery in both directions. Only humans can delegate or read across projects. Inbox shows one current memo per assignment with blocked questions first, then reviews. Prior questions, answers and authored memos remain in the thread. Retry starts a fresh preview. Without a new memo, completion shows the operational result.

### Human decisions

```sh
"$H" block 3 "Hold off on editing the public interface"
"$H" send 3 "Here is another constraint"   # keeps it paused
"$H" resume 3 "Keep the current interface and proceed"
```

Have the harness invoke block synchronously before a consequential action. The agent-side command waits for a human resume and the harness should check the decision in the thread before proceeding. Stop on command failure. A human can also initiate a pause. The worker checks for decisions on heartbeats at one-second intervals locally and four-second intervals over SSH. A healthy connection normally adds up to one interval plus round-trip time and scheduling delay. The headless supervisor sends SIGSTOP and SIGCONT to the command's process group. For interactive jobs a live pane supervisor controls a separate foreground group on the original PTY. This avoids tmux automatically continuing a stopped pane leader. The supervisor polls the local hold every 30 ms. The worker continues to renew the lease while paused. A hold during Git checkout gates command startup after checkout completes. The database records the request first. This is not an instantaneous interlock. External operations, independent process groups and remote services can continue. Restrict irreversible permissions separately.

Only resume a live run. If the process has exited, send guidance and retry after inspection. A stopped terminal can still buffer input. Use the thread for decisions.

### Transport

Upgrade the coordinator before workers. Worker slots reuse an ordered SSH session across claims, uploads and results. A separate monitor connection handles heartbeats for long runs. Log records carry up to 128 KiB of raw output each. Each exchange has a 25-second deadline. A timeout, malformed reply or disconnect closes the stream. A fresh request opens a new session. HQ never repeats a claim, assignment or message after losing its acknowledgment. Heartbeats, log chunks and results are safe to repeat, so workers do.

A lost connection does not stop a running job. The agent keeps working while its worker tries to reconnect every few seconds, for as long as it takes. A new job waits for the connection before its agent starts. After 60 seconds without contact the coordinator shows the job as `lost`. When the worker comes back, the same attempt continues, including an open question or a stop that was requested meanwhile. A job that ends during an outage commits its work first, keeps its result in `runs/SESSION/result`, and delivers it when the connection returns, or after the worker restarts. `stop ID` on a lost job gives up on it, and `retry ID` replaces it: the old agent then stops as soon as its worker reconnects, and its work stays on its own branch. If the connection drops at the moment a job is claimed, the job is not started and shows as `lost` until you retry it.

Single CLI invocations still start their own SSH process.

Data commands accept `--json` and emit arrays of objects with string values. Empty strings represent missing values. Diagnostics go to stderr and command errors return nonzero. Text fields are limited to 64 KiB. Piped logs stream raw bytes, and `--json` logs carry hex chunks, ordered by log ID. The coordinator checks contiguous 64-bit byte offsets and rejects conflicting duplicates. Treat output as untrusted terminal data. Keep secrets out of prompts, output and terminal sessions.

## How interactive jobs finish

Claude, Codex and OpenCode wait for more input when their turn ends. For an `--interactive` worker HQ learns from the agent itself that it has finished, asks it to exit, saves its last message as the memo (unless the agent wrote one), commits and moves the job to review or completed.

| Agent | Finish signal, for this session only |
| --- | --- |
| Claude | Stop, StopFailure, UserPromptSubmit, PreToolUse and idle Notification hooks in a generated file passed with `--settings`. Your own hooks still run. |
| Codex | `-c notify=...`, which replaces a `notify` program of your own in these jobs. The thread's file in `~/.codex/sessions` is read for errors and later turns. Runs with `--no-daemon`. |
| OpenCode | A generated plugin passed with `OPENCODE_CONFIG_CONTENT`. Runs with `--standalone`. |

A session stays open while someone is attached, while the job is blocked, while the agent waits for an answer or permission, and while its background agents, commands or scheduled wakeups are active. A background server that never exits therefore keeps the job open until you stop it.

* `--detach-grace SECONDS` or `HQ_DETACH_GRACE`, default 120: how long a finished session stays open after the last person detaches. `laptop-service.sh` writes the variable into the services.
* `--finish auto|off|claude|codex|opencode`, default auto: auto goes by the program's file name. Name the agent if the file is called something else. The program must be the agent itself, not a wrapper that rejects extra arguments.
* A last message that ends in a question mark puts the job in review with "ended with a question", never in completed, and blocks `--auto-merge`. This is a guess from the text. It misses questions followed by more text.
* A job that is stopped, interrupted, timed out or failed has its nonignored changes committed to the job branch with "INCOMPLETE work" in the commit message and the job detail. Repository hooks and signing are skipped for that commit. If it cannot be made, the detail says so and the worktree keeps the files.
* The job detail has the command that reopens the closed conversation. Run it in the job's `work` folder.
* Claude with `disableAllHooks` or `allowManagedHooksOnly` sends no signal. Such jobs still need `/exit`.

## Results and recovery

* Each attempt creates a unique branch and `$HQ_HOME/runs/SESSION/work` on the worker. The adjacent output and check files hold process and check logs. A successful command snapshots all nonignored changes in this initially clean worktree, including new files. Keep unrelated files, generated artifacts and secrets elsewhere. Failures retain the worktree. Use `runs ID` and `logs ID --run RUN` for history.
* Only enable `--auto-merge --check PROGRAM --check-arg ARG` on an explicitly authorized local worker. Repeat --check-arg as needed. Use a dedicated, exclusively managed target checkout. HQ checks the candidate in its worktree, verifies cleanliness and commit identities, renews the lease and allows only a fast-forward from the pinned base. A missing or failed check, conflict, changed candidate or moved target leaves work for review. Consider deployment triggers before enabling integration. HQ never deploys, and pushes only `hq/*` branches from workers started with `--github`.
* For a remote result, inspect the branch on the worker. For example, use `git bundle create /tmp/result.bundle refs/heads/BRANCH`, transfer securely and run `git fetch /path/to/result.bundle refs/heads/BRANCH` in the target clone. Inspect FETCH_HEAD and test the exact intended result. Uncommitted work and ignored artifacts need separate transfer. After human review or manual integration, record the decision with `resolve ID TEXT`. Resolve only updates the coordinator.
* Stop requests end the supervised process group or dedicated tmux server. SIGINT and SIGTERM stop the worker. A crash can leave execution ambiguous. Leases expire after 60 seconds of coordinator time, reflected on the next request. A lost job whose worker is still alive resumes by itself, see Transport. Otherwise inspect the owning machine, logs, checkout and refs before `retry ID`. For an orphaned terminal verify the exact session with `tmux -L SESSION list-sessions` before joining or stopping it manually. Retry retains the base policy, thread and run history. The latest policy can fetch a newer base. There is no automatic replay. Git and SQLite cannot commit atomically, so verify the actual target after an interruption during integration.
* Check storage and archive completed work using the maintenance tool.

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
python3 scripts/maintenance.py backup "$HOME/hq-before.sqlite3"
python3 scripts/maintenance.py --home "$HOME/hq-restore" restore "$HOME/hq-before.sqlite3"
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
stay. Weekly archives are kept in ~/.local/state/hq-archives until an operator moves
them to longer-term storage. Backup and archive timers belong on the coordinator
only. `hq doctor` shows the age of the last backup.

On configured WSL hosts run `bash scripts/laptop-service.sh /absolute/repo PROJECT SSH_PREFIX`
to enable supervised polling. Retire previous pollers only after verifying they
are idle. WSL must be running. It installs a service for each agent this PC has. The services share nine reservations in
HQ_HOME. --gpu-slots controls jobs tagged gpu or cuda. NVIDIA detection occurs
at installation. Check CUDA dependencies separately. Configure HQ_MIN_FREE_MIB,
HQ_MIN_DISK_MIB, HQ_MAX_LOAD and HQ_JOB_TIMEOUT per machine. Zero disables a
limit. The heartbeat monitor checks deadlines including pauses. Supervised Git
commands also stop on cancellation. Recognized authentication and rate-limit
failures suspend new claims by that provider on that worker for five minutes and
one minute respectively. The failed assignment needs an explicit retry. Interactive laptop jobs have no default deadline. Oracle defaults to two hours, with limits on
memory, CPU, tasks, temporary storage and individual files. Total checkout
size remains subject to available disk.

Uploaded logs mask HQ run and mailbox credentials. Protect local raw output and
other credentials printed by applications. Oracle masks sibling job directories
during copy, execution, patch generation and cleanup. Only the provider phase
requests write access to the shared account home. Provider configuration and
credentials can still persist across runs on that account.

## Trust boundary

Run only trusted harnesses, repositories, hooks and checks under the worker account. The coordinator restricts authenticated worker keys by name and project, and validates distinct live mailbox and lease credentials. The child receives mailbox access and no lease credential. A same-user process can still remove environment restrictions, read files, access SSH identities, edit shared Git metadata or escape a process group. Use separate OS accounts or containers with restricted mounts, keys and network access for untrusted code. Keep coordinator files, worker credentials, merge and deployment rights outside such environments. Worktrees isolate edits and provide no security boundary.
