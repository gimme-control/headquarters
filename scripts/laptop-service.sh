#!/usr/bin/env bash
# Install a separate systemd user service per agent. Existing jobs stay untouched.
# Usage: bash laptop-service.sh /absolute/repo project ssh-prefix
set -euo pipefail
umask 077
die() { echo "Orc laptop workers: $*" >&2; exit 1; }
repo=$(realpath "${1:?repository}")
project=${2:?project}
prefix=${3:?ssh-prefix}
# Seconds a finished session stays open after the last person detached.
grace=${ORC_DETACH_GRACE:-120}
[[ $grace =~ ^[0-9]{1,5}$ ]] || die "ORC_DETACH_GRACE must be whole seconds"
[[ $project =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$ && $prefix =~ ^orc-[a-zA-Z0-9_.-]+$ ]] || die "invalid project or SSH prefix"
[[ $repo =~ ^/[a-zA-Z0-9_./-]+$ && $HOME =~ ^/[a-zA-Z0-9_./-]+$ ]] || die "paths with spaces are not supported: $repo"
[[ $(git -C "$repo" config --local --get orc.project) == "$project" ]] || die "$repo is not registered as $project"
export PATH="$HOME/.local/bin:$HOME/.opencode/bin:/usr/local/bin:/usr/bin:/bin:/usr/lib/wsl/lib"
bin=$HOME/.local/bin/orc
dir=$HOME/.config/systemd/user
mkdir -p "$dir"
read -ra agents <<<"${ORC_AGENTS:-}"
if (( ! ${#agents[@]} )); then
  for a in claude codex opencode; do
    if command -v "$a" >/dev/null; then agents+=("$a"); else echo "Skipping $a, which is not installed."; fi
  done
fi
(( ${#agents[@]} )) || die "install at least one of claude, codex or opencode"
for prog in tmux ssh orc "${agents[@]}"; do
  command -v "$prog" >/dev/null || die "$prog is not installed"
done
tags=""
if command -v nvidia-smi >/dev/null && nvidia-smi -L 2>/dev/null | grep -q '^GPU '; then
  tags="--tags gpu,cuda"
fi
for role in "${agents[@]}"; do
  unit="orc-$project-$role.service"
  program=$(command -v "$role")
  if [[ $role == opencode ]]; then
    program+=" mini --prompt={prompt}"
  else
    program+=" -- {prompt}"
  fi
  cat > "$dir/$unit.new" <<EOF
[Unit]
Description=Orc $project laptop $role polling worker
StartLimitIntervalSec=0

[Service]
WorkingDirectory=$repo
Environment=PATH=$PATH
Environment=ORC_MIN_DISK_MIB=2048 ORC_MIN_FREE_MIB=1024
Environment=ORC_MAX_LOAD=$(nproc)
Environment=TERM=xterm-256color
Environment=ORC_DETACH_GRACE=$grace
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
systemctl --user enable --now "${agents[@]/#/orc-$project-}"
