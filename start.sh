#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
PYTHON="${PYTHON:-python3}"
if ! command -v "$PYTHON" >/dev/null 2>&1
then
  echo "Python 3.10+ is required. Install python3 and python3-venv, then try again."
  exit 1
fi
if ! "$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'
then
  echo "Python 3.10 or newer is required. Set PYTHON to a supported interpreter and try again."
  exit 1
fi
if [ ! -d .venv ]
then
  "$PYTHON" -m venv .venv
fi
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
exec python app.py
