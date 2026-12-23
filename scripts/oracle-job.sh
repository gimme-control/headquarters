#!/usr/bin/env bash
# One Oracle job. Orc runs this as its own user, in the job's worktree. The agent
# runs as orc-agent on a private copy, so it never sees Orc's files, keys or tokens.
# Only its final message (the memo) and a patch come back.
#
# The copy and the agent's session stay behind so that `orc attach` can reopen the
# conversation. maintenance.py removes a copy ORACLE_RESUME_HOURS (default 72)
# after it was last used, and only when everything in it is saved on a branch.
set -euo pipefail
umask 077

self=$(realpath "${BASH_SOURCE[0]}")
agent_home=${ORACLE_AGENT_HOME:-/var/lib/orc-agent}
hours=${ORACLE_RESUME_HOURS:-72}

use() { # LABEL UNIT
  [[ $1 =~ ^orc-[0-9]+-[0-9]+-[0-9a-f]{20}$ ]] || exit 2
  copy=$agent_home/jobs/$1
  unit=$2-$1
}

as_agent() { # STEP DIRECTORY PROGRAM ARGS...
  local step=$1 dir=$2 writable=$copy
  shift 2
  # Give every phase the same view of jobs, including Git clone and cleanup.
  # Only the provider process needs to refresh its shared authentication files.
  local how=(--wait --pipe)
  if [[ $step == run ]]; then writable=$agent_home; fi
  if [[ $step == run && -n ${terminal:-} ]]; then
    how=(--pty -p RuntimeMaxSec=12h --setenv=TERM="$terminal" --setenv=LANG=C.UTF-8)
  fi
  # ORACLE_UNIT is the worker's own unit. Its end must also end the job.
  if [[ -n ${ORACLE_UNIT:-} ]]; then how+=(-p BindsTo="$ORACLE_UNIT" -p After="$ORACLE_UNIT"); fi
  sudo -n systemd-run --quiet --collect --unit="$unit-$step" "${how[@]}" \
    --uid=orc-agent --gid=orc-agent --working-directory="$dir" \
    -p InaccessiblePaths=/var/tmp -p "TemporaryFileSystem=$agent_home/jobs:ro" -p "BindPaths=$copy" \
    -p "TemporaryFileSystem=/tmp:rw,nosuid,nodev,size=512M,mode=1777" \
    -p NoNewPrivileges=yes -p ProtectSystem=strict -p ProtectHome=yes \
    -p ReadWritePaths="$writable" -p UMask=0077 \
    -p CPUQuota=100% -p TasksMax=256 -p LimitFSIZE=512M -p PrivateDevices=yes \
    -p ProtectKernelTunables=yes -p ProtectControlGroups=yes -p RestrictSUIDSGID=yes \
    -p IPAddressDeny=169.254.169.254 -p MemoryMax=2G -- "$@"
}

changes() { # FROM: the difference between that tree and the files in the copy
  local tree
  tree=$(as_agent snap "$copy/work" bash -c 'git add -A && git write-tree')
  [[ $tree =~ ^[0-9a-f]{40,64}$ ]] || { echo "invalid snapshot" >&2; exit 1; }
  as_agent patch "$copy/work" git diff --binary --no-color --no-ext-diff --no-textconv \
    --src-prefix=a/ --dst-prefix=b/ "$1" "$tree"
}

case ${1:-} in
_watch)
  # Orc pauses and kills this script's process group, but cannot signal another
  # user's processes. Pass the same thing on to the job's systemd units.
  frozen=
  while state=$(ps -o stat= -p "$2") && [[ $state != Z* ]]; do
    if [[ $state == T* && -z $frozen ]]; then
      sudo -n systemctl freeze "$3-*.service" && frozen=1
    elif [[ $state != T* && -n $frozen ]]; then
      sudo -n systemctl thaw "$3-*.service" && frozen=
    fi
    sleep 0.5
  done
  # Twice, in case a unit was just starting.
  for _ in 1 2; do
    [[ -z $frozen ]] || sudo -n systemctl thaw "$3-*.service" || true
    sudo -n systemctl stop "$3-*.service" || true
    sleep 1
  done
  exit 0 ;;
_open) # LABEL AGENT SESSION [MODEL]: `orc attach` continues the conversation on this terminal.
  use "$2" orc-open
  terminal=${TERM:-xterm}
  [[ $terminal =~ ^[A-Za-z0-9._+-]{1,64}$ ]] || terminal=xterm
  model=()
  if [[ -n ${5:-} ]]; then model=(--model "$5"); fi
  case $3 in
    claude) as_agent run "$copy/work" claude --resume "$4" --strict-mcp-config "${model[@]}" ;;
    codex) as_agent run "$copy/work" codex resume "${model[@]}" "$4" ;;
    *) exit 2 ;;
  esac
  exit ;;
_save) # LABEL TREE: `orc attach` applies these changes to the job branch.
  use "$2" orc-open
  changes "$3"
  exit ;;
esac

out=$(dirname "$PWD")
label=$(basename "$out")
use "$label" orc-job
base=$(git rev-parse HEAD)
setsid bash "$self" _watch $$ "$unit" </dev/null >/dev/null 2>&1 &

