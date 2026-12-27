use git_1_click::core::GitCore;
use git_1_click::github::GitHubOps;
use git_1_click::runner::sanitize;
use git_1_click::safety::{classify_path, scan_text, SecretAllowlist};
use std::path::{Path, PathBuf};
use std::process::Command;

fn git(cwd: &Path, args: &[&str]) {
    let out = Command::new("git")
        .args(args)
        .current_dir(cwd)
        .env("GIT_AUTHOR_NAME", "Test")
        .env("GIT_AUTHOR_EMAIL", "test@example.com")
        .env("GIT_COMMITTER_NAME", "Test")
        .env("GIT_COMMITTER_EMAIL", "test@example.com")
        .output()
        .unwrap();
    assert!(
        out.status.success(),
        "git {:?}: {}",
        args,
        String::from_utf8_lossy(&out.stderr)
    );
}

struct Fixture {
    base: PathBuf,
    remote: PathBuf,
    repo: PathBuf,
    core: GitCore,
}

fn fixture(name: &str) -> Fixture {
    let base = std::env::temp_dir().join(format!(
        "git1click-rust-{name}-{}",
        std::process::id()
    ));
    let _ = std::fs::remove_dir_all(&base);
    std::fs::create_dir_all(&base).unwrap();
    let remote = base.join("remote.git");
    git(&base, &["init", "--bare", "-b", "main", remote.to_str().unwrap()]);
    let repo = base.join("repo");
    git(&base, &["clone", remote.to_str().unwrap(), repo.to_str().unwrap()]);
    git(&repo, &["config", "user.name", "Test"]);
    git(&repo, &["config", "user.email", "test@example.com"]);
    std::fs::write(repo.join("base.txt"), "base\n").unwrap();
    std::fs::write(repo.join("shared.txt"), "v1\n").unwrap();
    git(&repo, &["add", "."]);
    git(&repo, &["commit", "-m", "init"]);
    git(&repo, &["push", "-u", "origin", "main"]);
    Fixture {
        base,
        remote,
        repo,
        core: GitCore::new(SecretAllowlist::default()),
    }
}

impl Fixture {
    fn advance_remote(&self, file: &str, content: &str) {
        let other = self.base.join("other");
        let _ = std::fs::remove_dir_all(&other);
        git(
            &self.base,
            &["clone", self.remote.to_str().unwrap(), other.to_str().unwrap()],
        );
        git(&other, &["config", "user.name", "Test"]);
        git(&other, &["config", "user.email", "test@example.com"]);
        std::fs::write(other.join(file), content).unwrap();
        git(&other, &["add", "."]);
        git(&other, &["commit", "-m", "remote"]);
        git(&other, &["push"]);
    }
}

#[test]
fn safety_classify_and_scan() {
    assert!(classify_path(".env", Some(10), false, None)
        .iter()
        .any(|f| f.is_blocking()));
    assert!(classify_path(".env.production.example", Some(10), false, None)
        .is_empty());
    assert!(classify_path("node_modules/x/index.js", Some(10), false, None)
        .iter()
        .any(|f| f.is_blocking()));
    assert!(classify_path("data.db", Some(10), false, None)
        .iter()
        .any(|f| f.is_blocking()));
    let token = format!("ghp_{}", "A".repeat(40));
    let findings = scan_text("config.py", &format!("KEY='{token}'"), false, None, None, None);
    assert_eq!(findings.len(), 1);
    assert!(!findings[0].reason.contains(&token));
    // Lone ======= is Markdown, not conflict.
    assert!(scan_text("a.md", "Title\n=======\n", false, None, None, None).is_empty());
    assert!(!scan_text(
        "a.txt",
        "<<<<<<< HEAD\nx\n=======\ny\n>>>>>>> other\n",
        false, None, None, None
    )
    .is_empty());
    assert_eq!(
        sanitize("https://duck:s3cr3t@github.com/a/b.git"),
        "https://duck:[đã che]@github.com/a/b.git"
    );
}

#[test]
fn save_push_blocks_env() {
    let f = fixture("block-env");
    std::fs::write(f.repo.join(".env"), "SECRET=x\n").unwrap();
    std::fs::write(f.repo.join("app.py"), "print(1)\n").unwrap();
    let status = f.core.status(&f.repo);
    let result = f.core.save_and_push(
        &f.repo, None, Some(&status.fingerprint), false, None, None,
    );
    assert!(!result.ok);
    assert_eq!(result.stage, "blocked");
}

#[test]
fn key_in_unpushed_commit_blocked() {
    let f = fixture("unpushed-key");
    let token = format!("ghp_{}", "B".repeat(40));
    std::fs::write(f.repo.join("config.py"), format!("KEY='{token}'\n")).unwrap();
    git(&f.repo, &["add", "."]);
    git(&f.repo, &["commit", "-m", "oops"]);
    // Even deleting it in a later commit must still block.
    std::fs::remove_file(f.repo.join("config.py")).unwrap();
    git(&f.repo, &["add", "-A"]);
    git(&f.repo, &["commit", "-m", "remove"]);
    let status = f.core.status(&f.repo);
    let result = f.core.save_and_push(
        &f.repo, None, Some(&status.fingerprint), false, None, None,
    );
    assert!(!result.ok, "{}", result.message);
    assert_eq!(result.stage, "blocked");
}

