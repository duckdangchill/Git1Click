#!/usr/bin/env bash
# Build the double-click Linux package: one executable, no terminal,
# no Python needed on the user's machine. Git/gh still required for
# GitHub features; install.sh sets those up.
set -euo pipefail
cd "$(dirname "$0")"
python3 -m pip install --quiet pyinstaller "PySide6>=6.6,<7"
python3 -m PyInstaller --onefile --windowed --name git-1-click qt_app.py
echo "Xong: dist/git-1-click (bấm đúp là chạy)"
