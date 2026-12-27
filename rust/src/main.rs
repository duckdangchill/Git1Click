//! Git 1 Click Tauri v2 shell. Core logic lives in the library
//! (core/github/safety/runner); this file only bridges commands/events.
//! Heavy work runs on blocking threads, progress is emitted as events,
//! one write/network operation at a time, no lock held across commands.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use git_1_click::app_config;
use git_1_click::core::{GitCore, OperationResult, RepoStatus};
use git_1_click::github::GitHubOps;
use git_1_click::runner::{sanitize, which, CancelToken, ProgressCallback};
use git_1_click::safety::{classify_path, scan_text, Finding, SecretAllowlist};
use serde::Serialize;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use tauri::{AppHandle, Emitter, State};

struct AppState {
    core: Arc<GitCore>,
    busy: Arc<AtomicBool>,
    cancel: Mutex<Option<CancelToken>>,
    projects: Mutex<Vec<String>>,
}

#[derive(Serialize)]
struct ProjectView {
    status: RepoStatus,
    badge: String,
    findings: Vec<Finding>,
    default_message: String,
    github_url: Option<String>,
}

fn view(core: &GitCore, path: &str) -> ProjectView {
    let status = core.status(Path::new(path));
    let findings = if status.is_git && status.issues.is_empty() {
        core.scan_all(&status)
    } else {
        Vec::new()
    };
    ProjectView {
        badge: status.badge().to_string(),
        default_message: GitCore::default_message(&status.changed),
        github_url: core.github_url(Path::new(path)),
        status,
        findings,
    }
}

fn home() -> PathBuf {
    std::env::var_os("HOME")
        .or_else(|| std::env::var_os("USERPROFILE"))
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("."))
}

/// RAII busy flag: released on drop, including panic paths.
struct BusyGuard(Arc<AtomicBool>);
impl Drop for BusyGuard {
    fn drop(&mut self) {
        self.0.store(false, Ordering::SeqCst);
    }
}

fn claim_busy(state: &AppState) -> Result<BusyGuard, String> {
    if state
        .busy
        .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        return Err("Đang có một thao tác khác chạy, chờ nó xong đã.".into());
    }
    Ok(BusyGuard(Arc::clone(&state.busy)))
}

fn progress_cb(app: &AppHandle) -> ProgressCallback {
    let app = app.clone();
    Arc::new(move |line: &str| {
        let _ = app.emit("progress", line.to_string());
    })
}

fn new_cancel(state: &AppState) -> CancelToken {
    let token = CancelToken::new();
    if let Ok(mut slot) = state.cancel.lock() {
        *slot = Some(token.clone());
    }
    token
}

#[derive(Serialize)]
struct Bootstrap {
    projects: Vec<ProjectView>,
    accounts: Vec<String>,
    active_account: Option<String>,
    git_ok: bool,
    gh_ok: bool,
    log_path: String,
}

#[derive(Serialize)]
struct BootstrapFast {
    project_paths: Vec<String>,
    git_ok: bool,
    gh_ok: bool,
    log_path: String,
}

#[derive(Serialize)]
struct AccountsInfo {
    accounts: Vec<String>,
    active_account: Option<String>,
}

#[tauri::command]
async fn bootstrap_fast(state: State<'_, AppState>) -> Result<BootstrapFast, String> {
    let project_paths = state.projects.lock().map(|p| p.clone()).unwrap_or_default();
    tauri::async_runtime::spawn_blocking(move || BootstrapFast {
        project_paths,
        git_ok: which("git").is_some(),
        gh_ok: which("gh").is_some(),
        log_path: app_config::log_path().to_string_lossy().into_owned(),
    })
    .await
    .map_err(|e| e.to_string())
}

#[tauri::command]
async fn load_accounts(state: State<'_, AppState>) -> Result<AccountsInfo, String> {
    let core = Arc::clone(&state.core);
    tauri::async_runtime::spawn_blocking(move || {
        let ops = GitHubOps::new(&core);
        let (accounts, active_account) = if which("gh").is_some() {
            ops.list_accounts(&home())
        } else {
            (Vec::new(), None)
        };
        AccountsInfo {
            accounts,
            active_account,
        }
    })
    .await
    .map_err(|e| e.to_string())
}

fn truncate_diff(raw: &str, max_lines: usize) -> String {
    let mut out = String::new();
    for (count, line) in raw.lines().enumerate() {
        if count >= max_lines {
            out.push_str(&format!("\n... (đã rút gọn sau {max_lines} dòng)"));
            break;
        }
        out.push_str(line);
        out.push('\n');
    }
    out
}

