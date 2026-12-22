# HQ operator guide

Run these commands in WSL Bash. From PowerShell, enter `wsl.exe` first. The
command is `hq`. `hq-cli` is the same program under its old name and keeps
working. If `type -a hq` shows an old Python `hq` first, see
[the root README](../README.md#an-old-python-hq-on-your-path).

`hq` on its own prints a short status summary and the common commands.
`hq help` lists every command by task and `hq help assign` shows one command
with an example.

## Pick a project

```bash
hq-register --list
hq status --project headquarters
hq list --project emergence
```

The registry lives under your Linux account. The plugin reads it again on each
call. Each project has its own task numbers, so always identify both the project
and task. Inside a registered clone these commands use its project automatically.

```bash
cd /mnt/c/Users/haris/Desktop/projects/headquarters
hq context
hq doctor
hq workers
hq list
hq inbox
```

`context` is an offline lookup. Expect the project's Oracle SSH alias.
`status` summarizes the queue and workers. `doctor` also checks database health,
disk and build compatibility. `workers` shows capacity, heartbeat age and tags.
An idle Oracle worker starts on demand. Both projects share two Oracle slots and
nine laptop slots, including at most one GPU reservation on the PC.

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
hq-register my-app --oracle "$ORACLE"
```

This is an offline preview. It checks the checkout and local registry. It does
not test GitHub access or make changes on Oracle. Pick **one** of these commands.

```bash
# Public repo, review branches kept on Oracle, no new GitHub write key
hq-register my-app --oracle "$ORACLE" --apply

# Private repo, read-only deploy key, review branches kept on Oracle
hq-register my-app --oracle "$ORACLE" --private --apply

# GitHub review branches and optional PC workers, like Headquarters
hq-register my-app --oracle "$ORACLE" --write --laptop --apply
```

Remove `--laptop` to skip installing PC workers. It won't disable existing services.
Remove `--apply` from either command to preview it first. The remote setup expects
the existing Ubuntu HQ host with trusted SSH access, sudo, systemd user services,
HQ CLI and the setup scripts in `~/hq-cli/scripts`. Write mode also needs the
Oracle account's GitHub CLI to be authorized to inspect protection and manage
deploy keys. It checks classic protection on the default branch `main` for
mandatory pull requests including admins, blocked force pushes and blocked
deletion. It does not change branch rules or require an approving reviewer.
A deploy key has repository write access, so keep these rules enabled.

On apply, HQ prepares a separate queue, on-demand worker, recovery timer,
daily snapshots and weekly archival. It then creates restricted SSH access,
pins the checkout and, with `--laptop`, installs a WSL worker service for each of
Claude, Codex and OpenCode that this PC has.
In public review mode the review remote is
`~/.local/state/hq-projects/my-app/state/review.git` on Oracle.
A failure after provisioning begins can leave partial setup. Inspect the error
and rerun the same command after fixing it. Use the same publication mode.
Never reuse a name for a different repository.

```bash
hq-register --list
hq context
hq doctor
hq workers
```

Ask the desktop plugin to list projects. No plugin rebuild is needed.

### Existing coordinator or local experiments

```bash
# In the intended clone, using an already provisioned human SSH alias
hq init --project my-app --connect my-existing-human-alias
# In a different, disposable repository for local-only experimentation
hq init --local --project my-local-test
```

`init` writes the Git project name and records the current checkout for the
plugin. Repeating it in another clone can replace that mapping. It does not
create an Oracle worker, deploy key or backups. A saved remote route still wins
on later calls without `--local`. Use distinct names for local projects.
Explicit `--connect` overrides `HQ_CONNECT`, then HQ checks the saved route and
finally the repository's `hq.connect` when inferring the project from Git.
An unreachable pinned route fails instead of silently starting local work.

## Assign work

Run assignments from the correct clone. Even with an explicit `--project`,
the CLI reads the submitted commit from the current directory. Uncommitted
changes are excluded. Each example below creates a real job.

```bash
hq assign --agent codex "Review error handling. Report findings only."
hq assign --agent claude --base submitted "Add tests for the parser."
hq assign --machine laptop --agent opencode "Inspect the build scripts."
hq assign --machine laptop --agent codex --requires gpu,cuda "Run the GPU smoke test."
```

| Option | How to use it |
|---|---|
| `--agent claude` or `--agent codex` | Both run on Oracle or the PC. Oracle defaults to Claude. OpenCode needs the laptop. |
| `--machine oracle` | Default for these projects. Uses the latest default branch unless pinned. |
| `--machine laptop` | Runs on your PC from the submitted commit. Waits while the PC is offline. |
| `--requires gpu,cuda` | All comma-separated tags must match. Use with the laptop. |
| `--base latest` | Choose the latest default branch at Oracle execution time. |
| `--base submitted` | Use the checkout's committed HEAD. Oracle needs access to that commit on origin. |
| `--base FULL_SHA` | Pin an exact full lowercase commit hash available to the worker and local checkout. |
| `--request-id parser-001` | Repeat the identical submission with this key if the response was lost. Use a new key for a new job. |
| `--private` | Restrict discovery between agent mailboxes. Humans with project access can still see the task. |

To submit text that starts with a flag, put it after `--`, for example
`hq assign --agent codex -- "--help output needs a clearer example"`.
A read-only instruction in a prompt expresses intent. It is not an access control.

## Monitor and respond

Use the ID from `assign` or `list`. The sample task ID is 42. Attempt 7 is
an example run ID from `runs 42`, which can differ from the task ID.

```bash
hq list                   # newest first; a terminal shows 20, piped shows all
hq list --limit 10        # ten most recent assignments
hq inbox --limit 5        # five memos by priority
hq thread 42 --limit 20   # last twenty messages in conversation order
hq show 42                # status, machine, time, branch, memo and next steps
hq show 42 --prompt       # the same plus the full prompt
hq show 42 --verbose      # the same plus hashes, sessions and internal fields
hq events 42              # state changes
hq runs 42                # attempts, actual commits and results
hq logs 42                # the terminal recording as a readable transcript
hq logs 42 --follow       # keep printing until the run ends
hq logs 42 --raw          # exact recorded bytes
hq logs 42 --tail 12000   # last 12,000 bytes of the current attempt
hq logs 42 --run 7        # specific attempt
hq inbox                  # waiting for you, then ready for review, then recent
hq thread 42              # conversation in order
hq send 42 "Focus on the parser tests."
hq resume 42 "Use the existing public API."
```

`list`, `inbox`, `workers`, `runs` and `events` print aligned tables that fit
the terminal width. `inbox` prints one line per job with a memo preview and the
`hq show` command that prints it in full. On a terminal `logs` replays the tmux
recording on a virtual screen, so spinners and redraws collapse to the text that
stayed visible. Piped `logs` and `logs --raw` print the exact bytes. Colour is
off when `NO_COLOR` is set or output is piped.

`send` appends a message. The worker must read the thread to see it.
`resume` answers a live blocked run. Oracle's isolated agents do not use the
interactive mailbox. To join a running interactive laptop terminal from WSL,
use `hq attach 42`. Press Ctrl+B, then D to detach while keeping it running.

## Watch or reopen an Oracle job

```bash
hq watch 42          # follow it live without touching it
hq attach 42         # reopen the same conversation, with its files
hq attach 42 --yes   # do not ask before stopping a running job
```

`watch` works for every job. It shows a laptop terminal read-only and follows the
log of anything else. An Oracle job's log lists what the agent says and runs while
it works.

`attach` on a running Oracle job asks first, stops the unattended run, then opens
the conversation as `hq-agent` with the job's restrictions. Finished, failed and
stopped jobs open directly. When you leave, HQ commits the changes to the job's
`hq/*` branch, pushes it and adds a note to the thread. A dropped connection does
the same. If saving fails, HQ says why and the files stay where they are.

It uses your own SSH login to Oracle, never HQ's restricted keys. Set it once per
checkout. Oracle needs this version of `hq-cli` in `~/.local/bin`.

```bash
ssh oracle-login true    # a host in your ~/.ssh/config
git config --local hq.oracleLogin oracle-login
```

A job's files stay on Oracle for 72 hours after they were last used. After that the
next job removes them, but only if everything is on the job's branch. A stopped
job's files are not on a branch until you attach, so they stay until then.

## Stop, retry and review

```bash
hq stop 42
hq show 42
hq retry 42
```

These are separate actions. Stop cancels queued work or requests a running
worker to stop. Wait until the run ends before retrying. Retry starts a new
attempt and can consume model usage again. Check the previous run and thread
before retrying, especially if a push or SSH connection failed.

For a job in review, read `show` and `runs`, inspect the branch and test the
changes. GitHub-enabled Oracle workers push a review branch when applicable.
Laptop branches stay on the worker. Handle pull requests and merging separately.
Then record the actual outcome with a command such as

```bash
hq resolve 42 "Reviewed and merged in PR 17."
```

`resolve` only accepts a task in review. It records the message and marks the
task completed. It does not open a PR, merge a branch or deploy changes.

## Diagnostics and automation

```bash
hq help
hq help logs
hq-register --help
hq version
hq capabilities --project headquarters
hq --json status --project headquarters
hq --json list --project emergence
hq --json show 42
systemctl --user status hq-headquarters-codex.service
journalctl --user -u hq-headquarters-codex.service -n 40 --no-pager
```

`--json` returns an array for scripting and is unchanged from earlier
versions. Piped text output is plain but its layout may change, so scripts
should use `--json`. `logs --tail` accepts 1 to 1,048,576
bytes. Check each remote project's inbox separately. `inbox --all` is for an
unrestricted coordinator database and does not aggregate separate Oracle queues.

## Commands normally run by services

- `worker` polls a queue and starts programs. The managed services already do
  this. See [worker setup](README.md#one-coordinator) for program arguments,
  concurrency, tags and machine limits.
- `serve` handles a coordinator connection over standard input and output.
  SSH starts it with the project's role restrictions.
- `reply`, `memo` and `block` are normally used inside a mailbox-enabled job.
  They post a message, save a summary or request a decision. The human
  counterparts are `send`, `inbox` and `resume`.


## Recovery and storage

Run from the HQ source directory as the coordinator owner. Set `HQ_HOME`
to the specific project's state directory before maintenance. For example, on
Oracle, Headquarters uses `~/.local/state/hq-projects/headquarters/state`.
The original Emergence queue uses `~/.local/state/hq-cli`. A WSL worker has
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

For a worker, `--log-bytes 16777216` or `HQ_LOG_BYTES=16777216` keeps the first
16 MiB of combined output plus a truncation marker. Additional output is drained
so the child can finish. This applies separately to the main command and check.
Zero disables the limit. A cap can hide later diagnostics. This is not a quota
on worktrees, patches, bundles, provider caches or output created by job code.

If startup reports a mixed schema, stop writes, preserve the original and
choose a new backup path and an unused recovery directory. Example commands
assume the affected HQ_HOME is already set and the current binary is on PATH.

```bash
python3 scripts/maintenance.py backup "$HOME/hq-before-repair.sqlite3"
python3 scripts/maintenance.py --home "$HOME/hq-recovered" repair-copy "$HOME/hq-before-repair.sqlite3"
HQ_HOME="$HOME/hq-recovered" hq --local doctor --project headquarters
```

Repair validates integrity, foreign keys and the version 3 schema against a
fresh database, including columns, indexes and triggers. It only corrects the
version on a new copy, expires restored leases and refuses unknown layouts.
Inspect the copy before any cutover. Separate routes, SSH keys, launch scripts
and worktrees are outside the SQLite backup.
