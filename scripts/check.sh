#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

VENV_BIN="${VIRTUAL_ENV:+$VIRTUAL_ENV/bin}"
VENV_BIN="${VENV_BIN:-.venv/bin}"

"$VENV_BIN/ruff" format --check .
"$VENV_BIN/ruff" check .
"$VENV_BIN/mypy"
"$VENV_BIN/pytest" -q
