#!/usr/bin/env bash
# Canonical test gate for LocalReach.
#
# Every automated decision (autopilot merge, deploy) trusts this script and
# nothing else. Keep it boring and make it always run the same way.
#
# Why the PYTHONPATH unset: interactive Hermes/automation shells export
# PYTHONPATH pointing at a *different* interpreter's site-packages. Left set,
# it shadows the project venv and imports an incompatible pydantic_core, which
# looks like "the suite is broken" when it is really the shell.
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT=$PWD
VENV=${LOCALREACH_VENV:-.venv-ci}
PY=$VENV/bin/python

if [ ! -x "$PY" ]; then
  echo "test: creating $VENV with python3.12" >&2
  python3.12 -m venv "$VENV"
  env -u PYTHONPATH -u PYTHONHOME "$PY" -m pip install -q --upgrade pip
  env -u PYTHONPATH -u PYTHONHOME "$PY" -m pip install -q -r requirements.txt
fi

unset PYTHONPATH PYTHONHOME
exec "$PY" -m pytest -q "$@"
