#!/usr/bin/env python3
"""Git 1 Click — PySide6 slate GUI, one build for Windows and Linux.

Same tested core as before; only the presentation layer changed, because
CustomTkinter (Tk over XWayland) fought GNOME/Wayland and looked dated.
Every write still goes through GitCore/GitHubOps with the fingerprint of
the preview on screen.
"""

from __future__ import annotations

import os
import sys
import threading
import time
import webbrowser
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

import app_config
import gui_logic
from git_core import GitCore, OperationResult, RepoStatus, sanitize
from github_ops import GitHubOps
from safety import Finding

BG = "#0f172a"
PANEL = "#1e293b"
PANEL_SOFT = "#16213a"
CARD = "#1e293b"
CARD_SELECTED = "#273549"
BORDER = "#334155"
TEXT = "#e2e8f0"
MUTED = "#94a3b8"
FAINT = "#64748b"
ACCENT = "#475569"
ACCENT_HOVER = "#5b6b82"
DANGER_BG = "#3b1113"
DANGER_TEXT = "#fca5a5"
WARN_BG = "#3a2a10"
WARN_TEXT = "#fcd34d"

BADGE_COLORS = {
    "Sạch": ("#1f2d3d", "#a5c4d4"),
    "Có file sửa": (WARN_BG, WARN_TEXT),
    "Chưa đẩy lên": ("#1e2a4a", "#93c5fd"),
    "Chưa có Git": ("#2a2138", "#c4b5fd"),
    "Chưa gắn GitHub": ("#2a2138", "#c4b5fd"),
    "Cần xử lý": (DANGER_BG, DANGER_TEXT),
}

STATUS_LABELS = {
    "new": "Mới",
    "untracked": "Mới",
    "modified": "Sửa",
    "deleted": "Xóa",
    "renamed": "Đổi tên",
    "unmerged": "Conflict",
}

QSS = f"""
QMainWindow, QDialog {{ background: {BG}; }}
QWidget {{ color: {TEXT}; font-size: 14px; }}
QLabel#muted {{ color: {MUTED}; }}
QLabel#title {{ font-size: 24px; font-weight: 700; }}
QLabel#appTitle {{ font-size: 22px; font-weight: 700; }}
QLabel#meta {{ color: {MUTED}; font-family: "DejaVu Sans Mono", monospace; font-size: 12px; }}
QLineEdit, QPlainTextEdit {{
    background: {PANEL_SOFT}; border: 1px solid {BORDER};
    border-radius: 9px; padding: 8px 10px; selection-background-color: {ACCENT};
}}
QPushButton {{
    background: {PANEL_SOFT}; border: 1px solid {BORDER};
    border-radius: 9px; padding: 9px 14px;
}}
QPushButton:hover {{ background: {BORDER}; }}
QPushButton:disabled {{ color: {FAINT}; background: {PANEL_SOFT}; }}
QPushButton#primary {{
    background: {ACCENT}; font-size: 15px; font-weight: 700; padding: 13px;
}}
QPushButton#primary:hover {{ background: {ACCENT_HOVER}; }}
QPushButton#primary:disabled {{ background: {PANEL_SOFT}; color: {FAINT}; }}
QFrame#panel {{ background: {PANEL}; border: 1px solid {BORDER}; border-radius: 12px; }}
QFrame#card {{ background: {CARD}; border: 1px solid {BORDER}; border-radius: 10px; }}
QFrame#card[selected="true"] {{ background: {CARD_SELECTED}; border-color: {FAINT}; }}
QListWidget {{ background: transparent; border: none; outline: none; }}
QListWidget::item {{ background: transparent; padding: 2px; }}
QListWidget::item:selected {{ background: transparent; }}
QScrollArea {{ background: transparent; border: none; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {BORDER}; border-radius: 5px; min-height: 30px; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QProgressBar {{
    background: {PANEL_SOFT}; border: 1px solid {BORDER};
    border-radius: 6px; height: 10px; text-align: center;
}}
QProgressBar::chunk {{ background: #7aa2f7; border-radius: 6px; }}
QCheckBox, QRadioButton {{ spacing: 8px; }}
"""


def short_path(path: str) -> str:
    home = str(Path.home())
    if path.startswith(home):
        return "~" + path[len(home):]
    return path


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def ask(parent, title: str, body: str, choices: list[str],
        danger: bool = False) -> str:
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    dialog.setModal(True)
    dialog.setMinimumWidth(520)
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(22, 18, 22, 18)
    layout.setSpacing(12)
    heading = QLabel(title)
    heading.setStyleSheet(
        f"font-size: 17px; font-weight: 700;"
        f"color: {DANGER_TEXT if danger else TEXT};"
    )
    layout.addWidget(heading)
    text = QLabel(body)
    text.setWordWrap(True)
    layout.addWidget(text)
    row = QHBoxLayout()
    row.addStretch(1)
    result = {"choice": choices[0]}
    for index, choice in enumerate(choices):
        button = QPushButton(choice)
        if index == len(choices) - 1 and len(choices) > 1:
            button.setObjectName("primary")
        button.clicked.connect(
            lambda _checked=False, c=choice: (
                result.__setitem__("choice", c), dialog.accept()
            )
        )
        row.addWidget(button)
    layout.addLayout(row)
    dialog.exec()
    return result["choice"]


class GithubDialog(QDialog):
    """Create/attach GitHub repo dialog.  Private is the default."""

    def __init__(self, parent, *, mode: str, default_name: str, body: str):
        super().__init__(parent)
        self.mode = mode
        self.result: dict | None = None
        self.setWindowTitle(
            "Đưa project này lên GitHub" if mode == "init"
            else "Gắn GitHub & Đẩy lên"
        )
        self.setModal(True)
        self.setMinimumWidth(600)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(12)
        heading = QLabel(self.windowTitle())
        heading.setStyleSheet("font-size: 18px; font-weight: 700;")
        layout.addWidget(heading)
        text = QLabel(body)
        text.setWordWrap(True)
        text.setObjectName("muted")
        layout.addWidget(text)

        self.choice_create = QRadioButton("Tạo repo GitHub mới")
        self.choice_attach = QRadioButton("Gắn repo GitHub đã có")
        self.choice_create.setChecked(True)
        if mode == "no_origin":
            row = QHBoxLayout()
            row.addWidget(self.choice_create)
            row.addWidget(self.choice_attach)
            row.addStretch(1)
            layout.addLayout(row)
            self.choice_create.toggled.connect(self._sync_fields)

        layout.addWidget(QLabel("Tên repo GitHub"))
        self.name_entry = QLineEdit(default_name)
        layout.addWidget(self.name_entry)
        self.private_check = QCheckBox("Private (chỉ mình ông thấy)")
        self.private_check.setChecked(True)
        layout.addWidget(self.private_check)
        self.url_label = QLabel("Link repo GitHub đã có")
        self.url_entry = QLineEdit()
        self.url_entry.setPlaceholderText("https://github.com/ten/repo")
        layout.addWidget(self.url_label)
        layout.addWidget(self.url_entry)

        row = QHBoxLayout()
        row.addStretch(1)
        cancel = QPushButton("Hủy")
        cancel.clicked.connect(self.reject)
        submit = QPushButton("Thực hiện")
        submit.setObjectName("primary")
        submit.clicked.connect(self._submit)
        row.addWidget(cancel)
        row.addWidget(submit)
        layout.addLayout(row)
        self._sync_fields()

    def _sync_fields(self) -> None:
        attach = self.mode == "no_origin" and self.choice_attach.isChecked()
        self.url_label.setVisible(attach)
        self.url_entry.setVisible(attach)
        self.name_entry.setEnabled(not attach)
        self.private_check.setEnabled(not attach)

    def _submit(self) -> None:
        self.result = {
            "choice": "attach" if (
                self.mode == "no_origin" and self.choice_attach.isChecked()
            ) else "create",
            "name": self.name_entry.text().strip(),
            "private": self.private_check.isChecked(),
            "url": self.url_entry.text().strip(),
        }
        self.accept()


