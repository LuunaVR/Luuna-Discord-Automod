#!/bin/sh
# Starts the version named in state/current. Used by the systemd service.
# The pointer is switched atomically by the updater, so this always sees a whole version.
set -eu
root="$(cd "$(dirname "$0")/.." && pwd)"
version="$(cat "$root/state/current")"
case "$version" in
    ""|*[!0-9.]*) echo "state/current does not hold a valid version" >&2; exit 78 ;;
esac
export PYTHONPATH="$root/releases/$version/src"
export AUTOMOD_DATA_DIR="$root/data"
exec "$root/venvs/$version/bin/python" -m automod
