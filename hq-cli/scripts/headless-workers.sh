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
  memo='"$HQ_BIN" memo'
  # Claude refuses a command whose program is a variable, since it cannot check
  # what would run. Give it the value instead, so a plain allow rule matches.
  if [[ $2 == claude ]]; then memo="$HQ_BIN memo"; fi
  prompt="$HQ_PROMPT

---
You are running unattended in a fresh Git worktree. Nobody can answer questions
or approve actions. If something is refused, do not work around it. Say so in
the memo. HQ commits your changes when you exit.
Finish by saving a short plain-text memo: what you did, the evidence, and any
open question. Run exactly this form as a command of its own, with the memo in
single quotes and no single quotes inside it:
$memo 'your memo'"
  case "$2" in
    claude)
      # File edits are accepted, as is the memo command. Everything else follows
      # your own Claude settings, and anything that would ask is refused.
      exec claude -p --permission-mode acceptEdits --permission-prompts none \
        --strict-mcp-config --allowedTools "Bash($memo *)" -- "$prompt" ;;
    codex)
      # The sandbox stays on. Saving a memo writes to the HQ database, so that
      # folder is writable along with the worktree.
      exec codex exec --sandbox workspace-write --add-dir "$HQ_HOME" \
        --color never -- "$prompt" ;;
  esac
  exit 2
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
"$hq" init --project "$project" >/dev/null

pids=()
trap 'trap - EXIT INT TERM; kill "${pids[@]}" 2>/dev/null || true; wait' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
for agent in claude codex; do
  # Separate agent names keep these jobs away from any interactive workers.
  "$hq" worker --name "$project-$agent-headless" --agent "$agent-headless" \
    -- bash "$self" _job "$agent" &
  pids+=($!)
done
echo "Project $project: assign to claude-headless or codex-headless. Ctrl-C stops both."
wait -n
echo "A worker exited, stopping the other" >&2
exit 1
