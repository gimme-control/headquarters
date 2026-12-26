# orc

A git-inspired utility to orchestrate agents.

Give a coding agent a job. It works in its own git worktree on its own branch,
then reports back. You read the report, ask questions, and merge what is good.
You never wait for one agent before starting the next.

```sh
orc login ubuntu@192.0.2.1           # your server, once per computer
orc init                             # once per project, like git init
orc run "Add tests for the parser"   # an agent starts on it
orc inbox                            # reports, what needs you first
orc show 12                          # read one
orc diff 12                          # what it changed
orc merge 12                         # take it
```

## Commands

| Set up | |
| --- | --- |
| `orc login USER@SERVER` | Use a server |
| `orc init` | Use orc in this repository |

| Start | |
| --- | --- |
| `orc chat` | Open a persistent agent terminal in a fresh worktree |
| `orc run PROMPT` | Give an agent a job |
| `orc stop ID` | Stop it |
| `orc retry ID` | Run it again |

| Look | |
| --- | --- |
| `orc` | What needs you, what is running |
| `orc inbox` | Reports from agents |
| `orc log` | All jobs |
| `orc show ID` | One report |
| `orc diff ID` | What the job changed |
| `orc output ID` | What the agent printed |
| `orc watch ID` | Watch it live |
| `orc attach ID` | Take over its conversation |

| Decide | |
| --- | --- |
| `orc reply ID TEXT` | Answer an agent, or ask a finished job for more. A new agent continues from its changes |
| `orc merge ID` | Merge into your current branch and close the job |
| `orc close ID` | Finish without merging, or clear a failed job. The branch stays |

`orc help COMMAND` explains one command. `orc help --all` adds the rest.

`run` takes `--agent claude` or `--agent codex`, `--model NAME` such as `opus`, and
`--machine NAME` to choose where. The model is passed to the agent as you type it.
A job starts from your current commit, so commit your changes first. You do not have to
push it anywhere. `merge` works or changes
nothing, and never pushes.

## Install

Linux or WSL, with CMake 3.20, GCC 11, SQLite 3.37 development files, git and tmux.

```sh
git clone https://github.com/gimme-control/orc
cd orc
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build -j
cmake --install build --prefix ~/.local
```

## Set up

```sh
orc login ubuntu@192.0.2.1   # once per computer
cd my-project
orc init                     # once per project
```

`login` needs a server you can reach with `ssh` without a password, with sudo there. It
installs orc on it. Agents keep working while your laptop is off. After you upgrade orc,
run `orc login` with the same server again.

No server? Skip `login`. `orc init` then runs the agents you have on this computer.

More in [docs/operations.md](docs/operations.md).

## Chats

```sh
orc chat --agent claude --model opus --machine laptop
orc chat --agent codex --machine oracle
```

Detach with Ctrl-b then d, find the ID in `orc log`, and return with `orc attach ID`.
Use `orc watch ID` to look without typing into the chat. Exit the agent normally
to save changes for review. `orc close ID` interrupts a live chat. Chats
do not use up worker slots. See [setup and limits](docs/operations.md#persistent-chats).

## Inbox

[`contrib/orcmail`](contrib/orcmail) is an optional terminal inbox: read reports, reply, diff, merge and attach with one key each.

## How it works

- One SQLite database holds jobs, messages and output. Nothing is lost when an agent exits.
- The server keeps a git repository for each project. `run` pushes your commit to it and
  `diff` and `merge` fetch from it. GitHub is not involved.
- A dropped connection does not stop a job.
- Every attempt has its own worktree and an `orc/...` branch. A stopped or failed job
  keeps its files.
- On the server, agents run as their own user without sudo or your keys. On your own
  computer they run with your permissions. Give jobs only to agents you trust.

## Test

```sh
ctest --test-dir build --output-on-failure
```

MIT licensed.
