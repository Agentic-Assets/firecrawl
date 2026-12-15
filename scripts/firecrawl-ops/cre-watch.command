#!/bin/sh
# Read-only. Resolve the checkout even when Finder starts us in the home directory.
if [ "${1:-}" = --cloud ]; then
    [ "$#" -eq 1 ] || { echo "usage: $0 --cloud" >&2; exit 2; }
    # Follow the production unit, even after a new runtime checkout is installed.
    trap 'exit 0' INT TERM
    while :; do
        ssh -t -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=30 -o ServerAliveCountMax=3 cre-ovh '
            dir=$(systemctl show -p WorkingDirectory --value cre-series-daily.service) || exit 1
            case "$dir" in /srv/cre/*/scripts/firecrawl-ops/cre_collector) ;; *) echo "Missing CRE service directory" >&2; exit 1 ;; esac
            viewer="$dir/cre_series_status.py"
            if ! sudo -nHu cre test -r "$dir/reporting/series_board.py"; then
                viewer=/opt/cre-watch/scripts/firecrawl-ops/cre_collector/cre_series_status.py
            fi
            exec sudo -nHu cre python3 -B "$viewer" --board --board-root "$dir/out/checkpoint-series"
        '
        rc=$?
        [ "$rc" -eq 255 ] || exit "$rc"
        echo "SSH unavailable. Retrying in 15s. Press Ctrl+C to stop." >&2
        sleep 15
    done
fi
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit 1
exec python3 "$here/cre_collector/reporting/fleet_watch.py" "$@"
