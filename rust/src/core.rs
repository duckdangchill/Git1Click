//! Git core translated from git_core.py: status, scanning, save/push,
//! pull ff-only, merge trial, rescue buttons. No reset/checkout/clean/
//! stash/force-push path exists anywhere in this file.

use crate::runner::{sanitize, CancelToken, CommandResult, RunOptions, Runner};
use crate::safety::{
    blocking, classify_path, scan_bytes, sha256_text, warnings, Finding,
    SecretAllowlist,
};
use serde::Serialize;
use std::collections::HashSet;
use std::path::{Path, PathBuf};
use std::time::Duration;

pub type ProgressFn = crate::runner::ProgressCallback;

#[derive(Debug, Clone, Serialize)]
pub struct RepoIssue {
    pub code: String,
    pub message: String,
    pub guidance: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct ChangedFile {
    pub path: String,
    pub status: String, // untracked|new|modified|deleted|renamed|unmerged
    pub old_path: Option<String>,
    pub staged: bool,
    pub tracked: bool,
    pub in_head: bool,
    pub size: u64,
    pub mtime_ns: i128,
    pub nested_repo: bool,
}

#[derive(Debug, Clone, Serialize)]
pub struct RepoStatus {
    pub path: String,
    pub is_git: bool,
    pub branch: Option<String>,
    pub detached: bool,
    pub origin_url: Option<String>,
    pub upstream: Option<String>,
    pub ahead: usize,
    pub behind: usize,
    pub unpushed_commits: usize,
    pub has_head_commit: bool,
    pub changed: Vec<ChangedFile>,
    pub issues: Vec<RepoIssue>,
    pub fingerprint: String,
    pub repo_root: Option<String>,
}

impl RepoStatus {
    pub fn badge(&self) -> &'static str {
        if !self.issues.is_empty() {
            "Cần xử lý"
        } else if !self.is_git {
            "Chưa có Git"
        } else if !self.changed.is_empty() {
            "Có file sửa"
        } else if self.unpushed_commits > 0 {
            "Đã lưu, chưa đẩy"
        } else if self.behind > 0 {
            "Có bản mới"
        } else {
            "Đã đồng bộ"
        }
    }
    fn empty(path: &Path) -> Self {
        RepoStatus {
            path: path.to_string_lossy().into_owned(),
            is_git: false,
            branch: None,
            detached: false,
            origin_url: None,
            upstream: None,
            ahead: 0,
            behind: 0,
            unpushed_commits: 0,
            has_head_commit: false,
            changed: Vec::new(),
            issues: Vec::new(),
            fingerprint: String::new(),
            repo_root: None,
        }
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct OperationResult {
    pub ok: bool,
    pub stage: String,
    pub message: String,
    pub status: Option<RepoStatus>,
    pub findings: Vec<Finding>,
    pub committed: bool,
    pub pushed: bool,
    pub partial: bool,
    pub offer_local_only: bool,
    pub needs_confirmation: bool,
    pub cancelled: bool,
    pub raw_error: String,
    pub compare_url: Option<String>,
    pub steps: Vec<String>,
}

impl OperationResult {
    pub fn new(ok: bool, stage: &str, message: impl Into<String>) -> Self {
        OperationResult {
            ok,
            stage: stage.to_string(),
            message: message.into(),
            status: None,
            findings: Vec::new(),
            committed: false,
            pushed: false,
            partial: false,
            offer_local_only: false,
            needs_confirmation: false,
            cancelled: false,
            raw_error: String::new(),
            compare_url: None,
            steps: Vec::new(),
        }
    }
    pub fn with_status(mut self, status: RepoStatus) -> Self {
        self.status = Some(status);
        self
    }
}

pub struct GitCore {
    pub runner: Runner,
    pub allowlist: std::sync::RwLock<SecretAllowlist>,
}

impl GitCore {
    pub fn new(allowlist: SecretAllowlist) -> Self {
        GitCore {
            runner: Runner::new("git"),
            allowlist: std::sync::RwLock::new(allowlist),
        }
    }
    pub fn git(&self, repo: &Path, args: &[&str]) -> CommandResult {
        self.runner.quick(args, repo)
    }
    fn git_progress(
        &self,
        repo: &Path,
        args: &[&str],
        on_progress: Option<ProgressFn>,
        cancel: Option<CancelToken>,
    ) -> CommandResult {
        self.runner.run(
            args,
            repo,
            RunOptions {
                progress: true,
                inactivity_timeout: Duration::from_secs(120),
                total_timeout: None,
                cancel,
                input: None,
            },
            on_progress,
        )
    }

    fn changed_file(
        &self,
        root: &Path,
        path: &str,
        status: &str,
        old_path: Option<String>,
        staged: bool,
    ) -> ChangedFile {
        let full = root.join(path);
        let (size, mtime_ns) = match std::fs::metadata(&full) {
            Ok(m) => {
                let mt = m
                    .modified()
                    .ok()
                    .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                    .map(|d| d.as_nanos() as i128)
                    .unwrap_or(0);
                (m.len(), mt)
            }
            Err(_) => (0, 0),
        };
        ChangedFile {
            path: path.to_string(),
            status: status.to_string(),
            old_path,
            staged,
            tracked: status != "untracked",
            in_head: false,
            size,
            mtime_ns,
            nested_repo: false,
        }
    }

    pub fn status(&self, path: &Path) -> RepoStatus {
        let repo = expand_home(path);
        if !repo.is_dir() {
            let mut s = RepoStatus::empty(&repo);
            s.issues.push(RepoIssue {
                code: "missing".into(),
                message: "Thư mục project không còn tồn tại.".into(),
                guidance: None,
            });
            return s;
        }
        let top = self.git(&repo, &["rev-parse", "--show-toplevel"]);
        let repo_resolved =
            std::fs::canonicalize(&repo).unwrap_or_else(|_| repo.clone());
        if repo.join(".git").exists()
            && (!top.ok
                || std::fs::canonicalize(top.stdout.trim())
                    .unwrap_or_default()
                    != repo_resolved)
        {
            let mut s = RepoStatus::empty(&repo);
            s.is_git = true;
            s.issues.push(RepoIssue {
                code: "git_unreadable".into(),
                message: "Có thư mục .git nhưng Git không đọc được repo này."
                    .into(),
                guidance: Some(
                    "Kiểm tra quyền đọc .git và .git/HEAD, .git/config. \
                     Sao lưu cả thư mục trước khi sửa, đừng xóa .git."
                        .into(),
                ),
            });
            return s;
        }
        if !top.ok {
            return RepoStatus::empty(&repo);
        }
        let root = PathBuf::from(top.stdout.trim());
        if std::fs::canonicalize(&root).unwrap_or_default() != repo_resolved {
            let mut s = RepoStatus::empty(&repo);
            s.is_git = true;
            s.repo_root = Some(root.to_string_lossy().into_owned());
            s.fingerprint = format!("not-repo-root:{}", root.display());
            s.issues.push(RepoIssue {
                code: "not_repo_root".into(),
                message: "Thư mục này không phải gốc repo.".into(),
                guidance: Some(format!(
                    "Gốc repo đang ở {}. Hãy gỡ thẻ này và thêm đúng thư \
                     mục gốc đó. App khóa mọi nút ghi và không tự git init \
                     lồng bên trong thư mục con.",
                    root.display()
                )),
            });
            return s;
        }
        let git_dir_result =
            self.git(&root, &["rev-parse", "--absolute-git-dir"]);
        let git_dir = if git_dir_result.ok {
            PathBuf::from(git_dir_result.stdout.trim())
        } else {
            root.join(".git")
        };
        let porcelain = self.git(
            &root,
            &[
                "status", "--porcelain=v2", "-z", "--branch",
                "--untracked-files=all",
            ],
        );
        let mut branch: Option<String> = None;
        let mut detached = false;
        let mut upstream: Option<String> = None;
        let mut ahead = 0usize;
        let mut behind = 0usize;
        let mut has_head = false;
        let mut changed: Vec<ChangedFile> = Vec::new();
        let mut unmerged_paths: Vec<String> = Vec::new();

        let text = String::from_utf8_lossy(&porcelain.stdout_bytes);
        let tokens: Vec<&str> = text.split('\0').collect();
        let mut i = 0;
        while i < tokens.len() {
            let token = tokens[i];
            i += 1;
            if token.is_empty() {
                continue;
            } else if let Some(rest) = token.strip_prefix("# branch.oid ") {
                has_head = rest.trim() != "(initial)";
            } else if let Some(rest) = token.strip_prefix("# branch.head ") {
                let head = rest.trim();
                if head.starts_with('(') {
                    detached = true;
                } else {
                    branch = Some(head.to_string());
                }
            } else if let Some(rest) =
                token.strip_prefix("# branch.upstream ")
            {
                upstream = Some(rest.trim().to_string());
            } else if let Some(rest) = token.strip_prefix("# branch.ab ") {
                // +A -B
                for part in rest.split_whitespace() {
                    if let Some(v) = part.strip_prefix('+') {
                        ahead = v.parse().unwrap_or(0);
                    } else if let Some(v) = part.strip_prefix('-') {
                        behind = v.parse().unwrap_or(0);
                    }
                }
            } else if let Some(rest) = token.strip_prefix("? ") {
                changed.push(self.changed_file(
                    &root, rest, "untracked", None, false,
                ));
            } else if token.starts_with("u ") {
                let parts: Vec<&str> = token.splitn(11, ' ').collect();
                if parts.len() == 11 {
                    unmerged_paths.push(parts[10].to_string());
                    changed.push(self.changed_file(
                        &root, parts[10], "unmerged", None, true,
                    ));
                }
            } else if token.starts_with("2 ") {
                let parts: Vec<&str> = token.splitn(10, ' ').collect();
                let old_path = tokens.get(i).map(|s| s.to_string());
                i += 1;
                if parts.len() == 10 {
                    let staged = !parts[1].starts_with(['.', '?']);
                    changed.push(self.changed_file(
                        &root, parts[9], "renamed", old_path, staged,
                    ));
                }
            } else if token.starts_with("1 ") {
                let parts: Vec<&str> = token.splitn(9, ' ').collect();
                if parts.len() == 9 {
                    let xy = parts[1];
                    let kind = if xy.contains('D') {
                        "deleted"
                    } else if xy.contains('A') {
                        "new"
                    } else {
                        "modified"
                    };
                    let staged = !xy.starts_with(['.', '?']);
                    changed.push(self.changed_file(
                        &root, parts[8], kind, None, staged,
                    ));
                }
            }
        }

        let mut status_error: Option<String> = None;
        if !porcelain.ok {
            status_error = Some(
                porcelain
                    .stderr
                    .trim()
                    .lines()
                    .next()
                    .unwrap_or("git status báo lỗi không rõ nguyên nhân.")
                    .to_string(),
            );
            changed.clear();
        } else {
            if let Some(up) = upstream.clone() {
                let verify = self.git(
                    &root,
                    &["rev-parse", "--verify", "--quiet",
                      &format!("{up}^{{commit}}")],
                );
                if !verify.ok {
                    upstream = None;
                    ahead = 0;
                    behind = 0;
                }
            }
            if !has_head {
                for item in &mut changed {
                    item.in_head = false;
                    item.tracked = false;
                }
            } else if !changed.is_empty() {
                let tree = self.git(
                    &root,
                    &["ls-tree", "-r", "--name-only", "-z", "HEAD"],
                );
                if tree.ok {
                    let head_paths: HashSet<String> =
                        String::from_utf8_lossy(&tree.stdout_bytes)
                            .split('\0')
                            .filter(|s| !s.is_empty())
                            .map(|s| s.to_string())
                            .collect();
                    for item in &mut changed {
                        item.in_head = head_paths.contains(&item.path)
                            || item
                                .old_path
                                .as_ref()
                                .map(|o| head_paths.contains(o))
                                .unwrap_or(false);
                        item.tracked = item.in_head;
                    }
                } else {
                    status_error =
                        Some("Không đọc được cây file của HEAD.".into());
                }
            }
        }
        for item in &mut changed {
            let clean = item.path.trim_end_matches('/');
            let parts: Vec<&str> = clean.split('/').collect();
            for depth in 1..=parts.len() {
                let prefix = parts[..depth].join("/");
                if root.join(&prefix).join(".git").exists() {
                    item.nested_repo = true;
                    break;
                }
            }
        }
        let origin = self.git(&root, &["remote", "get-url", "origin"]);
        let origin_url = if origin.ok {
            Some(origin.stdout.trim().to_string())
        } else {
            None
        };

        let mut issues: Vec<RepoIssue> = Vec::new();
        if let Some(err) = status_error {
            issues.push(RepoIssue {
                code: "status_error".into(),
                message: format!(
                    "Không đọc được trạng thái Git, app khóa ghi để tránh \
                     đoán mò: {err}"
                ),
                guidance: None,
            });
        }
        for (file, code, msg) in [
            ("MERGE_HEAD", "merge", "Repo đang merge dở dang."),
            ("CHERRY_PICK_HEAD", "cherry_pick",
             "Repo đang cherry-pick dở dang."),
            ("REVERT_HEAD", "revert", "Repo đang revert dở dang."),
            ("REBASE_HEAD", "rebase", "Repo đang rebase dở dang."),
            ("BISECT_LOG", "bisect", "Repo đang bisect dở dang."),
        ] {
            if git_dir.join(file).exists() {
                issues.push(RepoIssue {
                    code: code.into(),
                    message: msg.into(),
                    guidance: None,
                });
            }
        }
        if (git_dir.join("rebase-merge").exists()
            || git_dir.join("rebase-apply").exists())
            && !issues.iter().any(|x| x.code == "rebase")
        {
            issues.push(RepoIssue {
                code: "rebase".into(),
                message: "Repo đang rebase dở dang.".into(),
                guidance: None,
            });
        }
        if git_dir.join("sequencer").exists() {
            issues.push(RepoIssue {
                code: "sequencer".into(),
                message: "Repo còn chuỗi thao tác Git dở dang.".into(),
                guidance: None,
            });
        }
        if !unmerged_paths.is_empty() {
            issues.push(RepoIssue {
                code: "conflict".into(),
                message: format!(
                    "Còn file conflict chưa giải quyết: {}",
                    unmerged_paths[..unmerged_paths.len().min(5)].join(", ")
                ),
                guidance: None,
            });
        }
        if detached {
            issues.push(RepoIssue {
                code: "detached_head".into(),
                message:
                    "Đang ở detached HEAD, không đứng trên branch nào."
                        .into(),
                guidance: None,
            });
        }
        let lock_path = git_dir.join("index.lock");
        if lock_path.exists() {
            issues.push(RepoIssue {
                code: "index_lock".into(),
                message: "Còn file index.lock, có thể do một lệnh Git bị \
                          ngắt để lại."
                    .into(),
                guidance: Some(format!(
                    "Đóng mọi công cụ Git khác, chắc chắn không còn tiến \
                     trình Git nào chạy, rồi bấm nút Gỡ index.lock. \
                     File lock: {}",
                    lock_path.display()
                )),
            });
        }

        let mut unpushed = 0usize;
        if has_head {
            let range = unpushed_range_args(upstream.as_deref(),
                                            origin_url.as_deref());
            let mut args: Vec<&str> = vec!["rev-list", "--count"];
            args.extend(range.iter().map(|s| s.as_str()));
            let count = self.git(&root, &args);
            if count.ok {
                unpushed = count.stdout.trim().parse().unwrap_or(0);
            }
        }

        let mut sorted = changed.clone();
        sorted.sort_by(|a, b| a.path.cmp(&b.path));
        let mut fp_source = format!(
            "{}|{}",
            branch.clone().unwrap_or_default(),
            upstream.clone().unwrap_or_default()
        );
        for item in &sorted {
            fp_source.push_str(&format!(
                "|{}:{}:{}->{}:{}:{}",
                item.status,
                item.staged as u8,
                item.old_path.clone().unwrap_or_default(),
                item.path,
                item.size,
                item.mtime_ns
            ));
        }

        RepoStatus {
            path: root.to_string_lossy().into_owned(),
            is_git: true,
            branch,
            detached,
            origin_url,
            upstream,
            ahead,
            behind,
            unpushed_commits: unpushed,
            has_head_commit: has_head,
            changed,
            issues,
            fingerprint: sha256_text(&fp_source),
            repo_root: Some(root.to_string_lossy().into_owned()),
        }
    }
}

pub fn expand_home(path: &Path) -> PathBuf {
    let s = path.to_string_lossy();
    if let Some(rest) = s.strip_prefix("~/") {
        if let Some(home) = std::env::var_os("HOME") {
            return PathBuf::from(home).join(rest);
        }
    }
    path.to_path_buf()
}

pub fn unpushed_range_args(
    upstream: Option<&str>,
    origin_url: Option<&str>,
) -> Vec<String> {
    match upstream {
        Some(up) => vec![format!("{up}..HEAD")],
        None => {
            if origin_url.is_some() {
                vec!["HEAD".into(), "--not".into(), "--remotes=origin".into()]
            } else {
                vec!["HEAD".into()]
            }
        }
    }
}

impl GitCore {
    pub fn scan_worktree(&self, status: &RepoStatus) -> Vec<Finding> {
        let root = Path::new(&status.path);
        let allowlist = self.allowlist.read().unwrap_or_else(|e| e.into_inner());
        let mut findings = Vec::new();
        for item in &status.changed {
            if item.status == "deleted" {
                continue;
            }
            let mut item_findings =
                classify_path(&item.path, Some(item.size), item.tracked, None);
            if item.nested_repo && item.status == "untracked" {
                let mut f = Finding::new(
                    "nested_repo",
                    &item.path,
                    "Thư mục chứa repo Git lồng bên trong, app không tự \
                     đưa lên."
                        .into(),
                );
                f.tracked = item.tracked;
                item_findings.push(f);
            }
            let full = root.join(&item.path);
            if full.is_file() {
                match std::fs::read(&full) {
                    Ok(data) => {
                        let slice = if data.len() > 5 * 1024 * 1024 + 1 {
                            &data[..5 * 1024 * 1024 + 1]
                        } else {
                            &data[..]
                        };
                        item_findings.extend(scan_bytes(
                            &item.path,
                            slice,
                            item.tracked,
                            None,
                            Some(&allowlist),
                            Some(root),
                        ));
                    }
                    Err(e) => {
                        let mut f = Finding::new(
                            "unscanned",
                            &item.path,
                            format!("Không đọc được file để quét: {e}"),
                        );
                        f.tracked = item.tracked;
                        item_findings.push(f);
                    }
                }
            }
            if item.tracked || item.in_head {
                for f in &mut item_findings {
                    if f.is_blocking()
                        && (f.kind == "blocked_file" || f.kind == "secret")
                    {
                        let note = "File này đã được Git theo dõi, thêm \
                            vào .gitignore không gỡ được nó. Nếu nó đã từng \
                            đẩy lên GitHub thì nó vẫn còn trong lịch sử \
                            GitHub kể cả sau khi gỡ khỏi bản mới nhất: phải \
                            đổi/thu hồi key trong đó ngay.";
                        f.guidance = Some(match &f.guidance {
                            Some(g) => format!("{g} {note}"),
                            None => note.to_string(),
                        });
                    }
                }
            }
            if item.staged && !item.in_head {
                for f in &mut item_findings {
                    if f.is_blocking() {
                        f.can_gitignore = false;
                        f.guidance = Some(
                            "File mới đã stage nhưng chưa từng commit. \
                             Dùng nút Gỡ khỏi Git để bỏ stage an toàn \
                             (file vẫn còn trên máy), rồi mới thêm vào \
                             .gitignore hoặc sửa nội dung."
                                .into(),
                        );
                    }
                }
            }
            findings.extend(item_findings);
        }
        findings
    }

    pub fn scan_unpushed(&self, status: &RepoStatus) -> Vec<Finding> {
        let allowlist = self.allowlist.read().unwrap_or_else(|e| e.into_inner());
        if !status.has_head_commit {
            return Vec::new();
        }
        let root = Path::new(&status.path);
        let range = unpushed_range_args(
            status.upstream.as_deref(),
            status.origin_url.as_deref(),
        );
        let failed = |reason: &str| -> Vec<Finding> {
            vec![Finding::new("unscanned", ".", reason.into())]
        };
        let mut args: Vec<&str> = vec!["rev-list", "--reverse", "--parents"];
        args.extend(range.iter().map(|s| s.as_str()));
        let log = self.git(root, &args);
        if !log.ok {
            return failed(
                "Không liệt kê được commit sắp đẩy để quét an toàn, app \
                 chặn đẩy.",
            );
        }
        let mut commits: Vec<String> = Vec::new();
        let mut parents: std::collections::HashMap<String, Vec<String>> =
            Default::default();
        for line in log.stdout.lines() {
            let parts: Vec<&str> = line.split_whitespace().collect();
            if !parts.is_empty() {
                commits.push(parts[0].to_string());
                parents.insert(
                    parts[0].to_string(),
                    parts[1..].iter().map(|s| s.to_string()).collect(),
                );
            }
        }
        if commits.is_empty() {
            return Vec::new();
        }
        let mut upstream_tree: std::collections::HashMap<String, String> =
            Default::default();
        if let Some(up) = &status.upstream {
            let tree = self.git(root, &["ls-tree", "-r", "-z", up]);
            if !tree.ok {
                return failed(
                    "Không đọc được cây file trên upstream để quét commit \
                     merge, app chặn đẩy.",
                );
            }
            for entry in String::from_utf8_lossy(&tree.stdout_bytes)
                .split('\0')
            {
                if let Some((meta, path)) = entry.split_once('\t') {
                    let fields: Vec<&str> = meta.split_whitespace().collect();
                    if fields.len() == 3 && !path.is_empty() {
                        upstream_tree
                            .insert(path.to_string(), fields[2].to_string());
                    }
                }
            }
        }
        let mut tuples: Vec<(String, String, String)> = Vec::new();
        let mut seen: HashSet<(String, String, String)> = HashSet::new();
        for commit in &commits {
            let diff = self.git(
                root,
                &[
                    "diff-tree", "-r", "--root", "-m", "--no-renames",
                    "--no-commit-id", "-z", commit,
                ],
            );
            if !diff.ok {
                return failed(&format!(
                    "Không quét được commit {} (diff-tree lỗi), app chặn đẩy.",
                    &commit[..12.min(commit.len())]
                ));
            }
            let text = String::from_utf8_lossy(&diff.stdout_bytes);
            let tokens: Vec<&str> = text.split('\0').collect();
            let mut i = 0;
            while i < tokens.len() {
                let header = tokens[i];
                i += 1;
                if !header.starts_with(':') {
                    continue;
                }
                let parts: Vec<&str> =
                    header[1..].split_whitespace().collect();
                if parts.len() != 5 {
                    return failed(
                        "Không đọc được kết quả quét commit, app chặn đẩy.",
                    );
                }
                let (new_mode, new_oid, change) =
                    (parts[1], parts[3], parts[4]);
                if i >= tokens.len() {
                    return failed(
                        "Kết quả quét commit bị cụt, app chặn đẩy.",
                    );
                }
                let path = tokens[i];
                i += 1;
                if change == "D" || new_oid.chars().all(|c| c == '0') {
                    continue;
                }
                if new_mode == "160000" {
                    continue;
                }
                if parents.get(commit).map(|p| p.len()).unwrap_or(0) > 1
                    && upstream_tree.get(path).map(|s| s.as_str())
                        == Some(new_oid)
                {
                    continue;
                }
                let key = (
                    commit.clone(),
                    path.to_string(),
                    new_oid.to_string(),
                );
                if seen.insert(key.clone()) {
                    tuples.push(key);
                }
            }
        }
        if tuples.is_empty() {
            return Vec::new();
        }
        let mut unique_oids: Vec<String> =
            tuples.iter().map(|t| t.2.clone()).collect();
        unique_oids.sort();
        unique_oids.dedup();
        let check = self.runner.run(
            &["cat-file",
              "--batch-check=%(objectname) %(objecttype) %(objectsize)"],
            root,
            RunOptions {
                input: Some(unique_oids.join("\n") + "\n"),
                ..Default::default()
            },
            None,
        );
        if !check.ok {
            return failed(
                "Không kiểm tra được blob sắp đẩy (cat-file lỗi), app chặn \
                 đẩy.",
            );
        }
        let mut info: std::collections::HashMap<String, (String, u64)> =
            Default::default();
        for line in check.stdout.lines() {
            let parts: Vec<&str> = line.split_whitespace().collect();
            if parts.len() == 3 {
                if let Ok(size) = parts[2].parse::<u64>() {
                    info.insert(
                        parts[0].to_string(),
                        (parts[1].to_string(), size),
                    );
                }
            }
        }
        if unique_oids.iter().any(|oid| !info.contains_key(oid)) {
            return failed(
                "Thiếu thông tin blob sắp đẩy (cat-file lỗi), app chặn đẩy.",
            );
        }
        let mut findings = Vec::new();
        let mut blob_cache: std::collections::HashMap<String, Vec<u8>> =
            Default::default();
        for (commit, path, oid) in &tuples {
            let (object_type, size) = &info[oid];
            if object_type != "blob" {
                continue;
            }
            let short = &commit[..12.min(commit.len())];
            let mut tuple_findings =
                classify_path(path, Some(*size), true, Some(short));
            if *size > 5 * 1024 * 1024 {
                let mut f = Finding::new(
                    "unscanned",
                    path,
                    format!(
                        "Blob {:.1} MB trong commit {short} quá lớn để quét \
                         hết nội dung key",
                        *size as f64 / 1024.0 / 1024.0
                    ),
                );
                f.severity = "warn".into();
                f.commit = Some(short.to_string());
                f.size = Some(*size);
                f.tracked = true;
                tuple_findings.push(f);
                for f in &mut tuple_findings {
                    f.blob_oid = Some(oid.clone());
                }
                findings.extend(tuple_findings);
                continue;
            }
            if !blob_cache.contains_key(oid) {
                let blob = self.git(root, &["cat-file", "blob", oid]);
                if !blob.ok {
                    return failed(&format!(
                        "Không đọc được blob của {path} trong commit \
                         {short} (cat-file lỗi), app chặn đẩy."
                    ));
                }
                blob_cache.insert(oid.clone(), blob.stdout_bytes);
            }
            tuple_findings.extend(scan_bytes(
                path,
                &blob_cache[oid],
                true,
                Some(short),
                Some(&allowlist),
                Some(root),
            ));
            for f in &mut tuple_findings {
                f.blob_oid = Some(oid.clone());
            }
            findings.extend(tuple_findings);
        }
        // Dedupe merge re-listings.
        let mut deduped = Vec::new();
        let mut seen_f: HashSet<String> = HashSet::new();
        for f in findings {
            let key = format!(
                "{}|{}|{:?}|{:?}|{:?}|{:?}|{:?}|{:?}|{}",
                f.kind, f.path, f.blob_oid, f.pattern_id, f.line_no,
                f.line_hash, f.match_hash, f.size, f.reason
            );
            if seen_f.insert(key) {
                deduped.push(f);
            }
        }
        deduped
    }

    pub fn scan_all(&self, status: &RepoStatus) -> Vec<Finding> {
        let mut all = self.scan_worktree(status);
        all.extend(self.scan_unpushed(status));
        all
    }

    pub fn fetch(
        &self,
        repo: &Path,
        on_progress: Option<ProgressFn>,
        cancel: Option<CancelToken>,
    ) -> CommandResult {
        self.git_progress(
            repo,
            &["fetch", "--progress", "origin"],
            on_progress,
            cancel,
        )
    }

    fn warnings_gate(
        &self,
        findings: &[Finding],
        confirm_large: bool,
        status: &RepoStatus,
    ) -> Option<OperationResult> {
        let blocked = blocking(findings);
        if !blocked.is_empty() {
            let mut r = OperationResult::new(
                false,
                "blocked",
                "Có nội dung bị chặn an toàn, xem danh sách phía trên.",
            )
            .with_status(status.clone());
            r.findings = findings.to_vec();
            return Some(r);
        }
        let warns = warnings(findings);
        if !warns.is_empty() && !confirm_large {
            let unscanned: Vec<_> =
                warns.iter().filter(|f| f.kind == "unscanned").collect();
            let message = if !unscanned.is_empty() {
                format!(
                    "Chưa quét hết nội dung của {} file. Xác nhận vẫn đẩy?",
                    unscanned.len()
                )
            } else {
                "Có file lớn cần xác nhận trước khi đẩy.".to_string()
            };
            let mut r = OperationResult::new(false, "confirm", message)
                .with_status(status.clone());
            r.findings = findings.to_vec();
            r.needs_confirmation = true;
            return Some(r);
        }
        None
    }

    fn commit_changes(
        &self,
        status: &RepoStatus,
        message: &str,
    ) -> Result<String, String> {
        let root = Path::new(&status.path);
        // Stage exactly the displayed changed files, never git add -A.
        let mut args: Vec<String> =
            vec!["add".into(), "--".into()];
        let mut any = false;
        for item in &status.changed {
            if item.nested_repo && item.status == "untracked" {
                return Err(format!(
                    "{} chứa repo Git lồng, app không stage.",
                    item.path
                ));
            }
            args.push(item.path.clone());
            any = true;
        }
        if any {
            let refs: Vec<&str> = args.iter().map(|s| s.as_str()).collect();
            let add = self.runner.run(
                &refs,
                root,
                RunOptions {
                    total_timeout: None,
                    ..Default::default()
                },
                None,
            );
            if !add.ok {
                return Err(add.stderr);
            }
        }
        let commit = self.runner.run(
            &["commit", "-m", message],
            root,
            RunOptions {
                total_timeout: None,
                ..Default::default()
            },
            None,
        );
        if !commit.ok {
            return Err(commit.stderr);
        }
        let hash = self.git(root, &["rev-parse", "--short", "HEAD"]);
        Ok(hash.stdout.trim().to_string())
    }

    pub fn default_message(changed: &[ChangedFile]) -> String {
        if changed.is_empty() {
            return "Cập nhật project".into();
        }
        let names: Vec<&str> =
            changed.iter().take(3).map(|c| c.path.as_str()).collect();
        let suffix = if changed.len() > 3 {
            format!(" và {} file khác", changed.len() - 3)
        } else {
            String::new()
        };
        format!("Cập nhật {}{suffix}", names.join(", "))
    }

    pub fn identity_missing(&self, repo: &Path) -> bool {
        for key in ["user.name", "user.email"] {
            let r = self.git(repo, &["config", "--global", "--get", key]);
            if !r.ok || r.stdout.trim().is_empty() {
                return true;
            }
        }
        false
    }

    pub fn set_identity(
        &self,
        name: &str,
        email: &str,
    ) -> Result<String, String> {
        if name.trim().is_empty() || !email.contains('@') {
            return Err("Tên không được trống, email phải có @.".into());
        }
        let home = std::env::var_os("HOME")
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from("."));
        for (key, value) in
            [("user.name", name.trim()), ("user.email", email.trim())]
        {
            let r = self.git(&home, &["config", "--global", key, value]);
            if !r.ok {
                return Err(r.stderr);
            }
        }
        Ok(format!(
            "Đã đặt tên/email Git: {} <{}>",
            name.trim(),
            email.trim()
        ))
    }

    #[allow(clippy::too_many_arguments)]
    pub fn save_and_push(
        &self,
        repo: &Path,
        message: Option<&str>,
        expected_fingerprint: Option<&str>,
        confirm_large: bool,
        on_progress: Option<ProgressFn>,
        cancel: Option<CancelToken>,
    ) -> OperationResult {
        let path = expand_home(repo);
        let status = self.status(&path);
        if !status.is_git {
            return OperationResult::new(
                false, "not_git", "Project chưa có Git.",
            )
            .with_status(status);
        }
        if !status.issues.is_empty() {
            return OperationResult::new(
                false,
                "locked",
                status.issues[0].message.clone(),
            )
            .with_status(status);
        }
        if let Some(expected) = expected_fingerprint {
            if expected != status.fingerprint {
                return OperationResult::new(
                    false,
                    "preview_changed",
                    "File đã thay đổi so với danh sách đang hiển thị. \
                     Hãy xem lại rồi bấm lại.",
                )
                .with_status(status);
            }
        }
        if status.origin_url.is_none() {
            return OperationResult::new(
                false,
                "no_origin",
                "Repo chưa gắn GitHub. Bấm nút gắn GitHub trước.",
            )
            .with_status(status);
        }
        let findings = self.scan_all(&status);
        if let Some(gate) = self.warnings_gate(&findings, confirm_large, &status)
        {
            return gate;
        }
        // Fetch first so divergence is known before committing.
        let fetched =
            self.fetch(&path, on_progress.clone(), cancel.clone());
        if !fetched.ok {
            if fetched.cancelled {
                let mut r = OperationResult::new(
                    false, "cancelled", "Đã hủy.",
                )
                .with_status(self.status(&path));
                r.cancelled = true;
                return r;
            }
            if fetched.error_kind() == Some("network") {
                let mut r = OperationResult::new(
                    false,
                    "fetch_network",
                    "Chưa kiểm tra được GitHub vì mất mạng.",
                )
                .with_status(self.status(&path));
                r.offer_local_only = true;
                r.raw_error = fetched.stderr;
                return r;
            }
            let mut r = OperationResult::new(
                false,
                "fetch_failed",
                "Không kiểm tra được GitHub. Nếu lỗi đăng nhập, bấm \
                 Đăng nhập GitHub trong app.",
            )
            .with_status(self.status(&path));
            r.raw_error = fetched.stderr;
            return r;
        }
        let status = self.status(&path);
        if status.behind > 0 && status.ahead > 0 {
            return OperationResult::new(
                false,
                "diverged",
                format!(
                    "Hai bên lệch hai hướng: máy hơn {} commit, GitHub \
                     hơn {} commit. Bấm Gộp thử để xử lý.",
                    status.ahead, status.behind
                ),
            )
            .with_status(status);
        }
        if status.behind > 0 && status.changed.is_empty()
            && status.unpushed_commits == 0
        {
            return OperationResult::new(
                false,
                "behind",
                "GitHub có bản mới, hãy kéo về trước.",
            )
            .with_status(status);
        }
        let mut committed = false;
        if !status.changed.is_empty() {
            if self.identity_missing(&path) {
                return OperationResult::new(
                    false,
                    "git_config",
                    "Git chưa có tên/email để ghi vào commit.",
                )
                .with_status(status);
            }
            let msg = message
                .filter(|m| !m.trim().is_empty())
                .map(|m| m.to_string())
                .unwrap_or_else(|| Self::default_message(&status.changed));
            match self.commit_changes(&status, &msg) {
                Ok(_) => committed = true,
                Err(e) => {
                    let mut r = OperationResult::new(
                        false, "commit", "Không tạo được commit.",
                    )
                    .with_status(self.status(&path));
                    r.raw_error = e;
                    return r;
                }
            }
        }
        let status = self.status(&path);
        if status.unpushed_commits == 0 && !committed {
            return OperationResult::new(
                true, "up_to_date", "Đã đồng bộ, không có gì để đẩy.",
            )
            .with_status(status);
        }
        // Re-scan unpushed after commit: the new commit is included.
        let findings = self.scan_unpushed(&status);
        if let Some(gate) = self.warnings_gate(&findings, confirm_large, &status)
        {
            let mut gate = gate;
            gate.partial = committed;
            gate.committed = committed;
            return gate;
        }
        let branch = status.branch.clone().unwrap_or_else(|| "main".into());
        let push_args: Vec<String> = if status.upstream.is_none() {
            vec![
                "push".into(), "--progress".into(), "-u".into(),
                "origin".into(), branch.clone(),
            ]
        } else {
            vec![
                "push".into(), "--progress".into(), "origin".into(),
                branch.clone(),
            ]
        };
        let refs: Vec<&str> = push_args.iter().map(|s| s.as_str()).collect();
        let push = self.git_progress(&path, &refs, on_progress, cancel);
        if push.ok {
            let mut r = OperationResult::new(
                true, "pushed", "Đã lưu và đẩy lên GitHub.",
            )
            .with_status(self.status(&path));
            r.committed = committed;
            r.pushed = true;
            return r;
        }
        if push.cancelled {
            // Verify whether it landed before claiming either way.
            let _ = self.fetch(&path, None, None);
            let after = self.status(&path);
            if after.unpushed_commits == 0 {
                let mut r = OperationResult::new(
                    true, "pushed", "Đã đẩy lên GitHub.",
                )
                .with_status(after);
                r.pushed = true;
                r.committed = committed;
                return r;
            }
            let mut r = OperationResult::new(
                false,
                "push_unknown",
                "Push bị ngắt, chưa rõ đã lên GitHub hay chưa. Bấm Làm \
                 mới để kiểm tra.",
            )
            .with_status(after);
            r.cancelled = true;
            r.committed = committed;
            r.partial = true;
            return r;
        }
        let mut r = OperationResult::new(
            false,
            "push_failed",
            if committed {
                "Đã lưu trên máy, chưa lên GitHub. Kiểm tra mạng/đăng \
                 nhập rồi bấm lại."
            } else {
                "Đẩy lên GitHub chưa được. Kiểm tra mạng/đăng nhập rồi \
                 bấm lại."
            },
        )
        .with_status(self.status(&path));
        r.committed = committed;
        r.partial = committed;
        r.raw_error = push.stderr;
        r
    }

    pub fn save_local_only(
        &self,
        repo: &Path,
        message: Option<&str>,
        expected_fingerprint: Option<&str>,
        confirm_large: bool,
    ) -> OperationResult {
        let path = expand_home(repo);
        let status = self.status(&path);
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
        let findings = self.scan_worktree(&status);
        if let Some(gate) = self.warnings_gate(&findings, confirm_large, &status)
        {
            return gate;
        }
        if status.changed.is_empty() {
            return OperationResult::new(
                true, "nothing", "Không có file nào để lưu.",
            )
            .with_status(status);
        }
        if self.identity_missing(&path) {
            return OperationResult::new(
                false, "git_config", "Git chưa có tên/email để ghi vào commit.",
            )
            .with_status(status);
        }
        let msg = message
            .filter(|m| !m.trim().is_empty())
            .map(|m| m.to_string())
            .unwrap_or_else(|| Self::default_message(&status.changed));
        match self.commit_changes(&status, &msg) {
            Ok(hash) => {
                let mut r = OperationResult::new(
                    true,
                    "saved_local",
                    format!(
                        "Đã lưu trên máy ({hash}), chưa lên GitHub. Nếu \
                         GitHub đã có commit mới, hai bên sẽ lệch hai \
                         hướng và cần Gộp thử."
                    ),
                )
                .with_status(self.status(&path));
                r.committed = true;
                r.partial = true;
                r
            }
            Err(e) => {
                let mut r = OperationResult::new(
                    false, "commit", "Không tạo được commit.",
                )
                .with_status(self.status(&path));
                r.raw_error = e;
                r
            }
        }
    }

    pub fn pull_ff(
        &self,
        repo: &Path,
        on_progress: Option<ProgressFn>,
        cancel: Option<CancelToken>,
    ) -> OperationResult {
        let path = expand_home(repo);
        let status = self.status(&path);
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
        if status.origin_url.is_none() {
            return OperationResult::new(
                false, "no_origin", "Repo chưa gắn GitHub.",
            )
            .with_status(status);
        }
        let fetched = self.fetch(&path, on_progress.clone(), cancel.clone());
        if !fetched.ok {
            let mut r = OperationResult::new(
                false,
                "fetch_failed",
                "Không tải được bản mới từ GitHub.",
            )
            .with_status(self.status(&path));
            r.raw_error = fetched.stderr;
            r.cancelled = fetched.cancelled;
            return r;
        }
        let status = self.status(&path);
        if status.behind == 0 {
            return OperationResult::new(
                true, "up_to_date", "Đã là bản mới nhất.",
            )
            .with_status(status);
        }
        if status.ahead > 0 {
            return OperationResult::new(
                false,
                "diverged",
                "Hai bên lệch hai hướng, không kéo thẳng được. Bấm Gộp thử.",
            )
            .with_status(status);
        }
        let branch = status.branch.clone().unwrap_or_else(|| "main".into());
        let remote_ref = format!("origin/{branch}");
        let merge = self.runner.run(
            &[
                "merge", "--ff-only", "--no-autostash",
                "--no-overwrite-ignore", &remote_ref,
            ],
            &path,
            RunOptions {
                total_timeout: None,
                cancel,
                ..Default::default()
            },
            on_progress,
        );
        if merge.ok {
            OperationResult::new(true, "pulled", "Đã kéo bản mới về.")
                .with_status(self.status(&path))
        } else {
            let mut r = OperationResult::new(
                false,
                "pull_failed",
                "Kéo bản mới chưa được, file trên máy giữ nguyên. Có thể \
                 file đang sửa chồng lấn bản GitHub vừa đổi.",
            )
            .with_status(self.status(&path));
            r.raw_error = merge.stderr;
            r
        }
    }

    pub fn merge_trial(
        &self,
        repo: &Path,
        on_progress: Option<ProgressFn>,
        cancel: Option<CancelToken>,
    ) -> OperationResult {
        let path = expand_home(repo);
        let status = self.status(&path);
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
        if !status.changed.is_empty() {
            return OperationResult::new(
                false,
                "dirty",
                "Hãy lưu hết file đã sửa trước khi Gộp thử.",
            )
            .with_status(status);
        }
        if status.origin_url.is_none() || status.branch.is_none() {
            return OperationResult::new(
                false, "no_origin", "Repo chưa gắn GitHub.",
            )
            .with_status(status);
        }
        let fetched = self.fetch(&path, on_progress.clone(), cancel.clone());
        if !fetched.ok {
            let mut r = OperationResult::new(
                false,
                "fetch_failed",
                "Không tải được bản mới từ GitHub để gộp thử.",
            )
            .with_status(self.status(&path));
            r.raw_error = fetched.stderr;
            return r;
        }
        let status = self.status(&path);
        if status.behind == 0 {
            return OperationResult::new(
                true,
                "nothing_to_merge",
                "GitHub không có commit mới nào để gộp.",
            )
            .with_status(status);
        }
        let branch = status.branch.clone().unwrap_or_else(|| "main".into());
        let remote_ref = format!("origin/{branch}");
        let merge = self.runner.run(
            &["merge", "--no-edit", &remote_ref],
            &path,
            RunOptions {
                total_timeout: None,
                cancel: cancel.clone(),
                ..Default::default()
            },
            on_progress.clone(),
        );
        if merge.ok {
            let push = self.git_progress(
                &path,
                &["push", "--progress", "origin", &branch],
                on_progress,
                cancel,
            );
            if push.ok {
                let mut r = OperationResult::new(
                    true, "merged", "Gộp sạch, đã đẩy lên nhánh chính.",
                )
                .with_status(self.status(&path));
                r.pushed = true;
                return r;
            }
            let mut r = OperationResult::new(
                false,
                "push_failed",
                "Gộp sạch trên máy nhưng đẩy lên GitHub chưa được. Bấm \
                 Lưu & Đẩy để thử lại.",
            )
            .with_status(self.status(&path));
            r.partial = true;
            r.raw_error = push.stderr;
            return r;
        }
        let _ = self.git(&path, &["merge", "--abort"]);
        let after = self.status(&path);
        if !after.changed.is_empty() || !after.issues.is_empty() {
            let mut r = OperationResult::new(
                false,
                "merge_abort_failed",
                "Gộp gặp conflict và app chưa trả repo về nguyên trạng \
                 được. Đừng bấm Đẩy, hãy kiểm tra lại project.",
            )
            .with_status(after);
            r.raw_error = merge.stderr;
            return r;
        }
        let stamp = chrono_stamp();
        let new_branch = format!("git1click-gop-{stamp}");
        let refspec = format!("HEAD:refs/heads/{new_branch}");
        let push = self.git_progress(
            &path,
            &["push", "--progress", "origin", &refspec],
            on_progress,
            cancel,
        );
        if !push.ok {
            let mut r = OperationResult::new(
                false,
                "branch_push_failed",
                "Gộp gặp conflict, app đã hủy gộp và giữ nguyên repo, \
                 nhưng đẩy sang nhánh mới chưa được.",
            )
            .with_status(self.status(&path));
            r.raw_error = push.stderr;
            return r;
        }
        let compare_url = self
            .github_url(&path)
            .map(|web| format!("{web}/compare/{branch}...{new_branch}"));
        let mut r = OperationResult::new(
            true,
            "conflict_branch",
            format!(
                "Gộp gặp conflict nên app đã hủy gộp, repo giữ nguyên. \
                 Commit của ông đã đẩy sang nhánh {new_branch}, mở trang \
                 so sánh để xử lý tiếp trên GitHub."
            ),
        )
        .with_status(self.status(&path));
        r.pushed = true;
        r.compare_url = compare_url;
        r
    }

    pub fn untrack_file(
        &self,
        repo: &Path,
        rel_path: &str,
    ) -> OperationResult {
        let path = expand_home(repo);
        let status = self.status(&path);
        if !status.is_git {
            return OperationResult::new(false, "not_git", "Project chưa có Git.")
                .with_status(status);
        }
        let result = self.git(&path, &["rm", "--cached", "--", rel_path]);
        if !result.ok {
            let mut r = OperationResult::new(
                false,
                "untrack_failed",
                format!("Không gỡ được {rel_path} khỏi Git."),
            )
            .with_status(self.status(&path));
            r.raw_error = result.stderr;
            return r;
        }
        OperationResult::new(
            true,
            "untracked",
            format!(
                "Đã gỡ {rel_path} khỏi Git, file vẫn còn trên máy. Bấm \
                 Lưu & Đẩy để đưa thay đổi này lên GitHub. Nếu file chứa \
                 key và đã từng đẩy lên, key vẫn còn trong lịch sử \
                 GitHub: hãy đổi/thu hồi key ngay."
            ),
        )
        .with_status(self.status(&path))
    }

    pub fn git_process_running_for(repo: &Path) -> bool {
        #[cfg(windows)]
        {
            let mut cmd = std::process::Command::new("tasklist");
            cmd.args(["/FI", "IMAGENAME eq git.exe"]);
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(0x0800_0000);
            return match cmd.output() {
                Ok(out) => String::from_utf8_lossy(&out.stdout)
                    .to_lowercase()
                    .contains("git.exe"),
                Err(_) => true,
            };
        }
        #[cfg(unix)]
        {
            if let Ok(entries) = std::fs::read_dir("/proc") {
                for entry in entries.flatten() {
                    let name = entry.file_name();
                    if name.to_string_lossy().chars().all(|c| c.is_ascii_digit())
                    {
                        if let Ok(comm) =
                            std::fs::read_to_string(entry.path().join("comm"))
                        {
                            if comm.trim() == "git" {
                                // Only a git process working in this
                                // repo blocks lock removal.
                                let cwd = std::fs::read_link(
                                    entry.path().join("cwd"),
                                )
                                .unwrap_or_default();
                                let repo_resolved =
                                    std::fs::canonicalize(repo)
                                        .unwrap_or_else(|_| repo.to_path_buf());
                                if cwd == repo_resolved
                                    || cwd.starts_with(&repo_resolved)
                                {
                                    return true;
                                }
                            }
                        }
                    }
                }
                return false;
            }
            true
        }
        #[cfg(not(any(unix, windows)))]
        {
            true
        }
    }

    pub fn remove_index_lock(&self, repo: &Path) -> OperationResult {
        let path = expand_home(repo);
        let git_dir_result = self.git(&path, &["rev-parse", "--git-dir"]);
        if !git_dir_result.ok {
            return OperationResult::new(
                false, "not_git", "Không đọc được thư mục .git.",
            )
            .with_status(self.status(&path));
        }
        let git_dir_raw = PathBuf::from(git_dir_result.stdout.trim());
        let git_dir = if git_dir_raw.is_absolute() {
            git_dir_raw
        } else {
            path.join(git_dir_raw)
        };
        let lock = git_dir.join("index.lock");
        if !lock.exists() {
            return OperationResult::new(
                true, "no_lock", "Không có index.lock nào.",
            )
            .with_status(self.status(&path));
        }
        if Self::git_process_running_for(&path) {
            return OperationResult::new(
                false,
                "git_running",
                "Đang có tiến trình Git chạy, app không gỡ index.lock. \
                 Đóng mọi công cụ Git khác rồi thử lại.",
            )
            .with_status(self.status(&path));
        }
        match std::fs::remove_file(&lock) {
            Ok(()) => OperationResult::new(
                true, "lock_removed", "Đã gỡ index.lock.",
            )
            .with_status(self.status(&path)),
            Err(e) => OperationResult::new(
                false,
                "lock_failed",
                format!("Không gỡ được index.lock: {e}"),
            )
            .with_status(self.status(&path)),
        }
    }

    pub fn add_to_gitignore(
        &self,
        repo: &Path,
        rel_path: &str,
    ) -> OperationResult {
        let path = expand_home(repo);
        let line = gitignore_line(rel_path);
        let ignore_file = path.join(".gitignore");
        let existing =
            std::fs::read_to_string(&ignore_file).unwrap_or_default();
        if existing.lines().any(|l| l.trim() == line) {
            return OperationResult::new(
                true,
                "already_ignored",
                format!("{line} đã có trong .gitignore."),
            )
            .with_status(self.status(&path));
        }
        let prefix = if existing.is_empty() || existing.ends_with('\n') {
            ""
        } else {
            "\n"
        };
        match std::fs::write(
            &ignore_file,
            format!("{existing}{prefix}{line}\n"),
        ) {
            Ok(()) => OperationResult::new(
                true,
                "gitignore_added",
                format!("Đã thêm {line} vào .gitignore."),
            )
            .with_status(self.status(&path)),
            Err(e) => OperationResult::new(
                false,
                "gitignore_failed",
                format!("Không ghi được .gitignore: {e}"),
            )
            .with_status(self.status(&path)),
        }
    }

    pub fn history(&self, repo: &Path, limit: usize) -> Vec<(String, String, String)> {
        let path = expand_home(repo);
        let limit_arg = format!("-{limit}");
        let result = self.git(
            &path,
            &["log", &limit_arg, "--pretty=format:%h%x09%ad%x09%s",
              "--date=short"],
        );
        if !result.ok {
            return Vec::new();
        }
        result
            .stdout
            .lines()
            .filter_map(|line| {
                let parts: Vec<&str> = line.splitn(3, '\t').collect();
                if parts.len() == 3 {
                    Some((
                        parts[0].to_string(),
                        parts[1].to_string(),
                        sanitize(parts[2]),
                    ))
                } else {
                    None
                }
            })
            .collect()
    }

    pub fn github_url(&self, repo: &Path) -> Option<String> {
        let path = expand_home(repo);
        let origin = self.git(&path, &["remote", "get-url", "origin"]);
        if !origin.ok {
            return None;
        }
        parse_github_web_url(origin.stdout.trim())
    }
}

pub fn parse_github_web_url(url: &str) -> Option<String> {
    let (owner, name) = crate::github::parse_github_url(url)?;
    Some(format!("https://github.com/{owner}/{name}"))
}

pub fn gitignore_line(path: &str) -> String {
    let parts: Vec<&str> = path.split('/').collect();
    for blocked in
        ["node_modules", "__pycache__", ".venv", "venv", ".next", ".cache"]
    {
        if let Some(idx) = parts[..parts.len().saturating_sub(1)]
            .iter()
            .position(|p| *p == blocked)
        {
            return format!("/{}/", parts[..=idx].join("/"));
        }
    }
    let escaped = path
        .replace('\\', "\\\\")
        .replace('#', "\\#")
        .replace('[', "\\[")
        .replace(']', "\\]")
        .replace('*', "\\*")
        .replace('?', "\\?");
    format!("/{escaped}")
}

fn chrono_stamp() -> String {
    // Seconds since epoch formatted compactly; no chrono dependency.
    let secs = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    format!("{secs}")
}
