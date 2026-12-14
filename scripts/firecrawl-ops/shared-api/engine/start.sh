#!/bin/sh
set -eu
FIRECRAWL_LOCAL_TOKEN=$(cat "${CREDENTIALS_DIRECTORY:?}/engine")
test "${#FIRECRAWL_LOCAL_TOKEN}" = 64
export FIRECRAWL_LOCAL_TOKEN FIRECRAWL_CLOUD=off
unset FIRECRAWL_LOCAL_ALLOW_PRIVATE
exec /opt/aa-firecrawl/current/firecrawl-local serve --host 127.0.0.1 --port 35303 --browser never
