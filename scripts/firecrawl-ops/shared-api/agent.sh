#!/bin/sh
# Keep the credential outside agent configuration and command arguments.
set -eu
case "${1:-}" in codex|claude) ;; *) echo 'Expected codex or claude' >&2; exit 2;; esac
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
SHARED_URL=$(cat "$here/endpoint")
SHARED_TOKEN=$(cat "$here/$1")
export SHARED_URL SHARED_TOKEN
exec node "$here/mcp.mjs"
