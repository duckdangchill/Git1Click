import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from git_core import GitCore  # noqa: E402
from github_ops import GhRunner, GitHubOps, parse_github_url  # noqa: E402

REAL_GIT = shutil.which("git") or "/usr/bin/git"
FAKE_TOKEN = "ghp_" + "A" * 36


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


class GitHubOpsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="git-1-click-gh-")
        self.base = Path(self.tmp.name)
        self.remotes = self.base / "remotes"
        self.remotes.mkdir()
        self.core = GitCore()
        # Global git identity for the no-Git flow, isolated in the temp dir.
        self.home = self.base / "home"
        self.home.mkdir()
        env = {**os.environ, "HOME": str(self.home)}
        subprocess.run(
            [REAL_GIT, "config", "--global", "user.name", "Test"],
            env=env, check=True,
        )
        subprocess.run(
            [REAL_GIT, "config", "--global", "user.email", "test@example.com"],
            env=env, check=True,
        )
        self._old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.home)

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._old_home
        self.tmp.cleanup()

    def fake_gh(self, mode="ok"):
        wrapper = self.base / f"fake-gh-{mode}"
        wrapper.write_text(
            f"""#!/usr/bin/env python3
import os, subprocess, sys
mode = os.environ.get("FAKE_GH_MODE", "ok")
remotes = os.environ["FAKE_GH_REMOTES"]
args = sys.argv[1:]
with open(os.path.join(remotes, "calls.log"), "a") as handle:
    handle.write(" ".join(args) + "\\n")
if args[:2] == ["auth", "status"]:
    if mode == "not_logged_in":
        print("You are not logged into any GitHub hosts.", file=sys.stderr)
        raise SystemExit(1)
    print("github.com")
    print("  Logged in to github.com account duck (keyring)")
    print("  - Active account: true")
    print("  Logged in to github.com account duck2 (keyring)")
    print("  - Active account: false")
    raise SystemExit(0)
if args[:2] == ["auth", "login"]:
    print("! First copy your one-time code: ABCD-1234", file=sys.stderr)
    print("Logged in as duck", file=sys.stderr)
    raise SystemExit(0)
if args[:2] in (["auth", "setup-git"], ["auth", "switch"],
                ["auth", "logout"]):
    raise SystemExit(0)
if args[:2] == ["repo", "list"]:
    print('[{{"nameWithOwner": "duck/Git1Click",'
          ' "url": "https://github.com/duck/Git1Click",'
          ' "isPrivate": false}}]')
    raise SystemExit(0)
if args[:2] == ["api", "user"]:
    if "--jq" in args:
        print("duck")
    else:
        print('{{"login": "duck", "id": 42, "name": "Duck",'
              ' "email": null}}')
    raise SystemExit(0)
if args[:2] == ["repo", "view"]:
    marker = os.path.join(remotes, args[2].split("/")[-1] + ".visibility")
    if os.path.exists(marker):
        print('{{"visibility": "' + open(marker).read().strip() + '"}}')
        raise SystemExit(0)
    if mode == "name_exists":
        print('{{"nameWithOwner": "duck/taken"}}')
        raise SystemExit(0)
    print("GraphQL: Could not resolve to a Repository", file=sys.stderr)
    raise SystemExit(1)
if args[:2] == ["repo", "create"]:
    name = args[2]
    bare = os.path.join(remotes, name + ".git")
    subprocess.run([{REAL_GIT!r}, "init", "--bare", "-b", "main", bare],
                   check=True, capture_output=True)
    subprocess.run([{REAL_GIT!r}, "remote", "add", "origin", bare],
                   check=True, capture_output=True)
    with open(os.path.join(remotes, name + ".visibility"), "w") as handle:
        handle.write("PRIVATE" if "--private" in args else "PUBLIC")
    print(f"https://github.com/duck/{{name}}")
    raise SystemExit(0)
print("unknown fake gh command", args, file=sys.stderr)
raise SystemExit(2)
""",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        gh = GhRunner(
            str(wrapper),
            extra_env={"FAKE_GH_MODE": mode, "FAKE_GH_REMOTES": str(self.remotes)},
        )
        return GitHubOps(self.core, gh=gh)

    def make_local_repo(self, name="local-repo"):
        repo = self.base / name
        repo.mkdir()
        git(repo, "init", "-b", "main")
        git(repo, "config", "user.name", "Test")
        git(repo, "config", "user.email", "test@example.com")
        (repo / "app.py").write_text("print('hi')\n", encoding="utf-8")
        git(repo, "add", ".")
        git(repo, "commit", "-m", "init")
        return repo

    def test_preview_init_uses_git_gitignore_negation(self):
        # Hand-written parser got negations/nested rules wrong; Git itself
        # must decide. *.log ignored but keep.log negated back in.
        project = self.base / "negation"
        project.mkdir()
        (project / ".gitignore").write_text(
            "*.log\n!keep.log\nbuild/\n!build/keep.txt\n",
            encoding="utf-8",
        )
        (project / "a.log").write_text("x\n", encoding="utf-8")
        (project / "keep.log").write_text("x\n", encoding="utf-8")
        build = project / "build"
        build.mkdir()
        (build / "out.txt").write_text("x\n", encoding="utf-8")
        (build / "keep.txt").write_text("x\n", encoding="utf-8")
        (project / "app.py").write_text("print(1)\n", encoding="utf-8")
        preview = self.fake_gh().preview_init(project)
        self.assertIn("keep.log", preview.included)
        self.assertIn("a.log", preview.excluded)
        self.assertIn("app.py", preview.included)
        self.assertFalse((project / ".git").exists())

    def test_list_accounts_and_active(self):
        accounts, active = self.fake_gh().list_accounts(self.base)
        self.assertEqual(accounts, ["duck", "duck2"])
        self.assertEqual(active, "duck")

    def test_login_web_streams_code_and_setup_git(self):
        lines = []
        result = self.fake_gh().login_web(
            self.base, on_progress=lines.append
        )
        self.assertTrue(result.ok, result.stderr)
        self.assertTrue(any("ABCD-1234" in line for line in lines))
        calls = (self.remotes / "calls.log").read_text(encoding="utf-8")
        self.assertIn("auth login --web --git-protocol https", calls)
        self.assertIn("auth setup-git", calls)

    def test_switch_logout_and_sync_identity(self):
        ops = self.fake_gh()
        self.assertTrue(ops.switch_account(self.base, "duck2").ok)
        self.assertTrue(ops.logout_account(self.base, "duck2").ok)
        ok, _message = ops.sync_identity(self.base)
        self.assertTrue(ok)
        calls = (self.remotes / "calls.log").read_text(encoding="utf-8")
        self.assertIn("auth switch", calls)
        self.assertIn("auth logout", calls)

    def test_login_web_missing_gh_reports_clearly(self):
        from github_ops import GhRunner, GitHubOps

        ops = GitHubOps(self.core, gh=GhRunner("/khong/co/gh-nay"))
        result = ops.login_web(self.base)
        self.assertFalse(result.ok)
        self.assertIn("chưa có GitHub CLI", result.stderr)

    def test_identity_preview_shows_old_and_new(self):
        old, new, error = self.fake_gh().identity_preview(self.base)
        self.assertEqual(error, "")
        self.assertEqual(old, ("Test", "test@example.com"))
        self.assertEqual(new, ("Duck", "42+duck@users.noreply.github.com"))

    def test_list_repos(self):
        repos, error = self.fake_gh().list_repos(self.base)
        self.assertEqual(error, "")
        self.assertEqual(repos[0]["name"], "duck/Git1Click")

    def test_clone_refuses_non_empty_dest_and_bad_url(self):
        ops = self.fake_gh()
        dest = self.base / "parent" / "Git1Click"
        dest.mkdir(parents=True)
        (dest / "file.txt").write_text("x\n", encoding="utf-8")
        result = ops.clone_repo(
            "https://github.com/duck/Git1Click", self.base / "parent"
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.stage, "dest_not_empty")
        self.assertTrue((dest / "file.txt").exists())
        bad = ops.clone_repo("https://example.com/x/y", self.base)
        self.assertEqual(bad.stage, "bad_url")

    def test_clone_success_via_url_rewrite(self):
        import subprocess as sp

        remote = self.base / "src.git"
        sp.run([REAL_GIT, "init", "--bare", "-b", "main", str(remote)],
               check=True, capture_output=True)
        seed = self.make_local_repo("seed")
        git(seed, "push", str(remote), "main")
        # Rewrite the GitHub URL to the local bare remote for the test.
        config = self.base / "gitconfig-test"
        config.write_text(
            f'[url "file://{remote}"]\n'
            "\tinsteadOf = https://github.com/duck/src\n",
            encoding="utf-8",
        )
        self.core.runner.extra_env["GIT_CONFIG_GLOBAL"] = str(config)
        result = self.fake_gh().clone_repo(
            "https://github.com/duck/src", self.base / "downloads"
        )
        self.assertTrue(result.ok, result.message + result.raw_error)
        self.assertTrue(
            (self.base / "downloads" / "src" / "app.py").exists()
        )

    # ---------------------------------------------------------- chưa có Git
    def test_init_and_create_private_by_default(self):
        project = self.base / "du-an-moi"
        project.mkdir()
        (project / "package.json").write_text('{"name": "x"}\n', encoding="utf-8")
        (project / "index.js").write_text("console.log(1)\n", encoding="utf-8")
        (project / ".env").write_text("SECRET=1\n", encoding="utf-8")
        node_modules = project / "node_modules" / "pkg"
        node_modules.mkdir(parents=True)
        (node_modules / "index.js").write_text("x\n", encoding="utf-8")
        ops = self.fake_gh()
        preview = ops.preview_init(project)
        self.assertIn(".env", preview.excluded)
        self.assertIn("node_modules/pkg/index.js", preview.excluded)
        self.assertIn("node_modules/", preview.gitignore_additions)

        result = ops.init_and_create(
            project, "du-an-moi", expected_fingerprint=preview.fingerprint
        )
        self.assertTrue(result.ok, result.message + result.raw_error)
        self.assertTrue(result.pushed)
        calls = (self.remotes / "calls.log").read_text(encoding="utf-8")
        self.assertIn("repo create du-an-moi --private", calls)
        tree = git(project, "ls-tree", "--name-only", "-r", "HEAD").stdout
        self.assertIn("index.js", tree)
        self.assertIn(".gitignore", tree)
        self.assertNotIn(".env", tree)
        self.assertNotIn("node_modules", tree)
        self.assertEqual(self.core.status(project).badge, "Sạch")

    def test_name_exists_stops_before_init(self):
        project = self.base / "taken"
        project.mkdir()
        (project / "a.txt").write_text("a\n", encoding="utf-8")
        result = self.fake_gh("name_exists").init_and_create(project, "taken")
        self.assertFalse(result.ok)
        self.assertEqual(result.stage, "name_exists")
        self.assertFalse((project / ".git").exists())

    def test_not_logged_in_stops_before_touching_folder(self):
        project = self.base / "chua-dang-nhap"
        project.mkdir()
        (project / "a.txt").write_text("a\n", encoding="utf-8")
        result = self.fake_gh("not_logged_in").init_and_create(
            project, "chua-dang-nhap"
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.stage, "gh_check")
        self.assertIn("Đăng nhập GitHub", result.message)
        self.assertFalse((project / ".git").exists())
        self.assertFalse((project / ".gitignore").exists())

    def test_secret_in_code_blocks_before_init(self):
        project = self.base / "lo-key"
        project.mkdir()
        (project / "config.py").write_text(
            f'TOKEN = "{FAKE_TOKEN}"\n', encoding="utf-8"
        )
        result = self.fake_gh().init_and_create(project, "lo-key")
        self.assertFalse(result.ok)
        self.assertEqual(result.stage, "blocked")
        self.assertFalse((project / ".git").exists())

    def test_existing_gitignore_is_not_overwritten(self):
        project = self.base / "co-gitignore"
        project.mkdir()
        (project / ".gitignore").write_text("dong-cua-duck/\n", encoding="utf-8")
        (project / "main.py").write_text("print(1)\n", encoding="utf-8")
        (project / "requirements.txt").write_text("requests\n", encoding="utf-8")
        result = self.fake_gh().init_and_create(project, "co-gitignore")
        self.assertTrue(result.ok, result.message + result.raw_error)
        content = (project / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("dong-cua-duck/", content)
        self.assertIn("__pycache__/", content)

    # ----------------------------------------------------- repo chưa origin
    def test_create_for_existing_repo_keeps_history(self):
        repo = self.make_local_repo()
        before = git(repo, "rev-parse", "HEAD").stdout.strip()
        (repo / "new.txt").write_text("new\n", encoding="utf-8")
        status = self.core.status(repo)
        self.assertEqual(status.badge, "Chưa gắn GitHub")
        result = self.fake_gh().create_for_existing(
            repo, "local-repo", expected_fingerprint=status.fingerprint
        )
        self.assertTrue(result.ok, result.message + result.raw_error)
        log = git(repo, "log", "--format=%H").stdout
        self.assertIn(before, log)
        self.assertEqual(self.core.status(repo).badge, "Sạch")

    def test_github_url_parsing(self):
        self.assertEqual(
            parse_github_url("https://github.com/duck/empty-target"),
            ("duck", "empty-target"),
        )
        self.assertEqual(
            parse_github_url("git@github.com:duck/repo.git"),
            ("duck", "repo"),
        )
        self.assertIsNone(parse_github_url("https://example.com/duck/x"))
        self.assertIsNone(parse_github_url("khong-phai-link"))

    def test_attach_unrelated_history_is_blocked(self):
        repo = self.make_local_repo()
        other = self.base / "other-history"
        other.mkdir()
        git(other, "init", "-b", "main")
        git(other, "config", "user.name", "Test")
        git(other, "config", "user.email", "test@example.com")
        (other / "other.txt").write_text("other\n", encoding="utf-8")
        git(other, "add", ".")
        git(other, "commit", "-m", "unrelated")
        bare = self.remotes / "unrelated.git"
        git(self.base, "clone", "--bare", str(other), str(bare))

        ops = self.fake_gh()
        # The parser is tested separately; route the validated URL to the
        # local bare remote so the history guard runs for real.
        import github_ops

        real_parse = github_ops.parse_github_url
        github_ops.parse_github_url = lambda url: ("duck", "unrelated")
        try:
            result = ops.attach_existing(repo, str(bare))
        finally:
            github_ops.parse_github_url = real_parse
        self.assertFalse(result.ok)
        self.assertEqual(result.stage, "unrelated")
        self.assertIsNone(self.core.status(repo).origin_url)
        refs = git(repo, "for-each-ref", "--format=%(refname)").stdout
        self.assertNotIn("__git1click_probe", refs)

    def test_attach_empty_remote_pushes(self):
        repo = self.make_local_repo()
        bare = self.remotes / "empty.git"
        git(self.base, "init", "--bare", "-b", "main", str(bare))
        import github_ops

        real_parse = github_ops.parse_github_url
        github_ops.parse_github_url = lambda url: ("duck", "empty")
        try:
            result = self.fake_gh().attach_existing(repo, str(bare))
        finally:
            github_ops.parse_github_url = real_parse
        self.assertTrue(result.ok, result.message + result.raw_error)
        self.assertTrue(result.pushed)
        self.assertEqual(self.core.status(repo).badge, "Sạch")


if __name__ == "__main__":
    unittest.main()
