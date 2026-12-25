# orcmail

Read and answer your agents like mail, in the terminal. It only runs `orc` commands.

    orcmail

| Key | |
| --- | --- |
| `j` `k`, `enter`, `q` | move, read, back or quit |
| `r` | reply. A waiting agent gets your answer, a finished job is continued by a new agent |
| `d` `o` | what it changed, what it printed |
| `m` `e` | merge, or close without merging |
| `a` | attach to a chat or take over a job |
| `c` | start a persistent chat |
| `w` | watch live, read-only |
| `p` | cycle through projects and back to all projects in the list |
| `n` `s` `u` | new job, stop, check now |

Both `n` and `c` open your editor. Edit Project, Agent, Model and Machine.
Leave Model blank for the agent's default. Write a task for `n`. For `c`, save just
the headers to enter the terminal. Clear the form to cancel.

Chats appear under Working. Detach with Ctrl-b then d. Use the same keys to
leave a read-only terminal, or Ctrl-C to leave a headless log. Exit the agent
to save work normally. Pressing `e` on a live chat asks before interrupting it.

One Python file, no packages needed. orc does not depend on it. To install it, run this here:

    ln -s "$PWD/orcmail" ~/.local/bin/orcmail

Your unread marks and unsent text are in `~/.local/state/orcmail`.

Test: `python3 test_orcmail.py` (needs tmux and orc, uses a throwaway orc of its own).
