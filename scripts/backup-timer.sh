#!/usr/bin/env bash
# Enable daily database backups, or with --archive weekly cleanup, as a user timer.
#   backup-timer.sh [--archive] [PROJECT]
set -euo pipefail
umask 077
die() { echo "Orc timer: $*" >&2; exit 1; }
trap 'echo "Orc timer: setup failed at line $LINENO. Fix the error above and run it again." >&2' ERR
unit=orc-backup when=daily job=daily
if [[ ${1:-} == --archive ]]; then unit=orc-archive when=weekly; shift; fi
root=$HOME/.local/state
state=$root/orc
if (( $# )); then
  [[ $# == 1 && $1 =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]*$ ]] || die "expected one project name"
  unit+="-$1"
  root=$root/orc-projects/$1
  state=$root/state
fi
[[ -f $state/orc.sqlite3 ]] || die "no database at $state. Register the project first."
if [[ $when == weekly ]]; then
  job="gc --days 30 --worktrees --outputs --archive-dir \"$root/orc-archives\""
fi

# Without lingering, user timers stop as soon as nobody is logged in.
me=$(id -un)
lingers() { [[ $(loginctl show-user "$me" --property=Linger --value 2>/dev/null) == yes ]]; }
lingers || loginctl enable-linger "$me" || sudo -n loginctl enable-linger "$me" || true
lingers || die "timers would stop at logout. Run: sudo loginctl enable-linger $me"

dir=$HOME/.config/systemd/user
mkdir -p "$dir" "$HOME/.local/lib/orc"
install -m700 "$(dirname "$0")/maintenance.py" "$HOME/.local/lib/orc/maintenance.py"
cat > "$dir/$unit.service" <<UNIT
[Unit]
Description=Orc $when maintenance

[Service]
Type=oneshot
UMask=0077
ExecStart=/usr/bin/python3 %h/.local/lib/orc/maintenance.py --home "$state" $job
UNIT
cat > "$dir/$unit.timer" <<UNIT
[Unit]
Description=Orc $when maintenance

[Timer]
OnCalendar=$when
Persistent=true
RandomizedDelaySec=10m

[Install]
WantedBy=timers.target
UNIT
systemctl --user daemon-reload
systemctl --user enable --now "$unit.timer"
if [[ $when == daily ]]; then
  systemctl --user start "$unit.service" ||
    die "the first backup failed. See: journalctl --user -u $unit.service"
  [[ -s $state/last-backup ]] || die "the first backup left no record in $state/last-backup"
  echo "Last backup: $(date -d "@$(<"$state/last-backup")")"
fi
