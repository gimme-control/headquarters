# orcmail

Read and answer your agents like mail, in the terminal. It only runs `orc` commands.

    orcmail

| Key | |
| --- | --- |
| `j` `k`, `enter`, `q` | move, read, back or quit |
| `r` | reply. A waiting agent gets your answer, a finished job is continued by a new agent |
| `d` `o` | what it changed, what it printed |
| `m` `e` | merge, or close without merging |
| `a` | go into the agent's session |
| `n` `s` `u` | new job, stop, check now |

One Python file, no packages needed. orc does not depend on it. To install it, run this here:

    ln -s "$PWD/orcmail" ~/.local/bin/orcmail

Your unread marks and unsent text are in `~/.local/state/orcmail`.

Test: `python3 test_orcmail.py` (needs tmux and orc, uses a throwaway orc of its own).
