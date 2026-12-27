//! Command runner: thread pipe readers (Windows-safe), cancellation,
//! process-tree kill, no interactive prompts, secret sanitizing.

use crate::safety::secret_patterns;
use regex::Regex;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

/// Progress callback invoked from the stderr reader thread.
pub type ProgressCallback = Arc<dyn Fn(&str) + Send + Sync>;

#[derive(Clone, Default)]
pub struct CancelToken {
    cancelled: Arc<AtomicBool>,
}
impl CancelToken {
    pub fn new() -> Self {
        Self::default()
    }
    pub fn cancel(&self) {
        self.cancelled.store(true, Ordering::SeqCst);
    }
    pub fn is_cancelled(&self) -> bool {
        self.cancelled.load(Ordering::SeqCst)
    }
}

#[derive(Debug, Clone)]
pub struct CommandResult {
    pub ok: bool,
    pub returncode: Option<i32>,
    pub stdout: String,
    pub stderr: String,
    pub stdout_bytes: Vec<u8>,
    pub cancelled: bool,
    pub no_progress: bool,
    pub timed_out: bool,
}

impl CommandResult {
    pub fn error_kind(&self) -> Option<&'static str> {
        let text = format!("{} {}", self.stdout, self.stderr).to_lowercase();
        const NETWORK: &[&str] = &[
            "could not resolve host", "failed to connect",
            "connection timed out", "connection refused",
            "network is unreachable", "temporary failure in name resolution",
            "operation timed out", "connection reset", "early eof",
            "rpc failed",
        ];
        const AUTH: &[&str] = &[
            "authentication failed", "permission denied",
            "could not read username", "terminal prompts disabled",
            "invalid username or password",
            "support for password authentication was removed", "publickey",
        ];
        if NETWORK.iter().any(|h| text.contains(h)) {
            Some("network")
        } else if AUTH.iter().any(|h| text.contains(h)) {
            Some("auth")
        } else {
            None
        }
    }
}

pub fn sanitize(text: &str) -> String {
    static URL_CRED: std::sync::OnceLock<Regex> = std::sync::OnceLock::new();
    let url_cred = URL_CRED
        .get_or_init(|| {
            // Static pattern, verified by unit tests; fallback never
            // matches anything if it somehow fails to compile.
            Regex::new(r"(://[^/\s:@]+):([^/\s@]+)@")
                .unwrap_or_else(|_| Regex::new(r"[^\s\S]").expect("empty regex"))
        });
    let mut cleaned = url_cred.replace_all(text, "$1:[đã che]@").into_owned();
    for pattern in secret_patterns() {
        cleaned = pattern.regex.replace_all(&cleaned, "[đã che]").into_owned();
    }
    cleaned
}

#[derive(Clone)]
pub struct Runner {
    pub bin: String,
    pub extra_env: Vec<(String, String)>,
}

pub struct RunOptions {
    pub progress: bool,
    pub inactivity_timeout: Duration,
    pub total_timeout: Option<Duration>,
    pub cancel: Option<CancelToken>,
    pub input: Option<String>,
}

impl Default for RunOptions {
    fn default() -> Self {
        RunOptions {
            progress: false,
            inactivity_timeout: Duration::from_secs(120),
            total_timeout: Some(Duration::from_secs(30)),
            cancel: None,
            input: None,
        }
    }
}

impl Runner {
    pub fn new(bin: &str) -> Self {
        Runner { bin: bin.to_string(), extra_env: Vec::new() }
    }
    pub fn with_env(mut self, key: &str, value: &str) -> Self {
        self.extra_env.push((key.to_string(), value.to_string()));
        self
    }

