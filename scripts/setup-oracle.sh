#!/usr/bin/env bash
# Run once on Oracle, as the user that owns the Orc database (it needs sudo).
# Afterwards each assignment starts its own worker. Safe to run again.
#
#   scripts/setup-oracle.sh OWNER/REPO PROJECT [--local-review | --private-review]
#
# Additional projects use separate queues and units with shared capacity.
set -euo pipefail
umask 077
repo=${1:?Usage: setup-oracle.sh OWNER/REPO PROJECT}
project=${2:?Usage: setup-oracle.sh OWNER/REPO PROJECT}
[[ $repo =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ && $project =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]*$ ]] ||
  { echo "Invalid repository or project name" >&2; exit 2; }
trap 'echo "setup-oracle.sh stopped at line $LINENO: $BASH_COMMAND" >&2' ERR
orc=$HOME/.local/bin/orc
home=$HOME/.local/state/orc
base=$home
unit=orc-worker
if [[ ! -f $base/launch/$project ]]; then
  home=$HOME/.local/state/orc-projects/$project/state
  unit=orc-worker-$project
  mkdir -p "$home" "$base/capacity"
  if [[ ! -e $home/capacity ]]; then ln -s "$base/capacity" "$home/capacity"; fi
  [[ $home/capacity -ef $base/capacity ]] || exit 1
fi
clone=$home/repos/$project
key=$HOME/.ssh/orc-deploy-$project
script=$(realpath "$(dirname "${BASH_SOURCE[0]}")")/oracle-job.sh
unset ORC_CONNECT ORC_PROJECT
export ORC_HOME=$home

# The agents' own user. It has no sudo and cannot open this user's home.
id orc-agent >/dev/null 2>&1 || sudo useradd --system --create-home \
  --home-dir /var/lib/orc-agent --shell /bin/bash orc-agent
sudo install -d -m 700 -o orc-agent -g orc-agent /var/lib/orc-agent /var/lib/orc-agent/jobs
chmod o-rwx "$HOME"

if [[ ${3:-} == --local-review || ${3:-} == --private-review ]]; then
  # Fetch anonymously, or with the read-only key orc-register made. Publish only
  # to a private bare repo.
  mkdir -p "$home/repos"
  url="https://github.com/$repo.git"
  if [[ $3 == --private-review ]]; then
    url="git@github.com:$repo.git"
    export GIT_SSH_COMMAND="ssh -i '$HOME/.ssh/orc-read-$project' -o IdentitiesOnly=yes -o IdentityAgent=none -o BatchMode=yes -o ConnectTimeout=10"
  fi
  if [[ ! -e $clone ]]; then
    GIT_TERMINAL_PROMPT=0 git -c credential.helper= clone -q "$url" "$clone"
  fi
  [[ $(git -C "$clone" remote get-url origin) == "$url" ]]
  git -C "$clone" config credential.helper ""
  [[ $3 != --private-review ]] || git -C "$clone" config core.sshCommand "$GIT_SSH_COMMAND"
  git init --bare -q "$home/review.git"
  git -C "$clone" config --replace-all remote.origin.pushurl "$home/review.git"
else
[[ -z ${3:-} ]] || { echo "Unknown option $3" >&2; exit 2; }
# A key for this repo only.
[[ -e $key ]] || ssh-keygen -q -t ed25519 -N '' -C "orc-$project" -f "$key"
public=$(cut -d' ' -f1,2 "$key.pub")
known=$(gh api --paginate "repos/$repo/keys" --jq '.[].key')
grep -Fqx -- "$public" <<<"$known" || gh api "repos/$repo/keys" \
  -f title="Orc on Oracle" -f key="$public" -F read_only=false >/dev/null
ssh="ssh -i '$key' -o IdentitiesOnly=yes -o IdentityAgent=none -o BatchMode=yes -o ConnectTimeout=10"
if [[ ! -e $clone ]]; then
  mkdir -p "$home/repos"
  GIT_SSH_COMMAND=$ssh git clone -q "git@github.com:$repo.git" "$clone"
fi
git -C "$clone" config core.sshCommand "$ssh"
fi
git -C "$clone" config user.name "Orc"
git -C "$clone" config user.email "orc@localhost"
(cd "$clone" && "$orc" init --project "$project")

sudo tee "/etc/systemd/system/$unit@.service" >/dev/null <<EOF
[Unit]
Description=Orc worker for $project (exits when nothing is queued)
Wants=network-online.target
After=network-online.target
CollectMode=inactive-or-failed

[Service]
User=$USER
WorkingDirectory=$clone
Environment=PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=ORACLE_UNIT=%n
Environment=ORC_HOME=$home ORC_MACHINE_SLOTS=2
Environment=ORC_JOB_TIMEOUT=7200 ORC_MIN_DISK_MIB=2048 ORC_MIN_FREE_MIB=768
UMask=0077
ExecStart=$orc worker --project $project --name oracle --agent claude,codex --concurrency 2 --drain --github -- bash $script
KillMode=mixed
TimeoutStopSec=20
EOF
# Picks up jobs still queued after a reboot, a crash or a failed start.
sudo tee "/etc/systemd/system/$unit.timer" >/dev/null <<EOF
[Unit]
Description=Resume queued Orc jobs

[Timer]
OnCalendar=minutely
AccuracySec=1s
Unit=$unit@timer.service

[Install]
WantedBy=timers.target
EOF
if [[ -f /etc/systemd/system/orc-worker@.service ]]; then
  sudo install -d -m755 /etc/systemd/system/orc-worker@.service.d
  printf '[Service]\nEnvironment=ORC_MACHINE_SLOTS=2\n' | sudo tee /etc/systemd/system/orc-worker@.service.d/orc-shared-slots.conf >/dev/null
fi
sudo systemctl daemon-reload
sudo systemctl enable --now "$unit.timer"

# Orc runs this after every assignment. systemd owns the worker, not the SSH session.
mkdir -p "$home/launch"
cat > "$home/launch/$project.tmp" <<EOF
#!/bin/sh
exec sudo -n systemctl start --no-block "$unit@\$(cat /proc/sys/kernel/random/uuid).service"
EOF
chmod 700 "$home/launch/$project.tmp"
mv "$home/launch/$project.tmp" "$home/launch/$project"
echo "Oracle now starts workers for $project."
