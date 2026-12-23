#!/usr/bin/env bash
# Run one headless Claude worker and one headless Codex worker for a repo.
# Ctrl-C stops both. Only use repos you trust.
#
#   scripts/headless-workers.sh REPO [PROJECT]
#
# ORC_BIN picks the orc binary and ORC_HOME the database folder.
set -euo pipefail

if [[ ${1:-} == _job ]]; then
  # Runs inside the job's own worktree. Orc sets ORC_BIN, ORC_HOME and ORC_PROMPT.
  # The trusted wrapper, not the agent, saves the final message.
  prompt="$ORC_PROMPT

---
You are working unattended. Orc commits your changes after exit. Do not push.
Return a short final memo with your findings, evidence and open questions."
  model=()
  if [[ -n ${ORC_MODEL:-} ]]; then model=(--model "$ORC_MODEL"); fi
  case "$2" in
    claude) cmd=(claude -p --permission-mode acceptEdits --permission-prompts none
                   --strict-mcp-config "${model[@]}" -- "$prompt") ;;
    codex) cmd=(codex exec --sandbox workspace-write --color never "${model[@]}" -- "$prompt") ;;
    *) exit 2 ;;
  esac
  rc=0
  memo=$(env -u ORC_HOME -u ORC_CONNECT -u ORC_BIN ORC_MAIL=disabled "${cmd[@]}" |
         tail -c 60000 | iconv -c -f utf-8 -t utf-8) || rc=$?
  if [[ -n ${memo//[[:space:]]/} ]]; then
    printf '%s\n' "$memo"
    "$ORC_BIN" memo -- "$memo"
  fi
  exit "$rc"
fi

repo=${1:?Usage: headless-workers.sh REPO [PROJECT]}
[[ -z ${ORC_MAIL:-} ]] || { echo "Refusing to run inside an Orc job" >&2; exit 1; }
self=$(realpath "${BASH_SOURCE[0]}")
orc=$(realpath "${ORC_BIN:-$HOME/.local/bin/orc}")
export ORC_HOME=${ORC_HOME:-$HOME/.local/state/orc}
# Always use the local database, even if this shell points at a remote one.
unset ORC_CONNECT ORC_PROJECT ORC_BIN
for tool in "$orc" claude codex git; do
  command -v "$tool" >/dev/null || { echo "Missing $tool" >&2; exit 1; }
done

cd "$repo"
git rev-parse --verify --quiet HEAD >/dev/null || { echo "$repo needs a commit" >&2; exit 1; }
project=${2:-$(git config --local --get orc.project || basename "$(git rev-parse --show-toplevel)")}
"$orc" --local init --project "$project" >/dev/null

pids=()
trap 'trap - EXIT INT TERM; kill "${pids[@]}" 2>/dev/null || true; wait' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
for agent in claude codex; do
  # Separate agent names keep these jobs away from any interactive workers.
  "$orc" --local worker --name "$project-$agent-headless" --agent "$agent-headless" \
    -- bash "$self" _job "$agent" &
  pids+=($!)
done
echo "Project $project: assign to claude-headless or codex-headless. Ctrl-C stops both."
wait -n
echo "A worker exited, stopping the other" >&2
exit 1
