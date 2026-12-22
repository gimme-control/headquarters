#!/usr/bin/env bash
# CI entry point for a native Linux runner. Run with a private build directory.
set -euo pipefail
cd "$(dirname "$0")/.."
unset HQ_CONNECT HQ_PROJECT HQ_MAIL HQ_HOME
b=${1:-$(mktemp -d)}
for script in scripts/*.sh tests/*.sh; do bash -n "$script"; done
if [[ $# -gt 0 ]]; then shift; fi
cmake -S . -B "$b" -DCMAKE_BUILD_TYPE=Release "$@"
cmake --build "$b" -j"${JOBS:-2}"
export HQ_TEST_SSHD=${HQ_TEST_SSHD:-/usr/sbin/sshd}
[[ -x $HQ_TEST_SSHD ]] || { echo "Missing sshd at $HQ_TEST_SSHD. Install openssh-server or set HQ_TEST_SSHD." >&2; exit 1; }
ctest --test-dir "$b" -V -j2
python3 -B tests/bench.py "$b/hq"
python3 -B tests/bench_remote.py "$b/hq" --sshd="$HQ_TEST_SSHD"
"$b/hq" version
sha256sum "$b/hq" mcp/server.py scripts/*.sh scripts/*.py
