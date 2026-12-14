#!/bin/sh
set -eu

if [ -z "${PUID:-}" ] && [ -z "${PGID:-}" ]; then
    exec "$@"
fi

if [ -z "${PUID:-}" ] || [ -z "${PGID:-}" ]; then
    echo "PUID and PGID must both be set, or both be left unset." >&2
    exit 64
fi

case "$PUID" in
    *[!0-9]*)
        echo "PUID must be a non-negative numeric user ID." >&2
        exit 64
        ;;
esac
case "$PGID" in
    *[!0-9]*)
        echo "PGID must be a non-negative numeric group ID." >&2
        exit 64
        ;;
esac

runtime_home="/tmp/discvault-home-${PUID}-${PGID}"
mkdir -p "$runtime_home"
chown "$PUID:$PGID" "$runtime_home"
chmod 700 "$runtime_home"
export HOME="$runtime_home"

exec setpriv --reuid "$PUID" --regid "$PGID" --clear-groups -- "$@"
