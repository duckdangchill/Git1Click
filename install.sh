#!/usr/bin/env bash
# Git 1 Click installer.  Everything lands under the user's home:
#   ~/.local/share/git-1-click/app   source
#   ~/.local/share/git-1-click/venv  PySide6
#   ~/.local/bin/git-1-click         launcher
#   ~/.local/share/applications      menu entry
# No sudo, no system changes.
set -euo pipefail

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
APP_HOME="$DATA_HOME/git-1-click"
APP_DIR="$APP_HOME/app"
VENV_DIR="$APP_HOME/venv"
BIN_DIR="$HOME/.local/bin"
DESKTOP_DIR="$DATA_HOME/applications"
ICON_DIR="$DATA_HOME/icons/hicolor/scalable/apps"

fail() {
    echo "Không cài được: $1" >&2
    exit 1
}

# Auto-install Git/gh with the system package manager when missing.
# This may ask for the sudo password once; the app itself needs no commands.
install_pkg() {
    if command -v apt-get >/dev/null 2>&1; then
        sudo apt-get update -qq && sudo apt-get install -y "$@"
    elif command -v dnf >/dev/null 2>&1; then
        sudo dnf install -y "$@"
    elif command -v pacman >/dev/null 2>&1; then
        sudo pacman -Sy --noconfirm "$@"
    else
        return 1
    fi
}
command -v python3 >/dev/null 2>&1 || install_pkg python3 python3-venv \
    || fail "máy chưa có python3 và không tự cài được."
command -v git >/dev/null 2>&1 || install_pkg git \
    || fail "máy chưa có Git và không tự cài được."
if ! command -v gh >/dev/null 2>&1; then
    install_pkg gh || echo "Lưu ý: chưa cài được GitHub CLI (gh); nút Đăng nhập/tạo repo cần gh."
fi

mkdir -p "$APP_DIR" "$BIN_DIR" "$DESKTOP_DIR" "$ICON_DIR"

for file in qt_app.py app_config.py git_core.py github_ops.py gui_logic.py \
            safety.py run.py; do
    cp "$SOURCE_DIR/$file" "$APP_DIR/$file"
done

if [ ! -x "$VENV_DIR/bin/python" ]; then
    python3 -m venv "$VENV_DIR" \
        || fail "không tạo được môi trường Python riêng. Cài bằng: sudo apt install python3-venv"
fi
"$VENV_DIR/bin/python" -m pip install --quiet --upgrade pip
"$VENV_DIR/bin/python" -m pip install --quiet "PySide6>=6.6,<7" \
    || fail "không cài được PySide6, kiểm tra mạng rồi chạy lại install.sh"
"$VENV_DIR/bin/python" -c 'import PySide6' \
    || fail "cài xong nhưng PySide6 không nạp được."

cat > "$BIN_DIR/git-1-click" <<EOF
#!/usr/bin/env bash
exec "$VENV_DIR/bin/python" "$APP_DIR/run.py" "\$@"
EOF
chmod +x "$BIN_DIR/git-1-click"

if [ -f "$SOURCE_DIR/icon.svg" ]; then
    cp "$SOURCE_DIR/icon.svg" "$ICON_DIR/git-1-click.svg"
fi

cat > "$DESKTOP_DIR/git-1-click.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Git 1 Click
Comment=Lưu và đẩy code lên GitHub trong một click
Exec="$BIN_DIR/git-1-click"
Icon=git-1-click
Terminal=false
Categories=Development;
StartupWMClass=Git 1 Click
EOF
chmod +x "$DESKTOP_DIR/git-1-click.desktop"

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true
fi

echo "Đã cài Git 1 Click."
echo "Mở từ menu ứng dụng, hoặc chạy: git-1-click"
case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *) echo "Lưu ý: $BIN_DIR chưa nằm trong PATH, hãy mở từ menu ứng dụng." ;;
esac
