#!/usr/bin/env bash
# =============================================================================
# Local development runner.
#
#   ./scripts/dev.sh          # create venv if needed, then run with reload
#   ./scripts/dev.sh test     # run the test suite
# =============================================================================
set -euo pipefail

cd "$(dirname "$0")/.."

PYTHON="${PYTHON:-python3}"
VENV="${VENV:-.venv}"

if [[ ! -d "$VENV" ]]; then
  echo "==> creating virtualenv in $VENV"
  "$PYTHON" -m venv "$VENV"
fi

# shellcheck disable=SC1091
source "$VENV/bin/activate"

if [[ ! -f "$VENV/.deps-installed" ]]; then
  echo "==> installing dependencies"
  python -m pip install --upgrade pip >/dev/null
  python -m pip install -r requirements-dev.txt
  touch "$VENV/.deps-installed"
fi

if [[ ! -f .env ]]; then
  echo "==> no .env found, copying .env.example (CHANGE THE SECRETS)"
  cp .env.example .env
fi

if [[ "${1:-}" == "test" ]]; then
  exec python -m pytest -q
fi

if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "!! ffmpeg is not installed - capture will fail. Install it first."
fi

export UVICORN_RELOAD=1
exec python -m uvicorn app.main:app --host "${HOST:-0.0.0.0}" --port "${PORT:-8000}" --reload
