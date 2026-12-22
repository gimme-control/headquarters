#!/usr/bin/env bash
# Install a separate systemd user service per agent. Existing jobs stay untouched.
# Usage: bash laptop-service.sh /absolute/repo project ssh-prefix
set -euo pipefail
umask 077
repo=$(realpath "${1:?repository}")
project=${2:?project}
prefix=${3:?ssh-prefix}
# Seconds a finished session stays open after the last person detached.
grace=${HQ_DETACH_GRACE:-120}
[[ $grace =~ ^[0-9]{1,5}$ ]]
[[ $project =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$ && $prefix =~ ^hq-[a-zA-Z0-9_.-]+$ ]]
[[ $repo =~ ^/[a-zA-Z0-9_./-]+$ && $HOME =~ ^/[a-zA-Z0-9_./-]+$ ]]
[[ $(git -C "$repo" config --local --get hq.project) == "$project" ]]
export PATH="$HOME/.local/bin:$HOME/.opencode/bin:/usr/local/bin:/usr/bin:/bin:/usr/lib/wsl/lib"
bin=$HOME/.local/bin/hq-cli
dir=$HOME/.config/systemd/user
mkdir -p "$dir"
for prog in tmux claude codex opencode ssh hq-cli; do command -v "$prog" >/dev/null; done
tags=""
if command -v nvidia-smi >/dev/null && nvidia-smi -L 2>/dev/null | grep -q '^GPU '; then
  tags="--tags gpu,cuda"
fi
for role in claude codex opencode; do
  unit="hq-$project-$role.service"
  program=$(command -v "$role")
  if [[ $role == opencode ]]; then
    program+=" mini --prompt={prompt}"
  else
    program+=" -- {prompt}"
  fi
  cat > "$dir/$unit.new" <<EOF
[Unit]
Description=HQ $project laptop $role polling worker
StartLimitIntervalSec=0

[Service]
WorkingDirectory=$repo
Environment=PATH=$PATH
Environment=HQ_MIN_DISK_MIB=2048 HQ_MIN_FREE_MIB=1024
Environment=HQ_MAX_LOAD=$(nproc)
Environment=TERM=xterm-256color
Environment=HQ_DETACH_GRACE=$grace
UMask=0077
ExecStart=$bin worker --project $project --connect $prefix-$role --mailbox $prefix-mail --name laptop-$role --agent $role --interactive $tags --concurrency 3 --machine-slots 9 --gpu-slots 1 -- $program
Restart=always
RestartSec=10
TimeoutStopSec=60
KillMode=mixed

[Install]
WantedBy=default.target
EOF
  mv "$dir/$unit.new" "$dir/$unit"
done
systemctl --user daemon-reload
systemctl --user enable --now "hq-$project-claude.service" "hq-$project-codex.service" "hq-$project-opencode.service"
