//! Safety scanning, translated from safety.py.
//! Never stores or prints a matched secret value: findings carry only
//! file, line, pattern class and one-way hashes.

use regex::Regex;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::HashSet;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

pub const WARN_FILE_BYTES: u64 = 50 * 1024 * 1024;
pub const BLOCK_FILE_BYTES: u64 = 100 * 1024 * 1024;
pub const MAX_CONTENT_SCAN_BYTES: usize = 5 * 1024 * 1024;

const BLOCKED_DIR_NAMES: &[&str] = &[
    "node_modules", "__pycache__", ".venv", "venv", ".next", ".cache",
];
const BLOCKED_EXTENSIONS: &[&str] = &[
    ".db", ".sqlite", ".sqlite3", ".pem", ".key", ".p12", ".pfx",
    ".keystore", ".jks",
];
const BLOCKED_FILENAMES: &[&str] = &[
    "credentials", "credentials.json", ".credentials", "id_rsa", "id_dsa",
    "id_ecdsa", "id_ed25519",
];

pub struct SecretPattern {
    pub id: &'static str,
    pub label: &'static str,
    pub regex: Regex,
}

pub fn secret_patterns() -> &'static Vec<SecretPattern> {
    static PATTERNS: OnceLock<Vec<SecretPattern>> = OnceLock::new();
    PATTERNS.get_or_init(|| {
        let defs: &[(&str, &str, &str)] = &[
            ("github_token", "GitHub token",
             r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b"),
            ("github_fine_grained_token", "GitHub fine-grained token",
             r"\bgithub_pat_[A-Za-z0-9_]{82,}\b"),
            ("openai_key", "OpenAI-style API key",
             r"\bsk-(?:proj-)?[A-Za-z0-9_-]{48,}\b"),
            ("anthropic_key", "Anthropic API key",
             r"\bsk-ant-(?:api03-)?[A-Za-z0-9_-]{40,}\b"),
            ("aws_access_key", "AWS access key", r"\bAKIA[0-9A-Z]{16}\b"),
            ("slack_token", "Slack token",
             r"\bxox[bpars]-[0-9]{10,}-[0-9]{10,}-[A-Za-z0-9]{20,}\b"),
            ("private_key", "Private key header",
             r"-----BEGIN (?:ENCRYPTED |RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----|-----BEGIN PGP PRIVATE KEY BLOCK-----"),
        ];
        defs.iter()
            .map(|(id, label, pat)| SecretPattern {
                id,
                label,
                // Static patterns verified by unit tests; a pattern that
                // fails to compile degrades to never matching, not a crash.
                regex: Regex::new(pat)
                    .unwrap_or_else(|_| Regex::new(r"[^\s\S]").expect("empty regex")),
            })
            .collect()
    })
}

/// Normalize a repo-relative path to `/` separators (Windows-safe
/// comparison, allowlist keys and .gitignore lines).
pub fn normalize_path(path: &str) -> String {
    path.replace('\\', "/")
}

