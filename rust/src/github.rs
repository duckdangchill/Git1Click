//! GitHub operations via `gh`, translated from github_ops.py.
//! Checks run before touching the folder; Private is verified with
//! GitHub before any code is pushed.

use crate::core::{expand_home, GitCore, OperationResult, ProgressFn};
use crate::runner::{which, CancelToken, RunOptions, Runner};
use crate::safety::{blocking, classify_path, scan_bytes, sha256_text, Finding};
use serde::Serialize;
use std::path::{Path, PathBuf};
use std::time::Duration;

const BASE_GITIGNORE: &[&str] =
    &[".env", ".env.*", "!.env.example", "*.log", ".DS_Store"];
const NODE_GITIGNORE: &[&str] =
    &["node_modules/", "dist/", "build/", ".next/"];
const PYTHON_GITIGNORE: &[&str] = &[
    "__pycache__/", ".venv/", "venv/", "*.pyc", ".pytest_cache/",
];

pub fn valid_repo_name(name: &str) -> bool {
    if name.is_empty() || name.len() > 100 || name == "." || name == ".." {
        return false;
    }
    let mut chars = name.chars();
    match chars.next() {
        Some(c) if c.is_ascii_alphanumeric() => {}
        _ => return false,
    }
    name.chars()
        .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'))
}

/// Parse https/ssh GitHub repo URL into (owner, name).
pub fn parse_github_url(url: &str) -> Option<(String, String)> {
    let trimmed = url.trim().trim_end_matches('/');
    let rest = trimmed
        .strip_prefix("https://github.com/")
        .or_else(|| trimmed.strip_prefix("git@github.com:"))
        .or_else(|| trimmed.strip_prefix("ssh://git@github.com/"))?;
    let rest = rest.strip_suffix(".git").unwrap_or(rest);
    let (owner, name) = rest.split_once('/')?;
    if owner.is_empty()
        || name.is_empty()
        || name.contains('/')
        || !owner
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-')
        || !name
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'))
    {
        return None;
    }
    Some((owner.to_string(), name.to_string()))
}

#[derive(Debug, Clone, Serialize)]
pub struct InitPreview {
    pub included: Vec<String>,
    pub excluded: Vec<String>,
    pub gitignore_additions: Vec<String>,
    pub findings: Vec<Finding>,
    pub fingerprint: String,
}

/// (old identity, new identity, error message)
pub type IdentityPreview =
    (Option<(String, String)>, Option<(String, String)>, String);

pub struct GitHubOps<'a> {
    pub core: &'a GitCore,
    pub gh: Runner,
}

impl<'a> GitHubOps<'a> {
    pub fn new(core: &'a GitCore) -> Self {
        GitHubOps { core, gh: Runner::new("gh") }
    }
    pub fn with_gh(core: &'a GitCore, gh: Runner) -> Self {
        GitHubOps { core, gh }
    }

    fn gh_run(&self, args: &[&str], cwd: &Path) -> crate::runner::CommandResult {
        self.gh.run(
            args,
            cwd,
            RunOptions {
                total_timeout: Some(Duration::from_secs(60)),
                ..Default::default()
            },
            None,
        )
    }

    /// (ok, message, login)
    pub fn check_cli(&self, cwd: &Path) -> (bool, String, Option<String>) {
        if which(&self.gh.bin).is_none() {
            return (
                false,
                "Máy chưa có GitHub CLI (gh). Hãy cài lại app bằng trình \
                 cài đặt để nó tự cài gh, rồi bấm nút Đăng nhập GitHub."
                    .into(),
                None,
            );
        }
        let auth = self.gh_run(&["auth", "status"], cwd);
        if !auth.ok {
            return (
                false,
                "Chưa đăng nhập GitHub. Bấm nút Đăng nhập GitHub trong \
                 app, nhập mã hiện trên màn hình vào trang GitHub mở ra."
                    .into(),
                None,
            );
        }
        let user = self.gh_run(&["api", "user", "--jq", ".login"], cwd);
        let login = user.stdout.trim().to_string();
        if !user.ok || login.is_empty() {
            return (
                false,
                "Không đọc được tài khoản GitHub. Bấm Đăng nhập GitHub \
                 trong app để đăng nhập lại."
                    .into(),
                None,
            );
        }
        (true, format!("Đã đăng nhập GitHub: {login}"), Some(login))
    }

