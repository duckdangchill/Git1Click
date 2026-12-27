"""Persistent app data for Git 1 Click.

Projects and the false-positive allowlist live under
~/.config/git-1-click/ so closing the app loses nothing.  The allowlist
stores only one-way hashes, never secret values.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from git_core import GitCore
from safety import SecretAllowlist

ENV_CONFIG_DIR = "GIT_1_CLICK_CONFIG_DIR"


def config_dir() -> Path:
    override = os.environ.get(ENV_CONFIG_DIR)
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "git-1-click"


def projects_path() -> Path:
    return config_dir() / "projects.json"


def allowlist_path() -> Path:
    return config_dir() / "allowlist.json"


def load_projects() -> list[str]:
    path = projects_path()
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    projects: list[str] = []
    for item in raw.get("projects", []):
        value = str(item)
        if value and value not in projects:
            projects.append(value)
    return projects


def save_projects(projects: list[str]) -> None:
    path = projects_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"projects": list(dict.fromkeys(projects))}
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def make_core() -> GitCore:
    """Core wired to the persistent allowlist file."""
    return GitCore(allowlist=SecretAllowlist(allowlist_path()))