#[tauri::command]
async fn file_diff(
    state: State<'_, AppState>,
    path: String,
    file: String,
) -> Result<String, String> {
    let core = Arc::clone(&state.core);
    tauri::async_runtime::spawn_blocking(move || {
        // Diff không bao giờ lộ nội dung file nhạy cảm hay key trong code.
        let normalized = file.replace('\\', "/");
        if normalized.starts_with('/') || normalized.split('/').any(|c| c == "..") {
            return String::from("(Đường dẫn file không hợp lệ.)");
        }
        if classify_path(&normalized, None, true, None)
            .iter()
            .any(|f| f.is_blocking())
        {
            return String::from(
                "(File nhạy cảm bị chặn an toàn — app không hiển thị nội dung diff.)",
            );
        }
        let repo = Path::new(&path);
        let mut r = core.git(repo, &["diff", "--no-color", "HEAD", "--", &file]);
        if !r.ok || r.stdout.trim().is_empty() {
            r = core.git(repo, &["diff", "--no-color", "--", &file]);
        }
        if r.ok && !r.stdout.trim().is_empty() {
            if !scan_text(&normalized, &r.stdout, true, None, None, None).is_empty() {
                return String::from(
                    "(Diff chứa mẫu key/bí mật — app không hiển thị nội dung.)",
                );
            }
            return truncate_diff(&sanitize(&r.stdout), 260);
        }
        let target = repo.join(&file);
        if target.is_file() {
            if let Ok(bytes) = std::fs::read(&target) {
                if bytes.iter().take(4096).any(|&b| b == 0) {
                    return format!(
                        "(File nhị phân — {} bytes, không hiển thị diff văn bản)",
                        bytes.len()
                    );
                }
                let text = String::from_utf8_lossy(&bytes);
                if !scan_text(&normalized, &text, false, None, None, None).is_empty() {
                    return String::from(
                        "(File chứa mẫu key/bí mật — app không hiển thị nội dung.)",
                    );
                }
                let mut out = String::from("+++ File mới (chưa commit)\n");
                for (count, line) in text.lines().enumerate() {
                    if count >= 120 {
                        out.push_str("\n... (đã rút gọn ở 120 dòng đầu)");
                        break;
                    }
                    out.push('+');
                    out.push(' ');
                    out.push_str(line);
                    out.push('\n');
                }
                return out;
            }
        }
        String::from("(Không có nội dung diff để hiển thị cho file này.)")
    })
    .await
    .map_err(|e| e.to_string())
}

#[tauri::command]
async fn bootstrap(state: State<'_, AppState>) -> Result<Bootstrap, String> {
    let core = Arc::clone(&state.core);
    let paths = state.projects.lock().map(|p| p.clone()).unwrap_or_default();
    tauri::async_runtime::spawn_blocking(move || {
        let projects: Vec<ProjectView> = std::thread::scope(|s| {
            let handles: Vec<_> = paths
                .iter()
                .map(|p| {
                    let core = &core;
                    s.spawn(move || view(core, p))
                })
                .collect();
            handles.into_iter().filter_map(|h| h.join().ok()).collect()
        });
        let ops = GitHubOps::new(&core);
        let (accounts, active) = if which("gh").is_some() {
            ops.list_accounts(&home())
        } else {
            (Vec::new(), None)
        };
        Bootstrap {
            projects,
            accounts,
            active_account: active,
            git_ok: which("git").is_some(),
            gh_ok: which("gh").is_some(),
            log_path: app_config::log_path().to_string_lossy().into_owned(),
        }
    })
    .await
    .map_err(|e| e.to_string())
}

#[tauri::command]
async fn refresh_project(
    state: State<'_, AppState>,
    path: String,
) -> Result<ProjectView, String> {
    let core = Arc::clone(&state.core);
    tauri::async_runtime::spawn_blocking(move || view(&core, &path))
        .await
        .map_err(|e| e.to_string())
}

#[tauri::command]
fn add_project(state: State<'_, AppState>, path: String) -> Result<(), String> {
    let mut projects = state.projects.lock().map_err(|e| e.to_string())?;
    if !projects.contains(&path) {
        projects.push(path);
        app_config::save_projects(&projects);
    }
    Ok(())
}

#[tauri::command]
fn remove_project(state: State<'_, AppState>, path: String) -> Result<(), String> {
    let mut projects = state.projects.lock().map_err(|e| e.to_string())?;
    projects.retain(|p| p != &path);
    app_config::save_projects(&projects);
    Ok(())
}

