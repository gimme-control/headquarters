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
             hq watch ID, hq thread ID, hq runs ID, hq events ID, hq attach ID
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

The Python Headquarters app is retired. If it is still installed, its `hq`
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

## The retired Python app

The first Headquarters was a Python terminal app. It is no longer used or maintained.
Its code, tests and original documentation are in
[archive/python-hq/](archive/python-hq/README.md).
