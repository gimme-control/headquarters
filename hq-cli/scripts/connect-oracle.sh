#!/usr/bin/env bash
# Run from the registered project in WSL. Assumes trusted harnesses under this user.
set -euo pipefail
umask 077
export PATH="$HOME/.local/bin:$HOME/.opencode/bin:$PATH:/usr/lib/wsl/lib"
host=${1:?Usage: bash connect-oracle.sh ORACLE_IP}
[[ $host =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || exit 2
project=${3:-$(git config --local --get hq.project)}
mode=${2:-}
case "$mode" in --oracle-only|--services|"") ;; *) echo "Unknown connection mode" >&2; exit 2 ;; esac
[[ $project =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$ ]] || exit 2
scripts=$(dirname "$(realpath "${BASH_SOURCE[0]}")")
cd "$(git rev-parse --show-toplevel)"
git rev-parse --verify HEAD >/dev/null
# hq-register passes the agents it found. Otherwise look for them here.
read -ra agents <<<"${HQ_AGENTS:-}"
if (( ! ${#agents[@]} )); then
  for a in claude codex opencode; do if command -v "$a" >/dev/null; then agents+=("$a"); fi; done
fi
roles=(human)
tools=(hq-cli ssh ssh-keygen)
if [[ $mode != --oracle-only ]]; then
  (( ${#agents[@]} )) || { echo "Install at least one of claude, codex or opencode" >&2; exit 1; }
  roles+=(mail "${agents[@]}")
  tools+=(tmux "${agents[@]}")
fi
for tool in "${tools[@]}"; do
  command -v "$tool" >/dev/null || { echo "Missing $tool" >&2; exit 1; }
done
unset HQ_MAIL HQ_PROJECT HQ_CONNECT
prefix="hq-$project-${host//./-}"
dir="$HOME/.ssh/$prefix"
mkdir -p "$dir"
tmp=$(mktemp -d)
trap 'rm -f "$tmp/keys" "$tmp/config"; rmdir "$tmp"' EXIT
ssh -o StrictHostKeyChecking=yes "ubuntu@$host" 'test -x /home/ubuntu/.local/bin/hq-cli'
remote_home="/home/ubuntu/.local/state/hq-projects/$project/state"
serve=/home/ubuntu/.local/bin/hq-cli
if ssh -o StrictHostKeyChecking=yes "ubuntu@$host" "test -x $remote_home/launch/$project"; then
  serve="env HQ_HOME=$remote_home $serve"
else
  ssh -o StrictHostKeyChecking=yes "ubuntu@$host" "test -x /home/ubuntu/.local/state/hq-cli/launch/$project"
fi
for role in "${roles[@]}"; do
  key="$dir/$role"
  if [[ ! -e $key && ! -e $key.pub ]]; then
    ssh-keygen -q -t ed25519 -N '' -C "$prefix-$role" -f "$key"
  fi
  pub=$(ssh-keygen -y -P '' -f "$key" | cut -d' ' -f1,2)
  case "$role" in
    human) flags="" ;;
    mail) flags=" --mailbox" ;;
    *) flags=" --worker laptop-$role" ;;
  esac
  printf 'restrict,command="%s serve --project %s%s" %s %s\n' \
    "$serve" "$project" "$flags" "$pub" "$prefix-$role" >> "$tmp/keys"
  if grep -Fqx "Host $prefix-$role" "$HOME/.ssh/config" 2>/dev/null; then continue; fi
  cat >> "$tmp/config" <<EOF
Host $prefix-$role
    HostName $host
    User ubuntu
    IdentityFile ~/.ssh/$prefix/$role
    IdentitiesOnly yes
    IdentityAgent none
    BatchMode yes
    StrictHostKeyChecking yes
    ControlPath none
EOF
done
config="$HOME/.ssh/config"
if [[ -s $tmp/config ]]; then
  { printf '\n'; cat "$tmp/config"; } >> "$config"
fi
# Append only missing, forced-command public keys. Leave existing SSH access intact.
ssh -o StrictHostKeyChecking=yes "ubuntu@$host" '
  set -eu
  umask 077
  mkdir -p ~/.ssh
  file=~/.ssh/authorized_keys
  touch "$file"
  while IFS= read -r key; do
    grep -Fqx -- "$key" "$file" || printf "\n%s\n" "$key" >> "$file"
  done
' < "$tmp/keys"

export HQ_CONNECT="$prefix-human"
hq-cli init --project "$project"
git config --local hq.connect "$HQ_CONNECT"
if [[ $mode == --oracle-only ]]; then
  hq-cli doctor
  exit 0
elif [[ $mode == --services ]]; then
  HQ_AGENTS="${agents[*]}" bash "$scripts/laptop-service.sh" "$PWD" "$project" "$prefix"
else
tags=""
if command -v nvidia-smi >/dev/null && nvidia-smi -L 2>/dev/null | grep -q '^GPU '; then
  tags=gpu,cuda
fi
for role in "${agents[@]}"; do
  # An installed user service owns the polling process across WSL restarts.
  # Never create a second tmux poller for the same registration.
  if systemctl --user is-enabled --quiet "hq-$project-$role.service" 2>/dev/null; then
    systemctl --user start "hq-$project-$role.service"
    continue
  fi
  session="$prefix-$role"
  if tmux has-session -t "=$session" 2>/dev/null; then continue; fi
  program=("$(command -v "$role")")
  if [[ $role == opencode ]]; then
    program+=(mini '--prompt={prompt}')
  else
    program+=(-- '{prompt}')
  fi
  tmux new-session -d -s "$session" -c "$PWD" \
    "$(command -v hq-cli)" worker --project "$project" --connect "$prefix-$role" \
    --mailbox "$prefix-mail" --name "laptop-$role" --agent "$role" --interactive \
    --tags "$tags" --concurrency 3 --machine-slots "${HQ_MACHINE_SLOTS:-9}" --gpu-slots "${HQ_GPU_SLOTS:-1}" -- "${program[@]}"
done
fi
printf 'Pinned human coordinator %s\n' "$HQ_CONNECT"
for attempt in {1..10}; do
  sleep 1
  workers=$(hq-cli workers --json)
  if python3 -c 'import json,sys
online = {w["name"] for w in json.load(sys.stdin) if w["liveness"] == "online"}
sys.exit(not {"laptop-"+a for a in sys.argv[1:]} <= online)' "${agents[@]}" <<< "$workers"; then
    hq-cli workers
    exit 0
  fi
done
echo "Not all of these workers checked in: ${agents[*]}. Inspect tmux ls and hq-cli workers." >&2
exit 1