    pub fn list_accounts(
        &self,
        cwd: &Path,
    ) -> (Vec<String>, Option<String>) {
        let result = self.gh_run(&["auth", "status"], cwd);
        let text = format!("{}\n{}", result.stdout, result.stderr);
        let mut accounts: Vec<String> = Vec::new();
        let mut active: Option<String> = None;
        let mut current: Option<String> = None;
        for line in text.lines() {
            if let Some(idx) = line.find("account ") {
                if line.contains("Logged in to") {
                    let rest = &line[idx + "account ".len()..];
                    let name = rest
                        .split_whitespace()
                        .next()
                        .unwrap_or("")
                        .trim_matches(|c| c == '(' || c == ')')
                        .to_string();
                    if !name.is_empty() {
                        if !accounts.contains(&name) {
                            accounts.push(name.clone());
                        }
                        current = Some(name);
                    }
                    continue;
                }
            }
            if line.contains("Active account: true") {
                if let Some(c) = &current {
                    active = Some(c.clone());
                }
            }
        }
        if active.is_none() {
            active = accounts.first().cloned();
        }
        (accounts, active)
    }

    /// gh auth login --web streamed; code arrives via on_progress.
    /// No 60s timeout; cancellable. Then gh auth setup-git.
    pub fn login_web(
        &self,
        cwd: &Path,
        on_progress: Option<ProgressFn>,
        cancel: Option<CancelToken>,
    ) -> Result<(), String> {
        if which(&self.gh.bin).is_none() {
            return Err(
                "Máy chưa có GitHub CLI (gh) nên chưa đăng nhập được. \
                 Cài lại app bằng trình cài đặt để nó tự cài gh, rồi \
                 bấm Đăng nhập lại."
                    .into(),
            );
        }
        let result = self.gh.run(
            &[
                "auth", "login", "--web", "--git-protocol", "https",
                "--hostname", "github.com",
            ],
            cwd,
            RunOptions {
                progress: true,
                inactivity_timeout: Duration::from_secs(600),
                total_timeout: None,
                cancel,
                input: None,
            },
            on_progress,
        );
        if result.cancelled {
            return Err("Đã hủy đăng nhập.".into());
        }
        if !result.ok {
            return Err(if result.stderr.trim().is_empty() {
                "Đăng nhập chưa xong, kiểm tra mạng rồi thử lại.".into()
            } else {
                result.stderr.trim().to_string()
            });
        }
        let setup = self.gh_run(&["auth", "setup-git"], cwd);
        if !setup.ok {
            return Err(format!(
                "Đăng nhập xong nhưng không nối được Git với GitHub: {}",
                setup.stderr.trim()
            ));
        }
        Ok(())
    }

    pub fn switch_account(&self, cwd: &Path, login: &str) -> Result<(), String> {
        let r = self.gh_run(
            &["auth", "switch", "--hostname", "github.com", "--user", login],
            cwd,
        );
        if r.ok {
            let _ = self.gh_run(&["auth", "setup-git"], cwd);
            Ok(())
        } else {
            Err(r.stderr.trim().to_string())
        }
    }

    pub fn logout_account(&self, cwd: &Path, login: &str) -> Result<(), String> {
        let r = self.gh_run(
            &["auth", "logout", "--hostname", "github.com", "--user", login],
            cwd,
        );
        if r.ok {
            Ok(())
        } else {
            Err(r.stderr.trim().to_string())
        }
    }

    /// (old, new, error) identity preview; GUI asks before applying.
    pub fn identity_preview(
        &self,
        cwd: &Path,
    ) -> IdentityPreview {
        let user = self.gh_run(&["api", "user"], cwd);
        if !user.ok {
            return (None, None, "Không đọc được tài khoản GitHub.".into());
        }
        let data: serde_json::Value = match serde_json::from_str(&user.stdout)
        {
            Ok(v) => v,
            Err(_) => {
                return (
                    None,
                    None,
                    "GitHub trả dữ liệu tài khoản không đọc được.".into(),
                )
            }
        };
        let login = data["login"].as_str().unwrap_or("").to_string();
        if login.is_empty() {
            return (
                None,
                None,
                "Tài khoản GitHub không có tên đăng nhập.".into(),
            );
        }
        let name = data["name"]
            .as_str()
            .filter(|s| !s.is_empty())
            .unwrap_or(&login)
            .to_string();
        let email = match data["email"].as_str().filter(|s| !s.is_empty()) {
            Some(e) => e.to_string(),
            None => format!(
                "{}+{login}@users.noreply.github.com",
                data["id"].as_i64().unwrap_or(0)
            ),
        };
        let old_name =
            self.core.git(cwd, &["config", "--global", "--get", "user.name"]);
        let old_email =
            self.core.git(cwd, &["config", "--global", "--get", "user.email"]);
        let old = (
            if old_name.ok {
                old_name.stdout.trim().to_string()
            } else {
                String::new()
            },
            if old_email.ok {
                old_email.stdout.trim().to_string()
            } else {
                String::new()
            },
        );
        (Some(old), Some((name, email)), String::new())
    }

