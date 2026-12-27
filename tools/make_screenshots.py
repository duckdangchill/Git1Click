#!/usr/bin/env python3
"""Seed five project states and screenshot the real GUI for each.

Run under a virtual display, for example:
  xvfb-run -a -s "-screen 0 1280x860x24" python3 tools/make_screenshots.py out/
Needs customtkinter and mss in the Python that runs it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = Path("/tmp/git1click-shots")


def git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Duck",
        "GIT_AUTHOR_EMAIL": "duck@example.com",
        "GIT_COMMITTER_NAME": "Duck",
        "GIT_COMMITTER_EMAIL": "duck@example.com",
    }
    result = subprocess.run(
        ["git", *args], cwd=cwd, env=env, text=True, capture_output=True
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}\n{result.stdout}\n{result.stderr}")
    return result


def make_repo(name: str) -> Path:
    remote = BASE / f"{name}.git"
    git(BASE, "init", "--bare", "-b", "main", str(remote))
    repo = BASE / name
    git(BASE, "clone", str(remote), str(repo))
    git(repo, "config", "user.name", "Duck")
    git(repo, "config", "user.email", "duck@example.com")
    (repo / "README.md").write_text(f"# {name}\n\nProject mẫu để chụp giao diện.\n")
    (repo / "app.py").write_text("print('xin chào')\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "Khởi tạo project")
    git(repo, "push", "-u", "origin", "main")
    return repo


def seed() -> list[tuple[str, Path]]:
    if BASE.exists():
        shutil.rmtree(BASE)
    BASE.mkdir(parents=True)
    states: list[tuple[str, Path]] = []

    states.append(("01-sach", make_repo("du-an-sach")))

    repo = make_repo("du-an-dang-sua")
    (repo / "README.md").write_text("# du-an-dang-sua\n\nĐã sửa phần giới thiệu.\n")
    (repo / "tinh-nang.py").write_text("def tinh_nang_moi():\n    return True\n")
    states.append(("02-co-file-sua", repo))

    repo = make_repo("du-an-bi-chan")
    (repo / ".env").write_text("API_KEY=khong-duoc-day-len\n")
    (repo / "app.py").write_text("print('bản mới')\n")
    states.append(("03-bi-chan-an-toan", repo))

    repo = make_repo("du-an-do-dang")
    git(repo, "checkout", "-b", "nhanh-phu")
    (repo / "app.py").write_text("print('nhánh phụ')\n")
    git(repo, "commit", "-am", "Sửa ở nhánh phụ")
    git(repo, "checkout", "main")
    (repo / "app.py").write_text("print('nhánh chính')\n")
    git(repo, "commit", "-am", "Sửa ở nhánh chính")
    git(repo, "merge", "nhanh-phu", check=False)  # leaves a real conflict
    states.append(("04-repo-do-dang", repo))

    repo = make_repo("du-an-chua-day")
    (repo / "ghi-chu.md").write_text("Việc đã lưu trên máy, chưa đẩy lên.\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "Thêm ghi chú")
    states.append(("05-da-luu-chua-day", repo))

    repo = make_repo("du-an-nhieu-file")
    bulk = repo / "du-lieu"
    bulk.mkdir()
    for index in range(3000):
        (bulk / f"file-{index:04d}.txt").write_text(f"dòng {index}\n")
    (repo / ".env").write_text("API_KEY=khong-duoc-day-len\n")
    states.append(("06-hang-nghin-file", repo))

    project = BASE / "du-an-chua-git"
    project.mkdir()
    (project / "package.json").write_text('{"name": "du-an-chua-git"}\n')
    (project / "index.js").write_text("console.log('xin chào')\n")
    (project / ".env").write_text("API_KEY=khong-duoc-day-len\n")
    modules = project / "node_modules" / "pkg"
    modules.mkdir(parents=True)
    (modules / "index.js").write_text("x\n")
    states.append(("07-hop-thoai-tao-repo", project))
    return states


def main() -> None:
    out_dir = Path(sys.argv[1] if len(sys.argv) > 1 else "screenshots")
    out_dir.mkdir(parents=True, exist_ok=True)
    states = seed()
    config_dir = BASE / "config"
    config_dir.mkdir()
    (config_dir / "projects.json").write_text(
        json.dumps({"projects": [str(repo) for _name, repo in states]}),
        encoding="utf-8",
    )

    import mss
    import mss.tools

    for shot_name, repo in states:
        ready = BASE / f"ready-{shot_name}"
        env = {
            **os.environ,
            "GIT_1_CLICK_CONFIG_DIR": str(config_dir),
            "GIT_1_CLICK_SELECT": repo.name,
            "GIT_1_CLICK_READY_FILE": str(ready),
            "GIT_1_CLICK_OPEN_DIALOG": "init" if shot_name.startswith("07") else "",
            "HOME": str(BASE),
        }
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "app.py")],
            cwd=ROOT, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        try:
            deadline = time.time() + 30
            while time.time() < deadline and not ready.exists():
                if proc.poll() is not None:
                    raise RuntimeError(proc.stdout.read() if proc.stdout else "")
                time.sleep(0.2)
            if not ready.exists():
                raise RuntimeError(f"App không sẵn sàng cho trạng thái {shot_name}")
            time.sleep(2.0 if shot_name.startswith("07") else 1.2)
            with mss.mss() as sct:
                shot = sct.grab(sct.monitors[1])
                target = out_dir / f"{shot_name}.png"
                mss.tools.to_png(shot.rgb, shot.size, output=str(target))
            print(target)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    main()