pub fn sha256_text(value: &str) -> String {
    let mut hasher = Sha256::new();
    hasher.update(value.as_bytes());
    format!("{:x}", hasher.finalize())
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct Finding {
    pub kind: String,
    pub path: String,
    pub reason: String,
    #[serde(default = "default_severity")]
    pub severity: String,
    pub pattern_id: Option<String>,
    pub line_no: Option<usize>,
    pub line_hash: Option<String>,
    pub match_hash: Option<String>,
    pub commit: Option<String>,
    pub size: Option<u64>,
    #[serde(default)]
    pub tracked: bool,
    #[serde(default)]
    pub can_gitignore: bool,
    pub guidance: Option<String>,
    pub blob_oid: Option<String>,
}

fn default_severity() -> String {
    "block".to_string()
}

impl Finding {
    pub fn new(kind: &str, path: &str, reason: String) -> Self {
        Finding {
            kind: kind.to_string(),
            path: normalize_path(path),
            reason,
            severity: "block".to_string(),
            pattern_id: None,
            line_no: None,
            line_hash: None,
            match_hash: None,
            commit: None,
            size: None,
            tracked: false,
            can_gitignore: false,
            guidance: None,
            blob_oid: None,
        }
    }
    pub fn is_blocking(&self) -> bool {
        self.severity == "block"
    }
}

/// Per-occurrence false-positive ignores, same JSON format as Python:
/// {"entries":[{repo,path,pattern_id,line_hash,match_hash}]}
#[derive(Debug, Clone, Default)]
pub struct SecretAllowlist {
    storage_path: Option<PathBuf>,
    entries: HashSet<(String, String, String, String, String)>,
}

#[derive(Serialize, Deserialize)]
struct AllowlistFile {
    entries: Vec<AllowlistEntry>,
}
#[derive(Serialize, Deserialize)]
struct AllowlistEntry {
    repo: String,
    path: String,
    pattern_id: String,
    line_hash: String,
    match_hash: String,
}

impl SecretAllowlist {
    pub fn load(storage_path: Option<PathBuf>) -> Self {
        let mut entries = HashSet::new();
        if let Some(path) = &storage_path {
            if let Ok(raw) = std::fs::read_to_string(path) {
                if let Ok(file) = serde_json::from_str::<AllowlistFile>(&raw) {
                    for e in file.entries {
                        entries.insert((
                            e.repo, e.path, e.pattern_id, e.line_hash,
                            e.match_hash,
                        ));
                    }
                }
                // Corrupt allowlist fails closed: ignore nothing.
            }
        }
        SecretAllowlist { storage_path, entries }
    }

    fn repo_key(repo_path: &Path) -> String {
        let resolved = std::fs::canonicalize(repo_path)
            .unwrap_or_else(|_| repo_path.to_path_buf());
        sha256_text(&resolved.to_string_lossy())
    }

    fn key(
        &self,
        repo_path: &Path,
        finding: &Finding,
    ) -> Option<(String, String, String, String, String)> {
        Some((
            Self::repo_key(repo_path),
            finding.path.clone(),
            finding.pattern_id.clone()?,
            finding.line_hash.clone()?,
            finding.match_hash.clone()?,
        ))
    }

    pub fn is_allowed(&self, repo_path: &Path, finding: &Finding) -> bool {
        self.key(repo_path, finding)
            .map(|k| self.entries.contains(&k))
            .unwrap_or(false)
    }

    pub fn add(
        &mut self,
        repo_path: &Path,
        finding: &Finding,
        confirmed: bool,
    ) -> Result<(), String> {
        if !confirmed {
            return Err("Bỏ qua cảnh báo key cần xác nhận trước.".into());
        }
        let key = self
            .key(repo_path, finding)
            .ok_or("Chỉ bỏ qua được từng chỗ khớp mẫu key cụ thể.")?;
        self.entries.insert(key);
        self.save()
    }

    fn save(&self) -> Result<(), String> {
        let Some(path) = &self.storage_path else {
            return Ok(());
        };
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
        }
        let mut sorted: Vec<_> = self.entries.iter().collect();
        sorted.sort();
        let file = AllowlistFile {
            entries: sorted
                .into_iter()
                .map(|(repo, p, pid, lh, mh)| AllowlistEntry {
                    repo: repo.clone(),
                    path: p.clone(),
                    pattern_id: pid.clone(),
                    line_hash: lh.clone(),
                    match_hash: mh.clone(),
                })
                .collect(),
        };
        let tmp = path.with_extension("json.tmp");
        std::fs::write(
            &tmp,
            serde_json::to_string_pretty(&file).map_err(|e| e.to_string())?,
        )
        .map_err(|e| e.to_string())?;
        std::fs::rename(&tmp, path).map_err(|e| e.to_string())
    }
}

pub fn classify_path(
    path: &str,
    size: Option<u64>,
    tracked: bool,
    commit: Option<&str>,
) -> Vec<Finding> {
    let mut findings = Vec::new();
    let parts: Vec<&str> = path.split('/').collect();
    let name = parts.last().copied().unwrap_or(path);
    let lower = name.to_lowercase();
    let suffix = match lower.rfind('.') {
        Some(i) if i > 0 => &lower[i..],
        _ => "",
    };
    let add = |reason: String, can_gitignore: bool, severity: &str,
                   findings: &mut Vec<Finding>| {
        let mut f = Finding::new(
            if severity == "block" { "blocked_file" } else { "large_file" },
            path,
            reason,
        );
        f.severity = severity.to_string();
        f.commit = commit.map(|c| c.to_string());
        f.size = size;
        f.tracked = tracked;
        f.can_gitignore = can_gitignore && !tracked && commit.is_none();
        findings.push(f);
    };

    if let Some(dir) = parts[..parts.len().saturating_sub(1)]
        .iter()
        .find(|p| BLOCKED_DIR_NAMES.contains(p))
    {
        add(
            format!("Nằm trong thư mục không nên commit: {dir}/"),
            true, "block", &mut findings,
        );
    }

    let sample_env = matches!(
        lower.as_str(),
        ".env.example" | ".env.sample" | ".env.template" | "example.env"
            | "sample.env" | "template.env"
    ) || lower.ends_with(".env.example")
        || lower.ends_with(".env.sample")
        || lower.ends_with(".env.template")
        || (lower.contains(".env.")
            && (lower.ends_with(".example")
                || lower.ends_with(".sample")
                || lower.ends_with(".template")));
    if sample_env {
        // Allowed by name; content still scanned separately.
    } else if lower == ".env"
        || lower.starts_with(".env.")
        || lower.ends_with(".env")
    {
        add("File môi trường có thể chứa bí mật".into(), true, "block",
            &mut findings);
    } else if BLOCKED_FILENAMES.contains(&lower.as_str()) {
        add("File credential/key không được đẩy lên GitHub".into(), true,
            "block", &mut findings);
    } else if BLOCKED_EXTENSIONS.contains(&suffix) {
        let reason = if matches!(suffix, ".db" | ".sqlite" | ".sqlite3") {
            "File database không được đẩy lên GitHub"
        } else {
            "File key/cert không được đẩy lên GitHub"
        };
        add(reason.into(), true, "block", &mut findings);
    }

    if let Some(size) = size {
        if size >= BLOCK_FILE_BYTES {
            add(
                format!(
                    "File quá lớn ({:.1} MB, từ 100 MB bị chặn)",
                    size as f64 / 1024.0 / 1024.0
                ),
                false, "block", &mut findings,
            );
        } else if size > WARN_FILE_BYTES {
            add(
                format!(
                    "File lớn ({:.1} MB, trên 50 MB cần xác nhận)",
                    size as f64 / 1024.0 / 1024.0
                ),
                false, "warn", &mut findings,
            );
        }
    }
    findings
}

