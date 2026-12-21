#!/usr/bin/env bash
# Run once on Oracle, as the user that owns the HQ database (it needs sudo).
# Afterwards each assignment starts its own worker. Safe to run again.
#
#   scripts/setup-oracle.sh OWNER/REPO PROJECT
#
# Serves one project. Opens no ports.
set -euo pipefail
umask 077
repo=${1:?Usage: setup-oracle.sh OWNER/REPO PROJECT}
project=${2:?Usage: setup-oracle.sh OWNER/REPO PROJECT}
[[ $repo =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ && $project =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]*$ ]] || exit 2
hq=$HOME/.local/bin/hq-cli
home=$HOME/.local/state/hq-cli
clone=$home/repos/$project
key=$HOME/.ssh/hq-deploy-$project
script=$(realpath "$(dirname "${BASH_SOURCE[0]}")")/oracle-job.sh
unset HQ_CONNECT HQ_PROJECT HQ_HOME

# The agents' own user. It has no sudo and cannot open this user's home.
id hq-agent >/dev/null 2>&1 || sudo useradd --system --create-home \
  --home-dir /var/lib/hq-agent --shell /bin/bash hq-agent
sudo install -d -m 700 -o hq-agent -g hq-agent /var/lib/hq-agent /var/lib/hq-agent/jobs
chmod o-rwx "$HOME"

# A key for this repo only.
[[ -e $key ]] || ssh-keygen -q -t ed25519 -N '' -C "hq-$project" -f "$key"
public=$(cut -d' ' -f1,2 "$key.pub")
known=$(gh api --paginate "repos/$repo/keys" --jq '.[].key')
grep -Fqx -- "$public" <<<"$known" || gh api "repos/$repo/keys" \
  -f title="HQ on Oracle" -f key="$public" -F read_only=false >/dev/null
ssh="ssh -i '$key' -o IdentitiesOnly=yes -o IdentityAgent=none -o BatchMode=yes -o ConnectTimeout=10"
if [[ ! -e $clone ]]; then
  mkdir -p "$home/repos"
  GIT_SSH_COMMAND=$ssh git clone -q "git@github.com:$repo.git" "$clone"
fi
git -C "$clone" config core.sshCommand "$ssh"
git -C "$clone" config user.name "HQ"
git -C "$clone" config user.email "hq@localhost"
(cd "$clone" && "$hq" init --project "$project")

sudo tee /etc/systemd/system/hq-worker@.service >/dev/null <<EOF
[Unit]
Description=HQ worker for $project (exits when nothing is queued)
Wants=network-online.target
After=network-online.target
CollectMode=inactive-or-failed

[Service]
User=$USER
WorkingDirectory=$clone
Environment=PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=ORACLE_UNIT=%n
ExecStart=$hq worker --project $project --name oracle --agent claude,codex --concurrency 2 --drain --github -- bash $script
KillMode=mixed
TimeoutStopSec=20
EOF
# Picks up jobs still queued after a reboot, a crash or a failed start.
sudo tee /etc/systemd/system/hq-worker.timer >/dev/null <<EOF
[Unit]
Description=Resume queued HQ jobs

[Timer]
OnCalendar=minutely
AccuracySec=1s
Unit=hq-worker@timer.service

[Install]
WantedBy=timers.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now hq-worker.timer

# HQ runs this after every assignment. systemd owns the worker, not the SSH session.
mkdir -p "$home/launch"
cat > "$home/launch/$project.tmp" <<'EOF'
#!/bin/sh
exec sudo -n systemctl start --no-block "hq-worker@$(cat /proc/sys/kernel/random/uuid).service"
EOF
chmod 700 "$home/launch/$project.tmp"
mv "$home/launch/$project.tmp" "$home/launch/$project"
echo "Oracle now starts workers for $project."
