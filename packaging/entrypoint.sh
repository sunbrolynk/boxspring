#!/bin/sh
set -eu

fail() {
    echo "entrypoint: $1" >&2
    exit 1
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
    bad="PUID and PGID must be whole numbers from 1 to 2147483646 without leading zeros, not '$id'"
    # setpriv leaves an id it cannot represent unchanged, which would keep root. The length
    # check comes first so the comparison never sees a number the shell cannot hold.
    case "$id" in
        '' | *[!0-9]* | 0*) fail "$bad" ;;
    esac
    if [ "${#id}" -gt 10 ] || [ "$id" -gt 2147483646 ]; then
        fail "$bad"
    fi
done

for folder in /app/config /app/db /app/hentai /app/log; do
    if ! setpriv --reuid="$puid" --regid="$pgid" --clear-groups -- test -w "$folder" -a -x "$folder"; then
        fail "$folder is not writable by $puid:$pgid; on the host, run chown -R $puid:$pgid on the folder mounted at $folder"
    fi
done

exec setpriv --reuid="$puid" --regid="$pgid" --clear-groups -- "$@"
