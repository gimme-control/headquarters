#!/usr/bin/env bash
# `orc login SERVER` runs this on your computer: check SSH, then put this version of orc on the server.
set -euo pipefail
server=$1 revision=$2
source=$(dirname "$(dirname "$(realpath "${BASH_SOURCE[0]}")")")
remote() { ssh -oBatchMode=yes -oConnectTimeout=10 "$server" "$@"; }

if ! error=$(remote true 2>&1 </dev/null); then
  # The first time, let ssh ask you about the host key or a password.
  if [[ -t 0 ]]; then ssh -oConnectTimeout=10 "$server" true || true; fi
  error=$(remote true 2>&1 </dev/null) || {
    echo "$error"
    echo "Orc needs this to work without a password first:  ssh $server"
    echo "If it asks for a password, run:  ssh-copy-id $server"
    exit 1
  } >&2
fi
found=$(remote '.local/bin/orc --json version 2>/dev/null || true' </dev/null)
if [[ $found == *"\"revision\":\"$revision\""* ]]; then
  remote 'bash .local/share/orc/scripts/server.sh' </dev/null
else
  echo "Installing orc on $server. This takes a minute or two."
  tar -C "$source" -czf - . | remote 'set -e; new=$(mktemp -d); trap "rm -rf $new" EXIT; tar -xzf - -C "$new"; bash "$new/scripts/server.sh" "$new"'
fi | sed "s/@SERVER@/$server/"
