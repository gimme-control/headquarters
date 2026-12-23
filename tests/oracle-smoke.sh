#!/usr/bin/env bash
# Integration smoke for a provisioned machine. Use only a disposable Git remote.
set -euo pipefail
umask 077
unset ORC_PROJECT ORC_CONNECT ORC_MAIL
root=$(cd "$(dirname "$0")/.." && pwd)
orc=${1:-$HOME/.local/bin/orc}
base=$(mktemp -d "$HOME/.local/state/orc-smoke.XXXXXXXX")
echo "smoke directory $base"
export ORC_HOME=$base/state
git init -qb main "$base/repo"
cd "$base/repo"
git config user.name "Orc smoke"
git config user.email test@example.invalid
git commit --allow-empty -qm test
git clone -q --bare . "$base/origin.git"
git remote add origin "$base/origin.git"
"$orc" --local init --project smoke
# Substitute the model executable only. Exercise the real bundle, systemd,
# patch, memo, Git commit, push, and cleanup in a private project.
python3 - "$root/scripts/oracle-job.sh" "$base/job" <<'PY'
import pathlib,sys
s = pathlib.Path(sys.argv[1]).read_text()
before="codex) cmd=(codex exec --json --sandbox workspace-write --color never "${model[@]}" -) ;;"
after="""codex) cmd=(bash -ec 'test -z "${ORC_MAIL:-}"; test ! -r /home/ubuntu/.ssh/authorized_keys; test ! -w ../..; cat >/dev/null; echo checked > smoke.txt; echo passed') ;;"""
assert before in s
pathlib.Path(sys.argv[2]).write_text(s.replace(before,after).replace('use "$label" orc-job','use "$label" orc-smoke'))
PY
cp "$root/scripts/agent-log.py" "$base/"
mkdir -p "$ORC_HOME/launch"
ln -s /bin/true "$ORC_HOME/launch/smoke"
"$orc" assign --agent codex "local smoke"
unit=orc-smoke-$(basename "$base" | tr . -)
sudo -n systemd-run --quiet --wait --pipe --collect --unit="$unit" \
  --uid="$(id -un)" --working-directory="$PWD" \
  --setenv=ORC_HOME="$ORC_HOME" --setenv=ORACLE_UNIT="$unit.service" \
  --setenv=HOME="$HOME" --setenv=PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin" \
  "$orc" worker --local --name oracle --agent claude,codex --drain --push --timeout 90 -- bash "$base/job"
"$orc" show 1
"$orc" logs 1
branch=$("$orc" --json show 1 | python3 -c 'import json,sys; x=json.load(sys.stdin)[0];assert x["status"]=="review" and x["memo"]=="passed" and "pushed" in x["detail"];print(x["branch"])')
test "$(git -C "$base/origin.git" show "$branch:smoke.txt")" = checked
test "$(git -C "$base/origin.git" rev-parse main)" = "$(git rev-parse main)"
echo "Oracle smoke passed"
