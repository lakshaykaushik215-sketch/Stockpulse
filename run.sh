#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
command -v python3 >/dev/null || { echo "Python 3 is not installed."; exit 1; }
[ -x .venv/bin/python ] || python3 -m venv .venv
if [ ! -f .venv/installed.ok ]; then
  .venv/bin/pip install -r requirements.txt && touch .venv/installed.ok
fi
[ -f .env ] || cp .env.example .env
if [ "$1" = "check" ]; then exec .venv/bin/python check.py; fi
exec .venv/bin/python main.py "$@"
