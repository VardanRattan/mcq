#!/bin/sh
set -eu
pid=$(pgrep -f 'mcq_local_assistant[.]py' || true)
if [ -n "$pid" ]; then
    kill $pid
    exit 0
fi
exec python3 /home/vr/dev/q/mcq_local_assistant.py "$@"
