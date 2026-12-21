#!/usr/bin/env bash
# Run from the registered project in WSL. Assumes trusted harnesses under this user.
set -euo pipefail
umask 077
host=${1:?Usage: bash connect-oracle.sh ORACLE_IP}
[[ $host =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || exit 2
project=$(git config --local --get hq.project)
[[ $project =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$ ]] || exit 2
cd "$(git rev-parse --show-toplevel)"
git rev-parse --verify HEAD >/dev/null
for tool in tmux hq-cli claude codex opencode ssh ssh-keygen; do
  command -v "$tool" >/dev/null || { echo "Missing $tool" >&2; exit 1; }
done
unset HQ_MAIL HQ_PROJECT HQ_CONNECT
prefix="hq-$project-${host//./-}"
dir="$HOME/.ssh/$prefix"
mkdir -p "$dir"
tmp=$(mktemp -d)
trap 'rm -f "$tmp/keys" "$tmp/config"; rmdir "$tmp"' EXIT
ssh -o StrictHostKeyChecking=yes "ubuntu@$host" 'test -x /home/ubuntu/.local/bin/hq-cli'
for role in human mail claude codex opencode; do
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
  printf 'restrict,command="/home/ubuntu/.local/bin/hq-cli serve --project %s%s" %s %s\n' \
    "$project" "$flags" "$pub" "$prefix-$role" >> "$tmp/keys"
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
if [[ -f $config ]] && grep -Fqx "Host $prefix-human" "$config"; then
  for role in human mail claude codex opencode; do
    grep -Fqx "Host $prefix-$role" "$config" || { echo "Incomplete SSH aliases" >&2; exit 1; }
  done
else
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
for role in claude codex opencode; do
  session="$prefix-$role"
  if tmux has-session -t "=$session" 2>/dev/null; then continue; fi
  program=("$(command -v "$role")")
  if [[ $role == opencode ]]; then program+=(mini --prompt); fi
  tmux new-session -d -s "$session" -c "$PWD" \
    "$(command -v hq-cli)" worker --project "$project" --connect "$prefix-$role" \
    --mailbox "$prefix-mail" --name "laptop-$role" --agent "$role" --interactive \
    --tags gpu,cuda --concurrency 3 -- "${program[@]}" '{prompt}'
done
printf 'For future terminals run: export HQ_CONNECT=%s\n' "$HQ_CONNECT"
for attempt in {1..10}; do
  sleep 1
  workers=$(hq-cli workers --json)
  if python3 -c 'import json,sys
online = {w["name"] for w in json.load(sys.stdin) if w["liveness"] == "online"}
sys.exit(not {"laptop-claude","laptop-codex","laptop-opencode"} <= online)' <<< "$workers"; then
    hq-cli workers
    exit 0
  fi
done
echo "Not all three workers checked in. Inspect tmux ls and hq-cli workers." >&2
exit 1