[[ $hours =~ ^[0-9]{1,5}$ ]] || { echo "ORACLE_RESUME_HOURS must be whole hours" >&2; exit 2; }
# Make room first. A copy that cannot be checked stays, and never stops this job.
if [[ -f ${self%/*}/maintenance.py ]]; then
  python3 "${self%/*}/maintenance.py" --home "$ORC_HOME" clean --copies "$hours" --apply | grep '^removed' >&2 || true
fi

session=
model=()
if [[ -n ${ORC_MODEL:-} ]]; then model=(--model "$ORC_MODEL"); fi
case $ORC_AGENT in
  claude)
    session=$(cat /proc/sys/kernel/random/uuid)
    # File edits are accepted. Anything that would ask is refused.
    cmd=(claude -p --permission-mode acceptEdits --permission-prompts none --strict-mcp-config
      --session-id "$session" --output-format stream-json --verbose "${model[@]}") ;;
  codex) cmd=(codex exec --json --sandbox workspace-write --color never "${model[@]}" -) ;;
  *) echo "Unknown agent $ORC_AGENT" >&2; exit 2 ;;
esac
# For `orc attach`. Orc's own file, so an agent cannot change what gets run. Written
# before the copy exists, so a stopped job can be reopened too.
printf '%s\n' "script=$self" "agent=$ORC_AGENT" "session=$session" > "$out/resume.env"

sudo -n -u orc-agent mkdir -m 700 -- "$copy"
started=$SECONDS
git bundle create -q - "refs/heads/$ORC_BRANCH" | as_agent copy "$copy" bash -c '
  set -e
  cat > "$1/.bundle"
  git clone -q -b "$2" "$1/.bundle" "$1/work"
  git -C "$1/work" remote remove origin
  printf "bundle_bytes=%s\n" "$(stat -c %s "$1/.bundle")" >&2
  rm "$1/.bundle"' _ "$copy" "$ORC_BRANCH"
printf 'checkout_seconds=%s\n' "$((SECONDS-started))" >&2

# Turns the agent's event stream into the readable log, the memo and the session
# ID that Codex picks. Output that is not an event is passed on, and is the memo
# of an agent that sends no events.
filter='
import json, re, sys
memo, resume = sys.argv[1:]
result = last = None
raw = ""
def say(text, lead="", lines=None):
    rows = str(text).strip().splitlines()
    for row in rows[:lines]:
        print(lead + (row[:200] if lines else row))
    if lines and len(rows) > lines:
        print(f"{lead}({len(rows) - lines} more lines)")
def event(e):
    global result, last
    kind, item = e.get("type"), e.get("item") or {}
    if kind == "thread.started" and re.fullmatch("[0-9A-Fa-f-]{32,64}", e["thread_id"]):
        with open(resume, "a") as f:
            f.write("session=" + e["thread_id"] + "\n")
    elif kind in ("assistant", "user"):
        content = e["message"]["content"]
        for part in content if isinstance(content, list) else []:
            if part["type"] == "text" and kind == "assistant":
                last = part["text"]
                say(last)
            elif part["type"] == "tool_use":
                used = part["input"]
                detail = next((used[k] for k in ("command", "file_path", "pattern", "url", "query", "description")
                               if used.get(k)), "")
                say(part["name"] + " " + str(detail), "> ", 1)
            elif part["type"] == "tool_result":
                got = part.get("content") or ""
                say(got if isinstance(got, str) else "\n".join(p.get("text", "") for p in got), "  ", 3)
    elif kind == "result":
        result = e.get("result")
        if result != last:
            say(result or e.get("subtype"))
    elif kind == "item.started" and item["type"] == "command_execution":
        say(item["command"], "> ", 1)
    elif kind == "item.completed" and item["type"] == "command_execution":
        say(item.get("aggregated_output") or "", "  ", 3)
    elif kind == "item.completed" and item["type"] == "agent_message":
        last = item["text"]
        say(last)
    elif kind == "item.completed" and item["type"] == "file_change":
        say("changed " + " ".join(c["path"] for c in item["changes"]), "> ", 1)
    elif kind in ("turn.failed", "error"):
        say((e.get("error") or e)["message"])
sys.stdout.reconfigure(errors="replace", line_buffering=True)
for line in sys.stdin.buffer:
    text = line.decode("utf-8", "replace")
    try:
        e = json.loads(text)
        if not isinstance(e, dict) or "type" not in e:
            raise ValueError
    except ValueError:
        raw = (raw + text)[-60000:]
        print(text, end="")
        continue
    try:
        event(e)
    except (KeyError, TypeError, AttributeError):
        pass  # an event this version does not know
with open(memo, "wb") as f:
    f.write(str(result or last or raw).encode("utf-8", "replace")[-60000:])
'
rc=0
# Both print problems on stderr. Stdout carries the events.
as_agent run "$copy/work" "${cmd[@]}" <<<"$ORC_PROMPT

---
You are running unattended in a fresh Git clone. Nobody can answer questions or
approve actions. If something is refused, do not work around it, say so. Orc
commits your file changes when you exit, so do not commit or push. Your final message is
saved as the memo: plain text, what you did, the evidence, and any open question." \
  | python3 -c "$filter" "$out/memo" "$out/resume.env" || rc=$?

memo=$(iconv -c -f utf-8 -t utf-8 "$out/memo" || true)
[[ -z ${memo//[[:space:]]/} ]] || "$ORC_BIN" memo -- "$memo"

changes "$base" > "$out/patch"
[[ ! -s $out/patch ]] || git apply --index --whitespace=nowarn "$out/patch"
exit "$rc"