class Bridge(QObject):
    refreshed = Signal(object, object, object)
    result = Signal(object, object)
    progress = Signal(str)
    log = Signal(str)
    preview_ready = Signal(object, object)
    login_code = Signal(str)
    login_done = Signal(object)
    accounts_ready = Signal(object, object)
    identity_ready = Signal(object, object, str)
    repos_ready = Signal(object, str)


class GitOneClickWindow(QMainWindow):
    def __init__(self, core: GitCore | None = None):
        super().__init__()
        self.setWindowTitle("Git 1 Click")
        self.resize(1180, 760)
        self.setMinimumSize(980, 640)
        self.core = core or app_config.make_core()
        self.github = GitHubOps(self.core)
        self.projects: list[str] = app_config.load_projects()
        wanted = os.environ.get("GIT_1_CLICK_SELECT", "")
        self.selected: str | None = next(
            (p for p in self.projects if wanted and wanted in p),
            self.projects[0] if self.projects else None,
        )
        self.statuses: dict[str, RepoStatus] = {}
        self.findings: list[Finding] = []
        self.scanned: dict[str, tuple[str, list[Finding]]] = {}
        self.displayed_fingerprint: str | None = None
        self.commit_drafts: dict[str, str] = {}
        self.running_repo: str | None = None
        self.close_after_finish = False
        self._refreshing = False
        self._refresh_pending = False
        self._last_refresh_at = 0.0
        self._ready_written = False
        self._previewing = False
        self._login_token = None
        self._cards_signature: tuple | None = None
        self._detail_signature: tuple | None = None

        self.bridge = Bridge()
        self.bridge.refreshed.connect(self._on_refreshed)
        self.bridge.result.connect(self._on_result)
        self.bridge.progress.connect(lambda line: self._log(sanitize(line)))
        self.bridge.log.connect(self._log)
        self.bridge.preview_ready.connect(self._on_preview_ready)
        self.bridge.accounts_ready.connect(self._on_accounts_ready)
        self.bridge.identity_ready.connect(self._on_identity_ready)
        self._refresh_accounts()

        self._build_ui()
        self.refresh_all()

    # ------------------------------------------------------------------- UI
    def _build_ui(self) -> None:
        root = QWidget()
        layout = QHBoxLayout(root)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(18)

        left = QVBoxLayout()
        left.setSpacing(10)
        title = QLabel("Git 1 Click")
        title.setObjectName("appTitle")
        left.addWidget(title)
        subtitle = QLabel("Lưu và đẩy code lên GitHub trong một click")
        subtitle.setObjectName("muted")
        left.addWidget(subtitle)
        self.account_label = QLabel("GitHub: đang kiểm tra…")
        self.account_label.setObjectName("muted")
        left.addWidget(self.account_label)
        account_row = QHBoxLayout()
        self.login_button = QPushButton("Đăng nhập GitHub")
        self.login_button.clicked.connect(self._on_login)
        self.switch_button = QPushButton("Đổi tài khoản")
        self.switch_button.clicked.connect(self._on_switch_account)
        self.logout_button = QPushButton("Đăng xuất")
        self.logout_button.clicked.connect(self._on_logout)
        for button in (self.login_button, self.switch_button,
                       self.logout_button):
            account_row.addWidget(button)
        left.addLayout(account_row)
        self.search_entry = QLineEdit()
        self.search_entry.setPlaceholderText("Tìm project…")
        self.search_entry.textChanged.connect(
            lambda _text: self._render_cards(force=True)
        )
        left.addWidget(self.search_entry)
        self.cards_list = QListWidget()
        self.cards_list.setVerticalScrollMode(
            QListWidget.ScrollMode.ScrollPerPixel
        )
        self.cards_list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        left.addWidget(self.cards_list, 1)
        add_button = QPushButton("Thêm project")
        add_button.setObjectName("primary")
        add_button.clicked.connect(self._add_project)
        left.addWidget(add_button)
        self.clone_button = QPushButton("Tải repo từ GitHub")
        self.clone_button.clicked.connect(self._on_clone)
        left.addWidget(self.clone_button)
        layout.addLayout(left, 0)
        self.cards_list.setFixedWidth(320)

        right = QVBoxLayout()
        right.setSpacing(10)
        header = QHBoxLayout()
        self.title_label = QLabel("Chưa chọn project")
        self.title_label.setObjectName("title")
        header.addWidget(self.title_label, 1)
        self.badge_label = QLabel("")
        self.badge_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header.addWidget(self.badge_label)
        right.addLayout(header)
        self.meta_label = QLabel("")
        self.meta_label.setObjectName("meta")
        right.addWidget(self.meta_label)
        self.summary_label = QLabel("")
        right.addWidget(self.summary_label)

        self.preview_scroll = QScrollArea()
        self.preview_scroll.setWidgetResizable(True)
        self.preview_panel = QFrame()
        self.preview_panel.setObjectName("panel")
        self.preview_layout = QVBoxLayout(self.preview_panel)
        self.preview_layout.setContentsMargins(14, 10, 14, 10)
        self.preview_layout.setSpacing(6)
        self.preview_scroll.setWidget(self.preview_panel)
        right.addWidget(self.preview_scroll, 3)

        self.commit_entry = QLineEdit()
        self.commit_entry.setPlaceholderText("Nội dung commit")
        self.commit_entry.textChanged.connect(self._on_commit_typed)
        right.addWidget(self.commit_entry)

        self.primary_button = QPushButton("Lưu & Đẩy lên GitHub")
        self.primary_button.setObjectName("primary")
        self.primary_button.clicked.connect(self._on_primary)
        right.addWidget(self.primary_button)

        row = QHBoxLayout()
        self.pull_button = QPushButton("Kéo bản mới về")
        self.pull_button.clicked.connect(self._on_pull)
        self.history_button = QPushButton("Lịch sử")
        self.history_button.clicked.connect(self._on_history)
        self.github_button = QPushButton("Mở GitHub")
        self.github_button.clicked.connect(self._on_open_github)
        self.refresh_button = QPushButton("Làm mới")
        self.refresh_button.clicked.connect(self.refresh_all)
        self.remove_button = QPushButton("Gỡ thẻ")
        self.remove_button.clicked.connect(self._remove_project)
        self.merge_button = QPushButton("Gộp thử")
        self.merge_button.clicked.connect(self._on_merge_trial)
        self.lock_button = QPushButton("Gỡ index.lock")
        self.lock_button.clicked.connect(self._on_remove_lock)
        for button in (self.pull_button, self.merge_button,
                       self.history_button, self.github_button,
                       self.refresh_button, self.lock_button,
                       self.remove_button):
            row.addWidget(button)
        right.addLayout(row)

        progress_row = QHBoxLayout()
        self.progress_label = QLabel("")
        self.progress_label.setObjectName("muted")
        progress_row.addWidget(self.progress_label, 1)
        self.cancel_button = QPushButton("Hủy")
        self.cancel_button.clicked.connect(self._on_cancel)
        self.cancel_button.hide()
        progress_row.addWidget(self.cancel_button)
        right.addLayout(progress_row)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.hide()
        right.addWidget(self.progress_bar)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(300)
        right.addWidget(self.log_view, 2)
        layout.addLayout(right, 1)
        self.setCentralWidget(root)

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        from PySide6.QtCore import QEvent

        if event.type() == QEvent.Type.ActivationChange and self.isActiveWindow():
            # Files may have changed while the user was in their editor;
            # refresh on focus return, throttled so clicks don't churn.
            if time.monotonic() - self._last_refresh_at > 5:
                self.refresh_all()

    def _log(self, message: str) -> None:
        if message == "__refresh__":
            self.refresh_all()
            return
        if message == "__offer_identity__":
            self._offer_account_identity()
            return
        if message:
            self.log_view.appendPlainText(message)

    # -------------------------------------------------------------- refresh
    def refresh_all(self) -> None:
        if self._refreshing:
            self._refresh_pending = True
            return
        self._refreshing = True
        projects = list(self.projects)
        selected = self.selected

        def work() -> None:
            statuses = {}
            for path in projects:
                try:
                    statuses[path] = self.core.status(path)
                except Exception as exc:
                    self.bridge.log.emit(f"Không đọc được {path}: {exc}")
            findings: list[Finding] = []
            if selected in statuses:
                target = selected
            else:
                wanted = os.environ.get("GIT_1_CLICK_SELECT", "")
                target = next(
                    (p for p in projects if wanted and wanted in p),
                    projects[0] if projects else None,
                )
            if target and target in statuses:
                try:
                    findings = self.core.scan_all(statuses[target])
                except Exception as exc:
                    self.bridge.log.emit(f"Không quét được {target}: {exc}")
            self.bridge.refreshed.emit(statuses, findings, target)

        threading.Thread(target=work, daemon=True).start()

    def _on_refreshed(self, statuses, findings, target) -> None:
        self._refreshing = False
        self._last_refresh_at = time.monotonic()
        self.statuses = statuses
        if target and target in statuses:
            self.scanned[target] = (statuses[target].fingerprint, findings)
        if self.selected not in self.projects:
            wanted = os.environ.get("GIT_1_CLICK_SELECT", "")
            match = next(
                (p for p in self.projects if wanted and wanted in p), None
            )
            self.selected = match or (self.projects[0] if self.projects else None)
        self.findings = gui_logic.findings_for_selected(
            self.selected, self.statuses.get(self.selected or ""), self.scanned
        )
        needs_rescan = self._refresh_pending or (
            self.selected is not None and target != self.selected
        )
        self._refresh_pending = False
        self._render_cards()
        self._render_detail()
        if not self._ready_written and not needs_rescan:
            self._ready_written = True
            ready = os.environ.get("GIT_1_CLICK_READY_FILE")
            if ready:
                Path(ready).write_text("ready\n", encoding="utf-8")
            shot = os.environ.get("GIT_1_CLICK_SCREENSHOT")
            if shot:
                from PySide6.QtCore import QTimer
                QTimer.singleShot(
                    600, lambda: self.grab().save(shot)
                )
            status = self.statuses.get(self.selected or "")
            if status is not None:
                self._log_state_summary(status)
                if os.environ.get("GIT_1_CLICK_OPEN_DIALOG") == "init":
                    from PySide6.QtCore import QTimer
                    QTimer.singleShot(300, self._on_primary)
                elif os.environ.get("GIT_1_CLICK_OPEN_DIALOG") == "remove":
                    from PySide6.QtCore import QTimer
                    QTimer.singleShot(300, self._remove_project)
        if needs_rescan:
            self.refresh_all()

    def _log_state_summary(self, status: RepoStatus) -> None:
        if status.issues:
            for issue in status.issues:
                self._log(issue.message)
                if issue.guidance:
                    self._log(issue.guidance)
        elif any(f.is_blocking for f in self.findings):
            self._log("Có nội dung bị chặn an toàn, xem danh sách phía trên.")
        elif status.unpushed_commits and not status.changed:
            self._log(
                f"Đã lưu trên máy, chưa lên GitHub: "
                f"{status.unpushed_commits} commit đang chờ đẩy."
            )
        elif status.changed:
            self._log(f"Có {len(status.changed)} file thay đổi chờ lưu và đẩy.")
        elif status.is_git:
            self._log("Đã đồng bộ, không có gì để đẩy.")

    # ---------------------------------------------------------------- cards
    def _render_cards(self, force: bool = False) -> None:
        query = self.search_entry.text().strip().lower()
        signature = (
            query, self.selected,
            tuple(
                (
                    path,
                    gui_logic.badge_for(
                        self.statuses[path],
                        self.scanned.get(path, (None, []))[1],
                        self.scanned.get(path, (None, []))[0],
                    ) if path in self.statuses else "Đang đọc…",
                    self.statuses[path].branch if path in self.statuses else None,
                )
                for path in self.projects
            ),
        )
        if not force and signature == self._cards_signature:
            return
        self._cards_signature = signature
        self.cards_list.clear()
        visible = [
            p for p in self.projects
            if not query or query in Path(p).name.lower() or query in p.lower()
        ]
        if not visible:
            label = QLabel(
                "Không có project khớp tìm kiếm." if query
                else "Chưa có project nào.\nBấm Thêm project để bắt đầu."
            )
            label.setObjectName("muted")
            item = QListWidgetItem()
            item.setSizeHint(label.sizeHint())
            self.cards_list.addItem(item)
            self.cards_list.setItemWidget(item, label)
            return
        for path in visible:
            status = self.statuses.get(path)
            if status:
                scanned_fp, scanned_findings = self.scanned.get(path, (None, []))
                badge = gui_logic.badge_for(status, scanned_findings, scanned_fp)
            else:
                badge = "Đang đọc…"
            bg, fg = BADGE_COLORS.get(badge, (PANEL, MUTED))
            card = QFrame()
            card.setObjectName("card")
            card.setProperty("selected", "true" if path == self.selected else "false")
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(14, 10, 14, 10)
            card_layout.setSpacing(2)
            top = QHBoxLayout()
            name = QLabel(Path(path).name or path)
            name.setStyleSheet("font-size: 15px; font-weight: 700;")
            top.addWidget(name, 1)
            pill = QLabel(badge)
            pill.setStyleSheet(
                f"background: {bg}; color: {fg}; border-radius: 8px;"
                "padding: 2px 8px; font-size: 11px; font-weight: 700;"
            )
            top.addWidget(pill)
            card_layout.addLayout(top)
            branch = status.branch if status and status.branch else "—"
            meta = QLabel(f"{branch}  ·  {short_path(path)}")
            meta.setObjectName("meta")
            meta.setWordWrap(True)
            card_layout.addWidget(meta)
            item = QListWidgetItem()
            hint = card.sizeHint()
            hint.setWidth(304)
            item.setSizeHint(hint)
            card.setFixedWidth(304)
            item.setData(Qt.ItemDataRole.UserRole, path)
            self.cards_list.addItem(item)
            self.cards_list.setItemWidget(item, card)
            card.mousePressEvent = (
                lambda _event, p=path: self._select(p)
            )

    def _select(self, path: str) -> None:
        if path == self.selected:
            return
        self.selected = path
        self.findings = gui_logic.findings_for_selected(
            path, self.statuses.get(path), self.scanned
        )
        self._render_cards()
        self._render_detail()
        self.refresh_all()

    # --------------------------------------------------------------- detail
    def _clear_layout(self, layout) -> None:
        while layout.count():
            child = layout.takeAt(0)
            widget = child.widget()
            if widget is not None:
                widget.deleteLater()
            elif child.layout() is not None:
                self._clear_layout(child.layout())

    def _preview_row(self, label: str, text: str, color: str,
                     detail: str | None = None,
                     action: tuple[str, object] | None = None) -> None:
        row = QHBoxLayout()
        row.setSpacing(12)
        tag = QLabel(label)
        tag.setFixedWidth(86)
        tag.setStyleSheet(f"color: {color}; font-weight: 700; font-size: 12px;")
        row.addWidget(tag)
        body = QVBoxLayout()
        body.setSpacing(1)
        main = QLabel(text)
        main.setWordWrap(True)
        main.setStyleSheet(
            f"font-family: 'DejaVu Sans Mono', monospace; font-size: 12px;"
        )
        body.addWidget(main)
        if detail:
            sub = QLabel(detail)
            sub.setWordWrap(True)
            sub.setObjectName("muted")
            body.addWidget(sub)
        row.addLayout(body, 1)
        if action is not None:
            button = QPushButton(action[0])
            button.setEnabled(self.running_repo is None)
            button.clicked.connect(action[1])
            row.addWidget(button)
        self.preview_layout.addLayout(row)

    def _finding_action(self, finding: Finding):
        status = self.statuses.get(self.selected or "")
        if status is None or status.issues:
            return None
        if finding.tracked and finding.severity == "block":
            return ("Gỡ khỏi Git, giữ trên máy",
                    lambda _c=False, f=finding: self._untrack(f))
        if finding.can_gitignore:
            return ("Thêm vào .gitignore",
                    lambda _c=False, f=finding: self._add_to_gitignore(f))
        if finding.kind == "secret" and finding.pattern_id:
            return ("Đây là báo nhầm, bỏ qua chỗ này",
                    lambda _c=False, f=finding: self._ignore_finding(f))
        return None

    def _render_detail(self) -> None:
        status = self.statuses.get(self.selected or "")
        signature = (
            self.selected,
            status.fingerprint if status else None,
            status.badge if status else None,
            tuple(
                (f.kind, f.path, f.severity)
                for f in gui_logic.findings_for_selected(
                    self.selected, status, self.scanned
                )
            ),
            self.running_repo,
        )
        if signature == self._detail_signature:
            return
        self._detail_signature = signature
        self._clear_layout(self.preview_layout)
        if status is None:
            self.title_label.setText("Chưa chọn project")
            self.meta_label.setText("")
            self.summary_label.setText("")
            self.badge_label.setText("")
            self.displayed_fingerprint = None
            self._update_buttons(None)
            return

        self.displayed_fingerprint = status.fingerprint
        self.findings = gui_logic.findings_for_selected(
            self.selected, status, self.scanned
        )
        self.title_label.setText(Path(status.path).name or status.path)
        scanned_fp, scanned_findings = self.scanned.get(status.path, (None, []))
        badge = gui_logic.badge_for(status, scanned_findings, scanned_fp)
        bg, fg = BADGE_COLORS.get(badge, (PANEL, MUTED))
        self.badge_label.setText(badge)
        self.badge_label.setStyleSheet(
            f"background: {bg}; color: {fg}; border-radius: 9px;"
            "padding: 5px 12px; font-weight: 700;"
        )
        branch = status.branch or ("detached HEAD" if status.detached else "—")
        origin = sanitize(status.origin_url) if status.origin_url else "chưa có origin"
        self.meta_label.setText(
            f"{short_path(status.path)}  ·  branch {branch}  ·  {origin}"
        )

        counts = gui_logic.summary_counts(status.changed)
        total_size = sum(item.size for item in status.changed)
        parts = [
            f"{counts['new']} mới",
            f"{counts['modified']} sửa",
            f"{counts['deleted']} xóa",
        ]
        if counts["conflict"]:
            parts.append(f"{counts['conflict']} conflict")
        if counts["other"]:
            parts.append(f"{counts['other']} khác")
        summary = (
            f"{len(status.changed)} file thay đổi ({', '.join(parts)})"
            f"  ·  {human_size(total_size)}"
            f"  ·  {status.unpushed_commits} commit chưa đẩy"
        )
        if len(status.changed) > gui_logic.PREVIEW_LIMIT:
            summary += (
                f"  ·  hiện {gui_logic.PREVIEW_LIMIT} dòng đầu, "
                f"và {len(status.changed) - gui_logic.PREVIEW_LIMIT} file khác"
            )
        if status.behind:
            summary += f"  ·  GitHub hơn {status.behind} commit"
        self.summary_label.setText(summary)

        for issue in status.issues:
            self._preview_row(
                "Cần xử lý", issue.message, DANGER_TEXT, detail=issue.guidance
            )
        if status.origin_url and (
            status.origin_url.startswith("git@")
            or status.origin_url.startswith("ssh://")
        ):
            self._preview_row(
                "SSH", "Repo này đang dùng SSH, app đăng nhập bằng HTTPS.",
                WARN_TEXT,
                detail="Đẩy/kéo bằng SSH cần SSH key trên máy. Nếu lỗi "
                       "đăng nhập, hãy gắn lại repo bằng link HTTPS.",
            )
        ordered = gui_logic.ordered_findings(self.findings)
        for finding in ordered[: gui_logic.PREVIEW_LIMIT]:
            where = finding.path
            if finding.line_no:
                where += f" dòng {finding.line_no}"
            if finding.commit:
                where += f" (commit {finding.commit})"
            detail = finding.reason
            if finding.guidance:
                detail += f"\n{finding.guidance}"
            if finding.severity == "warn":
                self._preview_row(
                    "Cảnh báo", where, WARN_TEXT,
                    detail=detail,
                    action=self._finding_action(finding),
                )
            elif finding.is_blocking:
                self._preview_row(
                    "Bị chặn", where, DANGER_TEXT,
                    detail=detail,
                    action=self._finding_action(finding),
                )
        if len(ordered) > gui_logic.PREVIEW_LIMIT:
            self._preview_row(
                "Còn nữa",
                f"và {len(ordered) - gui_logic.PREVIEW_LIMIT} cảnh báo khác",
                MUTED,
            )

        blocking_paths = {f.path for f in self.findings if f.is_blocking}
        shown, remaining = gui_logic.limit_preview(status.changed, self.findings)
        for item in shown:
            label = STATUS_LABELS.get(item.status, item.status)
            bits = []
            if item.old_path:
                bits.append(f"từ {item.old_path}")
            if item.additions is not None or item.deletions is not None:
                bits.append(f"+{item.additions or 0} −{item.deletions or 0} dòng")
            if item.size:
                bits.append(human_size(item.size))
            if item.staged:
                bits.append("đã stage")
            color = DANGER_TEXT if item.path in blocking_paths else TEXT
            self._preview_row(
                label, item.path, color,
                detail="  ·  ".join(bits) or None,
            )
        if remaining:
            self._preview_row(
                "Còn nữa", f"và {remaining} file khác", MUTED,
                detail=(
                    f"Danh sách chỉ hiện {gui_logic.PREVIEW_LIMIT} dòng đầu, "
                    "file bị chặn xếp trước. Nút Đẩy vẫn tính đủ mọi file "
                    "trong danh sách xem trước."
                ),
            )
        if not status.changed and not status.issues:
            text = (
                f"{status.unpushed_commits} commit đã lưu trên máy, "
                "chưa lên GitHub."
                if status.unpushed_commits
                else "Không có file thay đổi. Đã đồng bộ với GitHub."
                if status.origin_url else "Không có file thay đổi."
            )
            self._preview_row("Sạch", text, MUTED)
        self.preview_layout.addStretch(1)

        draft = self.commit_drafts.get(status.path)
        self.commit_entry.blockSignals(True)
        if draft is not None:
            self.commit_entry.setText(draft)
        elif status.changed:
            self.commit_entry.setText(
                GitCore._default_message(status.changed)
            )
        else:
            self.commit_entry.setText("")
        self.commit_entry.blockSignals(False)
        self._update_buttons(status)

    def _update_buttons(self, status: RepoStatus | None) -> None:
        running_anywhere = self.running_repo is not None or self._previewing
        self._update_account_buttons()
        if status is None:
            self.primary_button.setText("Lưu & Đẩy lên GitHub")
            self.primary_button.setEnabled(False)
            for button in (self.pull_button, self.history_button,
                           self.github_button, self.remove_button):
                button.setEnabled(False)
            return
        blocked = bool(gui_logic.blocking_findings(self.findings))
        if status.issues:
            label, enabled = "Cần xử lý trước khi đẩy", False
        elif blocked and status.is_git and status.origin_url:
            label, enabled = "Bị chặn an toàn, xử lý trước khi đẩy", False
        elif not status.is_git:
            label, enabled = "Đưa project này lên GitHub", True
        elif not status.origin_url:
            label, enabled = "Gắn GitHub & Đẩy lên", True
        elif status.changed:
            label = (
                f"Lưu & Đẩy lên GitHub ({len(status.changed)} file)"
            )
            enabled = True
        elif status.unpushed_commits:
            label = f"Đẩy {status.unpushed_commits} commit lên GitHub"
            enabled = True
        else:
            label, enabled = "Đã đồng bộ, kiểm tra lại", True
        self.primary_button.setText(label)
        self.primary_button.setEnabled(enabled and not running_anywhere)
        self.pull_button.setEnabled(
            status.is_git and not status.issues and not running_anywhere
        )
        self.history_button.setEnabled(status.is_git)
        self.github_button.setEnabled(status.is_git)
        self.merge_button.setEnabled(
            status.is_git and not status.issues and not running_anywhere
        )
        self.lock_button.setEnabled(status.is_git and not running_anywhere)
        self.remove_button.setEnabled(True)

    # -------------------------------------------------------------- accounts
    def _refresh_accounts(self) -> None:
        def work() -> None:
            try:
                accounts, active = self.github.list_accounts(Path.home())
            except Exception:
                accounts, active = [], None
            self.bridge.accounts_ready.emit(accounts, active)

        threading.Thread(target=work, daemon=True).start()

    def _on_accounts_ready(self, accounts, active) -> None:
        if active:
            self.account_label.setText(f"GitHub: {active}")
        else:
            self.account_label.setText("GitHub: chưa đăng nhập")
        self._accounts = accounts
        self._active_account = active
        self._update_account_buttons()

    def _update_account_buttons(self) -> None:
        busy = self.running_repo is not None or self._previewing
        accounts = getattr(self, "_accounts", [])
        active = getattr(self, "_active_account", None)
        self.login_button.setEnabled(not busy)
        self.switch_button.setEnabled(not busy and len(accounts) > 1)
        self.logout_button.setEnabled(not busy and bool(active))

    def _offer_account_identity(self) -> None:
        """Preview identity change in background, ask before overwriting."""
        def work() -> None:
            try:
                old, new, error = self.github.identity_preview(Path.home())
            except Exception as exc:
                old, new, error = None, None, str(exc)
            self.bridge.identity_ready.emit(old, new, error)

        threading.Thread(target=work, daemon=True).start()

    def _on_identity_ready(self, old, new, error: str) -> None:
        if error or new is None:
            if error:
                self._log(error)
            return
        if old == new:
            self._log(f"Tên/email commit đã đúng theo tài khoản: {new[0]} <{new[1]}>")
            return
        old_text = f"{old[0]} <{old[1]}>" if old and (old[0] or old[1]) else "(chưa đặt)"
        choice = ask(
            self, "Đặt tên/email commit theo tài khoản?",
            f"Hiện tại: {old_text}\n"
            f"Theo tài khoản GitHub: {new[0]} <{new[1]}>\n\n"
            "Đổi tên/email commit sang giá trị mới?",
            ["Giữ nguyên", "Đổi theo tài khoản"],
        )
        if choice != "Đổi theo tài khoản":
            self._log("Giữ nguyên tên/email commit hiện tại.")
            return
        ok, message = self.github.apply_identity(new[0], new[1])
        self._log(message)

    def _on_login(self) -> None:
        from git_core import CancelToken

        dialog = QDialog(self)
        dialog.setWindowTitle("Đăng nhập GitHub")
        dialog.setModal(True)
        dialog.setMinimumWidth(520)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(12)
        heading = QLabel("Nhập mã này vào trang GitHub")
        heading.setStyleSheet("font-size: 17px; font-weight: 700;")
        layout.addWidget(heading)
        code_label = QLabel("Đang lấy mã…")
        code_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        code_label.setStyleSheet(
            "font-size: 34px; font-weight: 800; letter-spacing: 4px;"
        )
        code_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        layout.addWidget(code_label)
        note = QLabel(
            "Bấm Mở trang đăng nhập, dán mã trên, chọn tài khoản của ông. "
            "App chờ ở đây, không cần gõ lệnh nào."
        )
        note.setWordWrap(True)
        note.setObjectName("muted")
        layout.addWidget(note)
        status_label = QLabel("")
        status_label.setObjectName("muted")
        layout.addWidget(status_label)
        row = QHBoxLayout()
        open_button = QPushButton("Mở trang đăng nhập")
        open_button.setObjectName("primary")
        open_button.clicked.connect(
            lambda: webbrowser.open("https://github.com/login/device")
        )
        cancel_button = QPushButton("Hủy")
        row.addWidget(open_button, 1)
        row.addWidget(cancel_button)
        layout.addLayout(row)

        token = CancelToken()
        self._login_token = token
        result_box: dict = {}

        def on_code(line: str) -> None:
            import re as _re

            match = _re.search(r"\b[A-Z0-9]{4}-[A-Z0-9]{4}\b", line)
            if match:
                self.bridge.login_code.emit(match.group(0))

        def work() -> None:
            result = self.github.login_web(
                Path.home(), on_progress=on_code, cancel_token=token
            )
            result_box["result"] = result
            self.bridge.login_done.emit(result)

        def on_login_code(code: str) -> None:
            code_label.setText(code)
            status_label.setText("Đang chờ ông xác nhận trên GitHub…")

        def on_login_done(result) -> None:
            if result.ok:
                status_label.setText("Đăng nhập xong.")
                dialog.accept()
            else:
                status_label.setText(
                    result.stderr or "Đăng nhập chưa xong, thử lại nhé."
                )

        self.bridge.login_code.connect(on_login_code)
        self.bridge.login_done.connect(on_login_done)
        cancel_button.clicked.connect(
            lambda: (token.cancel(), dialog.reject())
        )
        # X button / Esc / any close path cancels the gh login process.
        dialog.finished.connect(lambda _code: token.cancel())
        threading.Thread(target=work, daemon=True).start()
        dialog.exec()
        try:
            self.bridge.login_code.disconnect(on_login_code)
            self.bridge.login_done.disconnect(on_login_done)
        except Exception:
            pass
        result = result_box.get("result")
        if result is not None and result.ok:
            self._log("Đăng nhập xong.")
            self._refresh_accounts()
            self._offer_account_identity()
            self.refresh_all()

    def _on_switch_account(self) -> None:
        accounts = getattr(self, "_accounts", [])
        active = getattr(self, "_active_account", None)
        others = [a for a in accounts if a != active]
        if not others:
            self._log("Chỉ có một tài khoản, bấm Đăng nhập để thêm.")
            return
        choice = ask(
            self, "Đổi tài khoản GitHub",
            "Đang dùng: " + (active or "chưa đăng nhập")
            + "\nChuyển sang tài khoản nào?",
            ["Hủy"] + others,
        )
        if choice == "Hủy":
            return

        def work() -> None:
            result = self.github.switch_account(Path.home(), choice)
            if result.ok:
                self.bridge.log.emit(f"Đã chuyển sang {choice}.")
                self.bridge.log.emit("__offer_identity__")
            else:
                self.bridge.log.emit(
                    result.stderr or "Không đổi được tài khoản."
                )
            self._refresh_accounts()
            self.bridge.log.emit("__refresh__")

        threading.Thread(target=work, daemon=True).start()

    def _on_logout(self) -> None:
        active = getattr(self, "_active_account", None)
        if not active:
            return
        choice = ask(
            self, "Đăng xuất GitHub",
            f"Đăng xuất tài khoản {active} khỏi máy này?",
            ["Không", "Đăng xuất"],
            danger=True,
        )
        if choice != "Đăng xuất":
            return

        def work() -> None:
            result = self.github.logout_account(Path.home(), active)
            self.bridge.log.emit(
                f"Đã đăng xuất {active}." if result.ok
                else (result.stderr or "Không đăng xuất được.")
            )
            self._refresh_accounts()
            if result.ok:
                accounts, new_active = self.github.list_accounts(
                    Path.home()
                )
                if new_active and new_active != active:
                    self.bridge.log.emit(
                        f"Tài khoản đang dùng giờ là {new_active}."
                    )
                    self.bridge.log.emit("__offer_identity__")

        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------- operations
    def _on_commit_typed(self, text: str) -> None:
        if self.selected:
            self.commit_drafts[self.selected] = text

    def _run_operation(self, repo: str, label: str, fn, context: dict) -> None:
        if self.running_repo is not None:
            context = {**context, "busy_probe": True}
        else:
            self.running_repo = repo
            self.progress_label.setText(label)
            self.progress_bar.show()
            self.cancel_button.show()
            self._detail_signature = None
            self._update_buttons(self.statuses.get(self.selected or ""))

        def work() -> None:
            try:
                result = fn(lambda line: self.bridge.progress.emit(line))
            except Exception as exc:
                result = OperationResult(
                    False, "error", f"Có lỗi bất ngờ: {exc}",
                    status=self.statuses.get(repo),
                )
            self.bridge.result.emit(result, context)

        threading.Thread(target=work, daemon=True).start()

    def _finish_operation_ui(self) -> None:
        self.running_repo = None
        self.progress_bar.hide()
        self.cancel_button.hide()
        self.progress_label.setText("")
        self._detail_signature = None

    def _on_primary(self) -> None:
        status = self.statuses.get(self.selected or "")
        if status is None:
            return
        if not status.is_git or not status.origin_url:
            self._on_github_flow(status)
            return
        message = self.commit_entry.text().strip() or None
        fingerprint = self.displayed_fingerprint
        self._run_operation(
            status.path,
            "Đang lưu và đẩy lên GitHub…",
            lambda progress: self.core.save_and_push(
                status.path, message,
                expected_fingerprint=fingerprint,
                confirm_large=False,
                on_progress=progress,
            ),
            {"action": "save", "repo": status.path, "message": message,
             "fingerprint": fingerprint, "warnings_confirmed": False},
        )

    def _on_github_flow(self, status: RepoStatus) -> None:
        if not status.is_git:
            # Preview walks and scans the whole folder: background thread,
            # dialog opens when it is ready, UI never freezes.
            self._previewing = True
            self._update_buttons(self.statuses.get(self.selected or ""))
            if self.running_repo is None:
                self.progress_label.setText("Đang xem trước file sẽ đưa lên…")
                self.progress_bar.show()

            def work() -> None:
                try:
                    preview = self.github.preview_init(status.path)
                except Exception as exc:
                    self.bridge.log.emit(f"Không xem trước được: {exc}")
                    preview = None
                self.bridge.preview_ready.emit(status, preview)

            threading.Thread(target=work, daemon=True).start()
            return
        body = (
            "Tạo repo mới giữ nguyên lịch sử và commit local. "
            "Gắn repo đã có sẽ kiểm tra lịch sử repo đích trước; "
            "lịch sử lạ sẽ bị khóa cứng, không force push."
        )
        dialog = GithubDialog(
            self, mode="no_origin",
            default_name=Path(status.path).name, body=body,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted or not dialog.result:
            return
        result = dialog.result
        self._run_github_context({
            "action": "github_attach" if result["choice"] == "attach"
            else "github_create",
            "repo": status.path,
            "name": result["name"], "private": result["private"],
            "url": result["url"],
            "fingerprint": self.displayed_fingerprint,
            "warnings_confirmed": False,
        })

    def _on_preview_ready(self, status: RepoStatus, preview) -> None:
        self._previewing = False
        if self.running_repo is None:
            self.progress_bar.hide()
            self.progress_label.setText("")
        self._update_buttons(self.statuses.get(self.selected or ""))
        if preview is None:
            return
        excluded = preview.excluded[:12]
        body = (
            f"{len(preview.included)} file sẽ đưa lên, "
            f"{len(preview.excluded)} file bị loại bởi .gitignore đề xuất"
            + (":\n" + "\n".join(f"• {name}" for name in excluded)
               if excluded else ".")
            + (
                "\n\nDòng .gitignore sẽ thêm:\n"
                + "\n".join(preview.gitignore_additions)
                if preview.gitignore_additions else ""
            )
            + "\n\nApp kiểm tra gh, đăng nhập, tên repo và quét an toàn "
            "trước khi chạm vào thư mục."
        )
        dialog = GithubDialog(
            self, mode="init",
            default_name=Path(status.path).name, body=body,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted or not dialog.result:
            return
        result = dialog.result
        self._run_github_context({
            "action": "github_init", "repo": status.path,
            "name": result["name"], "private": result["private"],
            "fingerprint": preview.fingerprint,
            "warnings_confirmed": False,
        })

    def _run_github_context(self, context: dict) -> None:
        repo = context["repo"]
        confirm_large = bool(context.get("warnings_confirmed"))
        if context["action"] == "github_init":
            fn = lambda progress: self.github.init_and_create(
                repo, context["name"], private=context["private"],
                confirm_large=confirm_large,
                expected_fingerprint=context.get("fingerprint"),
                on_progress=progress,
            )
            label = "Đang tạo repo GitHub và đẩy lên…"
        elif context["action"] == "github_create":
            fn = lambda progress: self.github.create_for_existing(
                repo, context["name"], private=context["private"],
                confirm_large=confirm_large,
                expected_fingerprint=context.get("fingerprint"),
                on_progress=progress,
            )
            label = "Đang tạo repo GitHub và đẩy lên…"
        else:
            fn = lambda progress: self.github.attach_existing(
                repo, context["url"],
                confirm_large=confirm_large,
                expected_fingerprint=context.get("fingerprint"),
                on_progress=progress,
            )
            label = "Đang gắn repo GitHub và đẩy lên…"
        self._run_operation(repo, label, fn, context)

    def _on_pull(self) -> None:
        status = self.statuses.get(self.selected or "")
        if status is None:
            return
        self._run_operation(
            status.path,
            "Đang kéo bản mới về…",
            lambda progress: self.core.pull_ff(
                status.path, on_progress=progress
            ),
            {"action": "pull", "repo": status.path},
        )

    def _on_cancel(self) -> None:
        token = getattr(self, "_clone_token", None)
        if token is not None:
            token.cancel()
        if self.core.operations.cancel_current() or token is not None:
            self._log("Đang hủy thao tác…")
            self.progress_label.setText("Đang hủy…")

    def _on_result(self, result: OperationResult, context: dict) -> None:
        if not gui_logic.should_finish_operation_ui(
            result.stage, context, self.running_repo
        ):
            self._log(result.message)
            ask(self, "Đang chạy thao tác khác", result.message, ["Đã hiểu"])
            return
        self._finish_operation_ui()
        if context.get("action") == "clone" and result.ok and result.status:
            if result.status.path not in self.projects:
                self.projects.append(result.status.path)
                app_config.save_projects(self.projects)
            self.selected = result.status.path
        if getattr(result, "compare_url", None):
            webbrowser.open(result.compare_url)
        if result.status is not None:
            self.statuses[result.status.path] = result.status
        if (
            result.needs_confirmation
            and result.findings
            and not context.get("warnings_confirmed")
        ):
            if self._confirm_warnings(result):
                self._retry_with_warnings(
                    {**context, "warnings_confirmed": True}
                )
            else:
                self._log("Đã dừng, chưa đẩy gì lên.")
                self.refresh_all()
            return
        if result.offer_local_only and context.get("action") == "save":
            choice = ask(
                self,
                "Không kiểm tra được GitHub",
                result.message + "\n\n" + (result.warning or "")
                + "\n\nChỉ lưu trên máy bây giờ?",
                ["Không, để sau", "Chỉ lưu trên máy"],
                danger=True,
            )
            if choice == "Chỉ lưu trên máy":
                repo = context["repo"]
                self._run_operation(
                    repo,
                    "Đang lưu trên máy…",
                    lambda _p: self.core.commit_local_only(
                        repo,
                        context.get("message"),
                        confirmed_warning=True,
                        expected_fingerprint=context.get("fingerprint"),
                        confirm_large=bool(context.get("warnings_confirmed")),
                    ),
                    {**context, "action": "local_only"},
                )
                return
            self._log(result.message)
            self.refresh_all()
            return
        if result.stage == "git_config" or (
            "chưa có tên/email" in result.message
        ):
            for step in result.steps:
                self._log(step)
            if self._ask_identity():
                self._retry_context(context)
                return
            self._log("Chưa đặt tên/email Git, app dừng tại đây.")
            self.refresh_all()
            return
        for step in result.steps:
            self._log(step)
        self._log(result.message)
        if result.raw_error and not result.ok:
            self._log(result.raw_error)
        if result.stage == "busy":
            ask(self, "Đang chạy thao tác khác", result.message, ["Đã hiểu"])
        self.commit_drafts = gui_logic.drafts_after_result(
            self.commit_drafts, context.get("repo", ""),
            committed=result.committed,
        )
        self.refresh_all()
        if self.close_after_finish:
            self.close()

    def _ask_identity(self) -> bool:
        dialog = QDialog(self)
        dialog.setWindowTitle("Đặt tên/email cho Git")
        dialog.setModal(True)
        dialog.setMinimumWidth(480)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(10)
        heading = QLabel("Git cần tên và email để ghi vào commit")
        heading.setStyleSheet("font-size: 16px; font-weight: 700;")
        layout.addWidget(heading)
        note = QLabel(
            "Đặt một lần duy nhất trên máy này. Dùng tên GitHub và email "
            "GitHub của ông để commit hiện đúng avatar."
        )
        note.setWordWrap(True)
        note.setObjectName("muted")
        layout.addWidget(note)
        layout.addWidget(QLabel("Tên"))
        name_entry = QLineEdit()
        name_entry.setPlaceholderText("Ví dụ: duckdangchill")
        layout.addWidget(name_entry)
        layout.addWidget(QLabel("Email"))
        email_entry = QLineEdit()
        email_entry.setPlaceholderText("email@vidu.com")
        layout.addWidget(email_entry)
        row = QHBoxLayout()
        row.addStretch(1)
        cancel = QPushButton("Hủy")
        cancel.clicked.connect(dialog.reject)
        save = QPushButton("Lưu và làm tiếp")
        save.setObjectName("primary")
        save.clicked.connect(dialog.accept)
        row.addWidget(cancel)
        row.addWidget(save)
        layout.addLayout(row)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return False
        ok, message = self.core.set_identity(
            name_entry.text(), email_entry.text()
        )
        self._log(message)
        return ok

    def _retry_context(self, context: dict) -> None:
        if context.get("action", "").startswith("github_"):
            self._run_github_context(context)
        elif context.get("action") == "pull":
            self._on_pull()
        else:
            self._retry_with_warnings(
                {**context, "warnings_confirmed": bool(
                    context.get("warnings_confirmed"))}
            )

    def _confirm_warnings(self, result: OperationResult) -> bool:
        unscanned = [f for f in result.findings
                     if f.kind == "unscanned" and f.severity == "warn"]
        large = [f for f in result.findings if f.kind == "large_file"]
        if unscanned:
            lines = "\n".join(f"• {f.path}" for f in unscanned)
            choice = ask(
                self,
                "Chưa quét hết nội dung",
                "Các file sau quá lớn nên app chưa quét hết nội dung "
                "để tìm key:\n\n" + lines
                + "\n\nVẫn đẩy lên GitHub?",
                ["Không đẩy", "Vẫn đẩy"],
                danger=True,
            )
            if choice != "Vẫn đẩy":
                return False
        if large:
            lines = "\n".join(f"• {f.path}" for f in large)
            choice = ask(
                self,
                "File lớn",
                "Các file sau rất lớn, đẩy lên sẽ nặng repo:\n\n" + lines
                + "\n\nVẫn đẩy lên GitHub?",
                ["Không đẩy", "Vẫn đẩy"],
                danger=True,
            )
            if choice != "Vẫn đẩy":
                return False
        return True

    def _retry_with_warnings(self, context: dict) -> None:
        repo = context["repo"]
        if context.get("action", "").startswith("github_"):
            self._run_github_context(context)
            return
        if context.get("action") == "local_only":
            self._run_operation(
                repo,
                "Đang lưu trên máy…",
                lambda _p: self.core.commit_local_only(
                    repo,
                    context.get("message"),
                    confirmed_warning=True,
                    expected_fingerprint=context.get("fingerprint"),
                    confirm_large=bool(context.get("warnings_confirmed")),
                ),
                context,
            )
            return
        self._run_operation(
            repo,
            "Đang lưu và đẩy lên GitHub…",
            lambda progress: self.core.save_and_push(
                repo,
                context.get("message"),
                expected_fingerprint=context.get("fingerprint"),
                confirm_large=bool(context.get("warnings_confirmed")),
                on_progress=progress,
            ),
            context,
        )

    # --------------------------------------------------------------- actions
    def _on_clone(self) -> None:
        if self.running_repo is not None or self._previewing:
            self._log("Đang chạy thao tác khác, chờ xong rồi tải repo.")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Tải repo từ GitHub")
        dialog.setModal(True)
        dialog.setMinimumWidth(560)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(12)
        heading = QLabel("Chọn repo của tài khoản hoặc dán link")
        heading.setStyleSheet("font-size: 17px; font-weight: 700;")
        layout.addWidget(heading)
        repo_list = QListWidget()
        repo_list.addItem("Đang tải danh sách repo…")
        layout.addWidget(repo_list)
        url_entry = QLineEdit()
        url_entry.setPlaceholderText(
            "Hoặc dán link: https://github.com/chu/repo"
        )
        layout.addWidget(url_entry)
        dest_label = QLabel(f"Thư mục chứa: {Path.home()}")
        dest_label.setObjectName("muted")
        dest_label.setWordWrap(True)
        layout.addWidget(dest_label)
        dest = {"path": str(Path.home())}
        row = QHBoxLayout()
        pick_button = QPushButton("Chọn thư mục chứa")
        clone_button = QPushButton("Tải về")
        clone_button.setObjectName("primary")
        cancel_button = QPushButton("Hủy")
        row.addWidget(pick_button)
        row.addWidget(clone_button, 1)
        row.addWidget(cancel_button)
        layout.addLayout(row)
        repos_box: dict = {"repos": []}

        def fill_repos(repos, error):
            repo_list.clear()
            repos_box["repos"] = repos
            if error:
                repo_list.addItem(error)
                return
            if not repos:
                repo_list.addItem("Tài khoản chưa có repo nào.")
            for repo in repos:
                label = repo["name"] + (" (Private)" if repo["private"] else "")
                repo_list.addItem(label)

        def load_repos():
            repos, error = self.github.list_repos(Path.home())
            self.bridge.repos_ready.emit(repos, error)

        self.bridge.repos_ready.connect(fill_repos)
        threading.Thread(target=load_repos, daemon=True).start()

        def pick_dest():
            chosen = QFileDialog.getExistingDirectory(
                dialog, "Chọn thư mục chứa repo", dest["path"]
            )
            if chosen:
                dest["path"] = chosen
                dest_label.setText(f"Thư mục chứa: {chosen}")

        pick_button.clicked.connect(pick_dest)
        cancel_button.clicked.connect(dialog.reject)
        chosen_url = {}

        def accept():
            url = url_entry.text().strip()
            if not url:
                row_index = repo_list.currentRow()
                repos = repos_box["repos"]
                if 0 <= row_index < len(repos):
                    url = repos[row_index]["url"]
            if not url:
                self._log("Hãy chọn repo trong danh sách hoặc dán link.")
                return
            chosen_url["url"] = url
            dialog.accept()

        clone_button.clicked.connect(accept)
        repo_list.itemDoubleClicked.connect(lambda _item: accept())
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        try:
            self.bridge.repos_ready.disconnect(fill_repos)
        except Exception:
            pass
        if not accepted or not chosen_url.get("url"):
            return
        url = chosen_url["url"]
        parent = dest["path"]
        from git_core import CancelToken

        self._clone_token = CancelToken()
        self._run_operation(
            parent,
            "Đang tải repo từ GitHub…",
            lambda progress: self.github.clone_repo(
                url, parent, on_progress=progress,
                cancel_token=self._clone_token,
            ),
            {"action": "clone", "repo": parent},
        )

    def _add_project(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "Chọn thư mục project", str(Path.home())
        )
        if not chosen:
            return
        path = str(Path(chosen).expanduser())
        if path not in self.projects:
            self.projects.append(path)
            app_config.save_projects(self.projects)
        self.selected = path
        self._cards_signature = None
        self._detail_signature = None
        self.refresh_all()

    def _remove_project(self) -> None:
        if not self.selected:
            return
        choice = ask(
            self,
            "Gỡ thẻ project",
            f"Gỡ thẻ {Path(self.selected).name} khỏi app?\n"
            "Chỉ gỡ thẻ, thư mục project trên máy không bị xóa.",
            ["Không gỡ", "Gỡ thẻ"],
        )
        if choice != "Gỡ thẻ":
            return
        self.projects = [p for p in self.projects if p != self.selected]
        app_config.save_projects(self.projects)
        self.selected = self.projects[0] if self.projects else None
        self._cards_signature = None
        self._detail_signature = None
        self.refresh_all()

    def _on_history(self) -> None:
        if not self.selected:
            return
        rows = self.core.history(self.selected, limit=20)
        body = (
            "\n".join(
                f"{r['hash']}  {r['date'][:10]}  {r['author']}  {r['title']}"
                for r in rows
            ) if rows else "Chưa có commit nào."
        )
        ask(self, "Lịch sử commit", body, ["Đóng"])

    def _on_open_github(self) -> None:
        if not self.selected:
            return
        url = self.core.github_url(self.selected)
        if url:
            webbrowser.open(url)
            self._log(f"Đã mở {url}")
        else:
            self._log(
                "Remote origin không phải GitHub hoặc repo chưa gắn origin."
            )

    def _untrack(self, finding: Finding) -> None:
        status = self.statuses.get(self.selected or "")
        if status is None:
            return
        choice = ask(
            self, "Gỡ file khỏi Git?",
            f"Gỡ {finding.path} khỏi Git nhưng giữ nguyên file trên máy?\n\n"
            "Sau đó bấm Lưu & Đẩy để đưa thay đổi lên GitHub. Nếu file "
            "chứa key và đã từng đẩy, key vẫn còn trong lịch sử GitHub, "
            "hãy đổi/thu hồi key.",
            ["Không gỡ", "Gỡ khỏi Git"],
            danger=True,
        )
        if choice != "Gỡ khỏi Git":
            return
        result = self.core.untrack_file(status.path, finding.path)
        self._log(result.message)
        self.refresh_all()

    def _on_remove_lock(self) -> None:
        status = self.statuses.get(self.selected or "")
        if status is None:
            return
        choice = ask(
            self, "Gỡ index.lock?",
            "Chỉ gỡ khi không còn tiến trình Git nào đang chạy. "
            "App sẽ kiểm tra lại trước khi gỡ.",
            ["Không gỡ", "Kiểm tra và gỡ"],
            danger=True,
        )
        if choice != "Kiểm tra và gỡ":
            return
        result = self.core.remove_index_lock(status.path)
        self._log(result.message)
        self.refresh_all()

    def _on_merge_trial(self) -> None:
        status = self.statuses.get(self.selected or "")
        if status is None:
            return
        if status.changed:
            self._log("Hãy lưu hết file đã sửa trước khi Gộp thử.")
            return
        choice = ask(
            self, "Gộp thử bản GitHub vào máy?",
            "Không conflict: gộp và đẩy thẳng lên nhánh chính.\n"
            "Có conflict: app hủy gộp, giữ nguyên repo, đẩy commit của "
            "ông sang nhánh mới và mở trang so sánh.",
            ["Không gộp", "Gộp thử"],
        )
        if choice != "Gộp thử":
            return
        self._run_operation(
            status.path,
            "Đang gộp thử…",
            lambda progress: self.core.merge_trial(
                status.path, on_progress=progress
            ),
            {"action": "merge_trial", "repo": status.path},
        )

    def _add_to_gitignore(self, finding: Finding) -> None:
        if not self.selected:
            return
        repo = self.selected
        lines = self.core.preview_gitignore_lines([finding.path])
        choice = ask(
            self,
            "Thêm vào .gitignore",
            "App sẽ thêm đúng các dòng sau vào .gitignore, không sửa dòng cũ:\n\n"
            + "\n".join(lines)
            + f"\n\nFile {finding.path} sẽ không bị đưa lên GitHub.",
            ["Không thêm", "Thêm vào .gitignore"],
        )
        if choice != "Thêm vào .gitignore":
            return
        try:
            added = self.core.add_to_gitignore(
                repo, [finding.path], confirmed=True
            )
        except (PermissionError, ValueError) as exc:
            self._log(str(exc))
            return
        self._log(
            "Đã thêm vào .gitignore: " + ", ".join(added)
            if added else ".gitignore đã có dòng này rồi."
        )
        self._detail_signature = None
        self.refresh_all()

    def _ignore_finding(self, finding: Finding) -> None:
        if not self.selected:
            return
        where = finding.path + (
            f" dòng {finding.line_no}" if finding.line_no else ""
        )
        choice = ask(
            self,
            "Bỏ qua chỗ báo nhầm này",
            f"Chỉ bỏ qua đúng chỗ khớp mẫu tại {where}. "
            "Sửa dòng đó, đổi tên file hoặc chép sang file khác thì app sẽ "
            "báo lại. Danh sách bỏ qua được lưu trên máy và không chứa giá "
            "trị key.\n\nChắc chắn đây là báo nhầm?",
            ["Không bỏ qua", "Bỏ qua chỗ này"],
            danger=True,
        )
        if choice != "Bỏ qua chỗ này":
            return
        try:
            self.core.allowlist.add(self.selected, finding, confirmed=True)
        except (PermissionError, ValueError) as exc:
            self._log(str(exc))
            return
        self._log(f"Đã bỏ qua chỗ báo nhầm tại {where}.")
        self._detail_signature = None
        self.refresh_all()

    def closeEvent(self, event) -> None:
        if self.running_repo is None:
            event.accept()
            return
        choice = ask(
            self,
            "Đang chạy thao tác",
            "Một thao tác Git đang chạy. Đóng app giữa chừng có thể để lại "
            "trạng thái chưa rõ đã lên GitHub hay chưa.",
            ["Ở lại app", "Tiếp tục chờ", "Hủy thao tác rồi đóng"],
            danger=True,
        )
        if choice == "Hủy thao tác rồi đóng":
            self.close_after_finish = True
            self.core.operations.cancel_current()
            self._log("Đang hủy thao tác rồi đóng app…")
        event.ignore()


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("Git 1 Click")
    app.setStyleSheet(QSS)
    window = GitOneClickWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
