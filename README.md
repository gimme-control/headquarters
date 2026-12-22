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
demo · local database · needs attention
  ! 1 job waiting, but no machine has a free slot
    try: hq workers
  - Not heard from laptop-codex for over a minute
    try: check the worker service on that machine

Needs you (2)
  3  blocked  claude   laptop-claude  1m ago  May I change the public parser API? Two callers in to…
  1  review   claude   laptop-claude  1m ago  Add tests for the config loader and make sure that ev…

Waiting (1)
  4  queued   default  any            1m ago  Run the GPU smoke test

Machines
  laptop-claude  full   0/1  claude    8s ago
  laptop-codex   stale  0/1  codex     1m ago

Finished: 1 failed

Common commands
  hq assign "PROMPT"    start a job
  hq inbox              memos, what needs you first
  hq list               recent jobs
  hq show ID            one job in detail
  hq logs ID --follow   watch a job's output
  hq help               every command
```

A job that asks a question:

```text
$ hq show 3
#3  Résumé: 修复解析器 🙂 with wide characters and a very long title that must be cut somewhere
    sensible
  Status   blocked, waiting for your answer
  Agent    claude
  Machine  laptop-claude
  Time     running for 1m 19s
  Branch   hq/hq-3-3-2e8e041f4222f525341c

Question
  May I change the public parser API? Two callers in tools/ need updating.

Next
  hq resume 3 "answer"  answer and let it continue
  hq send 3 "text"      add a note, it stays paused
  hq stop 3             stop it instead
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