macro_rules! op_command {
    ($name:ident, $body:expr) => {
        #[tauri::command]
        async fn $name(
            app: AppHandle,
            state: State<'_, AppState>,
            args: serde_json::Value,
        ) -> Result<OperationResult, String> {
            let guard = claim_busy(&state)?;
            let core = Arc::clone(&state.core);
            let cancel = new_cancel(&state);
            let progress = progress_cb(&app);
            let result = tauri::async_runtime::spawn_blocking(move || {
                let _guard = guard;
                let run: &dyn Fn(
                    &GitCore,
                    &serde_json::Value,
                    ProgressCallback,
                    CancelToken,
                ) -> OperationResult = &$body;
                run(&core, &args, progress, cancel)
            })
            .await
            .map_err(|e| e.to_string())?;
            app_config::log_line(&format!("{}: {}", result.stage, result.message));
            Ok(result)
        }
    };
}

fn s(args: &serde_json::Value, key: &str) -> String {
    args[key].as_str().unwrap_or("").to_string()
}
fn b(args: &serde_json::Value, key: &str) -> bool {
    args[key].as_bool().unwrap_or(false)
}

op_command!(save_push, |core, args, progress, cancel| {
    core.save_and_push(
        Path::new(&s(args, "path")),
        Some(&s(args, "message")),
        Some(&s(args, "fingerprint")),
        b(args, "confirm_large"),
        Some(progress),
        Some(cancel),
    )
});
op_command!(save_local, |core, args, _progress, _cancel| {
    core.save_local_only(
        Path::new(&s(args, "path")),
        Some(&s(args, "message")),
        Some(&s(args, "fingerprint")),
        b(args, "confirm_large"),
    )
});
op_command!(pull, |core, args, progress, cancel| {
    core.pull_ff(Path::new(&s(args, "path")), Some(progress), Some(cancel))
});
op_command!(merge_trial, |core, args, progress, cancel| {
    core.merge_trial(Path::new(&s(args, "path")), Some(progress), Some(cancel))
});
op_command!(untrack, |core, args, _p, _c| {
    core.untrack_file(Path::new(&s(args, "path")), &s(args, "file"))
});
op_command!(gitignore_add, |core, args, _p, _c| {
    core.add_to_gitignore(Path::new(&s(args, "path")), &s(args, "file"))
});
op_command!(remove_lock, |core, args, _p, _c| {
    core.remove_index_lock(Path::new(&s(args, "path")))
});
op_command!(init_create, |core, args, progress, cancel| {
    GitHubOps::new(core).init_and_create(
        Path::new(&s(args, "path")),
        &s(args, "name"),
        b(args, "private"),
        b(args, "confirm_large"),
        Some(&s(args, "fingerprint")),
        Some(progress),
        Some(cancel),
    )
});
op_command!(create_existing, |core, args, progress, cancel| {
    GitHubOps::new(core).create_for_existing(
        Path::new(&s(args, "path")),
        &s(args, "name"),
        b(args, "private"),
        b(args, "confirm_large"),
        Some(&s(args, "fingerprint")),
        Some(progress),
        Some(cancel),
    )
});
op_command!(attach_existing, |core, args, progress, cancel| {
    GitHubOps::new(core).attach_existing(
        Path::new(&s(args, "path")),
        &s(args, "url"),
        b(args, "confirm_large"),
        Some(progress),
        Some(cancel),
    )
});
op_command!(clone_repo, |core, args, progress, cancel| {
    GitHubOps::new(core).clone_repo(
        &s(args, "url"),
        Path::new(&s(args, "dest_parent")),
        Some(progress),
        Some(cancel),
    )
});

#[tauri::command]
fn cancel_op(state: State<'_, AppState>) {
    if let Ok(slot) = state.cancel.lock() {
        if let Some(token) = slot.as_ref() {
            token.cancel();
        }
    }
}

#[tauri::command]
async fn history(
    state: State<'_, AppState>,
    path: String,
) -> Result<Vec<(String, String, String)>, String> {
    let core = Arc::clone(&state.core);
    tauri::async_runtime::spawn_blocking(move || core.history(Path::new(&path), 50))
        .await
        .map_err(|e| e.to_string())
}

#[tauri::command]
async fn preview_init(
    state: State<'_, AppState>,
    path: String,
) -> Result<git_1_click::github::InitPreview, String> {
    let core = Arc::clone(&state.core);
    tauri::async_runtime::spawn_blocking(move || {
        GitHubOps::new(&core).preview_init(Path::new(&path))
    })
    .await
    .map_err(|e| e.to_string())
}

