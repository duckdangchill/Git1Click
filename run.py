"""Launcher guard: a graphical start hides stderr, so a missing
dependency must become a visible dialog plus a log file, never a silent
exit.  Optional pieces (Pillow, the icon) degrade instead of killing the
app.
"""

from __future__ import annotations

import os
import shutil
import sys
import traceback
from datetime import datetime
from pathlib import Path


def log_path() -> Path:
    base = Path(
        os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    )
    return base / "git-1-click" / "git-1-click.log"


def write_log(message: str) -> Path:
    path = log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"[{datetime.now().isoformat(timespec='seconds')}] ")
            handle.write(message.rstrip() + "\n")
    except OSError:
        pass
    return path


def show_error(message: str) -> None:
    path = write_log(message)
    full = f"{message}\n\nChi tiết đã ghi vào:\n{path}"
    print(full, file=sys.stderr)
    try:
        import tkinter
        from tkinter import messagebox

        root = tkinter.Tk()
        root.withdraw()
        messagebox.showerror("Git 1 Click không mở được", full)
        root.destroy()
    except Exception:
        pass


def main() -> int:
    here = Path(__file__).resolve().parent
    if str(here) not in sys.path:
        sys.path.insert(0, str(here))

    problems: list[str] = []
    if shutil.which("git") is None:
        problems.append(
            "Máy chưa có Git. Cài bằng: sudo apt install git "
            "(hoặc trình quản lý gói của bản phân phối)."
        )
    try:
        import PySide6  # noqa: F401
    except ImportError:
        problems.append(
            "Thiếu thư viện giao diện PySide6. Hãy chạy lại "
            "install.sh (Linux) hoặc install.bat (Windows) trong gói "
            "Git 1 Click."
        )
    if problems:
        show_error("\n\n".join(problems))
        return 1

    try:
        import qt_app

        return qt_app.main()
    except Exception:
        show_error(
            "Git 1 Click gặp lỗi khi mở:\n\n" + traceback.format_exc()
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
