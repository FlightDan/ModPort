use rand::RngCore;
use serde::Deserialize;
use std::collections::HashMap;
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tokio::sync::Notify;

#[derive(Debug, Deserialize)]
struct ReadyBanner {
    port: u16,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ExitPhase {
    Running,
    Draining,
    ReadyToExit,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ExitDecision {
    Proceed,
    StartDrain,
    WaitForDrain,
}

pub struct InFlightGuard {
    counter: Arc<AtomicUsize>,
    notify: Arc<Notify>,
}

impl Drop for InFlightGuard {
    fn drop(&mut self) {
        let prev = self.counter.fetch_sub(1, Ordering::SeqCst);
        if prev == 1 {
            self.notify.notify_waiters();
        }
    }
}

pub struct PythonSidecar {
    token: String,
    port: Mutex<Option<u16>>,
    child: Mutex<Option<Child>>,
    stdin: Mutex<Option<ChildStdin>>,
    in_flight: Arc<AtomicUsize>,
    in_flight_zero: Arc<Notify>,
    exit_phase: Mutex<ExitPhase>,
    exited: Arc<AtomicBool>,
    sse_tasks: Mutex<HashMap<String, tokio::task::AbortHandle>>,
    pub data_root: PathBuf,
}

impl PythonSidecar {
    pub fn new(data_root: PathBuf) -> Self {
        let mut raw = [0u8; 32];
        rand::thread_rng().fill_bytes(&mut raw);
        let token: String = raw.iter().map(|b| format!("{b:02x}")).collect();
        Self {
            token,
            port: Mutex::new(None),
            child: Mutex::new(None),
            stdin: Mutex::new(None),
            in_flight: Arc::new(AtomicUsize::new(0)),
            in_flight_zero: Arc::new(Notify::new()),
            exit_phase: Mutex::new(ExitPhase::Running),
            exited: Arc::new(AtomicBool::new(false)),
            sse_tasks: Mutex::new(HashMap::new()),
            data_root,
        }
    }

    pub fn token(&self) -> &str {
        &self.token
    }

    pub fn port(&self) -> Result<u16, String> {
        self.port
            .lock()
            .map_err(|_| "sidecar state poisoned".to_string())?
            .ok_or_else(|| "Python UI service is not running".to_string())
    }

    pub fn acquire_in_flight(&self) -> Result<InFlightGuard, String> {
        let phase = *self
            .exit_phase
            .lock()
            .map_err(|_| "exit state poisoned".to_string())?;
        if phase != ExitPhase::Running {
            return Err("Application is shutting down".to_string());
        }
        self.in_flight.fetch_add(1, Ordering::SeqCst);
        Ok(InFlightGuard {
            counter: Arc::clone(&self.in_flight),
            notify: Arc::clone(&self.in_flight_zero),
        })
    }

    #[cfg(test)]
    pub fn active_request_count(&self) -> usize {
        self.in_flight.load(Ordering::SeqCst)
    }

    pub fn register_sse_task(&self, id: String, handle: tokio::task::AbortHandle) {
        if let Ok(mut map) = self.sse_tasks.lock() {
            map.insert(id, handle);
        }
    }

    pub fn abort_sse_task(&self, id: &str) -> bool {
        if let Ok(mut map) = self.sse_tasks.lock() {
            if let Some(handle) = map.remove(id) {
                handle.abort();
                return true;
            }
        }
        false
    }

    pub fn abort_all_sse(&self) {
        if let Ok(mut map) = self.sse_tasks.lock() {
            for (_, handle) in map.drain() {
                handle.abort();
            }
        }
    }

    pub fn resolve_python_and_source() -> Result<(PathBuf, PathBuf, PathBuf, bool), String> {
        let exe_dir = std::env::current_exe()
            .ok()
            .and_then(|p| p.parent().map(|d| d.to_path_buf()))
            .ok_or_else(|| "Cannot resolve executable directory".to_string())?;

        // Packaged portable layout:
        // - Linux/Windows: <bundle>/runtime/modport + <bundle>/python/...
        // - macOS .app bundle: ModPort.app/Contents/Resources/runtime/modport (or Contents/runtime/modport)
        let mut candidate_roots: Vec<PathBuf> = vec![exe_dir.clone()];
        if let Some(parent) = exe_dir.parent() {
            candidate_roots.push(parent.join("Resources"));
            candidate_roots.push(parent.to_path_buf());
            if let Some(app_parent) = parent.parent().and_then(|p| p.parent()) {
                candidate_roots.push(app_parent.to_path_buf());
            }
        }
        for candidate_root in candidate_roots {
            let runtime_modport = candidate_root.join("runtime").join("modport");
            if runtime_modport.is_dir() {
                let python = if cfg!(windows) {
                    candidate_root.join("python").join("python.exe")
                } else {
                    candidate_root.join("python").join("bin").join("python3")
                };
                return Ok((
                    python,
                    candidate_root.join("runtime"),
                    candidate_root,
                    true,
                ));
            }
        }

        // Development checkout layout
        let repo_root = std::env::var_os("MODPORT_REPO_ROOT")
            .map(PathBuf::from)
            .or_else(|| {
                let mut cur = std::env::current_dir().ok()?;
                for _ in 0..5 {
                    if cur.join("src").join("modport").is_dir() {
                        return Some(cur);
                    }
                    cur = cur.parent()?.to_path_buf();
                }
                None
            })
            .ok_or_else(|| "Cannot locate ModPort source directory (src/modport)".to_string())?;

        let python = std::env::var_os("MODPORT_DESKTOP_PYTHON")
            .map(PathBuf::from)
            .unwrap_or_else(|| {
                if cfg!(windows) {
                    repo_root.join(".venv").join("Scripts").join("python.exe")
                } else {
                    repo_root.join(".venv").join("bin").join("python")
                }
            });

        Ok((python, repo_root.join("src"), repo_root, false))
    }

    pub fn start(&self) -> Result<u16, String> {
        if !self.data_root.is_absolute() {
            return Err("Desktop data root must be absolute".to_string());
        }
        std::fs::create_dir_all(&self.data_root)
            .map_err(|e| format!("Failed to create data directory: {e}"))?;

        let (python, source_root, work_dir, packaged) = Self::resolve_python_and_source()?;
        let source_literal = serde_json::to_string(&source_root.to_string_lossy().to_string())
            .map_err(|e| e.to_string())?;
        let boot_code = format!(
            "import sys; sys.path.insert(0, {source_literal}); from modport.ui_server.__main__ import main; raise SystemExit(main())"
        );

        let mut cmd = Command::new(&python);
        cmd.args([
            "-I",
            "-c",
            &boot_code,
            "--mode",
            "desktop",
            "--data-root",
            &self.data_root.to_string_lossy(),
            "--token-stdin",
        ])
        .current_dir(&work_dir)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            const CREATE_NO_WINDOW: u32 = 0x0800_0000;
            cmd.creation_flags(CREATE_NO_WINDOW);
        }

        if packaged {
            let tools_dir = work_dir.join("tools");
            let old_path = std::env::var_os("PATH").unwrap_or_default();
            let mut paths: Vec<PathBuf> = Vec::new();
            if tools_dir.is_dir() {
                paths.push(tools_dir.clone());
                let oc_name = if cfg!(windows) { "opencode.exe" } else { "opencode" };
                let oc_path = tools_dir.join(oc_name);
                if oc_path.is_file() {
                    cmd.env("MODPORT_OPENCODE_BIN", oc_path);
                }
            }
            paths.extend(std::env::split_paths(&old_path));
            #[cfg(target_os = "macos")]
            {
                // macOS GUI apps launched from Finder receive only /usr/bin:/bin:/usr/sbin:/sbin.
                for extra in ["/opt/homebrew/bin", "/usr/local/bin"] {
                    let p = PathBuf::from(extra);
                    if !paths.iter().any(|existing| existing == &p) {
                        paths.push(p);
                    }
                }
            }
            if let Ok(joined) = std::env::join_paths(paths) {
                cmd.env("PATH", joined);
            }
        }

        let mut child = cmd
            .spawn()
            .map_err(|e| format!("Failed to launch Python service ({}): {e}", python.display()))?;

        let mut stdin = child
            .stdin
            .take()
            .ok_or_else(|| "Failed to capture Python stdin".to_string())?;
        writeln!(stdin, "{}", self.token)
            .and_then(|_| stdin.flush())
            .map_err(|e| format!("Failed to send token to Python service: {e}"))?;

        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| "Failed to capture Python stdout".to_string())?;
        let stderr = child.stderr.take();

        // Drain stderr in background so Python can never block on pipe buffer.
        let stderr_tail = Arc::new(Mutex::new(String::new()));
        let stderr_handle = stderr.map(|err_stream| {
            let tail_clone = Arc::clone(&stderr_tail);
            std::thread::spawn(move || {
                let reader = BufReader::new(err_stream);
                for line in reader.lines().map_while(Result::ok) {
                    if let Ok(mut buf) = tail_clone.lock() {
                        if buf.len() > 8192 {
                            let drain_to = buf.len() - 4096;
                            buf.drain(..drain_to);
                        }
                        buf.push_str(&line);
                        buf.push('\n');
                    }
                }
            })
        });

        let (tx, rx) = std::sync::mpsc::channel::<Result<u16, String>>();
        std::thread::spawn(move || {
            let reader = BufReader::new(stdout);
            for line in reader.lines().map_while(Result::ok) {
                if let Ok(banner) = serde_json::from_str::<ReadyBanner>(&line) {
                    if banner.port > 0 {
                        let _ = tx.send(Ok(banner.port));
                        return;
                    }
                }
            }
            let _ = tx.send(Err("Python UI service exited before reporting port".to_string()));
        });

        let bound_port = match rx.recv_timeout(Duration::from_secs(30)) {
            Ok(Ok(p)) => p,
            Ok(Err(msg)) => {
                let _ = child.kill();
                let _ = child.wait();
                if let Some(handle) = stderr_handle {
                    let _ = handle.join();
                }
                let detail = stderr_tail.lock().map(|s| s.clone()).unwrap_or_default();
                return Err(format!("{msg}: {detail}"));
            }
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                if let Some(handle) = stderr_handle {
                    let _ = handle.join();
                }
                let detail = stderr_tail.lock().map(|s| s.clone()).unwrap_or_default();
                return Err(format!("Timed out waiting for Python UI service: {detail}"));
            }
        };

