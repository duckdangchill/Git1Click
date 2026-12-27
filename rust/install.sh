#!/bin/sh
# Cài Git 1 Click (Tauri) cho user hiện tại, không cần sudo, không cần terminal sau khi cài.
set -eu
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
BIN_DIR="$HOME/.local/bin"
ICON_DIR="$HOME/.local/share/icons/hicolor/scalable/apps"
APP_DIR="$HOME/.local/share/applications"
mkdir -p "$BIN_DIR" "$ICON_DIR" "$APP_DIR"
install -m 755 "$DIR/git-1-click" "$BIN_DIR/git-1-click"
[ -f "$DIR/icon.svg" ] && install -m 644 "$DIR/icon.svg" "$ICON_DIR/git-1-click.svg"
cat > "$APP_DIR/git-1-click.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Git 1 Click
Comment=Lưu và đẩy code lên GitHub trong một click
Exec="$BIN_DIR/git-1-click"
Icon=git-1-click
Terminal=false
Categories=Development;
EOF
chmod 644 "$APP_DIR/git-1-click.desktop"
echo "Đã cài Git 1 Click. Mở từ menu ứng dụng hoặc chạy: $BIN_DIR/git-1-click"
command -v git >/dev/null 2>&1 || echo "Lưu ý: máy chưa có Git, hãy cài Git trước khi dùng."
command -v gh >/dev/null 2>&1 || echo "Lưu ý: máy chưa có GitHub CLI (gh), tính năng đăng nhập/tạo repo cần gh."
