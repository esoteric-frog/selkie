#!/bin/sh
# Double-click on a Mac (or run on Linux). First run installs everything.
cd "$(dirname "$0")" || exit 1
HERE=$(pwd -P)
if [ ! -x .venv/bin/python ] || [ "$(cat .venv/.installed 2>/dev/null)" != "$HERE" ]; then
  PY=$(command -v python3.13 || command -v python3.12 || command -v python3.11 || command -v python3)
  "$PY" -c 'import sys; sys.exit(sys.version_info < (3, 11))' || { echo "Install Python 3.11 or newer from https://python.org first."; exit 1; }
  "$PY" -m venv --clear .venv && .venv/bin/pip install -q -e . && .venv/bin/python -m playwright install chromium && echo "$HERE" > .venv/.installed || exit 1
fi
exec .venv/bin/selkie