    pub fn list_repos(
        &self,
        cwd: &Path,
    ) -> (Vec<(String, String, bool)>, String) {
        let result = self.gh_run(
            &[
                "repo", "list", "--limit", "100", "--json",
                "nameWithOwner,url,isPrivate",
            ],
            cwd,
        );
        if !result.ok {
            return (
                Vec::new(),
                if result.stderr.trim().is_empty() {
                    "Không đọc được danh sách repo.".into()
                } else {
                    result.stderr.trim().to_string()
                },
            );
        }
        let data: serde_json::Value = match serde_json::from_str(&result.stdout)
        {
            Ok(v) => v,
            Err(_) => {
                return (
                    Vec::new(),
                    "GitHub trả danh sách repo không đọc được.".into(),
                )
            }
        };
        let mut repos = Vec::new();
        if let Some(items) = data.as_array() {
            for item in items {
                let name = item["nameWithOwner"].as_str().unwrap_or("");
                if !name.is_empty() {
                    repos.push((
                        name.to_string(),
                        item["url"].as_str().unwrap_or("").to_string(),
                        item["isPrivate"].as_bool().unwrap_or(false),
                    ));
                }
            }
        }
        (repos, String::new())
    }

    pub fn clone_repo(
        &self,
        url: &str,
        dest_parent: &Path,
        on_progress: Option<ProgressFn>,
        cancel: Option<CancelToken>,
    ) -> OperationResult {
        let Some((_owner, name)) = parse_github_url(url) else {
            return OperationResult::new(
                false,
                "bad_url",
                "Link không phải repo GitHub hợp lệ.",
            );
        };
        let parent = expand_home(dest_parent);
        let dest = parent.join(&name);
        if dest.exists()
            && std::fs::read_dir(&dest)
                .map(|mut d| d.next().is_some())
                .unwrap_or(false)
        {
            return OperationResult::new(
                false,
                "dest_not_empty",
                format!(
                    "Thư mục {} đã có file, app không ghi đè. Hãy chọn \
                     thư mục khác.",
                    dest.display()
                ),
            );
        }
        if let Err(e) = std::fs::create_dir_all(&parent) {
            return OperationResult::new(
                false,
                "clone_failed",
                format!("Không tạo được thư mục chứa: {e}"),
            );
        }
        let dest_str = dest.to_string_lossy().into_owned();
        let result = self.core.runner.run(
            &["clone", "--progress", url, &dest_str],
            &parent,
            RunOptions {
                progress: true,
                inactivity_timeout: Duration::from_secs(120),
                total_timeout: None,
                cancel,
                input: None,
            },
            on_progress,
        );
        if result.cancelled {
            let mut r =
                OperationResult::new(false, "cancelled", "Đã hủy tải repo.");
            r.cancelled = true;
            if dest.exists() {
                r.status = Some(self.core.status(&dest));
            }
            return r;
        }
        if !result.ok {
            let mut r = OperationResult::new(
                false,
                "clone_failed",
                "Tải repo chưa được. Kiểm tra link, quyền truy cập và \
                 mạng rồi thử lại.",
            );
            r.raw_error = result.stderr;
            return r;
        }
        OperationResult::new(
            true,
            "cloned",
            format!("Đã tải {name} về {}.", dest.display()),
        )
        .with_status(self.core.status(&dest))
    }

    pub fn suggest_gitignore(&self, root: &Path) -> Vec<String> {
        let mut lines: Vec<&str> = BASE_GITIGNORE.to_vec();
        if root.join("package.json").exists() {
            lines.extend(NODE_GITIGNORE);
        }
        if ["pyproject.toml", "requirements.txt", "setup.py", "Pipfile"]
            .iter()
            .any(|m| root.join(m).exists())
        {
            lines.extend(PYTHON_GITIGNORE);
        }
        let existing: std::collections::HashSet<String> =
            std::fs::read_to_string(root.join(".gitignore"))
                .unwrap_or_default()
                .lines()
                .map(|l| l.trim().to_string())
                .collect();
        lines
            .into_iter()
            .filter(|l| !existing.contains(*l))
            .map(|l| l.to_string())
            .collect()
    }

