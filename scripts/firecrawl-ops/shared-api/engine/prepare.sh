#!/bin/sh
# Build from a clean archive of the reviewed upstream revision. No service configuration is copied.
set -eu
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
out=${1:?Pass a new absolute build directory}
case "$out" in /*) ;; *) exit 2;; esac
mkdir -m 700 "$out"
git -C "$here/../../../.." archive e60c2bec873eb567acf6e2c9b52af5d41ef7699a apps/local apps/api/native > "$out/source.tar"
tar -xf "$out/source.tar" -C "$out"
rm "$out/source.tar"
cd "$out"
git apply --no-index "$here/approved-hosts.patch"
git apply --no-index "$here/guard-tests.patch"
git apply --no-index "$here/map-robots.patch"
