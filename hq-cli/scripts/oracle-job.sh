#!/usr/bin/env bash
# One Oracle job. HQ runs this as its own user, in the job's worktree. The agent
# runs as hq-agent on a private copy, so it never sees HQ's files, keys or tokens.
# Only its final message (the memo) and a patch come back.
#
# The copy and the agent's session are kept for ORACLE_RESUME_HOURS (default 72,
# 0 disables) so that `hq attach` can reopen the conversation. HQ's own record
# of that lives in the run folder (resume.env), never in agent-writable files.
set -euo pipefail
umask 077

valid='^hq-[0-9]+-[0-9]+-[0-9a-f]{20}$'
self=$(realpath "${BASH_SOURCE[0]}")
agent_home=${ORACLE_AGENT_HOME:-/var/lib/hq-agent}
retention() { # Never called by _watch, which must always run to the end.
  hours=${ORACLE_RESUME_HOURS:-72}
  [[ $hours =~ ^[0-9]{1,5}$ ]] || { echo "ORACLE_RESUME_HOURS must be whole hours" >&2; exit 2; }
  hours=$((10#$hours))
}

as_agent() { # STEP DIRECTORY PROGRAM ARGS...
  local step=$1 dir=$2
  shift 2
  # Give every phase the same view of jobs, including Git clone and cleanup.
  # Only the provider process needs to refresh its shared authentication files.
  # src/remote.cpp builds the same restrictions for reopened sessions.
  local writable=$copy
  if [[ $step == run ]]; then writable=$agent_home; fi
  local isolation=(-p InaccessiblePaths=/var/tmp -p "TemporaryFileSystem=$agent_home/jobs:ro" -p "BindPaths=$copy"
    -p "TemporaryFileSystem=/tmp:rw,nosuid,nodev,size=512M,mode=1777")
  # ORACLE_UNIT is the worker's own unit. Its end must also end the job.
  sudo -n systemd-run --quiet --wait --pipe --collect --unit="$unit-$step" \
    --uid=hq-agent --gid=hq-agent --working-directory="$dir" \
    -p BindsTo="$ORACLE_UNIT" -p After="$ORACLE_UNIT" \
    -p NoNewPrivileges=yes -p ProtectSystem=strict -p ProtectHome=yes \
    "${isolation[@]}" -p ReadWritePaths="$writable" -p UMask=0077 \
    -p CPUQuota=100% -p TasksMax=256 -p LimitFSIZE=512M -p PrivateDevices=yes \
    -p ProtectKernelTunables=yes -p ProtectControlGroups=yes -p RestrictSUIDSGID=yes \
    -p IPAddressDeny=169.254.169.254 -p MemoryMax=2G -- "$@"
}

units_active() { # LABEL: any job step or reopened session still loaded?
  [[ -n $(systemctl list-units --plain --no-legend --no-pager "hq-job-$1-*" "hq-open-$1*" 2>/dev/null || true) ]]
}

if [[ ${1:-} == _watch ]]; then
  # HQ pauses and kills this script's process group, but cannot signal another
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
  exit 0
fi

if [[ ${1:-} == _drop ]]; then
  # Remove one expired kept copy. The caller holds the run's attach lock
  # (runs/LABEL/attached), so no reopened session can start meanwhile.
  retention
  label=${2:-}
  [[ $label =~ $valid ]] || exit 2
  dir=$HQ_HOME/runs/$label
  copy=$agent_home/jobs/$label
  unit=hq-job-$label
  if [[ -f $dir/resume.env ]]; then
    expires=$(sed -n 's/^expires=//p' "$dir/resume.env")
    [[ $expires =~ ^[0-9]+$ && $expires -lt $(date +%s) ]] || exit 0
  else
    # Left behind by a stopped job from before resume support.
    [[ -n $(find "$dir" -maxdepth 0 -mmin "+$((hours * 60))") ]] || exit 0
  fi
  ! units_active "$label" || exit 0
  if sudo -n -u hq-agent test -d "$copy"; then
    as_agent clean "$copy" find . -mindepth 1 -delete
    sudo -n -u hq-agent rmdir -- "$copy"
  fi
  [[ ! -f $dir/resume.env ]] || mv -f "$dir/resume.env" "$dir/resume.removed"
  printf 'removed_expired_copy=%s\n' "$label" >&2
  exit 0
fi

out=$(dirname "$PWD")
label=$(basename "$out")
copy=$agent_home/jobs/$label
unit=hq-job-$label
base=$(git rev-parse HEAD)
[[ $label =~ $valid ]] || exit 2
setsid bash "$self" _watch $$ "$unit" </dev/null >/dev/null 2>&1 &
retention

sweep() { # Remove this project's expired copies. Other projects own theirs.
  local name dir
  while IFS= read -r name; do
    [[ $name =~ $valid && $name != "$label" ]] || continue
    dir=$HQ_HOME/runs/$name
    [[ -d $dir && ! -L $dir ]] || continue
    flock -n "$dir/attached" bash "$self" _drop "$name" || true
  done < <(sudo -n -u hq-agent find "$agent_home/jobs" -mindepth 1 -maxdepth 1 -printf '%f\n' 2>/dev/null || true)
}
sweep

session=
case $HQ_AGENT in
  claude)
    # A chosen session ID, confirmed from the structured stream below.
    session=$(cat /proc/sys/kernel/random/uuid)
    # File edits are accepted. Anything that would ask is refused.
    cmd=(claude -p --permission-mode acceptEdits --permission-prompts none
      --strict-mcp-config --session-id "$session" --output-format stream-json --verbose) ;;
  codex)
    if [[ ${ORACLE_CODEX_RESUME:-0} == 1 ]]; then
      cmd=(codex exec --json --sandbox workspace-write --color never -)
    else
      cmd=(codex exec --sandbox workspace-write --color never -)
    fi ;;
  *) echo "Unknown agent $HQ_AGENT" >&2; exit 2 ;;
