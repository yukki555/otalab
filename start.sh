#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
if [[ -f .venv/bin/activate ]]; then
  source .venv/bin/activate
fi
export PYTHONDONTWRITEBYTECODE=1
export TMPDIR="$PWD"
exec python3 server.py "$@"
