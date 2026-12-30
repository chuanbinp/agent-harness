#!/bin/sh
set -eu

cd "$(dirname "$0")"
uv tool install .

if command -v code >/dev/null 2>&1; then
  uv run --no-project browser/vscode/install.py
else
  echo "VS Code bridge skipped: 'code' is not on PATH."
fi
