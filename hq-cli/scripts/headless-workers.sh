#!/usr/bin/env bash
# Run one headless Claude worker and one headless Codex worker for a repo.
# Ctrl-C stops both. Only use repos you trust.
#
#   scripts/headless-workers.sh REPO [PROJECT]
#
# HQ_BIN picks the hq-cli binary and HQ_HOME the database folder.
set -euo pipefail

if [[ ${1:-} == _job ]]; then
  # Runs inside the job's own worktree. HQ sets HQ_BIN, HQ_HOME and HQ_PROMPT.
  # The trusted wrapper, not the agent, saves the final message.
  prompt="$HQ_PROMPT

---
You are working unattended. HQ commits your changes after exit. Do not push.
Return a short final memo with your findings, evidence and open questions."
  case "$2" in
    claude) cmd=(claude -p --permission-mode acceptEdits --permission-prompts none
                   --strict-mcp-config -- "$prompt") ;;
    codex) cmd=(codex exec --sandbox workspace-write --color never -- "$prompt") ;;
    *) exit 2 ;;
  esac
  rc=0
  memo=$(env -u HQ_HOME -u HQ_CONNECT -u HQ_BIN HQ_MAIL=disabled "${cmd[@]}" |
         tail -c 60000 | iconv -c -f utf-8 -t utf-8) || rc=$?
  if [[ -n ${memo//[[:space:]]/} ]]; then
    printf '%s\n' "$memo"
    "$HQ_BIN" memo -- "$memo"
  fi
  exit "$rc"
fi

repo=${1:?Usage: headless-workers.sh REPO [PROJECT]}
[[ -z ${HQ_MAIL:-} ]] || { echo "Refusing to run inside an HQ job" >&2; exit 1; }
self=$(realpath "${BASH_SOURCE[0]}")
hq=$(realpath "${HQ_BIN:-$HOME/.local/bin/hq-cli}")
export HQ_HOME=${HQ_HOME:-$HOME/.local/state/hq-cli}
# Always use the local database, even if this shell points at a remote one.
unset HQ_CONNECT HQ_PROJECT HQ_BIN
for tool in "$hq" claude codex git; do
  command -v "$tool" >/dev/null || { echo "Missing $tool" >&2; exit 1; }
done

cd "$repo"
git rev-parse --verify --quiet HEAD >/dev/null || { echo "$repo needs a commit" >&2; exit 1; }
project=${2:-$(git config --local --get hq.project || basename "$(git rev-parse --show-toplevel)")}
"$hq" --local init --project "$project" >/dev/null

pids=()
trap 'trap - EXIT INT TERM; kill "${pids[@]}" 2>/dev/null || true; wait' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
for agent in claude codex; do
  # Separate agent names keep these jobs away from any interactive workers.
  "$hq" --local worker --name "$project-$agent-headless" --agent "$agent-headless" \
    -- bash "$self" _job "$agent" &
  pids+=($!)
done
echo "Project $project: assign to claude-headless or codex-headless. Ctrl-C stops both."
wait -n
echo "A worker exited, stopping the other" >&2
exit 1
