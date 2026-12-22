#!/usr/bin/env bash
# Run on the coordinator. Archive eligible completed logs before weekly cleanup.
set -euo pipefail
umask 077
unit=hq-archive
root=$HOME/.local/state
state=$root/hq-cli
if (( $# )); then
  [[ $# == 1 && $1 =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]*$ ]] || exit 2
  unit+="-$1"
  root=$root/hq-projects/$1
  state=$root/state
  [[ -f $state/hq.sqlite3 ]] || { echo "Missing project database" >&2; exit 1; }
fi
dir=$HOME/.config/systemd/user
mkdir -p "$dir" "$HOME/.local/lib/hq-cli" "$root/hq-archives"
install -m700 "$(dirname "$0")/maintenance.py" "$HOME/.local/lib/hq-cli/maintenance.py"
cat > "$dir/$unit.service" <<EOF
[Unit]
Description=Archive completed HQ logs and prune old clean checkouts
[Service]
Type=oneshot
UMask=0077
ExecStart=/usr/bin/python3 %h/.local/lib/hq-cli/maintenance.py --home "$state" gc --days 30 --worktrees --outputs --archive-dir "$root/hq-archives"
EOF
cat > "$dir/$unit.timer" <<EOF
[Unit]
Description=Weekly completed HQ run maintenance
[Timer]
OnCalendar=weekly
Persistent=true
RandomizedDelaySec=30m
[Install]
WantedBy=timers.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now $unit.timer