esac

meta() { # KEY=VALUE... Written atomically. src/remote.cpp reads and updates it.
  printf '%s\n' version=1 "agent=$HQ_AGENT" "session=$session" "label=$label" "copy=$copy" \
    "base=$base" "hours=$hours" "expires=$(($(date +%s) + hours * 3600))" "$@" > "$out/resume.env.tmp"
  mv -f "$out/resume.env.tmp" "$out/resume.env"
}
rm -f "$out/agent-session" "$out/session.jsonl" "$out/resume.removed"
# Before the copy exists, so a stopped job still leaves a record of it.
meta captured= bytes=

sudo -n -u hq-agent mkdir -m 700 -- "$copy"
started=$SECONDS
git bundle create -q - "refs/heads/$HQ_BRANCH" | as_agent copy "$copy" bash -c '
  set -e
  cat > "$1/.bundle"
  git clone -q -b "$2" "$1/.bundle" "$1/work"
  git -C "$1/work" remote remove origin
  printf "bundle_bytes=%s\n" "$(stat -c %s "$1/.bundle")" >&2' _ "$copy" "$HQ_BRANCH"
printf 'checkout_seconds=%s\n' "$((SECONDS-started))" >&2

# Keeps every agent stdout line in session.jsonl (read by `hq watch`), records
# the session ID the agent reports, and prints only the final message. Plain
# text output (older CLIs) still becomes the memo unchanged.
filter='
import json, os, re, sys
memo_path, log_path, sid_path, agent = sys.argv[1:5]
result = last = None
raw = b""
def keep(sid):
    if isinstance(sid, str) and re.fullmatch(r"[0-9A-Fa-f-]{32,64}", sid):
        with open(sid_path + ".tmp", "w") as f:
            f.write(sid)
        os.replace(sid_path + ".tmp", sid_path)
with open(log_path, "ab", buffering=0) as log:
    for line in sys.stdin.buffer:
        try:
            log.write(line)
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError
        except ValueError:
            raw = (raw + line)[-60000:]
            continue
        except Exception:
            continue
        try:
            kind = event.get("type")
            if agent == "claude" and kind == "system" and event.get("subtype") == "init":
                keep(event.get("session_id"))
            elif agent == "codex" and kind == "thread.started":
                keep(event.get("thread_id"))
            elif kind == "result" and isinstance(event.get("result"), str):
                result = event["result"]
            elif kind == "assistant":
                blocks = (event.get("message") or {}).get("content") or []
                text = "\n".join(b["text"] for b in blocks
                                 if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))
                if text:
                    last = text
            elif kind == "item.completed":
                item = event.get("item") or {}
                if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                    last = item["text"]
        except Exception:
            pass
memo = result if result is not None else last
data = memo.encode("utf-8", "replace") if memo is not None else raw
data = data[-60000:]
with open(memo_path, "wb") as f:
    f.write(data)
sys.stdout.buffer.write(data)
sys.stdout.buffer.flush()
'
rc=0
# Both print progress on stderr. Stdout carries the structured stream.
as_agent run "$copy/work" "${cmd[@]}" <<<"$HQ_PROMPT

---
You are running unattended in a fresh Git clone. Nobody can answer questions or
approve actions. If something is refused, do not work around it, say so. HQ
commits your file changes when you exit, so do not push. Your final message is
saved as the memo: plain text, what you did, the evidence, and any open question." \
  | python3 -c "$filter" "$out/memo" "$out/session.jsonl" "$out/agent-session" "$HQ_AGENT" || rc=$?

memo=$(tail -c 60000 "$out/memo" | iconv -c -f utf-8 -t utf-8 || true)
[[ -z ${memo//[[:space:]]/} ]] || "$HQ_BIN" memo -- "$memo"

# Snapshot the copy's files as a tree, then patch from the base to it. A later
# reopened session patches from this tree, so nothing is applied twice.
tree=$(as_agent snap "$copy/work" bash -c \
  'git add -A && t=$(git write-tree) && { git update-ref refs/hq/captured "$t" || true; } && printf "%s\n" "$t"')
[[ $tree =~ ^[0-9a-f]{40}([0-9a-f]{24})?$ ]] || { echo "invalid snapshot" >&2; exit 1; }
as_agent patch "$copy/work" git diff --binary --no-color --no-ext-diff --no-textconv \
  --src-prefix=a/ --dst-prefix=b/ "$base" "$tree" > "$out/patch"
[[ ! -s $out/patch ]] || git apply --index --whitespace=nowarn "$out/patch"

confirmed=$(cat "$out/agent-session" 2>/dev/null || true)
if [[ $hours -gt 0 && $confirmed =~ ^[0-9A-Fa-f-]{32,64}$ ]]; then
  session=$confirmed
  bytes=$(as_agent du "$copy" du -sb . | cut -f1) || bytes=
  [[ $bytes =~ ^[0-9]+$ ]] || bytes=
  meta "captured=$tree" "bytes=$bytes"
  printf 'kept_for_resume_hours=%s kept_bytes=%s\n' "$hours" "$bytes" >&2
else
  as_agent clean "$copy" find . -mindepth 1 -delete
  sudo -n -u hq-agent rmdir -- "$copy"
  mv -f "$out/resume.env" "$out/resume.removed"
fi
exit "$rc"
