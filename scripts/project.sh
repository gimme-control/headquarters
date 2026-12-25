#!/usr/bin/env bash
# Give a project its place on this server. `orc init` runs it over SSH, and it is safe to run again.
#   project.sh NAME FIRST_COMMIT
#
# orc-projects/NAME/repo.git      what `orc run` pushes to, and where jobs leave their branches
# orc-projects/NAME/state         jobs, messages, output and worktrees
set -euo pipefail
umask 077
project=$1 first=$2
[[ $project =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]*$ && $first =~ ^[0-9a-f]{40,64}$ ]] || { echo "invalid project" >&2; exit 2; }
trap 'echo "The server stopped at: $BASH_COMMAND" >&2' ERR
scripts=$(dirname "$(realpath "${BASH_SOURCE[0]}")")
orc=$HOME/.local/bin/orc
root=$HOME/.local/state/orc-projects/$project
state=$root/state repo=$root/repo.git
clone=$state/repos/$project
unit=orc-worker-$project
unset ORC_CONNECT ORC_PROJECT ORC_HOME

if [[ -e $root/first-commit && $(<"$root/first-commit") != "$first" ]]; then
  echo "name taken" >&2
  exit 3
fi
mkdir -p "$state/repos" "$state/launch" "$HOME/.local/state/orc/capacity"
echo "$first" > "$root/first-commit"
[[ -e $state/capacity ]] || ln -s "$HOME/.local/state/orc/capacity" "$state/capacity"
[[ -e $repo ]] || git init --bare -q "$repo"
# Workers ask for exact commits.
git -C "$repo" config uploadpack.allowAnySHA1InWant true
[[ -e $clone ]] || git init -q "$clone"
git -C "$clone" remote get-url origin >/dev/null 2>&1 || git -C "$clone" remote add origin "$repo"
if [[ $(git -C "$clone" remote get-url origin) != "$repo" ]]; then
  # Set up by an older orc, which used GitHub. Bring the branches of its jobs along.
  git -C "$clone" remote set-url origin "$repo"
  git -C "$clone" config --unset-all remote.origin.pushurl || true
  git -C "$clone" config --unset core.sshCommand || true
  if [[ -n $(git -C "$clone" for-each-ref refs/heads/orc/) ]]; then
    git -C "$clone" push -q origin 'refs/heads/orc/*:refs/heads/orc/*'
  fi
fi
git -C "$clone" config user.name "Orc"
git -C "$clone" config user.email "orc@localhost"
git -C "$clone" config orc.project "$project"
printf '{"v":"1","op":"init","project":"%s"}\n' "$project" | ORC_HOME=$state "$orc" serve --project "$project" >/dev/null

sudo -n tee "/etc/systemd/system/$unit@.service" >/dev/null <<EOF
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
Environment=ORC_HOME=$state ORC_MACHINE_SLOTS=2
Environment=ORC_JOB_TIMEOUT=7200 ORC_MIN_DISK_MIB=2048 ORC_MIN_FREE_MIB=768
UMask=0077
ExecStart=$orc worker --project $project --name oracle --chats --agent claude,codex --concurrency 2 --drain --push -- bash $scripts/oracle-job.sh
KillMode=mixed
TimeoutStopSec=20
EOF
# Picks up jobs still queued after a reboot, a crash or a failed start.
sudo -n tee "/etc/systemd/system/$unit.timer" >/dev/null <<EOF
[Unit]
Description=Resume queued Orc jobs

[Timer]
OnCalendar=minutely
AccuracySec=1s
Unit=$unit@timer.service

[Install]
WantedBy=timers.target
EOF
sudo -n systemctl daemon-reload
sudo -n systemctl enable --now "$unit.timer"

# Orc runs this after every assignment. systemd owns the worker, not the SSH session.
cat > "$state/launch/$project.tmp" <<EOF
#!/bin/sh
exec sudo -n systemctl start --no-block "$unit@\$(cat /proc/sys/kernel/random/uuid).service"
EOF
chmod 700 "$state/launch/$project.tmp"
mv "$state/launch/$project.tmp" "$state/launch/$project"
bash "$scripts/backup-timer.sh" "$project"
bash "$scripts/backup-timer.sh" --archive "$project"
