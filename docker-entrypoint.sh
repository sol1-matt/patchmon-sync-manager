#!/bin/sh
# Bind-mounted state dirs are often created by Docker as root; make sure the
# unprivileged app user can write to it, then drop privileges.
set -e
if [ "$(id -u)" = "0" ]; then
    chown -R app:app /app/state
    exec setpriv --reuid=app --regid=app --init-groups "$@"
fi
exec "$@"