    fn build_command(&self, args: &[&str], cwd: &Path) -> Command {
        let mut cmd = Command::new(&self.bin);
        cmd.args(args)
            .current_dir(cwd)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .env("GIT_TERMINAL_PROMPT", "0")
            .env("GIT_ASKPASS", if cfg!(windows) { "false" } else { "/bin/false" })
            .env("SSH_ASKPASS", if cfg!(windows) { "false" } else { "/bin/false" })
            .env("SSH_ASKPASS_REQUIRE", "never")
            .env("GCM_INTERACTIVE", "never")
            .env("GH_PROMPT_DISABLED", "1")
            .env("GH_NO_UPDATE_NOTIFIER", "1")
            .env("LC_ALL", "C");
        if std::env::var_os("GIT_SSH_COMMAND").is_none() {
            cmd.env(
                "GIT_SSH_COMMAND",
                "ssh -o BatchMode=yes -o ConnectTimeout=10",
            );
        }
        for (k, v) in &self.extra_env {
            cmd.env(k, v);
        }
        #[cfg(unix)]
        {
            use std::os::unix::process::CommandExt;
            cmd.process_group(0);
        }
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            const CREATE_NEW_PROCESS_GROUP: u32 = 0x0000_0200;
            const CREATE_NO_WINDOW: u32 = 0x0800_0000;
            cmd.creation_flags(CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW);
        }
        cmd
    }

    pub fn run(
        &self,
        args: &[&str],
        cwd: &Path,
        opts: RunOptions,
        on_progress: Option<ProgressCallback>,
    ) -> CommandResult {
        let started = Instant::now();
        let mut child = match self.build_command(args, cwd).spawn() {
            Ok(c) => c,
            Err(e) => {
                return CommandResult {
                    ok: false,
                    returncode: None,
                    stdout: String::new(),
                    stderr: sanitize(&format!("Không chạy được {}: {e}", self.bin)),
                    stdout_bytes: Vec::new(),
                    cancelled: false,
                    no_progress: false,
                    timed_out: false,
                }
            }
        };
        if let Some(mut stdin) = child.stdin.take() {
            if let Some(input) = &opts.input {
                use std::io::Write;
                let _ = stdin.write_all(input.as_bytes());
            }
            drop(stdin);
        }
        let activity = Arc::new(Mutex::new(Instant::now()));
        let stdout_buf = Arc::new(Mutex::new(Vec::<u8>::new()));
        let stderr_buf = Arc::new(Mutex::new(Vec::<u8>::new()));

        let mut handles = Vec::new();
        if let Some(mut out) = child.stdout.take() {
            let buf = Arc::clone(&stdout_buf);
            let act = Arc::clone(&activity);
            handles.push(std::thread::spawn(move || {
                let mut chunk = [0u8; 65536];
                loop {
                    match out.read(&mut chunk) {
                        Ok(0) | Err(_) => break,
                        Ok(n) => {
                            *act.lock().unwrap_or_else(|e| e.into_inner()) = Instant::now();
                            buf.lock()
                                .unwrap_or_else(|e| e.into_inner())
                                .extend_from_slice(&chunk[..n]);
                        }
                    }
                }
            }));
        }
        if let Some(mut err) = child.stderr.take() {
            let buf = Arc::clone(&stderr_buf);
            let act = Arc::clone(&activity);
            let progress_cb = on_progress.clone();
            handles.push(std::thread::spawn(move || {
                let mut chunk = [0u8; 65536];
                loop {
                    match err.read(&mut chunk) {
                        Ok(0) | Err(_) => break,
                        Ok(n) => {
                            *act.lock().unwrap_or_else(|e| e.into_inner()) = Instant::now();
                            buf.lock()
                                .unwrap_or_else(|e| e.into_inner())
                                .extend_from_slice(&chunk[..n]);
                            if let Some(cb) = &progress_cb {
                                cb(&sanitize(&String::from_utf8_lossy(
                                    &chunk[..n],
                                )));
                            }
                        }
                    }
                }
            }));
        }

        let mut cancelled = false;
        let mut no_progress = false;
        let mut timed_out = false;
        let mut kill_sent_at: Option<Instant> = None;
        let status;
        loop {
            match child.try_wait() {
                Ok(Some(s)) => {
                    status = Some(s);
                    break;
                }
                Ok(None) => {}
                Err(_) => {
                    status = None;
                    break;
                }
            }
            let now = Instant::now();
            let mut should_kill = false;
            if !cancelled
                && opts
                    .cancel
                    .as_ref()
                    .map(|t| t.is_cancelled())
                    .unwrap_or(false)
            {
                cancelled = true;
                should_kill = true;
            }
            if opts.progress
                && !cancelled
                && now.duration_since(
                        *activity.lock().unwrap_or_else(|e| e.into_inner()),
                    )
                    >= opts.inactivity_timeout
            {
                no_progress = true;
                should_kill = true;
            }
            if let Some(limit) = opts.total_timeout {
                if !timed_out && now.duration_since(started) >= limit {
                    timed_out = true;
                    should_kill = true;
                }
            }
            if should_kill && kill_sent_at.is_none() {
                stop_tree(&mut child, false);
                kill_sent_at = Some(now);
            }
            if let Some(sent) = kill_sent_at {
                if now.duration_since(sent) >= Duration::from_secs(2) {
                    stop_tree(&mut child, true);
                    kill_sent_at = Some(now + Duration::from_secs(3600));
                }
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        let returncode = status.and_then(|s| s.code());
        for h in handles {
            let _ = h.join();
        }
        let stdout_bytes = stdout_buf
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clone();
        let stderr_bytes = stderr_buf
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clone();
        CommandResult {
            ok: returncode == Some(0) && !cancelled && !timed_out && !no_progress,
            returncode,
            stdout: sanitize(&String::from_utf8_lossy(&stdout_bytes)),
            stderr: sanitize(&String::from_utf8_lossy(&stderr_bytes)),
            stdout_bytes,
            cancelled,
            no_progress,
            timed_out,
        }
    }

    /// Convenience: quick local command, 30s total limit.
    pub fn quick(&self, args: &[&str], cwd: &Path) -> CommandResult {
        self.run(args, cwd, RunOptions::default(), None)
    }
}

fn stop_tree(child: &mut Child, force: bool) {
    #[cfg(unix)]
    {
        let pid = child.id() as i32;
        let sig = if force { libc::SIGKILL } else { libc::SIGTERM };
        // SAFETY: killpg with a pid obtained from our own spawned child
        // (process_group(0) made it a group leader). Sending a signal to
        // a possibly-exited group is harmless: it returns ESRCH.
        unsafe {
            libc::killpg(pid, sig);
        }
    }
    #[cfg(windows)]
    {
        let _ = force;
        let mut cmd = Command::new("taskkill");
        cmd.args(["/PID", &child.id().to_string(), "/T", "/F"]);
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
        let _ = cmd.output();
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = force;
        let _ = child.kill();
    }
}

pub fn which(bin: &str) -> Option<PathBuf> {
    if bin.contains('/') || bin.contains('\\') {
        let p = PathBuf::from(bin);
        return if p.exists() { Some(p) } else { None };
    }
    let path_var = std::env::var_os("PATH")?;
    for dir in std::env::split_paths(&path_var) {
        let candidate = dir.join(bin);
        if candidate.exists() {
            return Some(candidate);
        }
        #[cfg(windows)]
        {
            let exe = dir.join(format!("{bin}.exe"));
            if exe.exists() {
                return Some(exe);
            }
        }
    }
    None
}
