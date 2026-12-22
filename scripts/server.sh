#!/usr/bin/env bash
# Prepare this server for orc. `orc login` runs it over SSH, and it is safe to run again.
# With a source folder it builds and installs that version first.
set -euo pipefail
umask 077
source=${1:-}
die() { echo "$*" >&2; exit 1; }
sudo -n true 2>/dev/null || die "Your user on the server needs sudo without a password."

if [[ -n $source ]]; then
  need=0
  for tool in cmake g++ git tmux python3; do command -v "$tool" >/dev/null || need=1; done
  [[ -e /usr/include/sqlite3.h ]] || need=1
  if (( need )); then
    sudo -n apt-get update -q >/dev/null || true
    sudo -n apt-get install -y -q cmake g++ libsqlite3-dev git tmux python3 >/dev/null ||
      die "Install cmake, g++, git, tmux, python3 and the SQLite development files on the server, then try again."
  fi
  log=$source/build.log
  { cmake -S "$source" -B "$source/build" -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=OFF &&
    cmake --build "$source/build" && cmake --install "$source/build" --prefix "$source/new"; } >"$log" 2>&1 </dev/null ||
    { tail -20 "$log" >&2; die "Building orc on the server failed."; }
  # Swap whole files, so that jobs already running keep the version they started with.
  mkdir -p "$HOME/.local/bin" "$HOME/.local/share"
  rm -rf "$HOME/.local/share/orc.old"
  cp -r "$source/new/share/orc" "$HOME/.local/share/orc.new"
  [[ ! -e $HOME/.local/share/orc ]] || mv "$HOME/.local/share/orc" "$HOME/.local/share/orc.old"
  mv "$HOME/.local/share/orc.new" "$HOME/.local/share/orc"
  rm -rf "$HOME/.local/share/orc.old"
  install -m755 "$source/new/bin/orc" "$HOME/.local/bin/orc.new"
  mv "$HOME/.local/bin/orc.new" "$HOME/.local/bin/orc"
fi

# Agents run as their own user. It has no sudo and cannot open this user's home.
agents=/var/lib/orc-agent
id orc-agent >/dev/null 2>&1 ||
  sudo -n useradd --system --create-home --home-dir "$agents" --shell /bin/bash orc-agent
sudo -n install -d -m 700 -o orc-agent -g orc-agent "$agents" "$agents/jobs"
chmod o-rwx "$HOME"
mkdir -p "$HOME/.local/state/orc/capacity"

found=0
sign_in() { # AGENT FILE COMMAND
  command -v "$1" >/dev/null || return 0
  found=1
  sudo -n test -s "$agents/$2" ||
    echo "Sign in $1 on the server once:  ssh -t @SERVER@ sudo -iu orc-agent $3"
}
sign_in claude .claude/.credentials.json "claude auth login"
sign_in codex .codex/auth.json "codex login --device-auth"
(( found )) || echo "Install claude or codex on the server for all users, for example in /usr/local/bin."