/// Placeholder check on the matched string ONLY. Never inspect the whole
/// line: a real key sharing a line with a `# example` comment must block.
fn looks_like_placeholder(matched: &str) -> bool {
    let lower = matched.to_lowercase();
    ["xxxx", "example", "placeholder", "dummy", "your_", "your-"]
        .iter()
        .any(|h| lower.contains(h))
}

pub fn scan_text(
    path: &str,
    text: &str,
    tracked: bool,
    commit: Option<&str>,
    allowlist: Option<&SecretAllowlist>,
    repo_path: Option<&Path>,
) -> Vec<Finding> {
    let mut findings = Vec::new();
    let lines: Vec<&str> = text.lines().collect();
    let has_open = lines.iter().any(|l| {
        l.starts_with("<<<<<<<")
            && (l.len() == 7 || l.as_bytes()[7].is_ascii_whitespace())
    });
    let has_close = lines.iter().any(|l| {
        l.starts_with(">>>>>>>")
            && (l.len() == 7 || l.as_bytes()[7].is_ascii_whitespace())
    });
    if has_open && has_close {
        let mut f = Finding::new(
            "conflict",
            path,
            "Còn dấu conflict chưa giải quyết (có cả <<<<<<< và >>>>>>>)"
                .into(),
        );
        f.commit = commit.map(|c| c.to_string());
        f.tracked = tracked;
        findings.push(f);
    }
    for (idx, line) in lines.iter().enumerate() {
        for pattern in secret_patterns() {
            for m in pattern.regex.find_iter(line) {
                let matched = m.as_str();
                if looks_like_placeholder(matched) {
                    continue;
                }
                let mut f = Finding::new(
                    "secret",
                    path,
                    format!("Có mẫu {} trong nội dung", pattern.label),
                );
                f.pattern_id = Some(pattern.id.to_string());
                f.line_no = Some(idx + 1);
                f.line_hash = Some(sha256_text(line));
                f.match_hash = Some(sha256_text(matched));
                f.commit = commit.map(|c| c.to_string());
                f.tracked = tracked;
                if let (Some(list), Some(repo)) = (allowlist, repo_path) {
                    if list.is_allowed(repo, &f) {
                        continue;
                    }
                }
                findings.push(f);
            }
        }
    }
    findings
}

pub fn scan_bytes(
    path: &str,
    data: &[u8],
    tracked: bool,
    commit: Option<&str>,
    allowlist: Option<&SecretAllowlist>,
    repo_path: Option<&Path>,
) -> Vec<Finding> {
    if data.len() > MAX_CONTENT_SCAN_BYTES {
        let mut f = Finding::new(
            "unscanned",
            path,
            "File text quá lớn để quét hết nội dung key".into(),
        );
        f.severity = "warn".into();
        f.commit = commit.map(|c| c.to_string());
        f.size = Some(data.len() as u64);
        f.tracked = tracked;
        return vec![f];
    }
    if data[..data.len().min(8192)].contains(&0) {
        return Vec::new();
    }
    let text = String::from_utf8_lossy(data);
    scan_text(path, &text, tracked, commit, allowlist, repo_path)
}

pub fn blocking(findings: &[Finding]) -> Vec<Finding> {
    findings.iter().filter(|f| f.is_blocking()).cloned().collect()
}
pub fn warnings(findings: &[Finding]) -> Vec<Finding> {
    findings.iter().filter(|f| !f.is_blocking()).cloned().collect()
}
