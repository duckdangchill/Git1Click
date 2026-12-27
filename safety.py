"""Safety scanning for Git 1 Click.

This module never prints or stores a matched secret value.  Findings carry
only the file, line, pattern class and one-way hashes, so a false positive can
be ignored for exactly one occurrence after explicit user confirmation.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, Optional

WARN_FILE_BYTES = 50 * 1024 * 1024
BLOCK_FILE_BYTES = 100 * 1024 * 1024
MAX_CONTENT_SCAN_BYTES = 5 * 1024 * 1024

BLOCKED_DIR_NAMES = {
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".next",
    ".cache",
}
BLOCKED_EXTENSIONS = {
    ".db",
    ".sqlite",
    ".sqlite3",
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".keystore",
    ".jks",
}
BLOCKED_FILENAMES = {
    "credentials",
    "credentials.json",
    ".credentials",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
}

# Exact-shape, minimum-length patterns only.  Merely mentioning a prefix in
# code, documentation or in these regular expressions must not match.
SECRET_PATTERNS: list[tuple[str, str, re.Pattern[str]]] = [
    (
        "github_token",
        "GitHub token",
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b"),
    ),
    (
        "github_fine_grained_token",
        "GitHub fine-grained token",
        re.compile(r"\bgithub_pat_[A-Za-z0-9_]{82,}\b"),
    ),
    (
        "openai_key",
        "OpenAI-style API key",
        re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{48,}\b"),
    ),
    (
        "anthropic_key",
        "Anthropic API key",
        re.compile(r"\bsk-ant-(?:api03-)?[A-Za-z0-9_-]{40,}\b"),
    ),
    (
        "aws_access_key",
        "AWS access key",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    ),
    (
        "slack_token",
        "Slack token",
        re.compile(r"\bxox[bpars]-[0-9]{10,}-[0-9]{10,}-[A-Za-z0-9]{20,}\b"),
    ),
    (
        "private_key",
        "Private key header",
        re.compile(
            r"-----BEGIN (?:ENCRYPTED |RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----"
            r"|-----BEGIN PGP PRIVATE KEY " r"BLOCK-----"
        ),
    ),
]

_PLACEHOLDER_HINTS = (
    "your_",
    "your-",
    "example",
    "placeholder",
    "dummy",
    "xxxx",
    "<token",
    "<key",
    "${",
    "process.env",
    "os.environ",
    "getenv(",
)


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


@dataclass
class Finding:
    kind: str
    path: str
    reason: str
    severity: str = "block"  # block | warn
    pattern_id: Optional[str] = None
    line_no: Optional[int] = None
    line_hash: Optional[str] = None
    match_hash: Optional[str] = None
    commit: Optional[str] = None
    size: Optional[int] = None
    tracked: bool = False
    can_gitignore: bool = False
    guidance: Optional[str] = None
    blob_oid: Optional[str] = None

    @property
    def is_blocking(self) -> bool:
        return self.severity == "block"

    def public_dict(self) -> dict:
        """A log/UI-safe representation; it contains no secret value."""
        return asdict(self)


class SecretAllowlist:
    """Per-occurrence false-positive ignores, stored without secret values."""

    def __init__(self, storage_path: Optional[Path] = None):
        self.storage_path = storage_path
        self._entries: set[tuple[str, str, str, str, str]] = set()
        if storage_path and storage_path.exists():
            try:
                raw = json.loads(storage_path.read_text(encoding="utf-8"))
                for item in raw.get("entries", []):
                    self._entries.add(
                        (
                            str(item["repo"]),
                            str(item["path"]),
                            str(item["pattern_id"]),
                            str(item["line_hash"]),
                            str(item["match_hash"]),
                        )
                    )
            except (OSError, ValueError, KeyError, TypeError):
                # A corrupt allowlist must fail closed: ignore nothing.
                self._entries = set()

    @staticmethod
    def _repo_key(repo_path: str | Path) -> str:
        return _sha256_text(str(Path(repo_path).resolve()))

    def _key(self, repo_path: str | Path, finding: Finding) -> Optional[tuple[str, str, str, str, str]]:
        if not (finding.pattern_id and finding.line_hash and finding.match_hash):
            return None
        return (
            self._repo_key(repo_path),
            finding.path,
            finding.pattern_id,
            finding.line_hash,
            finding.match_hash,
        )

    def is_allowed(self, repo_path: str | Path, finding: Finding) -> bool:
        key = self._key(repo_path, finding)
        return bool(key and key in self._entries)

    def add(self, repo_path: str | Path, finding: Finding, *, confirmed: bool) -> None:
        if not confirmed:
            raise PermissionError("Bỏ qua cảnh báo key cần Duck xác nhận trước.")
        key = self._key(repo_path, finding)
        if key is None:
            raise ValueError("Chỉ bỏ qua được từng chỗ khớp mẫu key cụ thể.")
        self._entries.add(key)
        self._save()

    def _save(self) -> None:
        if not self.storage_path:
            return
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "entries": [
                {
                    "repo": repo,
                    "path": path,
                    "pattern_id": pattern_id,
                    "line_hash": line_hash,
                    "match_hash": match_hash,
                }
                for repo, path, pattern_id, line_hash, match_hash in sorted(self._entries)
            ]
        }
        tmp = self.storage_path.with_suffix(self.storage_path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.storage_path)


def classify_path(
    path: str,
    *,
    size: Optional[int] = None,
    tracked: bool = False,
    commit: Optional[str] = None,
) -> list[Finding]:
    """Filename, directory and size rules for one path that would be pushed."""
    findings: list[Finding] = []
    pure = Path(path)
    parts = pure.parts
    name = pure.name
    lower_name = name.lower()
    suffix = pure.suffix.lower()

    def add(reason: str, *, can_gitignore: bool = False, severity: str = "block") -> None:
        findings.append(
            Finding(
                kind="blocked_file" if severity == "block" else "large_file",
                path=path,
                reason=reason,
                severity=severity,
                commit=commit,
                size=size,
                tracked=tracked,
                can_gitignore=bool(can_gitignore and not tracked and commit is None),
            )
        )

    blocked_dirs = [part for part in parts[:-1] if part in BLOCKED_DIR_NAMES]
    if blocked_dirs:
        add(f"Nằm trong thư mục không nên commit: {blocked_dirs[0]}/", can_gitignore=True)

    sample_env = lower_name in {
        ".env.example",
        ".env.sample",
        ".env.template",
        "example.env",
        "sample.env",
        "template.env",
    } or lower_name.endswith((".env.example", ".env.sample", ".env.template")) or (
        ".env." in lower_name
        and lower_name.endswith((".example", ".sample", ".template"))
    )
    if sample_env:
        pass  # Allowed by name; content is still scanned separately.
    elif lower_name == ".env" or lower_name.startswith(".env.") or lower_name.endswith(".env"):
        add("File môi trường có thể chứa bí mật", can_gitignore=True)
    elif lower_name in BLOCKED_FILENAMES:
        add("File credential/key không được đẩy lên GitHub", can_gitignore=True)
    elif suffix in BLOCKED_EXTENSIONS:
        if suffix in {".db", ".sqlite", ".sqlite3"}:
            add("File database không được đẩy lên GitHub", can_gitignore=True)
        else:
            add("File key/cert không được đẩy lên GitHub", can_gitignore=True)

    if size is not None:
        if size >= BLOCK_FILE_BYTES:
            add(f"File quá lớn ({size / 1024 / 1024:.1f} MB, từ 100 MB bị chặn)")
        elif size > WARN_FILE_BYTES:
            add(
                f"File lớn ({size / 1024 / 1024:.1f} MB, trên 50 MB cần xác nhận)",
                severity="warn",
            )
    return findings


def _looks_like_placeholder(line: str, matched: str) -> bool:
    lower_line = line.lower()
    lower_match = matched.lower()
    if any(hint in lower_match for hint in ("xxxx", "example", "placeholder", "dummy")):
        return True
    # A real-looking value assigned from the environment is not a literal key;
    # the exact-shape patterns normally will not match those lines anyway.
    return any(hint in lower_line for hint in _PLACEHOLDER_HINTS) and (
        "xxxx" in lower_line or "example" in lower_line or "placeholder" in lower_line
    )


def scan_text(
    path: str,
    text: str,
    *,
    tracked: bool = False,
    commit: Optional[str] = None,
    allowlist: Optional[SecretAllowlist] = None,
    repo_path: Optional[str | Path] = None,
) -> list[Finding]:
    findings: list[Finding] = []
    lines = text.splitlines()

    # Conflict markers block only as a pair.  A lone ======= line is normal
    # Markdown (setext heading underline) and must not block.
    has_open = any(re.match(r"<{7}(?:\s|$)", line) for line in lines)
    has_close = any(re.match(r">{7}(?:\s|$)", line) for line in lines)
    if has_open and has_close:
        findings.append(
            Finding(
                kind="conflict",
                path=path,
                reason="Còn dấu conflict chưa giải quyết (có cả <<<<<<< và >>>>>>>)",
                commit=commit,
                tracked=tracked,
            )
        )

    for line_no, line in enumerate(lines, start=1):
        for pattern_id, label, pattern in SECRET_PATTERNS:
            for match in pattern.finditer(line):
                matched = match.group(0)
                if _looks_like_placeholder(line, matched):
                    continue
                finding = Finding(
                    kind="secret",
                    path=path,
                    reason=f"Có mẫu {label} trong nội dung",
                    pattern_id=pattern_id,
                    line_no=line_no,
                    line_hash=_sha256_text(line),
                    match_hash=_sha256_text(matched),
                    commit=commit,
                    tracked=tracked,
                    can_gitignore=False,
                )
                if allowlist and repo_path and allowlist.is_allowed(repo_path, finding):
                    continue
                findings.append(finding)
    return findings


def scan_bytes(
    path: str,
    data: bytes,
    *,
    tracked: bool = False,
    commit: Optional[str] = None,
    allowlist: Optional[SecretAllowlist] = None,
    repo_path: Optional[str | Path] = None,
) -> list[Finding]:
    if len(data) > MAX_CONTENT_SCAN_BYTES:
        return [
            Finding(
                kind="unscanned",
                path=path,
                reason="File text quá lớn để quét hết nội dung key",
                severity="warn",
                commit=commit,
                size=len(data),
                tracked=tracked,
            )
        ]
    if b"\x00" in data[:8192]:
        return []  # Binary: filename and size rules still apply elsewhere.
    text = data.decode("utf-8", errors="replace")
    return scan_text(
        path,
        text,
        tracked=tracked,
        commit=commit,
        allowlist=allowlist,
        repo_path=repo_path,
    )


def blocking(findings: Iterable[Finding]) -> list[Finding]:
    return [finding for finding in findings if finding.is_blocking]


def warnings(findings: Iterable[Finding]) -> list[Finding]:
    return [finding for finding in findings if not finding.is_blocking]
