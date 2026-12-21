#!/usr/bin/env bash
# One Oracle job. HQ runs this as its own user, in the job's worktree. The agent
# runs as hq-agent on a private copy, so it never sees HQ's files, keys or tokens.
# Only its final message (the memo) and a patch come back.
set -euo pipefail
umask 077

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

out=$(dirname "$PWD")
label=$(basename "$out")
agent_home=${ORACLE_AGENT_HOME:-/var/lib/hq-agent}
copy=$agent_home/jobs/$label
unit=hq-job-$HQ_RUN
base=$(git rev-parse HEAD)
setsid bash "$(realpath "${BASH_SOURCE[0]}")" _watch $$ "$unit" </dev/null >/dev/null 2>&1 &

as_agent() { # STEP DIRECTORY PROGRAM ARGS...
  local step=$1 dir=$2
  shift 2
  # ORACLE_UNIT is the worker's own unit. Its end must also end the job.
  sudo -n systemd-run --quiet --wait --pipe --collect --unit="$unit-$step" \
    --uid=hq-agent --gid=hq-agent --working-directory="$dir" \
    -p BindsTo="$ORACLE_UNIT" -p After="$ORACLE_UNIT" \
    -p NoNewPrivileges=yes -p ProtectSystem=strict -p ProtectHome=yes \
    -p PrivateTmp=yes -p ReadWritePaths="$agent_home" -p UMask=0077 \
    -p IPAddressDeny=169.254.169.254 -p MemoryMax=2G -- "$@"
}

git bundle create -q - "refs/heads/$HQ_BRANCH" | as_agent copy "$agent_home/jobs" bash -c '
  set -e
  mkdir "$1"
  cat > "$1/.bundle"
  git clone -q -b "$2" "$1/.bundle" "$1/work"
  git -C "$1/work" remote remove origin' _ "$copy" "$HQ_BRANCH"

case $HQ_AGENT in
  claude)
    # File edits are accepted. Anything that would ask is refused.
    cmd=(claude -p --permission-mode acceptEdits --permission-prompts none
      --strict-mcp-config) ;;
  codex) cmd=(codex exec --sandbox workspace-write --color never -) ;;
  *) echo "Unknown agent $HQ_AGENT" >&2; exit 2 ;;
esac
rc=0
# Both print progress on stderr and only the final message on stdout.
as_agent run "$copy/work" "${cmd[@]}" <<<"$HQ_PROMPT

---
You are running unattended in a fresh Git clone. Nobody can answer questions or
approve actions. If something is refused, do not work around it, say so. HQ
commits your file changes when you exit, so do not push. Your final message is
saved as the memo: plain text, what you did, the evidence, and any open question." \
  | tee "$out/memo" || rc=$?

memo=$(tail -c 60000 "$out/memo" | iconv -c -f utf-8 -t utf-8 || true)
[[ -z ${memo//[[:space:]]/} ]] || "$HQ_BIN" memo -- "$memo"

as_agent patch "$copy/work" bash -c \
  'git add -A && git diff --cached --binary --no-ext-diff --no-textconv "$1"' _ "$base" \
  > "$out/patch"
[[ ! -s $out/patch ]] || git apply --index --whitespace=nowarn "$out/patch"
as_agent clean "$agent_home" rm -rf "$copy"
exit "$rc"
