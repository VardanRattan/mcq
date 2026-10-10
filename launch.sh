#!/bin/sh
set -eu
SCRIPT_DIR=$(dirname "$(readlink -f "$0")")
pid=$(pgrep -f 'mcq_local_assistant[.]py' || true)
if [ -n "$pid" ]; then
    kill $pid
    exit 0
fi
exec python3 "$SCRIPT_DIR/mcq_local_assistant.py" "$@"

