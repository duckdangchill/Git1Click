import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app_config  # noqa: E402
from safety import Finding  # noqa: E402


class AppConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="git-1-click-config-")
        self.config_dir = Path(self.tmp.name) / "config"
        patcher = mock.patch.dict(
            os.environ, {app_config.ENV_CONFIG_DIR: str(self.config_dir)}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_projects_round_trip(self):
        self.assertEqual(app_config.load_projects(), [])
        app_config.save_projects(["/tmp/a", "/tmp/b", "/tmp/a"])
        self.assertEqual(app_config.load_projects(), ["/tmp/a", "/tmp/b"])
        self.assertTrue((self.config_dir / "projects.json").exists())

    def test_allowlist_persists_across_app_restarts(self):
        repo = Path(self.tmp.name) / "repo"
        repo.mkdir()
        finding = Finding(
            kind="secret",
            path="config.py",
            reason="GitHub token",
            pattern_id="github_token",
            line_no=3,
            line_hash="a" * 64,
            match_hash="b" * 64,
        )
        core = app_config.make_core()
        self.assertEqual(
            core.allowlist.storage_path, self.config_dir / "allowlist.json"
        )
        core.allowlist.add(repo, finding, confirmed=True)
        self.assertTrue((self.config_dir / "allowlist.json").exists())

        restarted = app_config.make_core()
        self.assertTrue(restarted.allowlist.is_allowed(repo, finding))


if __name__ == "__main__":
    unittest.main()
