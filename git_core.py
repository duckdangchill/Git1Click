"""Core Git operations for Git 1 Click (phase 1, no GUI).

Safety invariants enforced here, not only in the future GUI:
- no reset/checkout/clean/stash/force-push/history-rewrite command exists;
- pull is fast-forward only and may run with dirty, non-overlapping files;
- diverged histories are hard-locked, never auto-merged;
- worktree files and every object in unpushed commits are scanned;
- fetch/push/pull stream --progress, have no total time limit, stop only
  after a configurable period with no progress, and can be cancelled;
- Git never waits for a password prompt.
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from safety import (
    SECRET_PATTERNS,
    Finding,
    SecretAllowlist,
    blocking,
    classify_path,
    scan_bytes,
    warnings,
)

LOCAL_ONLY_WARNING = (
    "Chưa kiểm tra được GitHub vì mất mạng. Nếu GitHub đã có commit mới, "
    "lưu trên máy bây giờ sẽ làm hai bên lệch hai hướng và app sẽ khóa cứng, "
    "không tự merge."
)

_NETWORK_HINTS = (
    "could not resolve host",
    "failed to connect",
    "connection timed out",
    "connection refused",
    "network is unreachable",
    "temporary failure in name resolution",
    "operation timed out",
    "connection reset",
    "early eof",
    "rpc failed",
)
_AUTH_HINTS = (
    "authentication failed",
    "permission denied",
    "could not read username",
    "terminal prompts disabled",
    "invalid username or password",
    "support for password authentication was removed",
    "publickey",
)


_URL_CREDENTIAL_RE = re.compile(r"(://[^/\s:@]+):([^/\s@]+)@")


def sanitize(text: str) -> str:
    """Remove anything shaped like a real secret from logs/errors.

    Covers secret-pattern matches and credentials embedded in URLs
    (https://user:token@github.com/...), which pattern scans miss.
    """
    cleaned = text or ""
    cleaned = _URL_CREDENTIAL_RE.sub(r"\1:[đã che]@", cleaned)
    for _pattern_id, _label, pattern in SECRET_PATTERNS:
        cleaned = pattern.sub("[đã che]", cleaned)
    return cleaned


class CancelToken:
    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()


@dataclass
class CommandResult:
    args: list[str]
    returncode: Optional[int]
    stdout: str = ""
    stderr: str = ""
    stdout_bytes: bytes = b""
    cancelled: bool = False
    no_progress_timeout: bool = False
    total_timeout: bool = False
    duration: float = 0.0

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.cancelled

    @property
    def error_kind(self) -> Optional[str]:
        if self.ok:
            return None
        if self.cancelled:
            return "cancelled"
        if self.no_progress_timeout:
            return "no_progress"
        lower = (self.stderr + "\n" + self.stdout).lower()
        if any(hint in lower for hint in _AUTH_HINTS):
            return "auth"
        if any(hint in lower for hint in _NETWORK_HINTS):
            return "network"
        return "git_error"


class GitRunner:
    """Runs Git without a shell and without any interactive prompt."""

    def __init__(
        self,
        git_bin: str = "git",
        *,
        local_timeout: float = 30.0,
        inactivity_timeout: float = 120.0,
        extra_env: Optional[dict[str, str]] = None,
    ) -> None:
        self.git_bin = git_bin
        self.local_timeout = local_timeout
        self.inactivity_timeout = inactivity_timeout
        self.extra_env = extra_env or {}

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env.update(
            {
                "GIT_TERMINAL_PROMPT": "0",
                # Never prompt: a failing askpass makes Git error out
                # instead of hanging. /bin/false does not exist on Windows.
                "GIT_ASKPASS": "false" if os.name == "nt" else "/bin/false",
                "SSH_ASKPASS": "false" if os.name == "nt" else "/bin/false",
                "SSH_ASKPASS_REQUIRE": "never",
                "GCM_INTERACTIVE": "never",
                "LC_ALL": "C",
            }
        )
        # Do not overwrite a user's own SSH command; the inactivity limit and
        # cancel button still protect the GUI in that case.
        if "GIT_SSH_COMMAND" not in env:
            env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes -o ConnectTimeout=10"
        env.update(self.extra_env)
        return env

    def run(
        self,
        args: list[str],
        cwd: str | Path,
        *,
        progress: bool = False,
        on_progress: Optional[Callable[[str], None]] = None,
        cancel_token: Optional[CancelToken] = None,
        input_text: Optional[str] = None,
        inactivity_timeout: Optional[float] = None,
        total_timeout: Optional[float] = None,
    ) -> CommandResult:
        """Run one Git command.

        progress=True means no total limit: the command may run for hours as
        long as output keeps arriving; it is stopped only after
        inactivity_timeout seconds with no output at all, or on cancel.
        """
        started = time.monotonic()
        last_activity = started
        inactivity_limit = (
            self.inactivity_timeout if inactivity_timeout is None else inactivity_timeout
        )
        if progress:
            total_limit = None
        elif total_timeout is None:
            total_limit = self.local_timeout
        elif total_timeout > 0:
            total_limit = total_timeout
        else:
            total_limit = None  # explicit 0: run until done or cancelled
        popen_kwargs: dict = {}
        if os.name == "nt":
            popen_kwargs["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP
                | subprocess.CREATE_NO_WINDOW
            )
        else:
            popen_kwargs["start_new_session"] = True
        proc = subprocess.Popen(
            [self.git_bin, *args],
            cwd=str(cwd),
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self._env(),
            **popen_kwargs,
        )
        if input_text is not None and proc.stdin is not None:
            try:
                proc.stdin.write(input_text.encode("utf-8"))
            except BrokenPipeError:
                pass
            finally:
                proc.stdin.close()

        # Reader threads, not selectors: selectors/os.read on pipes do not
        # work on Windows. One thread per stream, chunks via a queue-like
        # list guarded by a lock, activity timestamp shared.
        stdout_parts: list[bytes] = []
        stderr_parts: list[bytes] = []
        activity = {"at": time.monotonic()}
        lock = threading.Lock()

        def reader(stream, parts: list[bytes], is_stderr: bool) -> None:
            try:
                while True:
                    chunk = stream.read1(65536) if hasattr(stream, "read1") \
                        else stream.read(65536)
                    if not chunk:
                        break
                    with lock:
                        activity["at"] = time.monotonic()
                        parts.append(chunk)
                    if is_stderr and on_progress is not None:
                        on_progress(
                            sanitize(chunk.decode("utf-8", "replace"))
                        )
            except (OSError, ValueError):
                pass

        assert proc.stdout is not None and proc.stderr is not None
        threads = [
            threading.Thread(
                target=reader, args=(proc.stdout, stdout_parts, False),
                daemon=True,
            ),
            threading.Thread(
                target=reader, args=(proc.stderr, stderr_parts, True),
                daemon=True,
            ),
        ]
        for thread in threads:
            thread.start()

        cancelled = False
        no_progress = False
        total_timed_out = False
        kill_sent_at: Optional[float] = None

        def stop_tree(force: bool = False) -> None:
            """Stop the whole process tree on POSIX and Windows."""
            if proc.poll() is not None:
                return
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                return
            try:
                os.killpg(
                    proc.pid, signal.SIGKILL if force else signal.SIGTERM
                )
            except (ProcessLookupError, PermissionError, AttributeError):
                if force:
                    proc.kill()
                else:
                    proc.terminate()

        while proc.poll() is None:
            now = time.monotonic()
            if cancel_token is not None and cancel_token.cancelled \
                    and not cancelled:
                cancelled = True
                stop_tree()
                kill_sent_at = now
            if progress and not cancelled \
                    and now - activity["at"] >= inactivity_limit:
                no_progress = True
                stop_tree()
                kill_sent_at = now
            if total_limit is not None and now - started >= total_limit \
                    and not total_timed_out:
                total_timed_out = True
                stop_tree()
                kill_sent_at = now
            if kill_sent_at is not None and now - kill_sent_at >= 2.0 \
                    and proc.poll() is None:
                stop_tree(force=True)
                kill_sent_at = now + 3600  # do not loop on force kill
            time.sleep(0.05)

        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            stop_tree(force=True)
            proc.wait(timeout=5)
        for thread in threads:
            thread.join(timeout=2)
        for stream in (proc.stdout, proc.stderr):
            try:
                stream.close()
            except Exception:
                pass

        return CommandResult(
            args=[self.git_bin, *args],
            returncode=proc.returncode,
            stdout=b"".join(stdout_parts).decode("utf-8", "replace"),
            stdout_bytes=b"".join(stdout_parts),
            stderr=sanitize(b"".join(stderr_parts).decode("utf-8", "replace")),
            cancelled=cancelled,
            no_progress_timeout=no_progress,
            total_timeout=total_timed_out,
            duration=time.monotonic() - started,
        )


class BusyError(RuntimeError):
    """Another operation is already running; the GUI reports it, not crashes."""

    def __init__(self, current: dict):
        self.current = current
        super().__init__(
            f"Đang chạy {current['kind']} cho {current['repo']}, chưa chạy thêm được."
        )


class OperationManager:
    """Tracks the one network operation the GUI must ask about on close."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._current: Optional[dict] = None

    def begin(self, kind: str, repo: str | Path) -> CancelToken:
        with self._lock:
            if self._current is not None:
                raise BusyError(
                    {k: v for k, v in self._current.items() if k != "token"}
                )
            token = CancelToken()
            self._current = {
                "kind": kind,
                "repo": str(repo),
                "started_at": time.time(),
                "token": token,
            }
            return token

    def finish(self, token: CancelToken) -> None:
        with self._lock:
            if self._current is not None and self._current["token"] is token:
                self._current = None

    @property
    def current(self) -> Optional[dict]:
        with self._lock:
            if self._current is None:
                return None
            return {k: v for k, v in self._current.items() if k != "token"}

    @property
    def is_running(self) -> bool:
        return self.current is not None

    def cancel_current(self) -> bool:
        with self._lock:
            if self._current is None:
                return False
            self._current["token"].cancel()
            return True

    def request_close(self) -> dict:
        """What the GUI must do when the window close button is pressed."""
        current = self.current
        if current is None:
            return {"action": "close"}
        labels = {
            "push": "đẩy lên GitHub",
            "pull": "kéo bản mới về",
            "fetch": "kiểm tra GitHub",
            "commit": "lưu trên máy",
            "merge": "gộp bản mới về máy",
        }
        label = labels.get(current["kind"], current["kind"])
        return {
            "action": "ask",
            "kind": current["kind"],
            "repo": current["repo"],
            "message": (
                f"Đang {label}. Đóng app lúc này có thể ngắt thao tác giữa chừng. "
                "Tiếp tục chờ, hủy thao tác rồi đóng, hay ở lại app?"
            ),
            "choices": ["Tiếp tục chờ", "Hủy thao tác rồi đóng", "Ở lại app"],
        }


@dataclass
class ChangedFile:
    path: str
    status: str  # new | modified | deleted | renamed | untracked | unmerged
    old_path: Optional[str] = None
    size: int = 0
    additions: Optional[int] = None
    deletions: Optional[int] = None
    tracked: bool = True
    staged: bool = False
    in_head: bool = False
    nested_repo: bool = False
    mtime_ns: Optional[int] = None


@dataclass
class RepoIssue:
    code: str
    message: str
    guidance: Optional[str] = None


@dataclass
class RepoStatus:
    path: str
    is_git: bool
    branch: Optional[str] = None
    detached: bool = False
    origin_url: Optional[str] = None
    upstream: Optional[str] = None
    ahead: int = 0
    behind: int = 0
    unpushed_commits: int = 0
    has_head_commit: bool = False
    changed: list[ChangedFile] = field(default_factory=list)
    issues: list[RepoIssue] = field(default_factory=list)
    fingerprint: str = ""
    repo_root: Optional[str] = None

    @property
    def can_write(self) -> bool:
        return self.is_git and not self.issues

    @property
    def badge(self) -> str:
        if self.issues:
            return "Cần xử lý"
        if not self.is_git:
            return "Chưa có Git"
        if not self.origin_url:
            return "Chưa gắn GitHub"
        if self.changed:
            return "Có file sửa"
        if self.unpushed_commits:
            return "Chưa đẩy lên"
        return "Sạch"


@dataclass
class OperationResult:
    ok: bool
    stage: str
    message: str
    status: Optional[RepoStatus] = None
    findings: list[Finding] = field(default_factory=list)
    committed: bool = False
    commit_hash: Optional[str] = None
    pushed: bool = False
    partial: bool = False
    offer_local_only: bool = False
    warning: Optional[str] = None
    error_kind: Optional[str] = None
    cancelled: bool = False
    needs_confirmation: bool = False
    diverged: bool = False
    ahead: int = 0
    behind: int = 0
    raw_error: str = ""
    steps: list[str] = field(default_factory=list)
    compare_url: Optional[str] = None


class GitCore:
    def __init__(
        self,
        runner: Optional[GitRunner] = None,
        *,
        allowlist: Optional[SecretAllowlist] = None,
        operations: Optional[OperationManager] = None,
    ) -> None:
        self.runner = runner or GitRunner()
        self.allowlist = allowlist or SecretAllowlist()
        self.operations = operations or OperationManager()

    # ------------------------------------------------------------------ util
    def _git(self, repo: str | Path, args: list[str], **kwargs) -> CommandResult:
        return self.runner.run(args, repo, **kwargs)

    @staticmethod
    def _default_message(changed: list[ChangedFile]) -> str:
        if not changed:
            return "Cập nhật project"
        names = ", ".join(item.path for item in changed[:3])
        suffix = f" và {len(changed) - 3} file khác" if len(changed) > 3 else ""
        return f"Cập nhật {names}{suffix}"

    # ---------------------------------------------------------------- status
    def status(self, path: str | Path) -> RepoStatus:
        repo = Path(path).expanduser()
        if not repo.is_dir():
            return RepoStatus(
                path=str(repo),
                is_git=False,
                issues=[RepoIssue("missing", "Thư mục project không còn tồn tại.")],
            )
        top = self._git(repo, ["rev-parse", "--show-toplevel"])
        if (repo / ".git").exists() and (
            not top.ok or Path(top.stdout.strip()).resolve() != repo.resolve()
        ):
            return RepoStatus(
                path=str(repo),
                is_git=True,
                issues=[
                    RepoIssue(
                        "git_unreadable",
                        "Có thư mục .git nhưng Git không đọc được repo này.",
                        guidance=(
                            "Kiểm tra quyền đọc thư mục .git và nội dung .git/HEAD, "
                            ".git/config. Sao lưu cả thư mục project trước khi sửa, "
                            "đừng xóa .git nếu còn cần lịch sử commit."
                        ),
                    )
                ],
            )
        if not top.ok:
            return RepoStatus(path=str(repo), is_git=False)
        root = Path(top.stdout.strip())
        if root.resolve() != repo.resolve():
            return RepoStatus(
                path=str(repo),
                is_git=True,
                repo_root=str(root),
                fingerprint=f"not-repo-root:{root}",
                issues=[
                    RepoIssue(
                        "not_repo_root",
                        "Thư mục này không phải gốc repo.",
                        guidance=(
                            f"Gốc repo đang ở {root}. Hãy gỡ thẻ này và thêm "
                            "đúng thư mục gốc đó. App khóa mọi nút ghi và không "
                            "tự git init lồng bên trong thư mục con."
                        ),
                    )
                ],
            )
        git_dir_result = self._git(root, ["rev-parse", "--absolute-git-dir"])
        git_dir = Path(git_dir_result.stdout.strip()) if git_dir_result.ok else root / ".git"

        porcelain = self._git(
            root,
            ["status", "--porcelain=v2", "-z", "--branch", "--untracked-files=all"],
        )
        branch: Optional[str] = None
        detached = False
        upstream: Optional[str] = None
        ahead = behind = 0
        has_head = False
        changed: list[ChangedFile] = []
        unmerged_paths: list[str] = []

        tokens = porcelain.stdout.split("\0")
        index = 0
        while index < len(tokens):
            token = tokens[index]
            index += 1
            if not token:
                continue
            if token.startswith("# branch.oid "):
                has_head = not token.endswith("(initial)")
            elif token.startswith("# branch.head "):
                head = token.removeprefix("# branch.head ").strip()
                if head.startswith("("):
                    detached = True
                else:
                    branch = head
            elif token.startswith("# branch.upstream "):
                upstream = token.removeprefix("# branch.upstream ").strip()
            elif token.startswith("# branch.ab "):
                match = re.search(r"\+(\d+)\s+-(\d+)", token)
                if match:
                    ahead, behind = int(match.group(1)), int(match.group(2))
            elif token.startswith("? "):
                changed.append(self._changed_file(root, token[2:], "untracked", tracked=False))
            elif token.startswith("u "):
                parts = token.split(" ", 10)
                if len(parts) == 11:
                    unmerged_paths.append(parts[10])
                    changed.append(
                        self._changed_file(root, parts[10], "unmerged", staged=True)
                    )
            elif token.startswith("2 "):
                parts = token.split(" ", 9)
                old_path = tokens[index] if index < len(tokens) else None
                index += 1
                if len(parts) == 10:
                    changed.append(
                        self._changed_file(
                            root,
                            parts[9],
                            "renamed",
                            old_path=old_path,
                            staged=parts[1][0] not in ".?",
                        )
                    )
            elif token.startswith("1 "):
                parts = token.split(" ", 8)
                if len(parts) == 9:
                    xy, file_path = parts[1], parts[8]
                    if "D" in xy:
                        kind = "deleted"
                    elif "A" in xy:
                        kind = "new"
                    else:
                        kind = "modified"
                    changed.append(
                        self._changed_file(
                            root, file_path, kind, staged=xy[0] not in ".?"
                        )
                    )

        status_error: Optional[str] = None
        if not porcelain.ok:
            status_error = porcelain.stderr.strip() or "git status báo lỗi không rõ nguyên nhân."
            changed = []
        else:
            self._fill_diff_stats(root, changed, has_head)
            if upstream:
                # Configured upstream whose ref does not exist yet (for
                # example a clone of an empty repo) counts as no upstream,
                # so the first push can create it with push -u.
                verify = self._git(
                    root, ["rev-parse", "--verify", "--quiet", f"{upstream}^{{commit}}"]
                )
                if not verify.ok:
                    upstream = None
                    ahead = behind = 0
            if not has_head:
                for item in changed:
                    item.in_head = False
                    item.tracked = False
            if has_head and changed:
                tree = self._git(root, ["ls-tree", "-r", "--name-only", "-z", "HEAD"])
                if tree.ok:
                    head_paths = {item for item in tree.stdout.split("\0") if item}
                    for item in changed:
                        item.in_head = item.path in head_paths or (
                            item.old_path in head_paths if item.old_path else False
                        )
                        # A brand-new staged file has never been committed:
                        # it is not tracked yet, however it is staged.
                        item.tracked = item.in_head
                else:
                    status_error = tree.stderr.strip() or "Không đọc được cây file của HEAD."
        for item in changed:
            clean = item.path.rstrip("/")
            parts = Path(clean).parts
            for depth in range(1, len(parts) + 1):
                prefix = Path(*parts[:depth])
                if (root / prefix / ".git").exists():
                    item.nested_repo = True
                    break
        origin = self._git(root, ["remote", "get-url", "origin"])
        origin_url = origin.stdout.strip() if origin.ok else None

        issues: list[RepoIssue] = []
        if status_error:
            issues.append(
                RepoIssue(
                    "status_error",
                    "Không đọc được trạng thái Git, app khóa ghi để tránh đoán mò: "
                    + status_error.splitlines()[0],
                )
            )
        state_checks = [
            ("MERGE_HEAD", "merge", "Repo đang merge dở dang."),
            ("CHERRY_PICK_HEAD", "cherry_pick", "Repo đang cherry-pick dở dang."),
            ("REVERT_HEAD", "revert", "Repo đang revert dở dang."),
            ("REBASE_HEAD", "rebase", "Repo đang rebase dở dang."),
            ("BISECT_LOG", "bisect", "Repo đang bisect dở dang."),
        ]
        for filename, code, message in state_checks:
            if (git_dir / filename).exists():
                issues.append(RepoIssue(code, message))
        if (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists():
            if not any(issue.code == "rebase" for issue in issues):
                issues.append(RepoIssue("rebase", "Repo đang rebase dở dang."))
        if (git_dir / "sequencer").exists():
            issues.append(RepoIssue("sequencer", "Repo còn chuỗi thao tác Git dở dang."))
        if unmerged_paths:
            issues.append(
                RepoIssue(
                    "conflict",
                    "Còn file conflict chưa giải quyết: " + ", ".join(unmerged_paths[:5]),
                )
            )
        if detached:
            issues.append(
                RepoIssue("detached_head", "Đang ở detached HEAD, không đứng trên branch nào.")
            )
        lock_path = git_dir / "index.lock"
        if lock_path.exists():
            issues.append(
                RepoIssue(
                    "index_lock",
                    "Còn file index.lock, có thể do một lệnh Git bị ngắt để lại.",
                    guidance=self.index_lock_guidance(lock_path),
                )
            )

        unpushed = 0
        if has_head:
            range_args = self._unpushed_range_args(upstream, origin_url)
            count = self._git(root, ["rev-list", "--count", *range_args])
            if count.ok:
                try:
                    unpushed = int(count.stdout.strip() or "0")
                except ValueError:
                    unpushed = 0

        fingerprint_source = "|".join(
            [branch or "", upstream or ""]
            + [
                f"{item.status}:{int(item.staged)}:{item.old_path or ''}->{item.path}:{item.size}:{item.mtime_ns}"
                for item in sorted(changed, key=lambda c: c.path)
            ]
        )
        return RepoStatus(
            path=str(root),
            is_git=True,
            branch=branch,
            detached=detached,
            origin_url=origin_url,
            upstream=upstream,
            ahead=ahead,
            behind=behind,
            unpushed_commits=unpushed,
            has_head_commit=has_head,
            changed=changed,
            issues=issues,
            fingerprint=hashlib.sha256(fingerprint_source.encode()).hexdigest(),
            repo_root=str(root),
        )

    def _changed_file(
        self,
        root: Path,
        path: str,
        kind: str,
        *,
        old_path: Optional[str] = None,
        tracked: bool = True,
        staged: bool = False,
    ) -> ChangedFile:
        full = root / path
        size = 0
        mtime_ns: Optional[int] = None
        try:
            stat = full.stat()
            if full.is_file():
                size = stat.st_size
                mtime_ns = stat.st_mtime_ns
        except OSError:
            pass
        return ChangedFile(
            path=path,
            status=kind,
            old_path=old_path,
            size=size,
            tracked=tracked,
            staged=staged,
            mtime_ns=mtime_ns,
        )

    def _fill_diff_stats(self, root: Path, changed: list[ChangedFile], has_head: bool) -> None:
        if has_head and changed:
            result = self._git(root, ["diff", "--numstat", "-z", "HEAD", "--"])
            if result.ok:
                stats: dict[str, tuple[Optional[int], Optional[int]]] = {}
                for entry in result.stdout.split("\0"):
                    if not entry:
                        continue
                    parts = entry.split("\t")
                    if len(parts) >= 3:
                        added = int(parts[0]) if parts[0].isdigit() else None
                        deleted = int(parts[1]) if parts[1].isdigit() else None
                        stats[parts[-1]] = (added, deleted)
                for item in changed:
                    if item.path in stats:
                        item.additions, item.deletions = stats[item.path]
        for item in changed:
            if item.status == "untracked" and item.additions is None and item.size <= 5 * 1024 * 1024:
                try:
                    data = (root / item.path).read_bytes()
                except OSError:
                    continue
                if b"\x00" not in data[:8192]:
                    item.additions = len(data.decode("utf-8", "replace").splitlines())
                    item.deletions = 0

    @staticmethod
    def _unpushed_range_args(upstream: Optional[str], origin_url: Optional[str]) -> list[str]:
        if upstream:
            return [f"{upstream}..HEAD"]
        if origin_url:
            return ["HEAD", "--not", "--remotes=origin"]
        return ["HEAD"]

    @staticmethod
    def index_lock_guidance(lock_path: str | Path) -> str:
        return (
            "Cách gỡ an toàn: 1) Đóng mọi công cụ Git khác và chắc chắn không còn "
            "tiến trình Git nào đang chạy trên repo này. 2) Nếu lệnh trước đã bị ngắt "
            f"và không còn Git nào chạy, tự xóa đúng file này: {lock_path}. "
            "3) Mở lại app để kiểm tra. Đừng xóa lock khi Git còn đang chạy, "
            "vì có thể làm hỏng index."
        )

    # ----------------------------------------------------------------- scans
    def scan_worktree(self, status: RepoStatus) -> list[Finding]:
        findings: list[Finding] = []
        root = Path(status.path)
        for item in status.changed:
            if item.status == "deleted":
                continue
            if item.nested_repo and not item.in_head:
                if item.staged:
                    unstage = (
                        f"git restore --staged -- {shlex.quote(item.path.rstrip('/'))}"
                        if status.has_head_commit
                        else f"git rm --cached -- {shlex.quote(item.path.rstrip('/'))}"
                    )
                    guidance = (
                        f"Bỏ stage an toàn bằng: {unstage} (repo lồng vẫn còn "
                        "nguyên trên máy), rồi thêm nó vào .gitignore hoặc xử lý "
                        "submodule ngoài app."
                    )
                else:
                    guidance = (
                        "Muốn bỏ qua repo lồng này thì thêm nó vào .gitignore. "
                        "Muốn đưa file bên trong vào project chính thì xóa thư "
                        "mục .git bên trong nó trước. Muốn dùng submodule thật "
                        "thì cài đặt ngoài app."
                    )
                findings.append(
                    Finding(
                        kind="nested_repo",
                        path=item.path,
                        reason=(
                            "Đây là repo Git lồng chưa được theo dõi. App không tự "
                            "thêm nó thành gitlink/submodule, vì clone project về "
                            "sẽ không có nội dung bên trong."
                        ),
                        tracked=item.tracked,
                        can_gitignore=not item.staged,
                        guidance=guidance,
                    )
                )
                continue
            item_findings: list[Finding] = []
            item_findings.extend(
                classify_path(item.path, size=item.size, tracked=item.tracked)
            )
            full = root / item.path
            if full.is_file():
                try:
                    # Read at most one byte past the scan limit so oversized
                    # text is reported as unscanned instead of silently passed.
                    with full.open("rb") as handle:
                        data = handle.read(5 * 1024 * 1024 + 1)
                except OSError as exc:
                    item_findings.append(
                        Finding(
                            kind="unscanned",
                            path=item.path,
                            reason=f"Không đọc được file để quét: {exc.strerror or exc}",
                            tracked=item.tracked,
                        )
                    )
                    continue
                item_findings.extend(
                    scan_bytes(
                        item.path,
                        data,
                        tracked=item.tracked,
                        allowlist=self.allowlist,
                        repo_path=root,
                    )
                )
            if item.tracked or item.in_head:
                for finding in item_findings:
                    if finding.is_blocking and finding.kind in {"blocked_file", "secret"}:
                        note = (
                            "File này đã được Git theo dõi, thêm vào .gitignore "
                            "không gỡ được nó. Nếu nó đã từng đẩy lên GitHub thì "
                            "nó vẫn còn trong lịch sử GitHub kể cả sau khi gỡ "
                            "khỏi bản mới nhất: phải đổi/thu hồi key trong đó ngay."
                        )
                        finding.guidance = (
                            f"{finding.guidance} {note}" if finding.guidance else note
                        )
            if item.staged and not item.in_head:
                for finding in item_findings:
                    if finding.is_blocking:
                        finding.can_gitignore = False
                        unstage = (
                            f"git restore --staged -- {shlex.quote(item.path)}"
                            if status.has_head_commit
                            else f"git rm --cached -- {shlex.quote(item.path)}"
                        )
                        finding.guidance = (
                            "File mới đã stage nhưng chưa từng commit, nên chưa bị "
                            "Git theo dõi trong lịch sử. Bỏ stage an toàn bằng: "
                            f"{unstage} "
                            "(file vẫn còn nguyên trên máy), rồi mới thêm vào "
                            ".gitignore hoặc sửa nội dung."
                        )
            findings.extend(item_findings)
        return findings

    def scan_unpushed(self, status: RepoStatus) -> list[Finding]:
        """Scan every (commit, path, blob) tuple that would be pushed.

        Enumerating blobs with rev-list --objects is not enough: the same
        blob can appear at a safe path in one commit and at .env in another,
        and only one of those paths is reported.  diff-tree per commit sees
        each introduction, including merge commits (-m, against each parent)
        and files added in one commit then deleted in a later one.
        Any scan command failure blocks the push; nothing is skipped.
        """
        if not status.has_head_commit:
            return []
        root = Path(status.path)
        range_args = self._unpushed_range_args(status.upstream, status.origin_url)

        def scan_failed(reason: str) -> list[Finding]:
            return [Finding(kind="unscanned", path=".", reason=reason)]

        log = self._git(root, ["rev-list", "--reverse", "--parents", *range_args])
        if not log.ok:
            return scan_failed(
                "Không liệt kê được commit sắp đẩy để quét an toàn, app chặn đẩy."
            )
        commits: list[str] = []
        parents: dict[str, list[str]] = {}
        for line in log.stdout.splitlines():
            parts = line.split()
            if parts:
                commits.append(parts[0])
                parents[parts[0]] = parts[1:]
        if not commits:
            return []

        # Path -> blob already on upstream.  A merge commit diffed against
        # its second parent re-lists files that came from the first parent;
        # only those identical in both path and blob may be skipped.  The
        # same path with a different blob is new content and must be scanned.
        upstream_tree: dict[str, str] = {}
        if status.upstream:
            tree = self._git(root, ["ls-tree", "-r", "-z", status.upstream])
            if not tree.ok:
                return scan_failed(
                    "Không đọc được cây file trên upstream để quét commit merge, "
                    "app chặn đẩy."
                )
            for entry in tree.stdout.split(chr(0)):
                meta, _, path = entry.partition(chr(9))
                fields = meta.split()
                if len(fields) == 3 and path:
                    upstream_tree[path] = fields[2]

        tuples: list[tuple[str, str, str]] = []  # (commit, path, blob oid)
        seen_tuples: set[tuple[str, str, str]] = set()
        for commit in commits:
            diff = self._git(
                root,
                [
                    "diff-tree",
                    "-r",
                    "--root",
                    "-m",
                    "--no-renames",
                    "--no-commit-id",
                    "-z",
                    commit,
                ],
            )
            if not diff.ok:
                return scan_failed(
                    f"Không quét được commit {commit[:12]} (diff-tree lỗi), app chặn đẩy."
                )
            tokens = diff.stdout.split("\0")
            index = 0
            while index < len(tokens):
                header = tokens[index]
                index += 1
                if not header.startswith(":"):
                    continue
                parts = header[1:].split()
                if len(parts) != 5:
                    return scan_failed(
                        f"Không đọc được kết quả quét commit {commit[:12]}, app chặn đẩy."
                    )
                _old_mode, new_mode, _old_oid, new_oid, change = parts
                if index >= len(tokens):
                    return scan_failed(
                        f"Kết quả quét commit {commit[:12]} bị cụt, app chặn đẩy."
                    )
                path = tokens[index]
                index += 1
                if change == "D" or set(new_oid) == {"0"}:
                    continue
                if new_mode == "160000":
                    continue  # gitlink/submodule: no blob in this repo to scan
                if len(parents.get(commit, [])) > 1 and upstream_tree.get(path) == new_oid:
                    continue  # merge re-listing a file already on upstream
                key = (commit, path, new_oid)
                if key not in seen_tuples:
                    seen_tuples.add(key)
                    tuples.append(key)
        if not tuples:
            return []

        unique_oids = sorted({oid for _commit, _path, oid in tuples})
        check = self._git(
            root,
            ["cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)"],
            input_text="\n".join(unique_oids) + "\n",
        )
        if not check.ok:
            return scan_failed("Không kiểm tra được blob sắp đẩy (cat-file lỗi), app chặn đẩy.")
        info: dict[str, tuple[str, int]] = {}
        for line in check.stdout.splitlines():
            parts = line.split()
            if len(parts) == 3 and parts[2].isdigit():
                info[parts[0]] = (parts[1], int(parts[2]))
        missing = [oid for oid in unique_oids if oid not in info]
        if missing:
            return scan_failed("Thiếu thông tin blob sắp đẩy (cat-file lỗi), app chặn đẩy.")

        findings: list[Finding] = []
        blob_cache: dict[str, bytes] = {}
        for commit, path, oid in tuples:
            object_type, size = info[oid]
            if object_type != "blob":
                continue
            short = commit[:12]
            tuple_findings = classify_path(path, size=size, tracked=True, commit=short)
            if size > 5 * 1024 * 1024:
                tuple_findings.append(
                    Finding(
                        kind="unscanned",
                        path=path,
                        reason=(
                            f"Blob {size / 1024 / 1024:.1f} MB trong commit {short} "
                            "quá lớn để quét hết nội dung key"
                        ),
                        severity="warn",
                        commit=short,
                        size=size,
                        tracked=True,
                    )
                )
                for finding in tuple_findings:
                    finding.blob_oid = oid
                findings.extend(tuple_findings)
                continue
            if oid not in blob_cache:
                blob = self.runner.run(["cat-file", "blob", oid], root)
                if not blob.ok:
                    return scan_failed(
                        f"Không đọc được blob của {path} trong commit {short} "
                        "(cat-file lỗi), app chặn đẩy."
                    )
                blob_cache[oid] = blob.stdout_bytes
            tuple_findings.extend(
                scan_bytes(
                    path,
                    blob_cache[oid],
                    tracked=True,
                    commit=short,
                    allowlist=self.allowlist,
                    repo_path=root,
                )
            )
            for finding in tuple_findings:
                finding.blob_oid = oid
            findings.extend(tuple_findings)

        # The same blob at the same path can surface again through a merge
        # commit; report it once, attributed to the earliest commit seen.
        deduped: list[Finding] = []
        seen_findings: set[tuple] = set()
        for finding in findings:
            key = (
                finding.kind,
                finding.path,
                finding.blob_oid,
                finding.pattern_id,
                finding.line_no,
                finding.line_hash,
                finding.match_hash,
                finding.size,
                finding.reason,
            )
            if key in seen_findings:
                continue
            seen_findings.add(key)
            deduped.append(finding)
        return deduped

    def scan_all(self, status: RepoStatus) -> list[Finding]:
        return self.scan_worktree(status) + self.scan_unpushed(status)

    # --------------------------------------------------------------- network
    def fetch(
        self,
        repo: str | Path,
        *,
        on_progress: Optional[Callable[[str], None]] = None,
        cancel_token: Optional[CancelToken] = None,
        inactivity_timeout: Optional[float] = None,
    ) -> CommandResult:
        token = cancel_token or self.operations.begin("fetch", repo)
        owns_token = cancel_token is None
        try:
            return self._git(
                repo,
                ["fetch", "--progress", "origin"],
                progress=True,
                on_progress=on_progress,
                cancel_token=token,
                inactivity_timeout=inactivity_timeout,
            )
        finally:
            if owns_token:
                self.operations.finish(token)

    def _push(
        self,
        status: RepoStatus,
        *,
        on_progress: Optional[Callable[[str], None]] = None,
        inactivity_timeout: Optional[float] = None,
    ) -> CommandResult:
        args = ["push", "--progress"]
        if not status.upstream:
            args.append("-u")
        args.extend(["origin", f"HEAD:{status.branch}"])
        token = self.operations.begin("push", status.path)
        try:
            return self._git(
                status.path,
                args,
                progress=True,
                on_progress=on_progress,
                cancel_token=token,
                inactivity_timeout=inactivity_timeout,
            )
        finally:
            self.operations.finish(token)

    @staticmethod
    def _network_failure_message(result: CommandResult, action: str) -> str:
        if result.cancelled:
            return f"Đã hủy {action}."
        if result.no_progress_timeout:
            return f"{action.capitalize()} bị dừng vì 120 giây không có tiến triển."
        if result.error_kind == "auth":
            return (
                "GitHub chưa cho đăng nhập bằng cách hiện tại. "
                "Hãy đăng nhập lại bằng gh auth login hoặc kiểm tra SSH key."
            )
        if result.error_kind == "network":
            return f"Mất mạng hoặc không tới được GitHub khi {action}."
        return f"Git báo lỗi khi {action}."

    def _busy_result(self, repo: str | Path, exc: BusyError) -> OperationResult:
        labels = {
            "push": "đẩy lên GitHub",
            "pull": "kéo bản mới về",
            "fetch": "kiểm tra GitHub",
            "commit": "lưu trên máy",
            "merge": "gộp bản mới về máy",
        }
        kind = exc.current.get("kind", "")
        other = Path(str(exc.current.get("repo", ""))).name or exc.current.get("repo", "")
        return OperationResult(
            False,
            "busy",
            (
                f"Đang {labels.get(kind, kind)} cho project {other}. "
                "App chỉ chạy một thao tác tại một thời điểm, chờ thao tác đó "
                "xong rồi thử lại."
            ),
            status=self.status(repo),
        )

    def pull_ff(
        self,
        repo: str | Path,
        *,
        on_progress: Optional[Callable[[str], None]] = None,
        inactivity_timeout: Optional[float] = None,
    ) -> OperationResult:
        try:
            return self._pull_ff(repo, on_progress=on_progress,
                                 inactivity_timeout=inactivity_timeout)
        except BusyError as exc:
            return self._busy_result(repo, exc)

    def _pull_ff(
        self,
        repo: str | Path,
        *,
        on_progress: Optional[Callable[[str], None]] = None,
        inactivity_timeout: Optional[float] = None,
    ) -> OperationResult:
        status = self.status(repo)
        if not status.is_git:
            return OperationResult(False, "pull", "Project chưa có Git.", status=status)
        if status.issues:
            return OperationResult(
                False, "locked", status.issues[0].message, status=status
            )
        if not status.origin_url:
            return OperationResult(
                False, "no_origin", "Repo chưa gắn GitHub (chưa có origin).", status=status
            )
        fetched = self.fetch(
            status.path, on_progress=on_progress, inactivity_timeout=inactivity_timeout
        )
        if not fetched.ok:
            return OperationResult(
                False,
                "fetch",
                self._network_failure_message(fetched, "kéo bản mới về"),
                status=self.status(status.path),
                error_kind=fetched.error_kind,
                cancelled=fetched.cancelled,
                raw_error=fetched.stderr,
            )
        status = self.status(status.path)
        if not status.upstream:
            return OperationResult(
                False,
                "no_upstream",
                "Branch này chưa gắn với branch trên GitHub. Hãy đẩy lên một lần bằng nút chính.",
                status=status,
            )
        if status.behind == 0:
            return OperationResult(True, "pull", "Đã là bản mới nhất.", status=status)
        if status.ahead > 0:
            return OperationResult(
                False,
                "diverged",
                (
                    f"Hai bên đã lệch hai hướng: máy hơn {status.ahead} commit, "
                    f"GitHub hơn {status.behind} commit. App khóa cứng, không tự merge."
                ),
                status=status,
                diverged=True,
                ahead=status.ahead,
                behind=status.behind,
            )
        token = self.operations.begin("merge", status.path)
        try:
            merged = self._git(
                status.path,
                [
                    "merge",
                    "--ff-only",
                    "--no-autostash",
                    "--no-overwrite-ignore",
                    status.upstream,
                ],
                cancel_token=token,
                total_timeout=0,  # never kill a merge on a timer; user cancels
            )
        finally:
            self.operations.finish(token)
        new_status = self.status(status.path)
        if merged.cancelled:
            return OperationResult(
                False,
                "pull_cancelled",
                "Đã hủy kéo bản mới về.",
                status=new_status,
                cancelled=True,
                raw_error=merged.stderr,
            )
        if not merged.ok:
            overlap = self._overlap_files(merged.stderr)
            detail = f" File chồng lấn: {', '.join(overlap)}." if overlap else ""
            return OperationResult(
                False,
                "pull_refused",
                "Git từ chối kéo để không ghi đè file trên máy." + detail,
                status=new_status,
                raw_error=merged.stderr,
            )
        return OperationResult(True, "pull", "Đã kéo bản mới về.", status=new_status)

    @staticmethod
    def _overlap_files(stderr: str) -> list[str]:
        files: list[str] = []
        collecting = False
        for line in stderr.splitlines():
            if "would be overwritten" in line:
                collecting = True
                continue
            if collecting:
                stripped = line.strip()
                if not stripped or stripped.startswith(("Please", "Aborting", "error:")):
                    if files:
                        break
                    continue
                files.append(stripped)
        return files

    def set_identity(self, name: str, email: str) -> tuple[bool, str]:
        """Set global git user.name/user.email once, from the GUI dialog."""
        name = name.strip()
        email = email.strip()
        if not name or "@" not in email:
            return False, "Tên không được trống và email phải có dấu @."
        for key, value in (("user.name", name), ("user.email", email)):
            result = self._git(
                Path.home(), ["config", "--global", key, value]
            )
            if not result.ok:
                return False, f"Không đặt được {key}: {result.stderr.strip()}"
        return True, f"Đã đặt tên/email Git: {name} <{email}>."

    # ---------------------------------------------------------------- commit
    def _commit_changes(
        self, status: RepoStatus, message: str
    ) -> tuple[bool, Optional[str], str]:
        for key in ("user.name", "user.email"):
            configured = self._git(status.path, ["config", "--get", key])
            if not configured.ok or not configured.stdout.strip():
                return (
                    False,
                    None,
                    "Git chưa có tên/email để ghi vào commit. Hãy đặt một lần bằng "
                    "git config --global user.name và git config --global user.email.",
                )
        paths: list[str] = []
        for item in status.changed:
            if item.old_path:
                paths.append(item.old_path)
            paths.append(item.path)
        # git rm / git mv already staged the deletion/rename: the old path
        # no longer exists and is no longer in the index, so handing it to
        # git add fails with "pathspec did not match".  Only add paths that
        # exist in the worktree or are still in the index (unstaged delete).
        if any(item.nested_repo and not item.in_head for item in status.changed):
            return (
                False,
                None,
                "Có repo Git lồng chưa được theo dõi. App không tự thêm nó "
                "thành gitlink/submodule.",
            )
        root = Path(status.path)
        # A staged deletion (git rm, or git rm --cached with the file still
        # on disk, possibly ignored) must never be added back.
        staged_deleted = {
            item.path
            for item in status.changed
            if item.status == "deleted" and item.staged
        }
        other_paths = {
            item.path
            for item in status.changed
            if not (item.status == "deleted" and item.staged)
        }
        add_paths: list[str] = []
        for path in dict.fromkeys(paths):
            if path in staged_deleted and path not in other_paths:
                continue
            if (root / path).exists():
                add_paths.append(path)
                continue
            in_index = self._git(
                status.path,
                ["--literal-pathspecs", "ls-files", "--error-unmatch", "--", path],
            )
            if in_index.ok:
                add_paths.append(path)
        token = self.operations.begin("commit", status.path)
        try:
            if add_paths:
                added = self._git(
                    status.path,
                    ["--literal-pathspecs", "add", "-A", "--", *add_paths],
                    cancel_token=token,
                    total_timeout=0,  # never kill on a timer; user cancels
                )
                if added.cancelled:
                    return False, None, "Đã hủy lưu trên máy."
                if not added.ok:
                    return False, None, added.stderr
            staged = self._git(status.path, ["diff", "--cached", "--name-only", "-z"])
            staged_paths = {p for p in staged.stdout.split("\0") if p}
            expected = {item.path for item in status.changed}
            unexpected = staged_paths - expected
            if unexpected:
                return (
                    False,
                    None,
                    "Có file đã stage ngoài danh sách xem trước: "
                    + ", ".join(sorted(unexpected)),
                )
            if not staged_paths:
                return False, None, "Không có thay đổi nào để lưu."
            committed = self._git(
                status.path,
                ["commit", "-m", message],
                cancel_token=token,
                total_timeout=0,  # hooks may run long; never kill on a timer
            )
            if committed.cancelled:
                return False, None, "Đã hủy lưu trên máy."
            if not committed.ok:
                return False, None, committed.stderr or committed.stdout
        finally:
            self.operations.finish(token)
        head = self._git(status.path, ["rev-parse", "--short", "HEAD"])
        return True, head.stdout.strip() or None, ""

    def _preflight(
        self,
        repo: str | Path,
        *,
        expected_fingerprint: Optional[str],
        confirm_large: bool,
    ) -> tuple[RepoStatus, Optional[OperationResult]]:
        status = self.status(repo)
        if not status.is_git:
            return status, OperationResult(False, "not_git", "Project chưa có Git.", status=status)
        if status.issues:
            return status, OperationResult(
                False, "locked", status.issues[0].message, status=status
            )
        if expected_fingerprint and expected_fingerprint != status.fingerprint:
            return status, OperationResult(
                False,
                "preview_changed",
                "File đã thay đổi so với danh sách xem trước. Hãy xem lại rồi bấm lại.",
                status=status,
            )
        findings = self.scan_all(status)
        blocked = blocking(findings)
        if blocked:
            first = blocked[0]
            return status, OperationResult(
                False,
                "blocked",
                f"Bị chặn an toàn: {first.path} — {first.reason}",
                status=status,
                findings=findings,
            )
        soft = warnings(findings)
        if soft and not confirm_large:
            return status, OperationResult(
                False,
                "needs_confirmation",
                soft[0].reason,
                status=status,
                findings=findings,
                needs_confirmation=True,
            )
        return status, None

    def commit_local_only(
        self,
        repo: str | Path,
        message: Optional[str] = None,
        *,
        confirmed_warning: bool = False,
        expected_fingerprint: Optional[str] = None,
        confirm_large: bool = False,
    ) -> OperationResult:
        """The separate offline button shown after a network fetch failure."""
        try:
            return self._commit_local_only(
                repo, message, confirmed_warning=confirmed_warning,
                expected_fingerprint=expected_fingerprint,
                confirm_large=confirm_large,
            )
        except BusyError as exc:
            return self._busy_result(repo, exc)

    def _commit_local_only(
        self,
        repo: str | Path,
        message: Optional[str] = None,
        *,
        confirmed_warning: bool = False,
        expected_fingerprint: Optional[str] = None,
        confirm_large: bool = False,
    ) -> OperationResult:
        if not confirmed_warning:
            return OperationResult(
                False,
                "needs_confirmation",
                LOCAL_ONLY_WARNING,
                status=self.status(repo),
                needs_confirmation=True,
                warning=LOCAL_ONLY_WARNING,
            )
        status, failure = self._preflight(
            repo, expected_fingerprint=expected_fingerprint, confirm_large=confirm_large
        )
        if failure:
            return failure
        if not status.changed:
            return OperationResult(
                False, "nothing", "Không có file thay đổi để lưu trên máy.", status=status
            )
        ok, commit_hash, error = self._commit_changes(
            status, message or self._default_message(status.changed)
        )
        new_status = self.status(status.path)
        if not ok:
            return OperationResult(
                False, "commit", "Không lưu được trên máy.", status=new_status, raw_error=error
            )
        return OperationResult(
            True,
            "local_only",
            "Đã lưu trên máy, chưa lên GitHub.",
            status=new_status,
            committed=True,
            commit_hash=commit_hash,
            partial=True,
            warning=LOCAL_ONLY_WARNING,
        )

    def save_and_push(
        self,
        repo: str | Path,
        message: Optional[str] = None,
        *,
        expected_fingerprint: Optional[str] = None,
        confirm_large: bool = False,
        on_progress: Optional[Callable[[str], None]] = None,
        inactivity_timeout: Optional[float] = None,
    ) -> OperationResult:
        try:
            return self._save_and_push(
                repo, message, expected_fingerprint=expected_fingerprint,
                confirm_large=confirm_large, on_progress=on_progress,
                inactivity_timeout=inactivity_timeout,
            )
        except BusyError as exc:
            return self._busy_result(repo, exc)

    def _save_and_push(
        self,
        repo: str | Path,
        message: Optional[str] = None,
        *,
        expected_fingerprint: Optional[str] = None,
        confirm_large: bool = False,
        on_progress: Optional[Callable[[str], None]] = None,
        inactivity_timeout: Optional[float] = None,
    ) -> OperationResult:
        status, failure = self._preflight(
            repo, expected_fingerprint=expected_fingerprint, confirm_large=confirm_large
        )
        if failure:
            return failure
        if not status.origin_url:
            return OperationResult(
                False,
                "no_origin",
                "Repo chưa gắn GitHub (chưa có origin).",
                status=status,
            )
        if not status.changed and status.unpushed_commits == 0:
            # Still fetch once so "already synced" is based on fresh remote state.
            fetched = self.fetch(
                status.path, on_progress=on_progress, inactivity_timeout=inactivity_timeout
            )
            if not fetched.ok:
                return self._fetch_failure(status, fetched)
            fresh = self.status(status.path)
            if fresh.behind and not fresh.ahead:
                return OperationResult(
                    False,
                    "needs_pull",
                    "GitHub có bản mới. Hãy bấm Kéo bản mới về trước.",
                    status=fresh,
                    behind=fresh.behind,
                )
            if fresh.ahead and fresh.behind:
                return self._diverged(fresh)
            return OperationResult(
                True, "synced", "Đã đồng bộ, không có gì để đẩy.", status=fresh
            )

        fetched = self.fetch(
            status.path, on_progress=on_progress, inactivity_timeout=inactivity_timeout
        )
        if not fetched.ok:
            return self._fetch_failure(status, fetched)

        fresh = self.status(status.path)
        if fresh.fingerprint != status.fingerprint:
            return OperationResult(
                False,
                "preview_changed",
                "File đã thay đổi so với danh sách xem trước. Hãy xem lại rồi bấm lại.",
                status=fresh,
            )
        if fresh.behind and fresh.ahead:
            return self._diverged(fresh)
        if fresh.behind:
            return OperationResult(
                False,
                "needs_pull",
                "GitHub có bản mới. Hãy bấm Kéo bản mới về trước; kéo được cả khi đang có file sửa không chồng lấn.",
                status=fresh,
                behind=fresh.behind,
            )
        status = fresh

        committed = False
        commit_hash: Optional[str] = None
        if status.changed:
            ok, commit_hash, error = self._commit_changes(
                status, message or self._default_message(status.changed)
            )
            if not ok:
                return OperationResult(
                    False,
                    "commit",
                    "Không lưu được trên máy.",
                    status=self.status(status.path),
                    raw_error=error,
                )
            committed = True
            status = self.status(status.path)
            # The new commit itself was scanned as worktree content before
            # committing; scan again as unpushed history for defence in depth.
            findings = self.scan_unpushed(status)
            if blocking(findings):
                return OperationResult(
                    False,
                    "blocked_after_commit",
                    "Đã lưu trên máy nhưng bị chặn đẩy lên vì commit chứa nội dung không an toàn.",
                    status=status,
                    findings=findings,
                    committed=True,
                    commit_hash=commit_hash,
                    partial=True,
                )

        pushed = self._push(
            status, on_progress=on_progress, inactivity_timeout=inactivity_timeout
        )
        new_status = self.status(status.path)
        if pushed.ok:
            return OperationResult(
                True,
                "push",
                "Đã lưu và đẩy lên GitHub." if committed else "Đã đẩy lên GitHub.",
                status=new_status,
                committed=committed,
                commit_hash=commit_hash,
                pushed=True,
            )

        # Cancelled / network cut / no-progress: the push may still have
        # landed.  Verify against the remote before calling it a failure.
        verified_pushed = self._verify_pushed(status)
        if verified_pushed is None and (
            pushed.cancelled
            or pushed.no_progress_timeout
            or pushed.error_kind in {"network", "no_progress", "timeout"}
        ):
            return OperationResult(
                False,
                "push_unknown",
                (
                    "Đã lưu trên máy, chưa rõ đã lên GitHub hay chưa. "
                    "Hãy kiểm tra lại khi có mạng trước khi đẩy lại."
                    if committed
                    else "Chưa rõ đã lên GitHub hay chưa. "
                    "Hãy kiểm tra lại khi có mạng trước khi đẩy lại."
                ),
                status=new_status,
                committed=committed,
                commit_hash=commit_hash,
                pushed=False,
                partial=True,
                error_kind=pushed.error_kind,
                cancelled=pushed.cancelled,
                raw_error=pushed.stderr,
            )
        if verified_pushed:
            return OperationResult(
                True,
                "push",
                "Đã đẩy lên GitHub.",
                status=self.status(status.path),
                committed=committed,
                commit_hash=commit_hash,
                pushed=True,
            )
        return OperationResult(
            False,
            "push_failed",
            "Đã lưu trên máy, chưa lên GitHub.",
            status=new_status,
            committed=committed,
            commit_hash=commit_hash,
            pushed=False,
            partial=True,
            error_kind=pushed.error_kind,
            cancelled=pushed.cancelled,
            raw_error=pushed.stderr,
        )

    def _fetch_failure(self, status: RepoStatus, fetched: CommandResult) -> OperationResult:
        is_network = fetched.error_kind in {"network", "no_progress"}
        return OperationResult(
            False,
            "fetch",
            self._network_failure_message(fetched, "kiểm tra GitHub"),
            status=self.status(status.path),
            error_kind=fetched.error_kind,
            cancelled=fetched.cancelled,
            offer_local_only=is_network and bool(status.changed),
            warning=LOCAL_ONLY_WARNING if is_network else None,
            raw_error=fetched.stderr,
        )

    @staticmethod
    def _diverged(status: RepoStatus) -> OperationResult:
        return OperationResult(
            False,
            "diverged",
            (
                f"Hai bên đã lệch hai hướng: máy hơn {status.ahead} commit, "
                f"GitHub hơn {status.behind} commit. App khóa cứng, không tự merge."
            ),
            status=status,
            diverged=True,
            ahead=status.ahead,
            behind=status.behind,
        )

    def _verify_pushed(self, status: RepoStatus) -> Optional[bool]:
        """True: landed.  False: verified not landed.  None: cannot tell."""
        if not status.branch:
            return False
        fetched = self.fetch(status.path, inactivity_timeout=15.0)
        if not fetched.ok:
            return None
        fresh = self.status(status.path)
        return fresh.unpushed_commits == 0 and fresh.ahead == 0

    # ------------------------------------------------------------ misc tools
    # ---------------------------------------------------------- rescue (C)
    def untrack_file(self, repo: str | Path, rel_path: str) -> OperationResult:
        """Remove a file from Git tracking, keep it on disk."""
        path = Path(repo).expanduser()
        status = self.status(path)
        if not status.is_git:
            return OperationResult(False, "not_git", "Project chưa có Git.",
                                   status=status)
        result = self._git(
            path, ["rm", "--cached", "--", rel_path]
        )
        if not result.ok:
            return OperationResult(
                False, "untrack_failed",
                f"Không gỡ được {rel_path} khỏi Git.",
                status=self.status(path), raw_error=result.stderr,
            )
        return OperationResult(
            True, "untracked",
            f"Đã gỡ {rel_path} khỏi Git, file vẫn còn trên máy. "
            "Bấm Lưu & Đẩy để đưa thay đổi này lên GitHub. "
            "Nếu file chứa key và đã từng đẩy lên, key vẫn còn trong "
            "lịch sử GitHub: hãy đổi/thu hồi key ngay.",
            status=self.status(path),
        )

    @staticmethod
    def _git_process_running() -> bool:
        if os.name == "nt":
            try:
                out = subprocess.run(
                    ["tasklist", "/FI", "IMAGENAME eq git.exe"],
                    capture_output=True, text=True,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                return "git.exe" in out.stdout.lower()
            except OSError:
                return True
        proc = Path("/proc")
        if proc.exists():
            for entry in proc.iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    comm = (entry / "comm").read_text().strip()
                except OSError:
                    continue
                if comm == "git":
                    return True
            return False
        return True

    def remove_index_lock(self, repo: str | Path) -> OperationResult:
        """Remove .git/index.lock only when no Git process is running."""
        path = Path(repo).expanduser()
        git_dir_result = self._git(path, ["rev-parse", "--git-dir"])
        if not git_dir_result.ok:
            return OperationResult(
                False, "not_git", "Không đọc được thư mục .git.",
                status=self.status(path),
            )
        git_dir = Path(git_dir_result.stdout.strip())
        if not git_dir.is_absolute():
            git_dir = path / git_dir
        lock = git_dir / "index.lock"
        if not lock.exists():
            return OperationResult(
                True, "no_lock", "Không có index.lock nào.",
                status=self.status(path),
            )
        if self._git_process_running():
            return OperationResult(
                False, "git_running",
                "Đang có tiến trình Git chạy, app không gỡ index.lock. "
                "Đóng mọi công cụ Git khác rồi thử lại.",
                status=self.status(path),
            )
        try:
            lock.unlink()
        except OSError as exc:
            return OperationResult(
                False, "lock_failed", f"Không gỡ được index.lock: {exc}",
                status=self.status(path),
            )
        return OperationResult(
            True, "lock_removed", "Đã gỡ index.lock.",
            status=self.status(path),
        )

    def merge_trial(
        self, repo: str | Path, *, on_progress=None,
        inactivity_timeout: Optional[float] = None,
    ) -> OperationResult:
        """Trial-merge diverged histories safely.

        Requires everything saved. Clean merge pushes to the main branch.
        Conflict aborts back to the exact prior state, then pushes the
        local commits to a new branch and returns a compare URL.
        """
        path = Path(repo).expanduser()
        status = self.status(path)
        if not status.is_git or status.issues:
            return OperationResult(
                False, "locked",
                status.issues[0].message if status.issues
                else "Project chưa có Git.",
                status=status,
            )
        if status.changed:
            return OperationResult(
                False, "dirty",
                "Hãy lưu hết file đã sửa trước khi Gộp thử.",
                status=status,
            )
        if not status.origin_url or not status.branch:
            return OperationResult(
                False, "no_origin", "Repo chưa gắn GitHub.",
                status=status,
            )
        fetched = self.fetch(
            path, on_progress=on_progress,
            inactivity_timeout=inactivity_timeout,
        )
        if not fetched.ok:
            return OperationResult(
                False, "fetch_failed",
                "Không tải được bản mới từ GitHub để gộp thử.",
                status=self.status(path), raw_error=fetched.stderr,
            )
        status = self.status(path)
        if status.behind == 0:
            return OperationResult(
                True, "nothing_to_merge",
                "GitHub không có commit mới nào để gộp.",
                status=status,
            )
        remote_ref = f"origin/{status.branch}"
        merge = self._git(
            path, ["merge", "--no-edit", remote_ref], total_timeout=None,
        )
        if merge.ok:
            push = self._git(
                path, ["push", "--progress", "origin", status.branch],
                progress=True, on_progress=on_progress,
                inactivity_timeout=inactivity_timeout,
            )
            if not push.ok:
                return OperationResult(
                    False, "push_failed",
                    "Gộp sạch trên máy nhưng đẩy lên GitHub chưa được. "
                    "Bấm Lưu & Đẩy để thử lại.",
                    status=self.status(path), raw_error=push.stderr,
                    partial=True,
                )
            return OperationResult(
                True, "merged",
                "Gộp sạch, đã đẩy lên nhánh chính.",
                status=self.status(path), pushed=True,
            )
        # Conflict or other merge failure: abort to exact prior state.
        self._git(path, ["merge", "--abort"])
        after = self.status(path)
        if after.changed or after.issues:
            return OperationResult(
                False, "merge_abort_failed",
                "Gộp gặp conflict và app chưa trả repo về nguyên trạng "
                "được. Đừng bấm Đẩy, hãy kiểm tra lại project.",
                status=after, raw_error=merge.stderr,
            )
        stamp = time.strftime("%Y%m%d-%H%M%S")
        new_branch = f"git1click-gop-{stamp}"
        push = self._git(
            path,
            ["push", "--progress", "origin",
             f"HEAD:refs/heads/{new_branch}"],
            progress=True, on_progress=on_progress,
            inactivity_timeout=inactivity_timeout,
        )
        if not push.ok:
            return OperationResult(
                False, "branch_push_failed",
                "Gộp gặp conflict, app đã hủy gộp và giữ nguyên repo, "
                "nhưng đẩy sang nhánh mới chưa được.",
                status=self.status(path), raw_error=push.stderr,
            )
        compare_url = None
        web = self.github_url(path)
        if web:
            compare_url = f"{web}/compare/{status.branch}...{new_branch}"
        return OperationResult(
            True, "conflict_branch",
            f"Gộp gặp conflict nên app đã hủy gộp, repo giữ nguyên. "
            f"Commit của ông đã đẩy sang nhánh {new_branch}, mở trang "
            "so sánh để xử lý tiếp trên GitHub.",
            status=self.status(path), pushed=True,
            compare_url=compare_url,
        )

    def history(self, repo: str | Path, limit: int = 20) -> list[dict]:
        result = self._git(
            repo,
            [
                "log",
                f"-{max(1, limit)}",
                "--date=iso-strict",
                "--pretty=format:%h%x09%ad%x09%an%x09%s",
            ],
        )
        if not result.ok:
            return []
        rows = []
        for line in result.stdout.splitlines():
            parts = line.split("\t", 3)
            if len(parts) == 4:
                rows.append(
                    {"hash": parts[0], "date": parts[1], "author": parts[2], "title": parts[3]}
                )
        return rows

    def github_url(self, repo: str | Path) -> Optional[str]:
        status = self.status(repo)
        url = status.origin_url
        if not url:
            return None
        match = re.match(r"git@github\.com:(.+?)(?:\.git)?$", url)
        if match:
            return f"https://github.com/{match.group(1)}"
        match = re.match(r"ssh://git@github\.com/(.+?)(?:\.git)?$", url)
        if match:
            return f"https://github.com/{match.group(1)}"
        match = re.match(r"https://github\.com/(.+?)(?:\.git)?$", url)
        if match:
            return f"https://github.com/{match.group(1)}"
        return None

    @staticmethod
    def _gitignore_line(path: str) -> str:
        parts = Path(path).parts
        for blocked in ("node_modules", "__pycache__", ".venv", "venv", ".next", ".cache"):
            if blocked in parts[:-1]:
                prefix = "/".join(parts[: parts.index(blocked) + 1])
                return f"/{prefix}/"
        escaped = (
            path.replace("\\", "\\\\")
            .replace("#", "\\#")
            .replace("[", "\\[")
            .replace("]", "\\]")
            .replace("*", "\\*")
            .replace("?", "\\?")
        )
        if escaped.startswith("!"):
            escaped = "\\" + escaped
        return "/" + escaped

    def preview_gitignore_lines(self, paths: list[str]) -> list[str]:
        lines: list[str] = []
        for path in paths:
            line = self._gitignore_line(path)
            if line not in lines:
                lines.append(line)
        return lines

    def add_to_gitignore(
        self, repo: str | Path, paths: list[str], *, confirmed: bool
    ) -> list[str]:
        if not confirmed:
            raise PermissionError("Thêm vào .gitignore cần xem trước và xác nhận.")
        status = self.status(repo)
        eligible = {
            item.path
            for item in status.changed
            if not item.tracked and not item.staged
        }
        ineligible = [path for path in paths if path not in eligible]
        if ineligible:
            raise ValueError(
                "Chỉ thêm vào .gitignore được file chưa bị Git theo dõi và chưa "
                "stage. File mới đã stage thì bỏ stage an toàn trước bằng "
                "git restore --staged -- <file> (file vẫn còn nguyên trên máy): "
                + ", ".join(ineligible)
            )
        lines = self.preview_gitignore_lines(paths)
        ignore_file = Path(status.path) / ".gitignore"
        existing = ignore_file.read_text(encoding="utf-8") if ignore_file.exists() else ""
        existing_lines = set(existing.splitlines())
        new_lines = [line for line in lines if line not in existing_lines]
        if new_lines:
            prefix = "" if not existing or existing.endswith("\n") else "\n"
            with ignore_file.open("a", encoding="utf-8") as handle:
                handle.write(prefix + "\n".join(new_lines) + "\n")
        return new_lines
