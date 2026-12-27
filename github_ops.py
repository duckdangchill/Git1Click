"""Phase 3: create or attach a GitHub repo, without touching anything
before the checks pass.

Order matters and is deliberate: validate the name, check `gh` and the
login, check the repo name is free, scan everything that would be pushed,
and only then init / commit / create / attach / push.  A failure midway
reports exactly which steps already happened; nothing is deleted and no
origin is removed behind the user's back.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from git_core import BusyError, GitCore, OperationResult, sanitize
from safety import Finding, blocking, classify_path, scan_bytes, warnings

REPO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
GITHUB_URL_RE = re.compile(
    r"^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9][A-Za-z0-9._-]*?)(?:\.git)?/?$"
)

BASE_GITIGNORE = [".env", ".env.*", "!.env.example", "*.log", ".DS_Store"]
NODE_GITIGNORE = ["node_modules/", "dist/", "build/", ".next/"]
PYTHON_GITIGNORE = ["__pycache__/", ".venv/", "venv/", "*.pyc", ".pytest_cache/"]


@dataclass
class GhResult:
    ok: bool
    stdout: str = ""
    stderr: str = ""
    returncode: int = 0


class GhRunner:
    """Runs the GitHub CLI non-interactively; never asks for a password."""

    def __init__(
        self,
        gh_bin: str = "gh",
        *,
        extra_env: Optional[dict[str, str]] = None,
        timeout: float = 60.0,
    ) -> None:
        self.gh_bin = gh_bin
        self.extra_env = extra_env or {}
        self.timeout = timeout

    def available(self) -> bool:
        if "/" in self.gh_bin:
            return Path(self.gh_bin).exists()
        return shutil.which(self.gh_bin) is not None

    def run(self, args: list[str], cwd: str | Path) -> GhResult:
        env = dict(os.environ)
        env.update(
            {
                "GH_PROMPT_DISABLED": "1",
                "GH_NO_UPDATE_NOTIFIER": "1",
                "GIT_TERMINAL_PROMPT": "0",
                "LC_ALL": "C",
            }
        )
        env.update(self.extra_env)
        try:
            proc = subprocess.run(
                [self.gh_bin, *args],
                cwd=cwd,
                env=env,
                text=True,
                capture_output=True,
                timeout=self.timeout,
                creationflags=(
                    subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
                ),
            )
        except subprocess.TimeoutExpired:
            return GhResult(False, stderr="gh chạy quá lâu, app đã dừng nó.",
                            returncode=-1)
        except OSError as exc:
            return GhResult(False, stderr=str(exc), returncode=-1)
        return GhResult(
            proc.returncode == 0,
            stdout=sanitize(proc.stdout),
            stderr=sanitize(proc.stderr),
            returncode=proc.returncode,
        )


@dataclass
class GithubCheck:
    ok: bool
    message: str
    login: Optional[str] = None


@dataclass
class InitPreview:
    included: list[str] = field(default_factory=list)
    excluded: list[str] = field(default_factory=list)
    gitignore_additions: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    fingerprint: str = ""


def valid_repo_name(name: str) -> bool:
    return bool(REPO_NAME_RE.match(name)) and name not in {".", ".."}


def parse_github_url(url: str) -> Optional[tuple[str, str]]:
    match = GITHUB_URL_RE.match(url.strip())
    if not match:
        return None
    return match.group(1), match.group(2)


class GitHubOps:
    def __init__(self, core: GitCore, gh: Optional[GhRunner] = None) -> None:
        self.core = core
        self.gh = gh or GhRunner()

    # ---------------------------------------------------------------- checks
    def check_cli(self, cwd: str | Path) -> GithubCheck:
        if not self.gh.available():
            return GithubCheck(
                False,
                "Máy chưa có GitHub CLI (gh). Hãy cài lại app bằng trình "
                "cài đặt để nó tự cài gh, rồi bấm nút Đăng nhập GitHub.",
            )
        auth = self.gh.run(["auth", "status"], cwd)
        if not auth.ok:
            return GithubCheck(
                False,
                "Chưa đăng nhập GitHub. Bấm nút Đăng nhập GitHub trong "
                "app, nhập mã hiện trên màn hình vào trang GitHub mở ra.",
            )
        user = self.gh.run(["api", "user", "--jq", ".login"], cwd)
        login = user.stdout.strip() if user.ok else None
        if not login:
            return GithubCheck(
                False,
                "Không đọc được tài khoản GitHub. Bấm Đăng nhập GitHub "
                "trong app để đăng nhập lại.",
            )
        return GithubCheck(True, f"Đã đăng nhập GitHub: {login}", login=login)

    # -------------------------------------------------------------- accounts
    def list_accounts(self, cwd: str | Path) -> tuple[list[str], Optional[str]]:
        """All logged-in gh accounts and the active one, from gh itself."""
        result = self.gh.run(["auth", "status"], cwd)
        text = result.stdout + "\n" + result.stderr
        accounts: list[str] = []
        active: Optional[str] = None
        current: Optional[str] = None
        for line in text.splitlines():
            match = re.search(r"Logged in to \S+ account (\S+)", line)
            if match:
                current = match.group(1).strip("()")
                if current not in accounts:
                    accounts.append(current)
                continue
            if current and "Active account: true" in line:
                active = current
        if accounts and active is None:
            active = accounts[0]
        return accounts, active

    def login_web(self, cwd: str | Path, on_progress=None,
                  cancel_token=None) -> GhResult:
        """gh auth login --web, streamed, cancellable, no 60s timeout.

        The one-time code arrives through on_progress so the GUI can show
        it in-app. Afterwards gh auth setup-git wires HTTPS credentials.
        """
        if not self.gh.available():
            return GhResult(
                False,
                stderr="Máy chưa có GitHub CLI (gh) nên chưa đăng nhập "
                       "được. Cài lại app bằng trình cài đặt để nó tự "
                       "cài gh, rồi bấm Đăng nhập lại.",
                returncode=-1,
            )
        from git_core import GitRunner

        runner = GitRunner(
            self.gh.gh_bin,
            extra_env={
                **self.gh.extra_env,
                "GH_NO_UPDATE_NOTIFIER": "1",
            },
        )
        try:
            result = runner.run(
                ["auth", "login", "--web", "--git-protocol", "https",
                 "--hostname", "github.com"],
                cwd,
                progress=True,
                on_progress=on_progress,
                cancel_token=cancel_token,
                inactivity_timeout=600,
            )
        except Exception as exc:
            return GhResult(
                False,
                stderr=f"Đăng nhập gặp lỗi bất ngờ: {exc}. "
                       "Kiểm tra mạng rồi bấm Đăng nhập lại.",
                returncode=-1,
            )
        if result.cancelled:
            return GhResult(False, stderr="Đã hủy đăng nhập.", returncode=-1)
        if not result.ok:
            return GhResult(
                False, stdout=result.stdout, stderr=result.stderr,
                returncode=result.returncode,
            )
        setup = self.gh.run(["auth", "setup-git"], cwd)
        if not setup.ok:
            return GhResult(
                False,
                stderr="Đăng nhập xong nhưng không nối được Git với "
                       "GitHub: " + (setup.stderr or setup.stdout),
                returncode=setup.returncode,
            )
        return GhResult(True, stdout=result.stdout)

    def switch_account(self, cwd: str | Path, login: str) -> GhResult:
        result = self.gh.run(
            ["auth", "switch", "--hostname", "github.com", "--user", login],
            cwd,
        )
        if result.ok:
            self.gh.run(["auth", "setup-git"], cwd)
        return result

    def logout_account(self, cwd: str | Path, login: str) -> GhResult:
        return self.gh.run(
            ["auth", "logout", "--hostname", "github.com", "--user", login],
            cwd,
        )

    def identity_preview(
        self, cwd: str | Path
    ) -> tuple[Optional[tuple[str, str]], Optional[tuple[str, str]], str]:
        """(old, new, error): what syncing identity would change."""
        user = self.gh.run(["api", "user"], cwd)
        if not user.ok:
            return None, None, "Không đọc được tài khoản GitHub."
        try:
            data = json.loads(user.stdout)
        except ValueError:
            return None, None, "GitHub trả dữ liệu tài khoản không đọc được."
        login = str(data.get("login") or "")
        if not login:
            return None, None, "Tài khoản GitHub không có tên đăng nhập."
        name = str(data.get("name") or login)
        email = data.get("email") or (
            f"{data.get('id')}+{login}@users.noreply.github.com"
        )
        old_name = self.core._git(
            cwd, ["config", "--global", "--get", "user.name"]
        )
        old_email = self.core._git(
            cwd, ["config", "--global", "--get", "user.email"]
        )
        old = (
            old_name.stdout.strip() if old_name.ok else "",
            old_email.stdout.strip() if old_email.ok else "",
        )
        return old, (name, str(email)), ""

    def apply_identity(self, name: str, email: str) -> tuple[bool, str]:
        return self.core.set_identity(name, email)

    def sync_identity(self, cwd: str | Path) -> tuple[bool, str]:
        """Set commit name/email from the active GitHub account.

        Kept for tests/tools; the GUI asks first via identity_preview.
        """
        user = self.gh.run(["api", "user"], cwd)
        if not user.ok:
            return False, "Không đọc được tài khoản GitHub để đặt tên/email."
        try:
            data = json.loads(user.stdout)
        except ValueError:
            return False, "GitHub trả dữ liệu tài khoản không đọc được."
        login = str(data.get("login") or "")
        if not login:
            return False, "Tài khoản GitHub không có tên đăng nhập."
        name = str(data.get("name") or login)
        email = data.get("email")
        if not email:
            email = f"{data.get('id')}+{login}@users.noreply.github.com"
        return self.core.set_identity(name, str(email))

    # ----------------------------------------------------------------- clone
    def list_repos(self, cwd: str | Path) -> tuple[list[dict], str]:
        """Repos of the active account: [{name, url, private}]."""
        result = self.gh.run(
            ["repo", "list", "--limit", "100", "--json",
             "nameWithOwner,url,isPrivate"],
            cwd,
        )
        if not result.ok:
            return [], result.stderr or "Không đọc được danh sách repo."
        try:
            data = json.loads(result.stdout)
        except ValueError:
            return [], "GitHub trả danh sách repo không đọc được."
        repos = [
            {
                "name": item.get("nameWithOwner", ""),
                "url": item.get("url", ""),
                "private": bool(item.get("isPrivate")),
            }
            for item in data if item.get("nameWithOwner")
        ]
        return repos, ""

    def clone_repo(
        self, url: str, dest_parent: str | Path, *,
        on_progress=None, cancel_token=None,
    ) -> OperationResult:
        """Clone into dest_parent/<repo-name>; never overwrite files."""
        parsed = parse_github_url(url)
        if parsed is None:
            return OperationResult(
                False, "bad_url",
                "Link không phải repo GitHub hợp lệ.",
            )
        _owner, name = parsed
        parent = Path(dest_parent).expanduser()
        dest = parent / name
        if dest.exists() and any(dest.iterdir()):
            return OperationResult(
                False, "dest_not_empty",
                f"Thư mục {dest} đã có file, app không ghi đè. "
                "Hãy chọn thư mục khác.",
            )
        parent.mkdir(parents=True, exist_ok=True)
        result = self.core.runner.run(
            ["clone", "--progress", url, str(dest)],
            parent,
            progress=True,
            on_progress=on_progress,
            cancel_token=cancel_token,
            inactivity_timeout=120,
        )
        if result.cancelled:
            return OperationResult(
                False, "cancelled", "Đã hủy tải repo.",
                status=self.core.status(dest) if dest.exists() else None,
                cancelled=True,
            )
        if not result.ok:
            return OperationResult(
                False, "clone_failed",
                "Tải repo chưa được. Kiểm tra link, quyền truy cập "
                "và mạng rồi thử lại.",
                raw_error=result.stderr,
            )
        return OperationResult(
            True, "cloned", f"Đã tải {name} về {dest}.",
            status=self.core.status(dest),
        )

    def repo_exists(self, cwd: str | Path, owner: str, name: str) -> Optional[bool]:
        """True exists, False free, None could not tell."""
        result = self.gh.run(
            ["repo", "view", f"{owner}/{name}", "--json", "nameWithOwner"], cwd
        )
        if result.ok:
            return True
        text = (result.stderr + result.stdout).lower()
        if "not found" in text or "could not resolve" in text:
            return False
        return None

    # ------------------------------------------------------------- gitignore
    def suggest_gitignore(self, path: str | Path) -> list[str]:
        root = Path(path)
        lines = list(BASE_GITIGNORE)
        if (root / "package.json").exists():
            lines += NODE_GITIGNORE
        if any(
            (root / marker).exists()
            for marker in ("pyproject.toml", "requirements.txt", "setup.py",
                           "Pipfile")
        ):
            lines += PYTHON_GITIGNORE
        existing: set[str] = set()
        ignore_file = root / ".gitignore"
        if ignore_file.exists():
            existing = {
                line.strip()
                for line in ignore_file.read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines()
            }
        return [line for line in lines if line not in existing]

    def preview_init(self, path: str | Path) -> InitPreview:
        """Preview exactly what Git itself would add, via a temp git-dir.

        No hand-written .gitignore parser: a throwaway GIT_DIR with the
        real work tree lets `git ls-files --others --exclude-standard`
        apply the project's own .gitignore (negations, nested rules,
        global excludes) exactly as the later `git add` will. Suggested
        additions go into the temp dir's info/exclude for the preview.
        The folder itself is never touched.
        """
        root = Path(path)
        additions = self.suggest_gitignore(root)
        preview = InitPreview(gitignore_additions=additions)
        all_files: list[str] = []
        fingerprint_parts: list[str] = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d != ".git")
            for filename in sorted(filenames):
                full = Path(dirpath) / filename
                rel = full.relative_to(root).as_posix()
                all_files.append(rel)
                try:
                    stat = full.stat()
                    fingerprint_parts.append(
                        f"{rel}:{stat.st_size}:{stat.st_mtime_ns}"
                    )
                except OSError:
                    fingerprint_parts.append(f"{rel}:?")
        included: list[str] | None = None
        with tempfile.TemporaryDirectory(prefix="git1click-preview-") as tmp:
            git_dir = Path(tmp) / "gitdir"
            env = {
                "GIT_DIR": str(git_dir),
                "GIT_WORK_TREE": str(root),
            }
            runner = type(self.core.runner)(
                self.core.runner.git_bin,
                extra_env={**self.core.runner.extra_env, **env},
            )
            init = runner.run(["init", "-q", "-b", "main"], root)
            if init.ok:
                if additions:
                    exclude = git_dir / "info" / "exclude"
                    exclude.parent.mkdir(parents=True, exist_ok=True)
                    with exclude.open("a", encoding="utf-8") as handle:
                        handle.write("\n".join(additions) + "\n")
                listed = runner.run(
                    ["ls-files", "--others", "--exclude-standard", "-z"],
                    root,
                )
                if listed.ok:
                    included = sorted(
                        part for part in
                        listed.stdout_bytes.decode(
                            "utf-8", "surrogateescape"
                        ).split("\0")
                        if part
                    )
        if included is None:
            # Git itself failed: block rather than guess with a parser.
            preview.included = []
            preview.excluded = all_files
            preview.findings.append(Finding(
                kind="unscanned", path=".",
                reason="Không hỏi được Git danh sách file sẽ đưa lên, "
                       "app dừng để không đoán mò .gitignore.",
            ))
            preview.fingerprint = hashlib.sha256(
                "|".join(sorted(fingerprint_parts)).encode()
            ).hexdigest()
            return preview
        included_set = set(included)
        preview.included = included
        preview.excluded = [rel for rel in all_files if rel not in included_set]
        for rel in included:
            full = root / rel
            try:
                stat = full.stat()
                size = stat.st_size
            except OSError:
                size = None
            preview.findings.extend(
                classify_path(rel, size=size, tracked=False)
            )
            try:
                with full.open("rb") as handle:
                    data = handle.read(5 * 1024 * 1024 + 1)
            except OSError as exc:
                preview.findings.append(Finding(
                    kind="unscanned", path=rel,
                    reason=f"Không đọc được file để quét: {exc}",
                ))
                continue
            preview.findings.extend(
                scan_bytes(
                    rel, data, tracked=False,
                    allowlist=self.core.allowlist, repo_path=root,
                )
            )
        preview.fingerprint = hashlib.sha256(
            "|".join(sorted(fingerprint_parts)).encode()
        ).hexdigest()
        return preview

    # --------------------------------------------------------------- helpers
    def _busy(self, repo: str | Path, exc: BusyError) -> OperationResult:
        return self.core._busy_result(repo, exc)

    def _precheck_create(
        self, path: Path, name: str, steps: list[str]
    ) -> tuple[Optional[GithubCheck], Optional[OperationResult]]:
        if not valid_repo_name(name):
            return None, OperationResult(
                False, "invalid_name",
                "Tên repo GitHub chỉ gồm chữ, số, dấu chấm, gạch ngang và "
                "gạch dưới, tối đa 100 ký tự.",
                status=self.core.status(path), steps=steps,
            )
        check = self.check_cli(path)
        if not check.ok:
            return None, OperationResult(
                False, "gh_check", check.message,
                status=self.core.status(path), steps=steps,
            )
        steps.append(check.message)
        exists = self.repo_exists(path, check.login or "", name)
        if exists is True:
            return None, OperationResult(
                False, "name_exists",
                f"Repo {check.login}/{name} đã tồn tại trên GitHub. "
                "App không ghi đè repo có sẵn, hãy đổi tên khác.",
                status=self.core.status(path), steps=steps,
            )
        if exists is None:
            return None, OperationResult(
                False, "gh_check",
                "Không kiểm tra được tên repo có trống hay không, "
                "app dừng trước khi chạm vào thư mục.",
                status=self.core.status(path), steps=steps,
            )
        steps.append(f"Tên repo {check.login}/{name} còn trống.")
        return check, None

    def _warnings_gate(
        self, findings: list[Finding], confirm_large: bool,
        status, steps: list[str],
    ) -> Optional[OperationResult]:
        blocked = blocking(findings)
        if blocked:
            first = blocked[0]
            return OperationResult(
                False, "blocked",
                f"Bị chặn an toàn: {first.path} — {first.reason}. "
                "App dừng trước khi tạo repo, nên trên GitHub chưa có gì.",
                status=status, findings=findings, steps=steps,
            )
        soft = warnings(findings)
        if soft and not confirm_large:
            return OperationResult(
                False, "needs_confirmation", soft[0].reason,
                status=status, findings=findings,
                needs_confirmation=True, steps=steps,
            )
        return None

    def _create_remote_and_push(
        self, path: Path, name: str, private: bool, steps: list[str],
        *, committed: bool, commit_hash: Optional[str], on_progress=None,
    ) -> OperationResult:
        visibility = "--private" if private else "--public"
        token = self.core.operations.begin("push", path)
        try:
            created = self.gh.run(
                ["repo", "create", name, visibility,
                 "--source=.", "--remote=origin"],
                path,
            )
        finally:
            self.core.operations.finish(token)
        if not created.ok:
            return OperationResult(
                False, "create_failed",
                "Không tạo được repo GitHub. Các bước đã làm được ghi ở "
                "dưới, app không xóa gì cả.",
                status=self.core.status(path), committed=committed,
                commit_hash=commit_hash, partial=True,
                raw_error=created.stderr or created.stdout, steps=steps,
            )
        steps.append(
            f"Đã tạo repo GitHub {'Private' if private else 'Public'} "
            f"và gắn origin."
        )
        if private:
            # Verify with GitHub itself before any code leaves the machine.
            view = self.gh.run(
                ["repo", "view", name, "--json", "visibility"], path
            )
            visibility_seen = ""
            if view.ok:
                try:
                    visibility_seen = str(
                        json.loads(view.stdout).get("visibility", "")
                    ).upper()
                except (ValueError, AttributeError):
                    visibility_seen = ""
            if visibility_seen != "PRIVATE":
                return OperationResult(
                    False, "visibility_unverified",
                    "Repo đã tạo nhưng app không xác minh được nó là "
                    "Private"
                    + (f" (GitHub báo {visibility_seen})"
                       if visibility_seen else "")
                    + ". App dừng trước khi đẩy, chưa có code nào lên "
                    "GitHub. Hãy vào GitHub kiểm tra repo, đặt Private "
                    "nếu cần, rồi bấm nút chính để đẩy.",
                    status=self.core.status(path), committed=committed,
                    commit_hash=commit_hash, partial=True, steps=steps,
                )
            steps.append("Đã xác minh với GitHub: repo là Private.")
        status = self.core.status(path)
        pushed = self.core._push(status, on_progress=on_progress)
        new_status = self.core.status(path)
        if not pushed.ok:
            return OperationResult(
                False, "push_failed",
                "Đã tạo repo và gắn origin, nhưng chưa đẩy lên được. "
                "Bấm nút chính để đẩy lại.",
                status=new_status, committed=committed,
                commit_hash=commit_hash, partial=True,
                error_kind=pushed.error_kind, cancelled=pushed.cancelled,
                raw_error=pushed.stderr, steps=steps,
            )
        steps.append("Đã đẩy lên GitHub.")
        return OperationResult(
            True, "github_created",
            "Đã tạo repo GitHub và đẩy code lên.",
            status=new_status, committed=committed,
            commit_hash=commit_hash, pushed=True, steps=steps,
        )

    # ------------------------------------------------------ project chưa Git
    def init_and_create(
        self,
        path: str | Path,
        name: str,
        *,
        private: bool = True,
        confirm_large: bool = False,
        expected_fingerprint: Optional[str] = None,
        on_progress=None,
    ) -> OperationResult:
        try:
            return self._init_and_create(
                Path(path).expanduser(), name.strip(), private=private,
                confirm_large=confirm_large,
                expected_fingerprint=expected_fingerprint,
                on_progress=on_progress,
            )
        except BusyError as exc:
            return self._busy(path, exc)

    def _init_and_create(
        self, path: Path, name: str, *, private: bool, confirm_large: bool,
        expected_fingerprint: Optional[str], on_progress,
    ) -> OperationResult:
        steps: list[str] = []
        if not path.is_dir():
            return OperationResult(
                False, "missing", "Thư mục project không còn tồn tại.",
                status=self.core.status(path), steps=steps,
            )
        status = self.core.status(path)
        if status.is_git or status.issues:
            return OperationResult(
                False, "already_git",
                "Thư mục này đã có Git hoặc đang cần xử lý, "
                "không khởi tạo lại.",
                status=status, steps=steps,
            )
        _check, failure = self._precheck_create(path, name, steps)
        if failure:
            return failure
        for key in ("user.name", "user.email"):
            configured = self.core._git(path, ["config", "--global", "--get", key])
            if not configured.ok or not configured.stdout.strip():
                return OperationResult(
                    False, "git_config",
                    "Git chưa có tên/email để ghi vào commit. Hãy đặt một "
                    "lần bằng git config --global user.name và "
                    "git config --global user.email.",
                    status=status, steps=steps,
                )
        preview = self.preview_init(path)
        if expected_fingerprint and expected_fingerprint != preview.fingerprint:
            return OperationResult(
                False, "preview_changed",
                "File đã thay đổi so với danh sách xem trước. "
                "Hãy xem lại rồi bấm lại.",
                status=status, findings=preview.findings, steps=steps,
            )
        gate = self._warnings_gate(
            preview.findings, confirm_large, status, steps
        )
        if gate:
            return gate
        if not preview.included:
            return OperationResult(
                False, "nothing",
                "Không có file nào để đưa lên sau khi loại trừ .gitignore.",
                status=status, steps=steps,
            )
        steps.append(
            f"Đã quét {len(preview.included)} file sẽ đưa lên, "
            f"loại trừ {len(preview.excluded)} file theo .gitignore."
        )

        init = self.core._git(path, ["init", "-b", "main"])
        if not init.ok:
            return OperationResult(
                False, "init_failed", "Không khởi tạo được Git trong thư mục.",
                status=self.core.status(path), raw_error=init.stderr,
                steps=steps,
            )
        steps.append("Đã khởi tạo Git, branch main.")
        if preview.gitignore_additions:
            ignore_file = path / ".gitignore"
            existing = (
                ignore_file.read_text(encoding="utf-8", errors="replace")
                if ignore_file.exists() else ""
            )
            prefix = "" if not existing or existing.endswith("\n") else "\n"
            with ignore_file.open("a", encoding="utf-8") as handle:
                handle.write(
                    prefix + "\n".join(preview.gitignore_additions) + "\n"
                )
            steps.append("Đã ghi .gitignore đề xuất (không ghi đè dòng cũ).")
        status = self.core.status(path)
        # Scan exactly what Git is about to add, now that the real
        # .gitignore is in place; preview alone is not the last word.
        post_findings = self.core.scan_worktree(status)
        gate = self._warnings_gate(
            post_findings, confirm_large, status, steps
        )
        if gate:
            gate.partial = True
            return gate
        ok, commit_hash, error = self.core._commit_changes(
            status, "Khởi tạo project"
        )
        if not ok:
            return OperationResult(
                False, "commit", "Không tạo được commit đầu tiên.",
                status=self.core.status(path), raw_error=error,
                partial=True, steps=steps,
            )
        steps.append(f"Đã tạo commit đầu tiên {commit_hash or ''}.".strip())
        return self._create_remote_and_push(
            path, name, private, steps,
            committed=True, commit_hash=commit_hash, on_progress=on_progress,
        )

    # --------------------------------------------------- repo chưa có origin
    def create_for_existing(
        self,
        path: str | Path,
        name: str,
        *,
        private: bool = True,
        confirm_large: bool = False,
        expected_fingerprint: Optional[str] = None,
        on_progress=None,
    ) -> OperationResult:
        try:
            return self._create_for_existing(
                Path(path).expanduser(), name.strip(), private=private,
                confirm_large=confirm_large,
                expected_fingerprint=expected_fingerprint,
                on_progress=on_progress,
            )
        except BusyError as exc:
            return self._busy(path, exc)

    def _create_for_existing(
        self, path: Path, name: str, *, private: bool, confirm_large: bool,
        expected_fingerprint: Optional[str], on_progress,
    ) -> OperationResult:
        steps: list[str] = []
        status = self.core.status(path)
        if not status.is_git or status.issues:
            return OperationResult(
                False, "locked",
                status.issues[0].message if status.issues
                else "Project chưa có Git.",
                status=status, steps=steps,
            )
        if status.origin_url:
            return OperationResult(
                False, "has_origin", "Repo đã có origin rồi.",
                status=status, steps=steps,
            )
        _check, failure = self._precheck_create(path, name, steps)
        if failure:
            return failure
        status, failure = self.core._preflight(
            path, expected_fingerprint=expected_fingerprint,
            confirm_large=confirm_large,
        )
        if failure:
            failure.steps = steps
            return failure
        committed = False
        commit_hash: Optional[str] = None
        if status.changed:
            ok, commit_hash, error = self.core._commit_changes(
                status, self.core._default_message(status.changed)
            )
            if not ok:
                return OperationResult(
                    False, "commit", "Không lưu được trên máy.",
                    status=self.core.status(path), raw_error=error,
                    steps=steps,
                )
            committed = True
            steps.append("Đã lưu thay đổi trên máy.")
            status = self.core.status(path)
            gate = self._warnings_gate(
                self.core.scan_unpushed(status), confirm_large, status, steps
            )
            if gate:
                gate.committed = True
                gate.commit_hash = commit_hash
                gate.partial = True
                return gate
        return self._create_remote_and_push(
            path, name, private, steps,
            committed=committed, commit_hash=commit_hash,
            on_progress=on_progress,
        )

    def attach_existing(
        self,
        path: str | Path,
        url: str,
        *,
        confirm_large: bool = False,
        expected_fingerprint: Optional[str] = None,
        on_progress=None,
    ) -> OperationResult:
        try:
            return self._attach_existing(
                Path(path).expanduser(), url.strip(),
                confirm_large=confirm_large,
                expected_fingerprint=expected_fingerprint,
                on_progress=on_progress,
            )
        except BusyError as exc:
            return self._busy(path, exc)

    def _attach_existing(
        self, path: Path, url: str, *, confirm_large: bool,
        expected_fingerprint: Optional[str], on_progress,
    ) -> OperationResult:
        steps: list[str] = []
        parsed = parse_github_url(url)
        if parsed is None:
            return OperationResult(
                False, "invalid_url",
                "Link không phải repo GitHub hợp lệ. Hãy dán link dạng "
                "https://github.com/ten/repo.",
                status=self.core.status(path), steps=steps,
            )
        owner, repo_name = parsed
        status = self.core.status(path)
        if not status.is_git or status.issues:
            return OperationResult(
                False, "locked",
                status.issues[0].message if status.issues
                else "Project chưa có Git.",
                status=status, steps=steps,
            )
        if status.origin_url:
            return OperationResult(
                False, "has_origin", "Repo đã có origin rồi.",
                status=status, steps=steps,
            )
        status, failure = self.core._preflight(
            path, expected_fingerprint=expected_fingerprint,
            confirm_large=confirm_large,
        )
        if failure:
            failure.steps = steps
            return failure

        # Probe the remote before attaching anything.
        token = self.core.operations.begin("fetch", path)
        try:
            probe = self.core._git(
                path, ["ls-remote", "--heads", url],
                progress=True, cancel_token=token,
            )
        finally:
            self.core.operations.finish(token)
        if not probe.ok:
            return OperationResult(
                False, "fetch",
                self.core._network_failure_message(probe, "kiểm tra repo đích"),
                status=self.core.status(path), error_kind=probe.error_kind,
                cancelled=probe.cancelled, raw_error=probe.stderr,
                steps=steps,
            )
        remote_branches = [
            line.split("refs/heads/", 1)[1]
            for line in probe.stdout.splitlines()
            if "refs/heads/" in line
        ]
        steps.append(f"Đã kiểm tra repo đích {owner}/{repo_name}.")

        behind = 0
        if remote_branches:
            if not status.has_head_commit:
                return OperationResult(
                    False, "unrelated",
                    "Repo đích đã có lịch sử, máy chưa có commit nào. "
                    "App dừng để không trộn hai lịch sử.",
                    status=status, steps=steps,
                )
            token = self.core.operations.begin("fetch", path)
            try:
                fetched = self.core._git(
                    path,
                    ["fetch", "--progress", url,
                     "+refs/heads/*:refs/remotes/__git1click_probe/*"],
                    progress=True, cancel_token=token,
                )
            finally:
                self.core.operations.finish(token)
            try:
                if not fetched.ok:
                    return OperationResult(
                        False, "fetch",
                        self.core._network_failure_message(
                            fetched, "kéo thử lịch sử repo đích"
                        ),
                        status=self.core.status(path),
                        raw_error=fetched.stderr, steps=steps,
                    )
                related_branch: Optional[str] = None
                for branch in remote_branches:
                    base = self.core._git(
                        path,
                        ["merge-base", "HEAD",
                         f"refs/remotes/__git1click_probe/{branch}"],
                    )
                    if base.ok and base.stdout.strip():
                        related_branch = branch
                        break
                if related_branch is None:
                    return OperationResult(
                        False, "unrelated",
                        "Repo đích có lịch sử không liên quan tới lịch sử "
                        "trên máy. App khóa cứng, không force push và không "
                        "tự merge hai lịch sử lạ.",
                        status=self.core.status(path), steps=steps,
                    )
                counts = self.core._git(
                    path,
                    ["rev-list", "--left-right", "--count",
                     f"HEAD...refs/remotes/__git1click_probe/{related_branch}"],
                )
                if counts.ok:
                    parts = counts.stdout.split()
                    if len(parts) == 2:
                        behind = int(parts[1])
            finally:
                for branch in remote_branches:
                    self.core._git(
                        path,
                        ["update-ref", "-d",
                         f"refs/remotes/__git1click_probe/{branch}"],
                    )

        added = self.core._git(path, ["remote", "add", "origin", url])
        if not added.ok:
            return OperationResult(
                False, "attach_failed", "Không gắn được origin.",
                status=self.core.status(path), raw_error=added.stderr,
                steps=steps,
            )
        steps.append("Đã gắn origin.")
        fetched = self.core.fetch(path, on_progress=on_progress)
        if not fetched.ok:
            return OperationResult(
                False, "fetch",
                "Đã gắn origin nhưng chưa kiểm tra lại được GitHub.",
                status=self.core.status(path), partial=True,
                raw_error=fetched.stderr, steps=steps,
            )
        status = self.core.status(path)
        if behind or status.behind:
            return OperationResult(
                False, "needs_pull",
                "Đã gắn origin. GitHub có bản mới, hãy bấm Kéo bản mới về "
                "trước khi đẩy.",
                status=status, partial=True, behind=status.behind,
                steps=steps,
            )
        committed = False
        commit_hash: Optional[str] = None
        if status.changed:
            ok, commit_hash, error = self.core._commit_changes(
                status, self.core._default_message(status.changed)
            )
            if not ok:
                return OperationResult(
                    False, "commit",
                    "Đã gắn origin nhưng không lưu được trên máy.",
                    status=self.core.status(path), raw_error=error,
                    partial=True, steps=steps,
                )
            committed = True
            steps.append("Đã lưu thay đổi trên máy.")
            status = self.core.status(path)
        pushed = self.core._push(status, on_progress=on_progress)
        new_status = self.core.status(path)
        if not pushed.ok:
            return OperationResult(
                False, "push_failed",
                "Đã gắn origin, đã lưu trên máy, chưa lên GitHub.",
                status=new_status, committed=committed,
                commit_hash=commit_hash, partial=True,
                error_kind=pushed.error_kind, cancelled=pushed.cancelled,
                raw_error=pushed.stderr, steps=steps,
            )
        steps.append("Đã đẩy lên GitHub.")
        return OperationResult(
            True, "github_attached",
            "Đã gắn repo GitHub và đẩy code lên.",
            status=new_status, committed=committed,
            commit_hash=commit_hash, pushed=True, steps=steps,
        )