#[tauri::command]
async fn allow_finding(
    state: State<'_, AppState>,
    path: String,
    finding: Finding,
) -> Result<(), String> {
    let core = Arc::clone(&state.core);
    tauri::async_runtime::spawn_blocking(move || {
        let mut list = core.allowlist.write().map_err(|e| e.to_string())?;
        list.add(Path::new(&path), &finding, true)
    })
    .await
    .map_err(|e| e.to_string())?
}

#[tauri::command]
async fn set_identity(
    state: State<'_, AppState>,
    name: String,
    email: String,
) -> Result<String, String> {
    let core = Arc::clone(&state.core);
    tauri::async_runtime::spawn_blocking(move || core.set_identity(&name, &email))
        .await
        .map_err(|e| e.to_string())?
}

#[tauri::command]
async fn login(app: AppHandle, state: State<'_, AppState>) -> Result<(), String> {
    let guard = claim_busy(&state)?;
    let core = Arc::clone(&state.core);
    let cancel = new_cancel(&state);
    let progress = progress_cb(&app);
    tauri::async_runtime::spawn_blocking(move || {
        let _guard = guard;
        GitHubOps::new(&core).login_web(&home(), Some(progress), Some(cancel))
    })
    .await
    .map_err(|e| e.to_string())?
}

#[tauri::command]
async fn account_action(
    state: State<'_, AppState>,
    action: String,
    login_name: String,
) -> Result<serde_json::Value, String> {
    let guard = claim_busy(&state)?;
    let core = Arc::clone(&state.core);
    tauri::async_runtime::spawn_blocking(move || {
        let _guard = guard;
        let ops = GitHubOps::new(&core);
        match action.as_str() {
            "switch" => ops.switch_account(&home(), &login_name)?,
            "logout" => ops.logout_account(&home(), &login_name)?,
            _ => return Err("Hành động tài khoản không hợp lệ.".into()),
        }
        let (accounts, active) = ops.list_accounts(&home());
        let (old, new, err) = ops.identity_preview(&home());
        Ok(serde_json::json!({
            "accounts": accounts, "active": active,
            "identity_old": old, "identity_new": new, "identity_error": err
        }))
    })
    .await
    .map_err(|e| e.to_string())?
}

#[tauri::command]
async fn identity_preview(
    state: State<'_, AppState>,
) -> Result<serde_json::Value, String> {
    let core = Arc::clone(&state.core);
    tauri::async_runtime::spawn_blocking(move || {
        let (old, new, err) = GitHubOps::new(&core).identity_preview(&home());
        serde_json::json!({"old": old, "new": new, "error": err})
    })
    .await
    .map_err(|e| e.to_string())
}

#[tauri::command]
async fn list_repos(state: State<'_, AppState>) -> Result<serde_json::Value, String> {
    let core = Arc::clone(&state.core);
    tauri::async_runtime::spawn_blocking(move || {
        let (repos, err) = GitHubOps::new(&core).list_repos(&home());
        serde_json::json!({"repos": repos, "error": err})
    })
    .await
    .map_err(|e| e.to_string())
}

fn main() {
    app_config::log_line("Git 1 Click (Tauri) khởi động.");
    if which("git").is_none() {
        app_config::log_line("Thiếu git trên máy.");
    }
    if which("gh").is_none() {
        app_config::log_line("Thiếu gh (GitHub CLI) trên máy.");
    }
    let allowlist =
        SecretAllowlist::load(Some(app_config::config_dir().join("allowlist.json")));
    let state = AppState {
        core: Arc::new(GitCore::new(allowlist)),
        busy: Arc::new(AtomicBool::new(false)),
        cancel: Mutex::new(None),
        projects: Mutex::new(app_config::load_projects()),
    };
    let result = tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_opener::init())
        .manage(state)
        .invoke_handler(tauri::generate_handler![
            bootstrap,
            bootstrap_fast,
            load_accounts,
            file_diff,
            refresh_project,
            add_project,
            remove_project,
            save_push,
            save_local,
            pull,
            merge_trial,
            untrack,
            gitignore_add,
            remove_lock,
            init_create,
            create_existing,
            attach_existing,
            clone_repo,
            cancel_op,
            history,
            preview_init,
            allow_finding,
            set_identity,
            login,
            account_action,
            identity_preview,
            list_repos
        ])
        .run(tauri::generate_context!());
    if let Err(e) = result {
        app_config::log_line(&format!("Không mở được cửa sổ: {e}"));
    }
}
