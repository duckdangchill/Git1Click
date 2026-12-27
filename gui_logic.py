"""Pure GUI decisions for Git 1 Click, testable without a display."""

from __future__ import annotations

from git_core import ChangedFile, RepoStatus
from safety import Finding

PREVIEW_LIMIT = 200


def blocking_findings(findings: list[Finding]) -> list[Finding]:
    return [finding for finding in findings if finding.is_blocking]


def badge_for(
    status: RepoStatus,
    findings: list[Finding] | None = None,
    scanned_fingerprint: str | None = None,
) -> str:
    """Badge for a card/detail header.

    A missing folder or any repo issue is "Cần xử lý".  A project that was
    scanned and found blocked is also "Cần xử lý", but only while the scan
    still matches the status fingerprint it was taken from.
    """
    if status.issues:
        return "Cần xử lý"
    if (
        findings
        and scanned_fingerprint is not None
        and scanned_fingerprint == status.fingerprint
        and blocking_findings(findings)
    ):
        return "Cần xử lý"
    return status.badge


def findings_for_selected(
    selected: str | None,
    status: RepoStatus | None,
    scanned: dict[str, tuple[str, list[Finding]]],
) -> list[Finding]:
    """Findings belong to one project and one fingerprint, never leak."""
    if not selected or status is None:
        return []
    entry = scanned.get(selected)
    if entry is None:
        return []
    fingerprint, findings = entry
    if fingerprint != status.fingerprint:
        return []
    return findings


def order_changed(
    changed: list[ChangedFile], findings: list[Finding]
) -> list[ChangedFile]:
    blocked_paths = {finding.path for finding in blocking_findings(findings)}
    return sorted(changed, key=lambda item: item.path not in blocked_paths)


def limit_preview(
    changed: list[ChangedFile],
    findings: list[Finding],
    limit: int = PREVIEW_LIMIT,
) -> tuple[list[ChangedFile], int]:
    ordered = order_changed(changed, findings)
    shown = ordered[:limit]
    return shown, len(ordered) - len(shown)


def summary_counts(changed: list[ChangedFile]) -> dict[str, int]:
    counts = {"new": 0, "modified": 0, "deleted": 0, "conflict": 0, "other": 0}
    for item in changed:
        if item.status in {"new", "untracked"}:
            counts["new"] += 1
        elif item.status == "modified":
            counts["modified"] += 1
        elif item.status == "deleted":
            counts["deleted"] += 1
        elif item.status == "unmerged":
            counts["conflict"] += 1
        else:
            counts["other"] += 1
    return counts


def write_locked(running_repo: str | None) -> bool:
    """While anything runs, write buttons lock on every project."""
    return running_repo is not None


def should_finish_operation_ui(
    result_stage: str, context: dict, running_repo: str | None
) -> bool:
    """A busy answer must not stop the real operation's progress/cancel UI."""
    if context.get("busy_probe"):
        return False
    if result_stage == "busy" and running_repo is not None:
        return False
    return True


def drafts_after_result(
    drafts: dict[str, str], repo: str, *, committed: bool
) -> dict[str, str]:
    """Keep the typed commit message until a commit actually succeeds."""
    updated = dict(drafts)
    if committed:
        updated.pop(repo, None)
    return updated


def ordered_findings(findings: list[Finding]) -> list[Finding]:
    """Blocked first, then warnings; both render above the file list."""
    return sorted(findings, key=lambda finding: not finding.is_blocking)
