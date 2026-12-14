#!/bin/sh
# Read-only. Resolve the checkout even when Finder starts us in the home directory.
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit 1
exec python3 "$here/cre_collector/reporting/fleet_watch.py" "$@"
