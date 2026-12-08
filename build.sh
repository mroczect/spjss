#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

uv sync --extra dev

rm -rf build dist

uv run pyinstaller spjss.spec --clean --noconfirm

if command -v iscc >/dev/null 2>&1; then
  mkdir -p installer_out
  iscc installer.iss
  echo "done: installer_out/spjss-setup-vdb47e5bdff5cfb4e28f551e2d5d2408337c71853-dev.exe"
elif command -v wine >/dev/null 2>&1; then
  mkdir -p installer_out
  wine "C:\\Program Files (x86)\\Inno Setup 6\\ISCC.exe" installer.iss
  echo "done: installer_out/spjss-setup-vdb47e5bdff5cfb4e28f551e2d5d2408337c71853-dev.exe"
else
  echo "done: dist/spjss (installer skipped — iscc/wine not found)"
fi
