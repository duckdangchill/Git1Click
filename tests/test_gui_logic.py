import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import gui_logic  # noqa: E402
from git_core import ChangedFile, RepoIssue, RepoStatus  # noqa: E402
from safety import Finding  # noqa: E402


def status(path="/tmp/repo", fingerprint="fp1", **kwargs):
    return RepoStatus(
        path=path, is_git=True, branch="main",
        origin_url="https://github.com/x/y.git",
        fingerprint=fingerprint, **kwargs,
    )


class GuiLogicTest(unittest.TestCase):
    def test_scan_results_bound_to_project_and_fingerprint(self):
        finding = Finding(kind="blocked_file", path=".env", reason="secret")
        scanned = {"/tmp/a": ("fp1", [finding])}
        self.assertEqual(
            gui_logic.findings_for_selected("/tmp/a", status("/tmp/a"), scanned),
            [finding],
        )
        # Switching cards must not carry project A's findings to project B.
        self.assertEqual(
            gui_logic.findings_for_selected("/tmp/b", status("/tmp/b"), scanned),
            [],
        )
        # Same project, files changed since the scan: stale findings drop.
        self.assertEqual(
            gui_logic.findings_for_selected(
                "/tmp/a", status("/tmp/a", fingerprint="fp2"), scanned
            ),
            [],
        )

    def test_blocked_scan_badge_and_missing_folder_badge(self):
        finding = Finding(kind="blocked_file", path=".env", reason="secret")
        changed = status(changed=[ChangedFile(path=".env", status="untracked")])
        self.assertEqual(
            gui_logic.badge_for(changed, [finding], "fp1"), "Cần xử lý"
        )
        self.assertEqual(
            gui_logic.badge_for(changed, [finding], "stale"), "Có file sửa"
        )
        missing = RepoStatus(
            path="/tmp/gone", is_git=False,
            issues=[RepoIssue("missing", "Thư mục project không còn tồn tại.")],
        )
        self.assertEqual(missing.badge, "Cần xử lý")
        self.assertEqual(gui_logic.badge_for(missing), "Cần xử lý")

    def test_preview_limit_blocked_first_and_remaining_count(self):
        changed = [
            ChangedFile(path=f"file-{i:04d}.txt", status="untracked")
            for i in range(3000)
        ]
        changed.append(ChangedFile(path=".env", status="untracked"))
        finding = Finding(kind="blocked_file", path=".env", reason="secret")
        shown, remaining = gui_logic.limit_preview(changed, [finding])
        self.assertEqual(len(shown), 200)
        self.assertEqual(shown[0].path, ".env")
        self.assertEqual(remaining, 2801)

    def test_conflict_files_are_counted(self):
        changed = [
            ChangedFile(path="a.txt", status="unmerged"),
            ChangedFile(path="b.txt", status="unmerged"),
            ChangedFile(path="c.txt", status="modified"),
            ChangedFile(path="d.txt", status="untracked"),
            ChangedFile(path="e.txt", status="deleted"),
        ]
        counts = gui_logic.summary_counts(changed)
        self.assertEqual(counts["conflict"], 2)
        self.assertEqual(sum(counts.values()), len(changed))

    def test_write_lock_and_busy_keeps_progress_ui(self):
        self.assertTrue(gui_logic.write_locked("/tmp/a"))
        self.assertFalse(gui_logic.write_locked(None))
        # Busy answer for another project: do not finish the running UI.
        self.assertFalse(
            gui_logic.should_finish_operation_ui(
                "busy", {"repo": "/tmp/b", "busy_probe": True}, "/tmp/a"
            )
        )
        self.assertFalse(
            gui_logic.should_finish_operation_ui(
                "busy", {"repo": "/tmp/b"}, "/tmp/a"
            )
        )
        self.assertTrue(
            gui_logic.should_finish_operation_ui(
                "push", {"repo": "/tmp/a"}, "/tmp/a"
            )
        )

    def test_blocked_and_warning_findings_render_before_files(self):
        warn = Finding(
            kind="large_file", path="big.bin", reason="lớn", severity="warn"
        )
        blocked = Finding(kind="blocked_file", path=".env", reason="secret")
        ordered = gui_logic.ordered_findings([warn, blocked])
        self.assertEqual(ordered, [blocked, warn])

    def test_commit_draft_kept_until_commit_succeeds(self):
        drafts = {"/tmp/a": "nội dung đã gõ", "/tmp/b": "draft khác"}
        kept = gui_logic.drafts_after_result(drafts, "/tmp/a", committed=False)
        self.assertEqual(kept["/tmp/a"], "nội dung đã gõ")
        cleared = gui_logic.drafts_after_result(drafts, "/tmp/a", committed=True)
        self.assertNotIn("/tmp/a", cleared)
        self.assertEqual(cleared["/tmp/b"], "draft khác")


if __name__ == "__main__":
    unittest.main()
