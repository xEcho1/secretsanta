#!/bin/sh
# Make sure the data volume is writable, then drop root and start the app.
set -e
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
mkdir -p "${DATA_DIR:-/data}"
if [ "$(id -u)" = "0" ]; then
    chown -R "$PUID:$PGID" "${DATA_DIR:-/data}"
    exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups "$@"
fi
exec "$@"