    /// Preview exactly what Git would add, via a temp git-dir.
    pub fn preview_init(&self, path: &Path) -> InitPreview {
        let root = expand_home(path);
        let additions = self.suggest_gitignore(&root);
        let mut all_files: Vec<String> = Vec::new();
        let mut fp_parts: Vec<String> = Vec::new();
        walk_files(&root, &root, &mut all_files, &mut fp_parts);
        all_files.sort();
        fp_parts.sort();
        let fingerprint = sha256_text(&fp_parts.join("|"));

        let tmp = std::env::temp_dir().join(format!(
            "git1click-preview-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0)
        ));
        let git_dir = tmp.join("gitdir");
        let included = (|| -> Option<Vec<String>> {
            std::fs::create_dir_all(&tmp).ok()?;
            let runner = Runner::new("git")
                .with_env("GIT_DIR", &git_dir.to_string_lossy())
                .with_env("GIT_WORK_TREE", &root.to_string_lossy());
            let init = runner.quick(&["init", "-q", "-b", "main"], &root);
            if !init.ok {
                return None;
            }
            if !additions.is_empty() {
                let exclude = git_dir.join("info").join("exclude");
                if let Some(parent) = exclude.parent() {
                    std::fs::create_dir_all(parent).ok()?;
                }
                let mut content =
                    std::fs::read_to_string(&exclude).unwrap_or_default();
                content.push_str(&additions.join("\n"));
                content.push('\n');
                std::fs::write(&exclude, content).ok()?;
            }
            let listed = runner.quick(
                &["ls-files", "--others", "--exclude-standard", "-z"],
                &root,
            );
            if !listed.ok {
                return None;
            }
            let mut files: Vec<String> =
                String::from_utf8_lossy(&listed.stdout_bytes)
                    .split('\0')
                    .filter(|s| !s.is_empty())
                    .map(|s| s.to_string())
                    .collect();
            files.sort();
            Some(files)
        })();
        let _ = std::fs::remove_dir_all(&tmp);

        let Some(included) = included else {
            return InitPreview {
                included: Vec::new(),
                excluded: all_files,
                gitignore_additions: additions,
                findings: vec![Finding::new(
                    "unscanned",
                    ".",
                    "Không hỏi được Git danh sách file sẽ đưa lên, app \
                     dừng để không đoán mò .gitignore."
                        .into(),
                )],
                fingerprint,
            };
        };
        let included_set: std::collections::HashSet<&String> =
            included.iter().collect();
        let excluded: Vec<String> = all_files
            .iter()
            .filter(|f| !included_set.contains(f))
            .cloned()
            .collect();
        let mut findings = Vec::new();
        let allowlist = self
            .core
            .allowlist
            .read()
            .unwrap_or_else(|e| e.into_inner());
        for rel in &included {
            let full = root.join(rel);
            let size = std::fs::metadata(&full).map(|m| m.len()).ok();
            findings.extend(classify_path(rel, size, false, None));
            match std::fs::read(&full) {
                Ok(data) => {
                    let slice = if data.len() > 5 * 1024 * 1024 + 1 {
                        &data[..5 * 1024 * 1024 + 1]
                    } else {
                        &data[..]
                    };
                    findings.extend(scan_bytes(
                        rel,
                        slice,
                        false,
                        None,
                        Some(&allowlist),
                        Some(&root),
                    ));
                }
                Err(e) => findings.push(Finding::new(
                    "unscanned",
                    rel,
                    format!("Không đọc được file để quét: {e}"),
                )),
            }
        }
        InitPreview {
            included,
            excluded,
            gitignore_additions: additions,
            findings,
            fingerprint,
        }
    }

    fn repo_exists(&self, cwd: &Path, owner: &str, name: &str) -> Option<bool> {
        let full = format!("{owner}/{name}");
        let r = self.gh_run(
            &["repo", "view", &full, "--json", "nameWithOwner"],
            cwd,
        );
        if r.ok {
            return Some(true);
        }
        let text = format!("{} {}", r.stderr, r.stdout).to_lowercase();
        if text.contains("not found") || text.contains("could not resolve") {
            Some(false)
        } else {
            None
        }
    }

    /// Shared prechecks; returns login or a failure result.
    fn precheck_create(
        &self,
        path: &Path,
        name: &str,
        steps: &mut Vec<String>,
    ) -> Result<String, Box<OperationResult>> {
        if !valid_repo_name(name) {
            return Err(Box::new(OperationResult::new(
                false,
                "bad_name",
                "Tên repo không hợp lệ: chỉ chữ, số, dấu chấm, gạch \
                 ngang, gạch dưới.",
            )
            .with_status(self.core.status(path))));
        }
        let (ok, message, login) = self.check_cli(path);
        if !ok {
            let mut r = OperationResult::new(false, "gh_check", message)
                .with_status(self.core.status(path));
            r.steps = steps.clone();
            return Err(Box::new(r));
        }
        let login = login.unwrap_or_default();
        steps.push(format!("Đã đăng nhập GitHub: {login}"));
        match self.repo_exists(path, &login, name) {
            Some(true) => {
                let mut r = OperationResult::new(
                    false,
                    "name_taken",
                    format!(
                        "Tên repo {login}/{name} đã có người dùng. App \
                         dừng trước khi tạo repo, nên trên GitHub chưa có \
                         gì mới."
                    ),
                )
                .with_status(self.core.status(path));
                r.steps = steps.clone();
                Err(Box::new(r))
            }
            Some(false) => {
                steps.push(format!("Tên repo {login}/{name} còn trống."));
                Ok(login)
            }
            None => {
                let mut r = OperationResult::new(
                    false,
                    "gh_check",
                    "Không kiểm tra được tên repo còn trống hay không.",
                )
                .with_status(self.core.status(path));
                r.steps = steps.clone();
                Err(Box::new(r))
            }
        }
    }