#[test]
fn save_push_and_pull_ff() {
    let f = fixture("push-pull");
    std::fs::write(f.repo.join("new.txt"), "hello\n").unwrap();
    let status = f.core.status(&f.repo);
    let result = f.core.save_and_push(
        &f.repo, None, Some(&status.fingerprint), false, None, None,
    );
    assert!(result.ok, "{} {}", result.message, result.raw_error);
    assert!(result.pushed);
    f.advance_remote("remote.txt", "remote\n");
    let pulled = f.core.pull_ff(&f.repo, None, None);
    assert!(pulled.ok, "{}", pulled.message);
    assert!(f.repo.join("remote.txt").exists());
}

#[test]
fn merge_trial_clean_and_conflict() {
    let f = fixture("merge-clean");
    std::fs::write(f.repo.join("local.txt"), "local\n").unwrap();
    git(&f.repo, &["add", "."]);
    git(&f.repo, &["commit", "-m", "local"]);
    f.advance_remote("remote.txt", "remote\n");
    let result = f.core.merge_trial(&f.repo, None, None);
    assert!(result.ok, "{} {}", result.message, result.raw_error);
    assert_eq!(result.stage, "merged");

    let f = fixture("merge-conflict");
    std::fs::write(f.repo.join("shared.txt"), "local v2\n").unwrap();
    git(&f.repo, &["add", "."]);
    git(&f.repo, &["commit", "-m", "local shared"]);
    f.advance_remote("shared.txt", "remote v2\n");
    let result = f.core.merge_trial(&f.repo, None, None);
    assert!(result.ok, "{} {}", result.message, result.raw_error);
    assert_eq!(result.stage, "conflict_branch");
    assert_eq!(
        std::fs::read_to_string(f.repo.join("shared.txt")).unwrap(),
        "local v2\n"
    );
    let status = f.core.status(&f.repo);
    assert!(status.changed.is_empty());
    assert!(status.issues.is_empty());
}

#[test]
fn untrack_and_lock() {
    let f = fixture("rescue");
    std::fs::write(f.repo.join(".env"), "SECRET=x\n").unwrap();
    git(&f.repo, &["add", "-f", ".env"]);
    git(&f.repo, &["commit", "-m", "env"]);
    let result = f.core.untrack_file(&f.repo, ".env");
    assert!(result.ok, "{}", result.message);
    assert!(f.repo.join(".env").exists());

    let lock = f.repo.join(".git/index.lock");
    std::fs::write(&lock, "").unwrap();
    let result = f.core.remove_index_lock(&f.repo);
    assert!(result.ok, "{}", result.message);
    assert!(!lock.exists());
}

#[test]
fn clone_refuses_non_empty() {
    let f = fixture("clone");
    let ops = GitHubOps::new(&f.core);
    let dest = f.base.join("parent/Git1Click");
    std::fs::create_dir_all(&dest).unwrap();
    std::fs::write(dest.join("file.txt"), "x\n").unwrap();
    let result = ops.clone_repo(
        "https://github.com/duck/Git1Click",
        &f.base.join("parent"),
        None,
        None,
    );
    assert!(!result.ok);
    assert_eq!(result.stage, "dest_not_empty");
    assert!(dest.join("file.txt").exists());
}

#[test]
fn preview_init_uses_git_negation() {
    let base = std::env::temp_dir()
        .join(format!("git1click-rust-preview-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&base);
    std::fs::create_dir_all(&base).unwrap();
    std::fs::write(base.join(".gitignore"), "*.log\n!keep.log\n").unwrap();
    std::fs::write(base.join("a.log"), "x\n").unwrap();
    std::fs::write(base.join("keep.log"), "x\n").unwrap();
    std::fs::write(base.join("app.py"), "print(1)\n").unwrap();
    let core = GitCore::new(SecretAllowlist::default());
    let ops = GitHubOps::new(&core);
    let preview = ops.preview_init(&base);
    assert!(preview.included.contains(&"keep.log".to_string()));
    assert!(preview.excluded.contains(&"a.log".to_string()));
    assert!(!base.join(".git").exists());
}

#[test]
fn real_key_beside_example_comment_still_blocks() {
    // Regression: placeholder check must look at the match only, never the
    // whole line, or `# example` beside a real key would let it through.
    let key = format!("ghp_{}", "A".repeat(40));
    let text = format!("token = \"{key}\"  # example placeholder dummy xxxx\n");
    let findings = git_1_click::safety::scan_text("config.py", &text, false, None, None, None);
    assert!(
        findings.iter().any(|f| f.kind == "secret"),
        "key thật cạnh comment example vẫn phải bị chặn: {findings:?}"
    );
}
