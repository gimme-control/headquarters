#!/usr/bin/env bash
# Install a systemd user service that runs a project's jobs here. Existing jobs stay untouched.
# Usage: bash laptop-service.sh /absolute/repo project [SERVER]
set -euo pipefail
umask 077
die() { echo "Orc laptop workers: $*" >&2; exit 1; }
repo=$(realpath "${1:?repository}")
project=${2:?project}
connect=${3:+--connect $3}
job=$(dirname "$(realpath "${BASH_SOURCE[0]}")")/laptop-job.sh
[[ -f $job && $job =~ ^/[a-zA-Z0-9_./-]+$ ]] || die "cannot run jobs with $job"
[[ $project =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$ && $connect =~ ^[a-zA-Z0-9_.@\ -]*$ ]] || die "invalid project or server"
[[ $repo != *$'\n'* && $HOME =~ ^/[a-zA-Z0-9_./-]+$ ]] || die "this path is not supported: $repo"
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
for prog in python3 systemctl orc "${agents[@]}"; do
  command -v "$prog" >/dev/null || die "$prog is not installed"
done
tags=""
if command -v nvidia-smi >/dev/null && nvidia-smi -L 2>/dev/null | grep -q '^GPU '; then
  tags="--tags gpu,cuda"
fi
unit=orc-$project-laptop.service
cat > "$dir/$unit.new" <<EOF
[Unit]
Description=Orc $project laptop worker
StartLimitIntervalSec=0

[Service]
WorkingDirectory=${repo//%/%%}
Environment=PATH=$PATH
Environment=ORC_MIN_DISK_MIB=2048 ORC_MIN_FREE_MIB=1024
Environment=ORC_MAX_LOAD=$(nproc)
Environment=TERM=xterm-256color
UMask=0077
ExecStart=$bin worker --project $project $connect --name laptop --chats --agent $(IFS=,; echo "${agents[*]}") $tags --concurrency 3 --machine-slots 9 --gpu-slots 1 -- /usr/bin/env bash $job
Restart=always
RestartSec=10
TimeoutStopSec=60
KillMode=mixed

[Install]
WantedBy=default.target
EOF
mv "$dir/$unit.new" "$dir/$unit"
# There used to be one service for each agent. They may still be running jobs.
old=()
for a in claude codex opencode; do
  if [[ -f $dir/orc-$project-$a.service ]]; then old+=("orc-$project-$a.service"); fi
done
if (( ${#old[@]} )); then
  systemctl --user disable "${old[@]}"
  (cd "$dir" && rm -- "${old[@]}")
  echo "One service now runs every agent. When no job runs, stop the old ones: systemctl --user stop ${old[*]}" >&2
fi
systemctl --user daemon-reload
systemctl --user enable --now "$unit"