    fn create_remote_and_push(
        &self,
        path: &Path,
        name: &str,
        private: bool,
        steps: &mut Vec<String>,
        on_progress: Option<ProgressFn>,
        cancel: Option<CancelToken>,
    ) -> OperationResult {
        let visibility = if private { "--private" } else { "--public" };
        let create = self.gh_run(
            &[
                "repo", "create", name, visibility, "--source=.",
                "--remote=origin",
            ],
            path,
        );
        if !create.ok {
            let mut r = OperationResult::new(
                false,
                "create_failed",
                "Không tạo được repo trên GitHub.",
            )
            .with_status(self.core.status(path));
            r.partial = true;
            r.raw_error = create.stderr;
            r.steps = steps.clone();
            return r;
        }
        steps.push(format!(
            "Đã tạo repo {} trên GitHub.",
            if private { "Private" } else { "Public" }
        ));
        if private {
            // Verify PRIVATE with GitHub before pushing any code.
            let view = self.gh_run(
                &["repo", "view", name, "--json", "visibility"],
                path,
            );
            let visibility_ok = view.ok
                && serde_json::from_str::<serde_json::Value>(&view.stdout)
                    .map(|v| {
                        v["visibility"].as_str() == Some("PRIVATE")
                    })
                    .unwrap_or(false);
            if !visibility_ok {
                let mut r = OperationResult::new(
                    false,
                    "visibility_unverified",
                    "Không xác minh được repo là Private nên app dừng \
                     trước khi đẩy, chưa có code nào lên GitHub. Hãy vào \
                     GitHub kiểm tra/đặt Private, rồi bấm nút chính để \
                     đẩy.",
                )
                .with_status(self.core.status(path));
                r.partial = true;
                r.steps = steps.clone();
                return r;
            }
            steps.push("Đã xác minh với GitHub: repo là Private.".into());
        }
        let status = self.core.status(path);
        let branch = status.branch.clone().unwrap_or_else(|| "main".into());
        let push = self.core.runner.run(
            &["push", "--progress", "-u", "origin", &branch],
            path,
            RunOptions {
                progress: true,
                inactivity_timeout: Duration::from_secs(120),
                total_timeout: None,
                cancel,
                input: None,
            },
            on_progress,
        );
        if push.ok {
            let mut r = OperationResult::new(
                true,
                "created_pushed",
                format!("Đã đưa project lên GitHub: {name}"),
            )
            .with_status(self.core.status(path));
            r.pushed = true;
            r.committed = true;
            r.steps = steps.clone();
            r
        } else {
            let mut r = OperationResult::new(
                false,
                "push_failed",
                "Repo đã tạo nhưng đẩy code chưa được. Bấm nút chính để \
                 đẩy lại.",
            )
            .with_status(self.core.status(path));
            r.partial = true;
            r.raw_error = push.stderr;
            r.steps = steps.clone();
            r
        }
    }

