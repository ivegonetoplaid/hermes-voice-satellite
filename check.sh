#!/bin/sh
set -eu
cd "$(dirname "$0")"
exec test-bed/quick --base "${BASE:-origin/main}"
