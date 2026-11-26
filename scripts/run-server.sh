#!/bin/sh
set -eu
base=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec "${BLOCKPILOT_PYTHON:-python3}" "$base/run-server.py" "$@"