    #[allow(clippy::too_many_arguments)]
    pub fn init_and_create(
        &self,
        path: &Path,
        name: &str,
        private: bool,
        confirm_large: bool,
        expected_fingerprint: Option<&str>,
        on_progress: Option<ProgressFn>,
        cancel: Option<CancelToken>,
    ) -> OperationResult {
        let path = expand_home(path);
        let mut steps: Vec<String> = Vec::new();
        if !path.is_dir() {
            return OperationResult::new(
                false,
                "missing",
                "Thư mục project không còn tồn tại.",
            )
            .with_status(self.core.status(&path));
        }
        let status = self.core.status(&path);
        if status.is_git || !status.issues.is_empty() {
            return OperationResult::new(
                false,
                "already_git",
                "Thư mục này đã có Git hoặc đang cần xử lý, không khởi \
                 tạo lại.",
            )
            .with_status(status);
        }
        if let Err(failure) = self.precheck_create(&path, name, &mut steps) {
            return *failure;
        }
        if self.core.identity_missing(&path) {
            let mut r = OperationResult::new(
                false,
                "git_config",
                "Git chưa có tên/email để ghi vào commit.",
            )
            .with_status(status);
            r.steps = steps;
            return r;
        }
        let preview = self.preview_init(&path);
        if let Some(expected) = expected_fingerprint {
            if expected != preview.fingerprint {
                let mut r = OperationResult::new(
                    false,
                    "preview_changed",
                    "File đã thay đổi so với danh sách xem trước. Hãy xem \
                     lại rồi bấm lại.",
                )
                .with_status(self.core.status(&path));
                r.findings = preview.findings;
                r.steps = steps;
                return r;
            }
        }
        if let Some(gate) =
            self.findings_gate(&preview.findings, confirm_large, &path, &steps)
        {
            return gate;
        }
        if preview.included.is_empty() {
            return OperationResult::new(
                false,
                "nothing",
                "Không có file nào để đưa lên sau khi loại trừ .gitignore.",
            )
            .with_status(self.core.status(&path));
        }
        steps.push(format!(
            "Đã quét {} file sẽ đưa lên, loại trừ {} file theo .gitignore.",
            preview.included.len(),
            preview.excluded.len()
        ));
        let init = self.core.git(&path, &["init", "-b", "main"]);
        if !init.ok {
            let mut r = OperationResult::new(
                false,
                "init_failed",
                "Không khởi tạo được Git trong thư mục.",
            )
            .with_status(self.core.status(&path));
            r.raw_error = init.stderr;
            r.steps = steps;
            return r;
        }
        steps.push("Đã khởi tạo Git, branch main.".into());
        if !preview.gitignore_additions.is_empty() {
            let ignore_file = path.join(".gitignore");
            let existing =
                std::fs::read_to_string(&ignore_file).unwrap_or_default();
            let prefix =
                if existing.is_empty() || existing.ends_with('\n') {
                    ""
                } else {
                    "\n"
                };
            let _ = std::fs::write(
                &ignore_file,
                format!(
                    "{existing}{prefix}{}\n",
                    preview.gitignore_additions.join("\n")
                ),
            );
            steps.push(
                "Đã ghi .gitignore đề xuất (không ghi đè dòng cũ).".into(),
            );
        }
        // Scan exactly what Git is about to add, real .gitignore in place.
        let status = self.core.status(&path);
        let post_findings = self.core.scan_worktree(&status);
        if let Some(mut gate) =
            self.findings_gate(&post_findings, confirm_large, &path, &steps)
        {
            gate.partial = true;
            return gate;
        }
        match self.core_commit_first(&status) {
            Ok(hash) => {
                steps.push(format!("Đã tạo commit đầu tiên {hash}."));
            }
            Err(e) => {
                let mut r = OperationResult::new(
                    false,
                    "commit",
                    "Không tạo được commit đầu tiên.",
                )
                .with_status(self.core.status(&path));
                r.partial = true;
                r.raw_error = e;
                r.steps = steps;
                return r;
            }
        }
        self.create_remote_and_push(
            &path, name, private, &mut steps, on_progress, cancel,
        )
    }

    fn core_commit_first(
        &self,
        status: &crate::core::RepoStatus,
    ) -> Result<String, String> {
        // Reuse save_local_only path pieces via direct git add of changed.
        let root = Path::new(&status.path);
        let mut args: Vec<String> = vec!["add".into(), "--".into()];
        for item in &status.changed {
            args.push(item.path.clone());
        }
        let refs: Vec<&str> = args.iter().map(|s| s.as_str()).collect();
        let add = self.core.runner.run(
            &refs,
            root,
            RunOptions { total_timeout: None, ..Default::default() },
            None,
        );
        if !add.ok {
            return Err(add.stderr);
        }
        let commit = self.core.runner.run(
            &["commit", "-m", "Khởi tạo project"],
            root,
            RunOptions { total_timeout: None, ..Default::default() },
            None,
        );
        if !commit.ok {
            return Err(commit.stderr);
        }
        let hash = self.core.git(root, &["rev-parse", "--short", "HEAD"]);
        Ok(hash.stdout.trim().to_string())
    }

    fn findings_gate(
        &self,
        findings: &[Finding],
        confirm_large: bool,
        path: &Path,
        steps: &[String],
    ) -> Option<OperationResult> {
        let blocked = blocking(findings);
        if !blocked.is_empty() {
            let mut r = OperationResult::new(
                false,
                "blocked",
                "Bị chặn an toàn. App dừng trước khi tạo repo, nên trên \
                 GitHub chưa có gì.",
            )
            .with_status(self.core.status(path));
            r.findings = findings.to_vec();
            r.steps = steps.to_vec();
            return Some(r);
        }
        let warns = crate::safety::warnings(findings);
        if !warns.is_empty() && !confirm_large {
            let mut r = OperationResult::new(
                false,
                "confirm",
                "Có cảnh báo file lớn/chưa quét hết cần xác nhận.",
            )
            .with_status(self.core.status(path));
            r.findings = findings.to_vec();
            r.needs_confirmation = true;
            r.steps = steps.to_vec();
            return Some(r);
        }
        None
    }

