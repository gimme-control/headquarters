#!/usr/bin/env bash
# Run everything before pushing to main. Give it a private build directory.
set -euo pipefail
cd "$(dirname "$0")/.."
unset ORC_CONNECT ORC_PROJECT ORC_MAIL ORC_HOME
b=${1:-$(mktemp -d)}
for script in scripts/*.sh tests/*.sh; do bash -n "$script"; done
if [[ $# -gt 0 ]]; then shift; fi
cmake -S . -B "$b" -DCMAKE_BUILD_TYPE=Release "$@"
cmake --build "$b" -j"${JOBS:-2}"
export ORC_TEST_SSHD=${ORC_TEST_SSHD:-/usr/sbin/sshd}
[[ -x $ORC_TEST_SSHD ]] || { echo "Missing sshd at $ORC_TEST_SSHD. Install openssh-server or set ORC_TEST_SSHD." >&2; exit 1; }
ctest --test-dir "$b" --output-on-failure -j"${JOBS:-2}"
python3 -B tests/bench.py "$b/orc"
python3 -B tests/bench_remote.py "$b/orc" --sshd="$ORC_TEST_SSHD"
"$b/orc" version
sha256sum "$b/orc" mcp/server.py scripts/*.sh scripts/*.py
