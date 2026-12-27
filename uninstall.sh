#!/usr/bin/env bash
# Removes the app, launcher, menu entry and icon.
# Keeps ~/.config/git-1-click (project list + allowlist) unless --purge.
set -euo pipefail

DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"

rm -rf "$DATA_HOME/git-1-click"
rm -f "$HOME/.local/bin/git-1-click"
rm -f "$DATA_HOME/applications/git-1-click.desktop"
rm -f "$DATA_HOME/icons/hicolor/scalable/apps/git-1-click.svg"

if [ "${1:-}" = "--purge" ]; then
    rm -rf "$HOME/.config/git-1-click"
    echo "Đã gỡ Git 1 Click và xóa luôn danh sách project đã lưu."
else
    echo "Đã gỡ Git 1 Click. Danh sách project vẫn giữ ở ~/.config/git-1-click"
    echo "Muốn xóa cả danh sách: ./uninstall.sh --purge"
fi