    #[allow(clippy::too_many_arguments)]
    pub fn create_for_existing(
        &self,
        path: &Path,
        name: &str,
        private: bool,
        confirm_large: bool,
        expected_fingerprint: Option<&str>,
        on_progress: Option<ProgressFn>,
        cancel: Option<CancelToken>,
    ) -> OperationResult {
        let path = expand_home(path);
        let mut steps = Vec::new();
        let status = self.core.status(&path);
        if !status.is_git || !status.issues.is_empty() {
            return OperationResult::new(
                false,
                "locked",
                status
                    .issues
                    .first()
                    .map(|i| i.message.clone())
                    .unwrap_or_else(|| "Project chưa có Git.".into()),
            )
            .with_status(status);
        }
        if status.origin_url.is_some() {
            return OperationResult::new(
                false, "has_origin", "Repo đã có origin rồi.",
            )
            .with_status(status);
        }
        if let Err(failure) = self.precheck_create(&path, name, &mut steps) {
            return *failure;
        }
        if let Some(expected) = expected_fingerprint {
            if expected != status.fingerprint {
                return OperationResult::new(
                    false,
                    "preview_changed",
                    "File đã thay đổi so với danh sách đang hiển thị.",
                )
                .with_status(status);
            }
        }
        let findings = self.core.scan_all(&status);
        if let Some(gate) =
            self.findings_gate(&findings, confirm_large, &path, &steps)
        {
            return gate;
        }
        if !status.changed.is_empty() {
            if self.core.identity_missing(&path) {
                return OperationResult::new(
                    false,
                    "git_config",
                    "Git chưa có tên/email để ghi vào commit.",
                )
                .with_status(status);
            }
            let saved = self.core.save_local_only(
                &path,
                None,
                Some(&status.fingerprint),
                confirm_large,
            );
            if !saved.ok {
                return saved;
            }
            steps.push("Đã lưu thay đổi trên máy.".into());
        }
        self.create_remote_and_push(
            &path, name, private, &mut steps, on_progress, cancel,
        )
    }

