import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from git_core import GitCore, GitRunner, OperationManager  # noqa: E402
from safety import SecretAllowlist, scan_text  # noqa: E402

REAL_GIT = shutil.which("git") or "/usr/bin/git"
FAKE_GITHUB_TOKEN = "ghp_" + "A" * 36


def git(cwd, *args, check=True):
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_TERMINAL_PROMPT": "0",
    }
    result = subprocess.run(
        [REAL_GIT, *args], cwd=cwd, env=env, text=True, capture_output=True
    )
    if check and result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}\n{result.stdout}\n{result.stderr}")
    return result


class GitCoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="git-1-click-test-")
        self.base = Path(self.tmp.name)
        self.remote = self.base / "remote.git"
        git(self.base, "init", "--bare", "-b", "main", str(self.remote))
        self.repo = self.base / "repo"
        git(self.base, "clone", str(self.remote), str(self.repo))
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.com")
        (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
        (self.repo / "shared.txt").write_text("v1\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "init")
        git(self.repo, "push", "-u", "origin", "main")
        self.core = GitCore()

    def tearDown(self):
        self.tmp.cleanup()

    def clone_second(self):
        other = self.base / "other"
        git(self.base, "clone", str(self.remote), str(other))
        git(other, "config", "user.name", "Test")
        git(other, "config", "user.email", "test@example.com")
        return other

    def advance_remote(self, filename="remote.txt", content="remote\n"):
        other = self.clone_second()
        (other / filename).write_text(content, encoding="utf-8")
        git(other, "add", ".")
        git(other, "commit", "-m", "remote change")
        git(other, "push")
        return other

    def fake_git(self, mode, seconds="3", local_timeout=30.0):
        wrapper = self.base / f"fake-git-{mode}"
        wrapper.write_text(
            f"""#!/usr/bin/env python3
import os, sys, time
mode = os.environ.get("FAKE_GIT_MODE", "")
seconds = float(os.environ.get("FAKE_GIT_SECONDS", "3"))
args = sys.argv[1:]
command = args[0] if args else ""
if mode == "slow_push" and command == "push":
    end = time.time() + seconds
    while time.time() < end:
        print("Writing objects: progress", file=sys.stderr, flush=True)
        time.sleep(0.2)
elif mode == "hang_push" and command == "push":
    time.sleep(seconds)
elif mode == "push_network_cut" and command == "push":
    print("Writing objects: 50%", file=sys.stderr, flush=True)
    time.sleep(0.2)
    print("fatal: Could not resolve host: github.com", file=sys.stderr)
    raise SystemExit(128)
elif mode == "push_cut_then_fetch_fail" and command == "push":
    marker = os.path.join(os.getcwd(), ".git", "fake-push-cut")
    open(marker, "w").close()
    print("fatal: Could not resolve host: github.com", file=sys.stderr)
    raise SystemExit(128)
elif mode == "push_cut_then_fetch_fail" and command == "fetch":
    marker = os.path.join(os.getcwd(), ".git", "fake-push-cut")
    if os.path.exists(marker):
        print("fatal: Could not resolve host: github.com", file=sys.stderr)
        raise SystemExit(128)
elif mode == "fetch_network" and command == "fetch":
    print("fatal: Could not resolve host: github.com", file=sys.stderr)
    raise SystemExit(128)
elif mode == "fetch_hang" and command == "fetch":
    time.sleep(seconds)
elif mode == "diff_tree_fail" and command == "diff-tree":
    print("fatal: simulated diff-tree failure", file=sys.stderr)
    raise SystemExit(128)
elif mode == "cat_file_fail" and command == "cat-file":
    print("fatal: simulated cat-file failure", file=sys.stderr)
    raise SystemExit(128)
elif mode == "status_fail" and command == "status":
    print("fatal: simulated status failure", file=sys.stderr)
    raise SystemExit(128)
elif mode in ("slow_commit", "hang_commit") and command == "commit":
    time.sleep(seconds)
elif mode in ("slow_merge", "hang_merge") and command == "merge":
    time.sleep(seconds)
os.execv({REAL_GIT!r}, [{REAL_GIT!r}] + args)
""",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        runner = GitRunner(
            str(wrapper),
            local_timeout=local_timeout,
            extra_env={"FAKE_GIT_MODE": mode, "FAKE_GIT_SECONDS": str(seconds)},
        )
        return GitCore(runner=runner, operations=OperationManager())

    # ------------------------------------------------------------- push/pull
    def test_clean_repo_creates_no_empty_commit(self):
        before = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        result = self.core.save_and_push(self.repo)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.stage, "synced")
        self.assertEqual(before, git(self.repo, "rev-parse", "HEAD").stdout.strip())

    def test_commit_and_push_changed_file(self):
        (self.repo / "new.txt").write_text("hello\n", encoding="utf-8")
        status = self.core.status(self.repo)
        self.assertEqual(status.badge, "Có file sửa")
        self.assertEqual([item.path for item in status.changed], ["new.txt"])
        result = self.core.save_and_push(
            self.repo, expected_fingerprint=status.fingerprint
        )
        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.committed)
        self.assertTrue(result.pushed)
        self.assertEqual(self.core.status(self.repo).badge, "Sạch")

    def test_preview_fingerprint_blocks_surprise_file(self):
        (self.repo / "a.txt").write_text("a\n", encoding="utf-8")
        fingerprint = self.core.status(self.repo).fingerprint
        (self.repo / "surprise.txt").write_text("surprise\n", encoding="utf-8")
        result = self.core.save_and_push(self.repo, expected_fingerprint=fingerprint)
        self.assertFalse(result.ok)
        self.assertEqual(result.stage, "preview_changed")
        self.assertEqual(self.core.status(self.repo).unpushed_commits, 0)

    def test_new_branch_push_sets_upstream(self):
        git(self.repo, "checkout", "-b", "feature")
        (self.repo / "feature.txt").write_text("feature\n", encoding="utf-8")
        result = self.core.save_and_push(self.repo)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(self.core.status(self.repo).upstream, "origin/feature")

    def test_pull_fast_forward_with_dirty_non_overlapping_file(self):
        self.advance_remote()
        (self.repo / "base.txt").write_text("dirty local\n", encoding="utf-8")
        result = self.core.pull_ff(self.repo)
        self.assertTrue(result.ok, result.message)
        self.assertEqual((self.repo / "base.txt").read_text(), "dirty local\n")
        self.assertTrue((self.repo / "remote.txt").exists())

    def test_pull_refuses_dirty_overlap_and_preserves_local(self):
        self.advance_remote("base.txt", "remote v2\n")
        (self.repo / "base.txt").write_text("dirty local\n", encoding="utf-8")
        result = self.core.pull_ff(self.repo)
        self.assertFalse(result.ok)
        self.assertEqual(result.stage, "pull_refused")
        self.assertEqual((self.repo / "base.txt").read_text(), "dirty local\n")

    def test_pull_does_not_overwrite_ignored_env(self):
        (self.repo / ".gitignore").write_text(".env\n", encoding="utf-8")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-m", "ignore env")
        git(self.repo, "push")
        other = self.clone_second()
        (other / ".env").write_text("REMOTE=1\n", encoding="utf-8")
        git(other, "add", "-f", ".env")
        git(other, "commit", "-m", "remote env")
        git(other, "push")
        (self.repo / ".env").write_text("LOCAL=1\n", encoding="utf-8")
        result = self.core.pull_ff(self.repo)
        self.assertFalse(result.ok)
        self.assertEqual((self.repo / ".env").read_text(), "LOCAL=1\n")

    def test_diverged_is_hard_locked(self):
        self.advance_remote()
        (self.repo / "local.txt").write_text("local\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "local commit")
        before = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        pulled = self.core.pull_ff(self.repo)
        self.assertFalse(pulled.ok)
        self.assertTrue(pulled.diverged)
        pushed = self.core.save_and_push(self.repo)
        self.assertFalse(pushed.ok)
        self.assertTrue(pushed.diverged)
        self.assertEqual(before, git(self.repo, "rev-parse", "HEAD").stdout.strip())

    def test_behind_with_dirty_file_points_to_pull_then_succeeds(self):
        self.advance_remote()
        (self.repo / "base.txt").write_text("dirty local\n", encoding="utf-8")
        result = self.core.save_and_push(self.repo)
        self.assertFalse(result.ok)
        self.assertEqual(result.stage, "needs_pull")
        self.assertTrue(self.core.pull_ff(self.repo).ok)
        self.assertTrue(self.core.save_and_push(self.repo).ok)

    # ---------------------------------------------------------------- safety
    def test_env_blocked_but_env_example_allowed(self):
        (self.repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
        result = self.core.save_and_push(self.repo)
        self.assertFalse(result.ok)
        self.assertEqual(result.stage, "blocked")
        (self.repo / ".env").unlink()
        (self.repo / ".env.example").write_text("SECRET=\n", encoding="utf-8")
        self.assertTrue(self.core.save_and_push(self.repo).ok)

    def test_env_example_with_real_token_blocked(self):
        (self.repo / ".env.example").write_text(
            f"TOKEN={FAKE_GITHUB_TOKEN}\n", encoding="utf-8"
        )
        result = self.core.save_and_push(self.repo)
        self.assertFalse(result.ok)
        self.assertTrue(any(f.kind == "secret" for f in result.findings))

    def test_secret_added_then_deleted_in_unpushed_commits_blocked(self):
        (self.repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
        git(self.repo, "add", "-f", ".env")
        git(self.repo, "commit", "-m", "oops")
        git(self.repo, "rm", ".env")
        git(self.repo, "commit", "-m", "remove env")
        result = self.core.save_and_push(self.repo)
        self.assertFalse(result.ok)
        self.assertEqual(result.stage, "blocked")
        self.assertTrue(any(f.path == ".env" and f.commit for f in result.findings))

    def test_secret_patterns_require_exact_shape_and_length(self):
        mentions = "ghp_abc sk-short github_pat_short BEGIN PRIVATE KEY AKIA123\n"
        self.assertEqual(scan_text("docs.md", mentions), [])
        exact = "\n".join(
            [
                FAKE_GITHUB_TOKEN,
                "github_pat_" + "B" * 82,
                "sk-proj-" + "C" * 48,
                "AKIA" + "D" * 16,
                "-----BEGIN " + "PRIVATE KEY-----",
            ]
        )
        findings = scan_text("config.py", exact)
        self.assertEqual(len([f for f in findings if f.kind == "secret"]), 5)
        for finding in findings:
            self.assertNotIn(FAKE_GITHUB_TOKEN, str(finding.public_dict()))

    def test_scanner_does_not_block_its_own_source(self):
        for name in ("safety.py", "git_core.py"):
            text = (ROOT / name).read_text(encoding="utf-8")
            secrets = [f for f in scan_text(name, text) if f.kind == "secret"]
            self.assertEqual(secrets, [], name)

    def test_false_positive_ignore_is_per_occurrence_and_confirmed(self):
        allowlist = SecretAllowlist(self.base / "allowlist.json")
        core = GitCore(allowlist=allowlist)
        (self.repo / "config.py").write_text(
            f'TOKEN = "{FAKE_GITHUB_TOKEN}"  # fixture\n', encoding="utf-8"
        )
        status = core.status(self.repo)
        findings = [f for f in core.scan_worktree(status) if f.kind == "secret"]
        self.assertEqual(len(findings), 1)
        with self.assertRaises(PermissionError):
            allowlist.add(self.repo, findings[0], confirmed=False)
        allowlist.add(self.repo, findings[0], confirmed=True)
        self.assertEqual(
            [f for f in core.scan_worktree(core.status(self.repo)) if f.kind == "secret"],
            [],
        )
        # Same line copied to another file is a new occurrence.
        (self.repo / "copy.py").write_text(
            f'TOKEN = "{FAKE_GITHUB_TOKEN}"  # fixture\n', encoding="utf-8"
        )
        copied = [f for f in core.scan_worktree(core.status(self.repo)) if f.kind == "secret"]
        self.assertEqual([f.path for f in copied], ["copy.py"])

    def test_markdown_equals_line_is_not_conflict(self):
        self.assertEqual(scan_text("README.md", "Title\n=======\n\nBody\n"), [])
        conflict = "<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> branch\n"
        findings = scan_text("file.txt", conflict)
        self.assertTrue(any(f.kind == "conflict" for f in findings))

    def test_node_modules_blocked_and_gitignore_flow(self):
        package = self.repo / "node_modules" / "pkg"
        package.mkdir(parents=True)
        (package / "index.js").write_text("x\n", encoding="utf-8")
        (self.repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
        result = self.core.save_and_push(self.repo)
        self.assertFalse(result.ok)
        paths = ["node_modules/pkg/index.js", ".env"]
        self.assertEqual(
            self.core.preview_gitignore_lines(paths), ["/node_modules/", "/.env"]
        )
        with self.assertRaises(PermissionError):
            self.core.add_to_gitignore(self.repo, paths, confirmed=False)
        added = self.core.add_to_gitignore(self.repo, paths, confirmed=True)
        self.assertEqual(added, ["/node_modules/", "/.env"])
        changed_paths = {item.path for item in self.core.status(self.repo).changed}
        self.assertEqual(changed_paths, {".gitignore"})
        with self.assertRaises(ValueError):
            self.core.add_to_gitignore(self.repo, ["base.txt"], confirmed=True)

    def test_large_file_needs_confirmation(self):
        big = self.repo / "big.bin"
        with big.open("wb") as handle:
            handle.truncate(51 * 1024 * 1024)
        result = self.core.save_and_push(self.repo)
        self.assertFalse(result.ok)
        self.assertTrue(result.needs_confirmation)

    # ------------------------------------------------------------ state gate
    def test_detached_head_locked(self):
        git(self.repo, "checkout", "--detach", "HEAD")
        status = self.core.status(self.repo)
        self.assertTrue(any(issue.code == "detached_head" for issue in status.issues))
        self.assertFalse(self.core.save_and_push(self.repo).ok)

    def test_merge_conflict_locked(self):
        git(self.repo, "checkout", "-b", "side")
        (self.repo / "shared.txt").write_text("side\n", encoding="utf-8")
        git(self.repo, "commit", "-am", "side")
        git(self.repo, "checkout", "main")
        (self.repo / "shared.txt").write_text("main\n", encoding="utf-8")
        git(self.repo, "commit", "-am", "main change")
        git(self.repo, "merge", "side", check=False)
        status = self.core.status(self.repo)
        self.assertTrue(status.issues)
        self.assertFalse(self.core.save_and_push(self.repo).ok)

    def test_index_lock_guidance_and_app_does_not_delete_it(self):
        lock = self.repo / ".git" / "index.lock"
        lock.write_text("", encoding="utf-8")
        status = self.core.status(self.repo)
        issue = next(issue for issue in status.issues if issue.code == "index_lock")
        self.assertIn("không còn tiến trình Git", issue.guidance)
        self.assertIn(str(lock), issue.guidance)
        self.assertFalse(self.core.save_and_push(self.repo).ok)
        self.assertTrue(lock.exists())

    def test_no_origin_badge_and_no_commit(self):
        git(self.repo, "remote", "remove", "origin")
        (self.repo / "local.txt").write_text("local\n", encoding="utf-8")
        status = self.core.status(self.repo)
        self.assertEqual(status.badge, "Chưa gắn GitHub")
        result = self.core.save_and_push(self.repo)
        self.assertFalse(result.ok)
        self.assertEqual(result.stage, "no_origin")
        self.assertEqual(self.core.status(self.repo).unpushed_commits, 1)

    # ---------------------------------------------- progress, cancel, network
    def test_noninteractive_environment(self):
        env = GitRunner()._env()
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["SSH_ASKPASS_REQUIRE"], "never")
        if "GIT_SSH_COMMAND" in env:
            self.assertIn("BatchMode=yes", env["GIT_SSH_COMMAND"])

    def test_push_longer_than_inactivity_limit_succeeds_with_progress(self):
        core = self.fake_git("slow_push", seconds="2.5")
        (self.repo / "slow.txt").write_text("slow\n", encoding="utf-8")
        started = time.monotonic()
        result = core.save_and_push(self.repo, inactivity_timeout=1.0)
        self.assertTrue(result.ok, result.message)
        self.assertGreater(time.monotonic() - started, 2.5)

    @unittest.skipUnless(
        os.environ.get("GIT1CLICK_LONG_TEST") == "1",
        "set GIT1CLICK_LONG_TEST=1 for the real >120s push test",
    )
    def test_push_longer_than_120_seconds_succeeds_with_progress(self):
        core = self.fake_git("slow_push", seconds="125")
        (self.repo / "very-slow.txt").write_text("slow\n", encoding="utf-8")
        started = time.monotonic()
        result = core.save_and_push(self.repo)  # default: 120s without progress
        self.assertTrue(result.ok, result.message)
        self.assertGreater(time.monotonic() - started, 120)

    def test_push_stops_after_no_progress(self):
        core = self.fake_git("hang_push", seconds="30")
        (self.repo / "hang.txt").write_text("hang\n", encoding="utf-8")
        started = time.monotonic()
        result = core.save_and_push(self.repo, inactivity_timeout=0.5)
        self.assertFalse(result.ok)
        self.assertTrue(result.partial)
        self.assertEqual(result.error_kind, "no_progress")
        self.assertLess(time.monotonic() - started, 10)

    def test_network_cut_mid_push_reports_partial_then_retry_pushes_only(self):
        core = self.fake_git("push_network_cut")
        (self.repo / "cut.txt").write_text("cut\n", encoding="utf-8")
        result = core.save_and_push(self.repo)
        self.assertFalse(result.ok)
        self.assertTrue(result.committed)
        self.assertFalse(result.pushed)
        self.assertTrue(result.partial)
        self.assertEqual(result.message, "Đã lưu trên máy, chưa lên GitHub.")
        commits_before = git(self.repo, "rev-list", "--count", "HEAD").stdout.strip()
        retry = self.core.save_and_push(self.repo)
        self.assertTrue(retry.ok, retry.message)
        self.assertFalse(retry.committed)
        self.assertEqual(
            commits_before, git(self.repo, "rev-list", "--count", "HEAD").stdout.strip()
        )

    def test_fetch_network_failure_offers_local_only_with_warning(self):
        core = self.fake_git("fetch_network")
        (self.repo / "offline.txt").write_text("offline\n", encoding="utf-8")
        result = core.save_and_push(self.repo)
        self.assertFalse(result.ok)
        self.assertTrue(result.offer_local_only)
        self.assertIn("lệch hai hướng", result.warning)
        unconfirmed = core.commit_local_only(self.repo)
        self.assertTrue(unconfirmed.needs_confirmation)
        saved = core.commit_local_only(self.repo, confirmed_warning=True)
        self.assertTrue(saved.ok, saved.message)
        self.assertTrue(saved.committed)
        self.assertFalse(saved.pushed)
        self.assertEqual(saved.message, "Đã lưu trên máy, chưa lên GitHub.")

    def test_close_app_during_push_asks_then_cancel_closes(self):
        core = self.fake_git("slow_push", seconds="30")
        (self.repo / "closing.txt").write_text("closing\n", encoding="utf-8")
        outcome = {}

        def run_push():
            outcome["result"] = core.save_and_push(self.repo)

        thread = threading.Thread(target=run_push)
        thread.start()
        deadline = time.time() + 10
        while time.time() < deadline:
            current = core.operations.current
            if current and current["kind"] == "push":
                break
            time.sleep(0.05)
        self.assertEqual(core.operations.current["kind"], "push")
        close = core.operations.request_close()
        self.assertEqual(close["action"], "ask")
        self.assertEqual(close["kind"], "push")
        self.assertIn("Hủy thao tác rồi đóng", close["choices"])
        self.assertTrue(core.operations.cancel_current())
        thread.join(timeout=15)
        self.assertFalse(thread.is_alive())
        self.assertTrue(outcome["result"].cancelled)
        self.assertTrue(outcome["result"].partial)
        self.assertEqual(core.operations.request_close()["action"], "close")

    # --------------------------------------- phase 1 fixes, one test per bug
    def test_unpushed_scan_per_commit_path_blob_tuple(self):
        # Same blob first at a safe path, then at .env: rev-list --objects
        # would report the blob once with a single path and could miss .env.
        (self.repo / "safe.txt").write_text("hello\n", encoding="utf-8")
        git(self.repo, "add", "safe.txt")
        git(self.repo, "commit", "-m", "safe")
        (self.repo / ".env").write_text("hello\n", encoding="utf-8")
        git(self.repo, "add", "-f", ".env")
        git(self.repo, "commit", "-m", "env same blob")
        env_commit = git(self.repo, "rev-parse", "--short=12", "HEAD").stdout.strip()
        findings = self.core.scan_unpushed(self.core.status(self.repo))
        env_findings = [f for f in findings if f.path == ".env"]
        self.assertTrue(env_findings)
        self.assertEqual(env_findings[0].commit, env_commit)
        self.assertFalse(self.core.save_and_push(self.repo).ok)

    def test_large_unpushed_blob_warns_unscanned(self):
        big = self.repo / "big.txt"
        big.write_text("x" * 1024 + "\n", encoding="utf-8")
        with big.open("a", encoding="utf-8") as handle:
            for _ in range(6 * 1024):
                handle.write("y" * 1024 + "\n")
        git(self.repo, "add", "big.txt")
        git(self.repo, "commit", "-m", "big")
        findings = self.core.scan_unpushed(self.core.status(self.repo))
        unscanned = [f for f in findings if f.kind == "unscanned"]
        self.assertTrue(unscanned)
        self.assertEqual(unscanned[0].severity, "warn")
        result = self.core.save_and_push(self.repo)
        self.assertFalse(result.ok)
        self.assertTrue(result.needs_confirmation)
        self.assertTrue(self.core.save_and_push(self.repo, confirm_large=True).ok)

    def test_diff_tree_failure_blocks_push(self):
        (self.repo / "normal.txt").write_text("normal\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "normal")
        core = self.fake_git("diff_tree_fail")
        result = core.save_and_push(self.repo)
        self.assertFalse(result.ok)
        self.assertEqual(result.stage, "blocked")
        self.assertTrue(any(f.kind == "unscanned" for f in result.findings))

    def test_cat_file_failure_blocks_push(self):
        (self.repo / "normal.txt").write_text("normal\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "normal")
        core = self.fake_git("cat_file_fail")
        result = core.save_and_push(self.repo)
        self.assertFalse(result.ok)
        self.assertEqual(result.stage, "blocked")
        self.assertTrue(any(f.kind == "unscanned" for f in result.findings))

    def test_configured_upstream_missing_counts_as_no_upstream(self):
        empty_remote = self.base / "empty.git"
        git(self.base, "init", "--bare", "-b", "main", str(empty_remote))
        clone = self.base / "empty-clone"
        git(self.base, "clone", str(empty_remote), str(clone))
        git(clone, "config", "user.name", "Test")
        git(clone, "config", "user.email", "test@example.com")
        (clone / "first.txt").write_text("first\n", encoding="utf-8")
        status = self.core.status(clone)
        self.assertIsNone(status.upstream)
        result = self.core.save_and_push(clone)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(self.core.status(clone).upstream, "origin/main")

    def test_commit_after_git_rm(self):
        git(self.repo, "rm", "base.txt")
        result = self.core.save_and_push(self.repo)
        self.assertTrue(result.ok, result.message)
        tree = git(self.repo, "ls-tree", "--name-only", "HEAD").stdout
        self.assertNotIn("base.txt", tree)

    def test_commit_after_git_mv(self):
        git(self.repo, "mv", "base.txt", "renamed.txt")
        result = self.core.save_and_push(self.repo)
        self.assertTrue(result.ok, result.message)
        tree = git(self.repo, "ls-tree", "--name-only", "HEAD").stdout
        self.assertIn("renamed.txt", tree)
        self.assertNotIn("base.txt", tree)

    def test_literal_pathspec_filename_with_glob_chars(self):
        (self.repo / "[a].txt").write_text("literal\n", encoding="utf-8")
        result = self.core.save_and_push(self.repo)
        self.assertTrue(result.ok, result.message)
        tree = git(self.repo, "ls-tree", "--name-only", "HEAD").stdout
        self.assertIn("[a].txt", tree)

    def test_git_status_failure_badge_and_write_lock(self):
        (self.repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        core = self.fake_git("status_fail")
        status = core.status(self.repo)
        self.assertEqual(status.badge, "Cần xử lý")
        self.assertFalse(status.can_write)
        self.assertTrue(any(i.code == "status_error" for i in status.issues))
        result = core.save_and_push(self.repo)
        self.assertFalse(result.ok)
        self.assertEqual(result.stage, "locked")

    def test_untrack_keeps_file_on_disk(self):
        (self.repo / ".env").write_text("SECRET=x\n", encoding="utf-8")
        git(self.repo, "add", "-f", ".env")
        git(self.repo, "commit", "-m", "add env")
        result = self.core.untrack_file(self.repo, ".env")
        self.assertTrue(result.ok, result.message)
        self.assertTrue((self.repo / ".env").exists())
        tracked = git(self.repo, "ls-files").stdout
        self.assertNotIn(".env", tracked.splitlines())
        self.assertIn("đổi/thu hồi key", result.message)

    def test_remove_index_lock(self):
        lock = self.repo / ".git" / "index.lock"
        lock.write_text("", encoding="utf-8")
        result = self.core.remove_index_lock(self.repo)
        self.assertTrue(result.ok, result.message)
        self.assertFalse(lock.exists())

    def test_merge_trial_clean_pushes_main(self):
        (self.repo / "local.txt").write_text("local\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "local")
        self.advance_remote()
        result = self.core.merge_trial(self.repo)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.stage, "merged")
        self.assertTrue((self.repo / "remote.txt").exists())
        remote_log = git(self.remote, "log", "--oneline", "main").stdout
        self.assertIn("local", remote_log)

    def test_merge_trial_conflict_aborts_and_pushes_branch(self):
        (self.repo / "shared.txt").write_text("local v2\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "local shared")
        self.advance_remote("shared.txt", "remote v2\n")
        result = self.core.merge_trial(self.repo)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.stage, "conflict_branch")
        # Repo back to exact prior state: clean, local content intact.
        self.assertEqual(
            (self.repo / "shared.txt").read_text(encoding="utf-8"),
            "local v2\n",
        )
        self.assertEqual(git(self.repo, "status", "--porcelain").stdout, "")
        branches = git(self.remote, "branch", "--list").stdout
        self.assertIn("git1click-gop-", branches)

    def test_merge_trial_requires_saved(self):
        (self.repo / "base.txt").write_text("dirty\n", encoding="utf-8")
        result = self.core.merge_trial(self.repo)
        self.assertFalse(result.ok)
        self.assertEqual(result.stage, "dirty")

    def test_sanitize_masks_url_credentials(self):
        from git_core import sanitize

        cleaned = sanitize(
            "fatal: https://duck:s3cr3t-value@github.com/duck/repo.git"
        )
        self.assertNotIn("s3cr3t-value", cleaned)
        self.assertIn("[đã che]@github.com", cleaned)
        cleaned = sanitize(
            "remote: https://x-access-token:tok123@github.com/a/b.git"
        )
        self.assertNotIn("tok123", cleaned)

    def test_runner_env_has_no_bin_false_on_windows(self):
        from git_core import GitRunner
        import os as _os

        env = GitRunner()._env()
        if _os.name == "nt":
            self.assertNotEqual(env["GIT_ASKPASS"], "/bin/false")
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")

    def test_star_env_blocked_sample_env_allowed(self):
        (self.repo / "prod.env").write_text("SECRET=1\n", encoding="utf-8")
        result = self.core.save_and_push(self.repo)
        self.assertFalse(result.ok)
        self.assertEqual(result.stage, "blocked")
        (self.repo / "prod.env").unlink()
        (self.repo / "prod.env.example").write_text("SECRET=\n", encoding="utf-8")
        (self.repo / ".env.production.example").write_text(
            "SECRET=\n", encoding="utf-8"
        )
        (self.repo / "sample.env").write_text("SECRET=\n", encoding="utf-8")
        self.assertTrue(self.core.save_and_push(self.repo).ok)

    def test_encrypted_and_pgp_private_key_headers(self):
        text = (
            "-----BEGIN ENCRYPTED " + "PRIVATE KEY-----\n"
            "-----BEGIN PGP " + "PRIVATE KEY BLOCK-----\n"
        )
        findings = [f for f in scan_text("keys.txt", text) if f.kind == "secret"]
        self.assertEqual(len(findings), 2)

    def test_staged_new_file_not_tracked_with_unstage_guidance(self):
        (self.repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
        git(self.repo, "add", "-f", ".env")
        status = self.core.status(self.repo)
        item = next(i for i in status.changed if i.path == ".env")
        self.assertTrue(item.staged)
        self.assertFalse(item.in_head)
        self.assertFalse(item.tracked)
        findings = [f for f in self.core.scan_worktree(status) if f.path == ".env"]
        self.assertTrue(findings)
        self.assertFalse(findings[0].can_gitignore)
        self.assertIn("git restore --staged", findings[0].guidance)
        self.assertIn("còn nguyên trên máy", findings[0].guidance)
        with self.assertRaises(ValueError):
            self.core.add_to_gitignore(self.repo, [".env"], confirmed=True)
        git(self.repo, "restore", "--staged", ".env")
        self.assertTrue((self.repo / ".env").exists())
        added = self.core.add_to_gitignore(self.repo, [".env"], confirmed=True)
        self.assertEqual(added, ["/.env"])

    def test_slow_commit_not_killed_by_local_timeout(self):
        core = self.fake_git("slow_commit", seconds="2.5", local_timeout=1.0)
        (self.repo / "slow-commit.txt").write_text("slow\n", encoding="utf-8")
        started = time.monotonic()
        result = core.save_and_push(self.repo)
        self.assertTrue(result.ok, result.message)
        self.assertGreater(time.monotonic() - started, 2.5)

    def test_slow_merge_not_killed_by_local_timeout(self):
        self.advance_remote()
        core = self.fake_git("slow_merge", seconds="2.5", local_timeout=1.0)
        started = time.monotonic()
        result = core.pull_ff(self.repo)
        self.assertTrue(result.ok, result.message)
        self.assertGreater(time.monotonic() - started, 2.5)
        self.assertTrue((self.repo / "remote.txt").exists())

    def test_cancel_commit(self):
        core = self.fake_git("hang_commit", seconds="30")
        (self.repo / "cancel-commit.txt").write_text("x\n", encoding="utf-8")
        before = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        outcome = {}
        thread = threading.Thread(
            target=lambda: outcome.setdefault("result", core.save_and_push(self.repo))
        )
        thread.start()
        deadline = time.time() + 15
        while time.time() < deadline:
            current = core.operations.current
            if current and current["kind"] == "commit":
                break
            time.sleep(0.05)
        self.assertEqual(core.operations.current["kind"], "commit")
        self.assertTrue(core.operations.cancel_current())
        thread.join(timeout=15)
        self.assertFalse(thread.is_alive())
        self.assertFalse(outcome["result"].ok)
        self.assertEqual(before, git(self.repo, "rev-parse", "HEAD").stdout.strip())

    def test_cancel_merge(self):
        self.advance_remote()
        core = self.fake_git("hang_merge", seconds="30")
        before = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        outcome = {}
        thread = threading.Thread(
            target=lambda: outcome.setdefault("result", core.pull_ff(self.repo))
        )
        thread.start()
        deadline = time.time() + 15
        while time.time() < deadline:
            current = core.operations.current
            if current and current["kind"] == "merge":
                break
            time.sleep(0.05)
        self.assertEqual(core.operations.current["kind"], "merge")
        self.assertTrue(core.operations.cancel_current())
        thread.join(timeout=15)
        self.assertFalse(thread.is_alive())
        self.assertTrue(outcome["result"].cancelled)
        self.assertEqual(before, git(self.repo, "rev-parse", "HEAD").stdout.strip())
        self.assertFalse((self.repo / ".git" / "MERGE_HEAD").exists())

    def test_rm_cached_ignored_file_not_added_back(self):
        (self.repo / ".gitignore").write_text("base.txt\n", encoding="utf-8")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-m", "ignore base")
        git(self.repo, "push")
        git(self.repo, "rm", "--cached", "base.txt")
        self.assertTrue((self.repo / "base.txt").exists())
        result = self.core.save_and_push(self.repo)
        self.assertTrue(result.ok, result.message)
        tree = git(self.repo, "ls-tree", "--name-only", "HEAD").stdout
        self.assertNotIn("base.txt", tree)
        self.assertTrue((self.repo / "base.txt").exists())

    def test_gitlink_skipped_when_scanning_unpushed(self):
        nested = self.repo / "nested"
        nested.mkdir()
        git(nested, "init", "-b", "main")
        git(nested, "config", "user.name", "Test")
        git(nested, "config", "user.email", "test@example.com")
        (nested / "n.txt").write_text("nested\n", encoding="utf-8")
        git(nested, "add", ".")
        git(nested, "commit", "-m", "nested")
        git(self.repo, "add", "nested")
        git(self.repo, "commit", "-m", "add gitlink")
        findings = self.core.scan_unpushed(self.core.status(self.repo))
        self.assertEqual([f for f in findings if f.kind == "unscanned"], [])
        self.assertTrue(self.core.save_and_push(self.repo).ok)

    def test_untracked_nested_repo_blocked_before_staging(self):
        nested = self.repo / "nested"
        nested.mkdir()
        git(nested, "init", "-b", "main")
        git(nested, "config", "user.name", "Test")
        git(nested, "config", "user.email", "test@example.com")
        (nested / "n.txt").write_text("nested\n", encoding="utf-8")
        git(nested, "add", ".")
        git(nested, "commit", "-m", "nested")
        before = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        result = self.core.save_and_push(self.repo)
        self.assertFalse(result.ok)
        self.assertEqual(result.stage, "blocked")
        nested_findings = [f for f in result.findings if f.kind == "nested_repo"]
        self.assertTrue(nested_findings)
        self.assertIn("gitlink", nested_findings[0].reason)
        self.assertIn(".gitignore", nested_findings[0].guidance)
        # Nothing may be left in the index.
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-only").stdout, "")
        self.assertEqual(before, git(self.repo, "rev-parse", "HEAD").stdout.strip())

    def test_merge_scan_skips_path_and_blob_already_on_upstream(self):
        (self.repo / ".env").write_text("ALREADY=pushed\n", encoding="utf-8")
        git(self.repo, "add", "-f", ".env")
        git(self.repo, "commit", "-m", "env already upstream")
        git(self.repo, "push")
        git(self.repo, "checkout", "-b", "side", "HEAD~1")
        (self.repo / "side.txt").write_text("side\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "side")
        git(self.repo, "checkout", "main")
        git(self.repo, "merge", "--no-ff", "side", "-m", "merge side")
        findings = self.core.scan_unpushed(self.core.status(self.repo))
        self.assertEqual([f for f in findings if f.path == ".env"], [])
        self.assertTrue(self.core.save_and_push(self.repo).ok)

    def test_merge_scan_blocks_same_path_different_blob(self):
        (self.repo / "config.py").write_text("TOKEN = ''\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "clean config")
        git(self.repo, "push")
        git(self.repo, "checkout", "-b", "side", "HEAD~1")
        (self.repo / "side.txt").write_text("side\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "side")
        git(self.repo, "checkout", "main")
        git(self.repo, "merge", "--no-commit", "--no-ff", "side")
        (self.repo / "config.py").write_text(
            f'TOKEN = "{FAKE_GITHUB_TOKEN}"\n', encoding="utf-8"
        )
        git(self.repo, "add", "config.py")
        git(self.repo, "commit", "-m", "merge with changed config")
        result = self.core.save_and_push(self.repo)
        self.assertFalse(result.ok)
        self.assertEqual(result.stage, "blocked")
        self.assertTrue(
            any(f.path == "config.py" and f.kind == "secret" for f in result.findings)
        )

    def test_unreadable_git_dir_shows_needs_attention(self):
        bad = self.base / "bad-repo"
        (bad / ".git").mkdir(parents=True)
        (bad / ".git" / "HEAD").write_text("garbage\n", encoding="utf-8")
        (bad / "file.txt").write_text("x\n", encoding="utf-8")
        status = self.core.status(bad)
        self.assertEqual(status.badge, "Cần xử lý")
        self.assertFalse(status.can_write)
        self.assertTrue(any(i.code == "git_unreadable" for i in status.issues))
        self.assertFalse(self.core.save_and_push(bad).ok)

    def test_no_commit_yet_guidance_uses_rm_cached(self):
        fresh = self.base / "fresh"
        fresh.mkdir()
        git(fresh, "init", "-b", "main")
        git(fresh, "config", "user.name", "Test")
        git(fresh, "config", "user.email", "test@example.com")
        (fresh / ".env").write_text("SECRET=1\n", encoding="utf-8")
        git(fresh, "add", "-f", ".env")
        status = self.core.status(fresh)
        self.assertFalse(status.has_head_commit)
        findings = [f for f in self.core.scan_worktree(status) if f.path == ".env"]
        self.assertTrue(findings)
        self.assertIn("git rm --cached -- .env", findings[0].guidance)
        self.assertNotIn("restore --staged", findings[0].guidance)
        # The suggested command really works and keeps the file.
        git(fresh, "rm", "--cached", "--", ".env")
        self.assertTrue((fresh / ".env").exists())

    def test_busy_operation_reports_clearly_not_runtime_error(self):
        other = self.base / "other-project"
        other.mkdir()
        token = self.core.operations.begin("push", other)
        try:
            (self.repo / "busy.txt").write_text("busy\n", encoding="utf-8")
            result = self.core.save_and_push(self.repo)
            self.assertFalse(result.ok)
            self.assertEqual(result.stage, "busy")
            self.assertIn("Đang đẩy lên GitHub", result.message)
            self.assertIn("other-project", result.message)
            pulled = self.core.pull_ff(self.repo)
            self.assertEqual(pulled.stage, "busy")
        finally:
            self.core.operations.finish(token)

    def test_push_cut_and_cannot_verify_reports_unknown(self):
        core = self.fake_git("push_cut_then_fetch_fail")
        (self.repo / "unknown.txt").write_text("unknown\n", encoding="utf-8")
        result = core.save_and_push(self.repo)
        self.assertFalse(result.ok)
        self.assertEqual(result.stage, "push_unknown")
        self.assertTrue(result.committed)
        self.assertIn("chưa rõ đã lên GitHub hay chưa", result.message)
        self.assertNotIn("chưa lên GitHub.", result.message)

    def test_tracked_env_guidance_warns_history_and_rotate_key(self):
        (self.repo / ".env").write_text("SECRET=old\n", encoding="utf-8")
        git(self.repo, "add", "-f", ".env")
        git(self.repo, "commit", "-m", "env tracked")
        git(self.repo, "push")
        (self.repo / ".env").write_text("SECRET=new\n", encoding="utf-8")
        findings = [
            f
            for f in self.core.scan_worktree(self.core.status(self.repo))
            if f.path == ".env"
        ]
        self.assertTrue(findings)
        self.assertFalse(findings[0].can_gitignore)
        self.assertIn("lịch sử GitHub", findings[0].guidance)
        self.assertIn("đổi/thu hồi key", findings[0].guidance)

    def test_missing_folder_badge_needs_attention(self):
        missing = self.base / "khong-con-ton-tai"
        status = self.core.status(missing)
        self.assertEqual(status.badge, "Cần xử lý")
        self.assertFalse(status.can_write)
        self.assertTrue(any(i.code == "missing" for i in status.issues))

    def test_subfolder_is_not_repo_root_and_write_locked(self):
        sub = self.repo / "thu-muc-con"
        sub.mkdir()
        (sub / "file.txt").write_text("con\n", encoding="utf-8")
        status = self.core.status(sub)
        self.assertEqual(status.badge, "Cần xử lý")
        self.assertFalse(status.can_write)
        self.assertEqual(status.repo_root, str(self.repo))
        issue = next(i for i in status.issues if i.code == "not_repo_root")
        self.assertIn(str(self.repo), issue.guidance)
        self.assertIn("không tự git init lồng", issue.guidance)
        self.assertEqual(self.core.save_and_push(sub).stage, "locked")
        self.assertEqual(self.core.pull_ff(sub).stage, "locked")
        self.assertFalse((sub / ".git").exists())

    def test_history_and_github_url(self):
        self.assertEqual(len(self.core.history(self.repo)), 1)
        git(self.repo, "remote", "set-url", "origin", "git@github.com:duck/example.git")
        self.assertEqual(self.core.github_url(self.repo), "https://github.com/duck/example")


if __name__ == "__main__":
    unittest.main()
