//! Config/log locations and project list persistence.
//! Linux: ~/.config/git-1-click, log ~/.local/share/git-1-click/.
//! Windows: %APPDATA%\Git1Click, log %LOCALAPPDATA%\Git1Click\.
//! GIT_1_CLICK_CONFIG_DIR overrides the config dir (tests/portable).

use std::path::PathBuf;

fn home() -> PathBuf {
    #[cfg(windows)]
    {
        if let Some(p) = std::env::var_os("USERPROFILE") {
            return PathBuf::from(p);
        }
    }
    std::env::var_os("HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("."))
}

/// Directory holding projects.json and allowlist.json.
pub fn config_dir() -> PathBuf {
    if let Ok(dir) = std::env::var("GIT_1_CLICK_CONFIG_DIR") {
        if !dir.is_empty() {
            return PathBuf::from(dir);
        }
    }
    #[cfg(windows)]
    {
        if let Some(appdata) = std::env::var_os("APPDATA") {
            return PathBuf::from(appdata).join("Git1Click");
        }
    }
    home().join(".config").join("git-1-click")
}

/// Startup/operation log file path.
pub fn log_path() -> PathBuf {
    #[cfg(windows)]
    {
        if let Some(local) = std::env::var_os("LOCALAPPDATA") {
            return PathBuf::from(local)
                .join("Git1Click")
                .join("git-1-click.log");
        }
    }
    home()
        .join(".local")
        .join("share")
        .join("git-1-click")
        .join("git-1-click.log")
}

/// Append one line to the log; failures are ignored (never crash the app).
pub fn log_line(message: &str) {
    let path = log_path();
    if let Some(parent) = path.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    use std::io::Write;
    if let Ok(mut f) = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(&path)
    {
        let _ = writeln!(f, "{}", crate::runner::sanitize(message));
    }
}

/// Load saved project paths (same projects.json format as Python build).
pub fn load_projects() -> Vec<String> {
    let path = config_dir().join("projects.json");
    let Ok(raw) = std::fs::read_to_string(path) else {
        return Vec::new();
    };
    let Ok(value) = serde_json::from_str::<serde_json::Value>(&raw) else {
        return Vec::new();
    };
    let mut projects = Vec::new();
    if let Some(items) = value["projects"].as_array() {
        for item in items {
            if let Some(s) = item.as_str() {
                if !s.is_empty() && !projects.iter().any(|p| p == s) {
                    projects.push(s.to_string());
                }
            }
        }
    }
    projects
}

/// Persist project paths atomically (tmp + rename).
pub fn save_projects(projects: &[String]) {
    let dir = config_dir();
    let _ = std::fs::create_dir_all(&dir);
    let payload = serde_json::json!({ "projects": projects });
    let tmp = dir.join("projects.json.tmp");
    if std::fs::write(&tmp, payload.to_string()).is_ok() {
        let _ = std::fs::rename(&tmp, dir.join("projects.json"));
    }
}