    pub fn attach_existing(
        &self,
        path: &Path,
        url: &str,
        confirm_large: bool,
        on_progress: Option<ProgressFn>,
        cancel: Option<CancelToken>,
    ) -> OperationResult {
        let path = expand_home(path);
        let mut steps = Vec::new();
        let status = self.core.status(&path);
        if !status.is_git || !status.issues.is_empty() {
            return OperationResult::new(
                false,
                "locked",
                status
                    .issues
                    .first()
                    .map(|i| i.message.clone())
                    .unwrap_or_else(|| "Project chưa có Git.".into()),
            )
            .with_status(status);
        }
        if status.origin_url.is_some() {
            return OperationResult::new(
                false, "has_origin", "Repo đã có origin rồi.",
            )
            .with_status(status);
        }
        if parse_github_url(url).is_none() {
            return OperationResult::new(
                false,
                "bad_url",
                "Link không phải repo GitHub hợp lệ.",
            )
            .with_status(status);
        }
        let findings = self.core.scan_all(&status);
        if let Some(gate) =
            self.findings_gate(&findings, confirm_large, &path, &steps)
        {
            return gate;
        }
        // Probe remote history before attaching origin.
        let ls = self.core.runner.run(
            &["ls-remote", url],
            &path,
            RunOptions {
                progress: true,
                inactivity_timeout: Duration::from_secs(120),
                total_timeout: None,
                cancel: cancel.clone(),
                input: None,
            },
            on_progress.clone(),
        );
        if !ls.ok {
            let mut r = OperationResult::new(
                false,
                "ls_remote_failed",
                "Không đọc được repo GitHub đích. Kiểm tra link và quyền \
                 truy cập.",
            )
            .with_status(self.core.status(&path));
            r.raw_error = ls.stderr;
            return r;
        }
        let remote_has_refs = ls
            .stdout
            .lines()
            .any(|l| l.contains("refs/heads/"));
        if remote_has_refs && status.has_head_commit {
            let fetch = self.core.runner.run(
                &[
                    "fetch", "--progress", url,
                    "+refs/heads/*:refs/remotes/__git1click_probe/*",
                ],
                &path,
                RunOptions {
                    progress: true,
                    inactivity_timeout: Duration::from_secs(120),
                    total_timeout: None,
                    cancel: cancel.clone(),
                    input: None,
                },
                on_progress.clone(),
            );
            let related = if fetch.ok {
                let branch =
                    status.branch.clone().unwrap_or_else(|| "main".into());
                let probe = format!("refs/remotes/__git1click_probe/{branch}");
                let base = self.core.git(
                    &path,
                    &["merge-base", "HEAD", &probe],
                );
                base.ok && !base.stdout.trim().is_empty()
            } else {
                false
            };
            // Clean probe refs whatever happened.
            let refs = self.core.git(
                &path,
                &[
                    "for-each-ref", "--format=%(refname)",
                    "refs/remotes/__git1click_probe/",
                ],
            );
            for line in refs.stdout.lines() {
                let _ = self
                    .core
                    .git(&path, &["update-ref", "-d", line.trim()]);
            }
            if !related {
                return OperationResult::new(
                    false,
                    "unrelated",
                    "Repo GitHub đích có lịch sử khác hẳn project này. \
                     App khóa cứng, không force push, không tự merge.",
                )
                .with_status(self.core.status(&path));
            }
            steps.push("Lịch sử repo đích liên quan tới project.".into());
        }
        let add = self.core.git(&path, &["remote", "add", "origin", url]);
        if !add.ok {
            let mut r = OperationResult::new(
                false, "attach_failed", "Không gắn được origin.",
            )
            .with_status(self.core.status(&path));
            r.raw_error = add.stderr;
            return r;
        }
        steps.push("Đã gắn origin.".into());
        if !status.changed.is_empty() {
            let fresh = self.core.status(&path);
            let saved = self.core.save_local_only(
                &path,
                None,
                Some(&fresh.fingerprint),
                confirm_large,
            );
            if !saved.ok {
                return saved;
            }
        }
        // Push (or report pull-first when remote is ahead).
        let fetched = self.core.fetch(&path, on_progress.clone(), cancel.clone());
        if fetched.ok {
            let after = self.core.status(&path);
            if after.behind > 0 && after.ahead == 0 {
                let mut r = OperationResult::new(
                    true,
                    "attached_pull_first",
                    "Đã gắn repo GitHub. GitHub có bản mới, hãy kéo về \
                     trước.",
                )
                .with_status(after);
                r.steps = steps;
                return r;
            }
            if after.behind > 0 && after.ahead > 0 {
                let mut r = OperationResult::new(
                    true,
                    "attached_diverged",
                    "Đã gắn repo GitHub. Hai bên lệch hai hướng, bấm Gộp \
                     thử.",
                )
                .with_status(after);
                r.steps = steps;
                return r;
            }
        }
        let status = self.core.status(&path);
        let branch = status.branch.clone().unwrap_or_else(|| "main".into());
        let push = self.core.runner.run(
            &["push", "--progress", "-u", "origin", &branch],
            &path,
            RunOptions {
                progress: true,
                inactivity_timeout: Duration::from_secs(120),
                total_timeout: None,
                cancel,
                input: None,
            },
            on_progress,
        );
        if push.ok {
            let mut r = OperationResult::new(
                true,
                "attached_pushed",
                "Đã gắn repo GitHub và đẩy lên.",
            )
            .with_status(self.core.status(&path));
            r.pushed = true;
            r.steps = steps;
            r
        } else {
            let mut r = OperationResult::new(
                false,
                "push_failed",
                "Đã gắn origin nhưng đẩy chưa được. Bấm nút chính để đẩy \
                 lại.",
            )
            .with_status(self.core.status(&path));
            r.partial = true;
            r.raw_error = push.stderr;
            r.steps = steps;
            r
        }
    }
}

fn walk_files(
    root: &Path,
    dir: &Path,
    files: &mut Vec<String>,
    fp_parts: &mut Vec<String>,
) {
    let Ok(entries) = std::fs::read_dir(dir) else {
        return;
    };
    let mut entries: Vec<PathBuf> =
        entries.flatten().map(|e| e.path()).collect();
    entries.sort();
    for entry in entries {
        let name = entry
            .file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .unwrap_or_default();
        if entry.is_dir() {
            if name != ".git" {
                walk_files(root, &entry, files, fp_parts);
            }
        } else if let Ok(rel) = entry.strip_prefix(root) {
            let rel_str = rel.to_string_lossy().replace('\\', "/");
            files.push(rel_str.clone());
            match std::fs::metadata(&entry) {
                Ok(m) => {
                    let mt = m
                        .modified()
                        .ok()
                        .and_then(|t| {
                            t.duration_since(std::time::UNIX_EPOCH).ok()
                        })
                        .map(|d| d.as_nanos())
                        .unwrap_or(0);
                    fp_parts.push(format!("{rel_str}:{}:{mt}", m.len()));
                }
                Err(_) => fp_parts.push(format!("{rel_str}:?")),
            }
        }
    }
}
