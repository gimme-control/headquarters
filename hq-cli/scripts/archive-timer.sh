#!/usr/bin/env bash
# Weekly archive and cleanup. PROJECT state lives in hq-projects/PROJECT/state.
exec bash "$(dirname "$0")/backup-timer.sh" --archive "$@"
