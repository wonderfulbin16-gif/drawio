#!/bin/sh
set -eu

/opt/drawio-library/venv/bin/python /opt/drawio-library/backend.py &
library_pid=$!
/docker-entrypoint.sh nginx -g 'daemon off;' &
nginx_pid=$!

stop() {
    kill -TERM "$library_pid" "$nginx_pid" 2>/dev/null || true
    wait "$library_pid" "$nginx_pid" 2>/dev/null || true
}

trap 'stop; exit 0' INT TERM QUIT
status=0
wait -n "$library_pid" "$nginx_pid" || status=$?
stop
exit "$status"
