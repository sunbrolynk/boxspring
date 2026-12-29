#!/bin/sh
# Applies UMASK, then drops from root to PUID:PGID before starting the command.
set -eu

fail() {
    echo "entrypoint: $1" >&2
    exit 2
}

umask_value="${UMASK:-022}"
case "$umask_value" in
    [0-7][0-7][0-7] | [0-7][0-7][0-7][0-7]) ;;
    *) fail "UMASK must be 3 or 4 octal digits, for example 022" ;;
esac
umask "$umask_value"

if [ "$(id -u)" != 0 ]; then
    # Started with --user: already unprivileged, so PUID and PGID do not apply.
    exec "$@"
fi

puid="${PUID:-1000}"
pgid="${PGID:-1000}"
for id in "$puid" "$pgid"; do
    case "$id" in
        '' | *[!0-9]*) fail "PUID and PGID must be numbers" ;;
    esac
done
if [ "$puid" -eq 0 ] || [ "$pgid" -eq 0 ]; then
    fail "PUID and PGID must not be 0; the app does not run as root"
fi
exec setpriv --reuid="$puid" --regid="$pgid" --clear-groups -- "$@"