        *self.port.lock().map_err(|_| "port lock poisoned")? = Some(bound_port);
        *self.stdin.lock().map_err(|_| "stdin lock poisoned")? = Some(stdin);
        *self.child.lock().map_err(|_| "child lock poisoned")? = Some(child);
        Ok(bound_port)
    }

    /// Transitions the exit state machine. Returns `Proceed` when ready to exit,
    /// `StartDrain` on the first shutdown transition (caller must spawn `drain_and_shutdown`),
    /// or `WaitForDrain` if draining is already underway.
    pub fn request_exit(&self) -> ExitDecision {
        let mut phase = self.exit_phase.lock().unwrap_or_else(|e| e.into_inner());
        match *phase {
            ExitPhase::ReadyToExit => ExitDecision::Proceed,
            ExitPhase::Draining => ExitDecision::WaitForDrain,
            ExitPhase::Running => {
                let has_child = self
                    .child
                    .lock()
                    .map(|g| g.is_some())
                    .unwrap_or(false);
                if self.in_flight.load(Ordering::SeqCst) == 0 && !has_child {
                    *phase = ExitPhase::ReadyToExit;
                    ExitDecision::Proceed
                } else {
                    *phase = ExitPhase::Draining;
                    ExitDecision::StartDrain
                }
            }
        }
    }

    /// Drains all accepted in-flight requests, closes Python stdin for graceful Uvicorn drain,
    /// and waits for the sidecar process to terminate cleanly.
    pub async fn drain_and_shutdown(&self, drain_timeout: Duration) {
        self.abort_all_sse();

        // Wait until all in-flight RPC requests complete so durable submissions are never interrupted.
        let deadline = Instant::now() + drain_timeout;
        while self.in_flight.load(Ordering::SeqCst) > 0 {
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                break;
            }
            let _ = tokio::time::timeout(remaining, self.in_flight_zero.notified()).await;
        }

        // Drop Python stdin -> EOF triggers Uvicorn shutdown + in-flight drain inside Python.
        if let Ok(mut stdin_guard) = self.stdin.lock() {
            stdin_guard.take();
        }

        // Wait up to 10s for Python process to exit cleanly after draining.
        let wait_deadline = Instant::now() + Duration::from_secs(10);
        loop {
            let done = {
                if let Ok(mut child_guard) = self.child.lock() {
                    match child_guard.as_mut() {
                        Some(child) => match child.try_wait() {
                            Ok(Some(_)) => {
                                *child_guard = None;
                                true
                            }
                            Ok(None) => false,
                            Err(_) => {
                                *child_guard = None;
                                true
                            }
                        },
                        None => true,
                    }
                } else {
                    true
                }
            };
            if done {
                break;
            }
            if Instant::now() >= wait_deadline {
                if let Ok(mut child_guard) = self.child.lock() {
                    if let Some(mut child) = child_guard.take() {
                        let _ = child.kill();
                        let _ = child.wait();
                    }
                }
                break;
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }

        self.exited.store(true, Ordering::SeqCst);
        if let Ok(mut phase) = self.exit_phase.lock() {
            *phase = ExitPhase::ReadyToExit;
        }
    }

    #[cfg_attr(not(windows), allow(dead_code))]
    pub fn resolve_windows_short_root(
        user_profile: Option<&Path>,
        local_appdata: Option<&Path>,
        legacy_roaming: &Path,
    ) -> PathBuf {
        if let Some(profile) = user_profile {
            if profile.is_absolute() {
                return profile.join(".modport");
            }
        }
        if let Some(local) = local_appdata {
            if local.is_absolute() {
                return local.join("ModPort");
            }
        }
        legacy_roaming.to_path_buf()
    }

    /// Copy non-symlink lightweight user settings (API provider configs, UI locale, custom JDK binding)
    /// and atomically relocate already-downloaded portable JDKs from legacy Windows Roaming AppData
    /// (`AppData\Roaming\io.github.flightdan.modport`) into the short `%USERPROFILE%\.modport` root.
    #[cfg_attr(not(windows), allow(dead_code))]
    pub fn migrate_legacy_windows_data_root(legacy_roaming: &Path, short_root: &Path) {
        if legacy_roaming == short_root {
            return;
        }
        let Ok(legacy_meta) = std::fs::symlink_metadata(legacy_roaming) else {
            return;
        };
        if legacy_meta.file_type().is_symlink() || !legacy_meta.is_dir() {
            return;
        }
        if std::fs::create_dir_all(short_root).is_err() {
            return;
        }

        // 1. Copy single JSON config files if absent in short_root
        for rel in [
            Path::new("ui-settings.json"),
            Path::new("instances-config.json"),
            Path::new("toolchains").join("java-config.json").as_path(),
        ] {
            let src = legacy_roaming.join(rel);
            let dst = short_root.join(rel);
            if dst.exists() {
                continue;
            }
            if let Ok(meta) = std::fs::symlink_metadata(&src) {
                if !meta.file_type().is_symlink() && meta.is_file() && meta.len() <= 256 * 1024 {
                    if let Some(parent) = dst.parent() {
                        let _ = std::fs::create_dir_all(parent);
                    }
                    let _ = std::fs::copy(&src, &dst);
                }
            }
        }

        // 2. Copy model-settings directory files (API provider configs & keys) if absent in short_root
        let legacy_ms = legacy_roaming.join("model-settings");
        let short_ms = short_root.join("model-settings");
        if !short_ms.exists() {
            if let Ok(ms_meta) = std::fs::symlink_metadata(&legacy_ms) {
                if !ms_meta.file_type().is_symlink() && ms_meta.is_dir() {
                    if std::fs::create_dir_all(&short_ms).is_ok() {
                        if let Ok(entries) = std::fs::read_dir(&legacy_ms) {
                            for entry in entries.flatten() {
                                let p = entry.path();
                                if let Ok(fmeta) = std::fs::symlink_metadata(&p) {
                                    if !fmeta.file_type().is_symlink()
                                        && fmeta.is_file()
                                        && fmeta.len() <= 1024 * 1024
                                    {
                                        let _ = std::fs::copy(&p, short_ms.join(entry.file_name()));
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }

        // 3. Relocate already-downloaded portable JDKs (`toolchains/jdks/*` -> `jdks/*`) via O(1) same-volume rename
        let legacy_jdks = legacy_roaming.join("toolchains").join("jdks");
        if let Ok(jmeta) = std::fs::symlink_metadata(&legacy_jdks) {
            if !jmeta.file_type().is_symlink() && jmeta.is_dir() {
                let short_jdks = short_root.join("jdks");
                if std::fs::create_dir_all(&short_jdks).is_ok() {
                    if let Ok(entries) = std::fs::read_dir(&legacy_jdks) {
                        for entry in entries.flatten() {
                            let name = entry.file_name();
                            let name_str = name.to_string_lossy();
                            if name_str.starts_with('.') {
                                continue;
                            }
                            let src_jdk = entry.path();
                            let dst_jdk = short_jdks.join(&name);
                            if dst_jdk.exists() {
                                continue;
                            }
                            if let Ok(dmeta) = std::fs::symlink_metadata(&src_jdk) {
                                if !dmeta.file_type().is_symlink() && dmeta.is_dir() {
                                    let _ = std::fs::rename(&src_jdk, &dst_jdk);
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    #[cfg_attr(not(target_os = "macos"), allow(dead_code))]
    pub fn resolve_macos_short_root(home: Option<&Path>, app_default: &Path) -> PathBuf {
        if let Some(h) = home {
            if h.is_absolute() {
                return h.join(".modport");
            }
        }
        app_default.to_path_buf()
    }

    pub fn resolve_data_root(app_default: PathBuf) -> Result<PathBuf, String> {
        if let Some(override_root) = std::env::var_os("MODPORT_DESKTOP_DATA_ROOT") {
            let p = PathBuf::from(override_root);
            if !p.is_absolute() {
                return Err("MODPORT_DESKTOP_DATA_ROOT must be absolute".to_string());
            }
            return Ok(p);
        }
        #[cfg(windows)]
        {
            let profile = std::env::var_os("USERPROFILE").map(PathBuf::from);
            let local = std::env::var_os("LOCALAPPDATA").map(PathBuf::from);
            let short_root = Self::resolve_windows_short_root(
                profile.as_deref(),
                local.as_deref(),
                &app_default,
            );
            Self::migrate_legacy_windows_data_root(&app_default, &short_root);
            return Ok(short_root);
        }
        #[cfg(target_os = "macos")]
        {
            let home = std::env::var_os("HOME").map(PathBuf::from);
            return Ok(Self::resolve_macos_short_root(home.as_deref(), &app_default));
        }
        #[cfg(all(not(windows), not(target_os = "macos")))]
        {
            Ok(app_default)
        }
    }

    pub fn is_valid_instance_id(id: &str) -> bool {
        if !id.starts_with("desktop-") || id.len() != 40 {
            return false;
        }
        id[8..].bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
    }

    pub fn artifacts_dir(&self, instance_id: &str, hinted_dir: Option<&str>) -> Result<PathBuf, String> {
        if !Self::is_valid_instance_id(instance_id) {
            return Err("Invalid instance ID".to_string());
        }
        let mut candidates: Vec<PathBuf> = Vec::new();
        if let Some(raw) = hinted_dir {
            let pb = PathBuf::from(raw);
            if pb.is_absolute()
                && pb.file_name().and_then(|s| s.to_str()) == Some("artifacts")
                && pb.parent().and_then(|p| p.file_name()).and_then(|s| s.to_str()) == Some(instance_id)
            {
                candidates.push(pb);
            }
        }
        let cfg_path = self.data_root.join("instances-config.json");
        if let Ok(meta) = std::fs::symlink_metadata(&cfg_path) {
            if !meta.file_type().is_symlink() && meta.is_file() && meta.len() <= 16384 {
                if let Ok(raw) = std::fs::read_to_string(&cfg_path) {
                    if let Ok(doc) = serde_json::from_str::<serde_json::Value>(&raw) {
                        if let Some(inst_dir) = doc.get("instances_dir").and_then(|v| v.as_str()) {
                            let base = PathBuf::from(inst_dir);
                            if base.is_absolute() {
                                candidates.push(base.join(instance_id).join("artifacts"));
                            }
                        }
                    }
                }
            }
        }
        candidates.push(self.data_root.join("instances").join(instance_id).join("artifacts"));

        for dir in candidates {
            if let Ok(meta) = std::fs::symlink_metadata(&dir) {
                if !meta.file_type().is_symlink() && meta.is_dir() {
                    return Ok(dir);
                }
            }
        }
        Err("Artifacts directory is not available yet".to_string())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn exit_drain_waits_for_in_flight_guard_before_ready() {
        let sidecar = Arc::new(PythonSidecar::new(PathBuf::from("/tmp/modport-test-drain")));
        let guard = sidecar.acquire_in_flight().expect("guard acquired");
        assert_eq!(sidecar.active_request_count(), 1);
        assert_eq!(sidecar.request_exit(), ExitDecision::StartDrain);
        // Subsequent exit requests while draining must wait, not re-spawn drain.
        assert_eq!(sidecar.request_exit(), ExitDecision::WaitForDrain);
        // New requests are rejected while draining
        assert!(sidecar.acquire_in_flight().is_err());

        let sc_clone = Arc::clone(&sidecar);
        let drain_task = tokio::spawn(async move {
            sc_clone.drain_and_shutdown(Duration::from_secs(5)).await;
        });

        tokio::time::sleep(Duration::from_millis(60)).await;
        assert!(!drain_task.is_finished());

        drop(guard);
        tokio::time::timeout(Duration::from_secs(2), drain_task)
            .await
            .expect("drain finishes promptly after guard drop")
            .expect("drain task ok");

        assert_eq!(sidecar.request_exit(), ExitDecision::Proceed);
    }

    #[tokio::test]
    async fn sidecar_boots_serves_bootstrap_blocks_unauthenticated_and_drains_cleanly() {
        let Ok((python, _, _, _)) = PythonSidecar::resolve_python_and_source() else {
            return;
        };
        if !python.is_file() {
            return;
        }
        let tmp = std::env::temp_dir().join(format!("modport-sidecar-it-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&tmp).unwrap();
        let sidecar = Arc::new(PythonSidecar::new(tmp.clone()));
        let port = sidecar.start().expect("python sidecar starts and reports port");
        assert!(port > 0);

        // Authenticated loopback proxy request succeeds
        let boot = crate::proxy::forward_to_sidecar(
            &sidecar,
            "GET",
            "/api/bootstrap",
            None,
            "zh-CN",
            false,
        )
        .await
        .expect("bootstrap succeeds through proxy");
        assert_eq!(boot.get("mode").and_then(|v| v.as_str()), Some("desktop"));
        assert_eq!(
            boot.get("capabilities")
                .and_then(|c| c.get("configure_providers"))
                .and_then(|v| v.as_bool()),
            Some(true)
        );
        assert_eq!(
            boot.get("capabilities")
                .and_then(|c| c.get("create_run"))
                .and_then(|v| v.as_bool()),
            Some(true)
        );

        // Unauthenticated direct request MUST be rejected
        let client = crate::proxy::loopback_client().unwrap();
        let unauth = client
            .get(format!("http://127.0.0.1:{port}/api/bootstrap"))
            .send()
            .await
            .expect("unauth request sent");
        assert!(unauth.status().as_u16() == 401 || unauth.status().as_u16() == 403);

        // Graceful drain & EOF shutdown
        assert_eq!(sidecar.request_exit(), ExitDecision::StartDrain);
        sidecar.drain_and_shutdown(Duration::from_secs(5)).await;
        assert_eq!(sidecar.request_exit(), ExitDecision::Proceed);
        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[test]
    fn windows_short_root_and_legacy_migration_and_custom_artifacts_dir() {
        let tmp = std::env::temp_dir().join(format!("modport-win-mig-{}", uuid::Uuid::new_v4()));
        let profile = tmp.join("user-home");
        let legacy = tmp.join("roaming-io-github-flightdan-modport");
        std::fs::create_dir_all(legacy.join("model-settings")).unwrap();
        std::fs::create_dir_all(legacy.join("toolchains").join("jdks").join("temurin-21").join("bin")).unwrap();
        std::fs::write(legacy.join("ui-settings.json"), r#"{"language":"zh-CN"}"#).unwrap();
        std::fs::write(legacy.join("model-settings").join("providers.json"), r#"{"ok":true}"#).unwrap();
        std::fs::write(legacy.join("toolchains").join("jdks").join("temurin-21").join("bin").join("java"), "bin").unwrap();

        let short = PythonSidecar::resolve_windows_short_root(Some(&profile), None, &legacy);
        assert_eq!(short, profile.join(".modport"));
        PythonSidecar::migrate_legacy_windows_data_root(&legacy, &short);

        assert!(short.join("ui-settings.json").is_file());
        assert!(short.join("model-settings").join("providers.json").is_file());
        assert!(short.join("jdks").join("temurin-21").join("bin").join("java").is_file());

        // Custom instances directory artifacts lookup
        let custom_inst = tmp.join("short-runs");
        let inst_id = "desktop-0123456789abcdef0123456789abcdef";
        let custom_art = custom_inst.join(inst_id).join("artifacts");
        std::fs::create_dir_all(&custom_art).unwrap();
        std::fs::write(
            short.join("instances-config.json"),
            serde_json::to_string(&serde_json::json!({ "instances_dir": custom_inst })).unwrap(),
        )
        .unwrap();

        let sidecar = PythonSidecar::new(short);
        assert_eq!(sidecar.artifacts_dir(inst_id, None).unwrap(), custom_art);
        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[test]
    fn macos_short_root_avoids_spaces_in_application_support() {
        let home = PathBuf::from("/Users/tester");
        let app_default = PathBuf::from("/Users/tester/Library/Application Support/io.github.flightdan.modport");
        assert_eq!(
            PythonSidecar::resolve_macos_short_root(Some(&home), &app_default),
            PathBuf::from("/Users/tester/.modport")
        );
        assert_eq!(
            PythonSidecar::resolve_macos_short_root(None, &app_default),
            app_default
        );
    }
}
