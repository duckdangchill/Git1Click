"""GUI-level identity tests: login/switch must show old-vs-new dialog.

Skipped when PySide6 is unavailable (core test env); run with the Qt venv:
    QT_QPA_PLATFORM=offscreen python -m unittest tests.test_qt_identity
"""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from PySide6.QtWidgets import QApplication
except ImportError:  # pragma: no cover
    QApplication = None


@unittest.skipIf(QApplication is None, "PySide6 chưa cài")
class IdentityDialogGuiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv)

    def setUp(self):
        import qt_app

        self.qt_app = qt_app
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["GIT_1_CLICK_CONFIG_DIR"] = self.tmp.name
        self.window = qt_app.GitOneClickWindow()
        self.asks = []

        def fake_ask(parent, title, body, options, danger=False):
            self.asks.append((title, body, options))
            return options[-1]

        self._old_ask = qt_app.ask
        qt_app.ask = fake_ask

    def tearDown(self):
        self.qt_app.ask = self._old_ask
        self.window.close()
        self.tmp.cleanup()

    def pump_until(self, predicate, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            time.sleep(0.02)
        return predicate()

    def stub_github(self):
        window = self.window
        window.github.identity_preview = lambda cwd: (
            ("Ten Cu", "cu@example.com"),
            ("duckdangchill", "239003206+duckdangchill@users.noreply.github.com"),
            "",
        )
        applied = []
        window.github.apply_identity = lambda n, e: (
            applied.append((n, e)) or (True, "ok")
        )
        return applied

    def test_offer_identity_shows_old_vs_new(self):
        applied = self.stub_github()
        self.window._offer_account_identity()
        self.assertTrue(self.pump_until(lambda: bool(self.asks)))
        _title, body, options = self.asks[0]
        self.assertIn("Ten Cu <cu@example.com>", body)
        self.assertIn("duckdangchill", body)
        self.assertIn("Giữ nguyên", options)
        self.assertEqual(
            applied,
            [("duckdangchill",
              "239003206+duckdangchill@users.noreply.github.com")],
        )

    def test_switch_account_shows_old_vs_new(self):
        applied = self.stub_github()
        window = self.window
        window._accounts = ["duck", "duck2"]
        window._active_account = "duck"
        window.github.switch_account = lambda cwd, login: type(
            "R", (), {"ok": True, "stderr": ""}
        )()
        window.github.list_accounts = lambda cwd: (["duck", "duck2"], "duck2")
        # First ask picks the account, second is the identity comparison.
        answers = iter(["duck2", "Đổi theo tài khoản"])
        seen = []

        def fake_ask(parent, title, body, options, danger=False):
            seen.append((title, body))
            return next(answers)

        self.qt_app.ask = fake_ask
        window._on_switch_account()
        self.assertTrue(self.pump_until(lambda: len(seen) >= 2))
        self.assertIn("Hiện tại: Ten Cu <cu@example.com>", seen[1][1])
        self.assertTrue(applied)


if __name__ == "__main__":
    unittest.main()
