#!/usr/bin/env bash
# One unattended job on this computer. Orc runs this in the job's worktree. The agent
# runs as you, with its usual settings. Nobody can answer it, so what it would ask is
# refused. The conversation stays, so that `orc attach` can reopen it.
set -euo pipefail

if [[ ${1:-} == _open ]]; then # WORKTREE AGENT SESSION [MODEL]: `orc attach`, on this terminal.
  cd "$2"
  model=()
  if [[ -n ${5:-} ]]; then model=(--model "$5"); fi
  case $3 in
    claude) exec claude --resume "$4" "${model[@]}" ;;
    codex) exec codex resume "${model[@]}" "$4" ;;
    opencode) exec opencode mini --standalone --session "$4" "${model[@]}" ;;
    *) exit 2 ;;
  esac
fi

self=$(realpath "${BASH_SOURCE[0]}")
out=$(dirname "$PWD")
prompt="$ORC_PROMPT

---
You are running unattended in your own Git worktree. Nobody can answer questions or
approve actions. If something is refused, do not work around it, say so. Orc
commits your file changes when you exit, so do not commit or push. Your final message is
saved as the memo: plain text, what you did, the evidence, and any open question."
session=
model=()
if [[ -n ${ORC_MODEL:-} ]]; then model=(--model "$ORC_MODEL"); fi
if [[ ${ORC_CHAT:-0} == 1 ]]; then
  case $ORC_AGENT in
    claude|codex) exec "$ORC_AGENT" "${model[@]}" ;;
    opencode) exec opencode mini --standalone "${model[@]}" ;;
    *) echo "Unknown agent $ORC_AGENT" >&2; exit 2 ;;
  esac
fi
case $ORC_AGENT in
  claude)
    session=$(cat /proc/sys/kernel/random/uuid)
    # Claude's auto mode runs what it judges safe, such as builds and tests.
    cmd=(claude -p --permission-mode auto --permission-prompts none --strict-mcp-config
      --session-id "$session" --output-format stream-json --verbose "${model[@]}") ;;
  codex) cmd=(codex exec --json --sandbox workspace-write --color never "${model[@]}" -) ;;
  # Its shared background server would run the commands outside this job.
  opencode) cmd=(opencode run --format json --standalone "${model[@]}" -- "$prompt") ;;
  *) echo "Unknown agent $ORC_AGENT" >&2; exit 2 ;;
esac
# For `orc attach`, written before the start so that a stopped job can be reopened too.
printf '%s\n' "script=$self" "agent=$ORC_AGENT" "session=$session" > "$out/resume.env"
# The worker sends the memo, so it also arrives after the network was down.
"${cmd[@]}" <<<"$prompt" | python3 "${self%/*}/agent-log.py" "$out/memo" "$out/resume.env"
