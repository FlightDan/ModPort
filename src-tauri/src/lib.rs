mod native;
mod proxy;
mod python_sidecar;
mod updates;

use crate::native::LanguageStore;
use crate::python_sidecar::{ExitDecision, PythonSidecar};
use crate::updates::UpdateChecker;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;
use tauri::{Manager, RunEvent};

fn record_and_report_startup_error(data_root: Option<&Path>, error: &str) {
    let log_path: PathBuf = match data_root {
        Some(root) => {
            let logs = root.join("logs");
            let _ = std::fs::create_dir_all(&logs);
            logs.join("startup-error.log")
        }
        None => std::env::temp_dir().join("modport-startup-error.log"),
    };
    let timestamp = chrono::Utc::now().to_rfc3339();
    let payload = format!("[{timestamp}] ModPort startup failed:\n{error}\n");
    let _ = std::fs::write(&log_path, &payload);
    eprintln!("{payload}");

    #[cfg(windows)]
    {
        #[link(name = "user32")]
        extern "system" {
            fn MessageBoxW(
                hwnd: *mut core::ffi::c_void,
                text: *const u16,
                caption: *const u16,
                utype: u32,
            ) -> i32;
        }
        let summary: String = error.chars().take(1800).collect();
        let message = format!(
            "ModPort failed to start:\n\n{summary}\n\nLog saved to:\n{}",
            log_path.display()
        );
        let wide_msg: Vec<u16> = message.encode_utf16().chain(std::iter::once(0)).collect();
        let wide_title: Vec<u16> = "ModPort Startup Error"
            .encode_utf16()
            .chain(std::iter::once(0))
            .collect();
        const MB_OK_ICONERROR: u32 = 0x0000_0010;
        unsafe {
            let _ = MessageBoxW(
                core::ptr::null_mut(),
                wide_msg.as_ptr(),
                wide_title.as_ptr(),
                MB_OK_ICONERROR,
            );
        }
    }

    #[cfg(target_os = "macos")]
    {
        let summary: String = error.chars().take(1800).collect();
        let message = format!(
            "ModPort failed to start:\n\n{summary}\n\nLog saved to:\n{}",
            log_path.display()
        );
        let _ = std::process::Command::new("/usr/bin/osascript")
            .args([
                "-e",
                "on run argv\ndisplay alert \"ModPort Startup Error\" message (item 1 of argv) as critical\nend run",
                "--",
                &message,
            ])
            .status();
    }
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_opener::init())
        .setup(|app| {
            let default_dir = app.path().app_data_dir().map_err(|e| {
                let msg = format!("Could not resolve app data directory: {e}");
                record_and_report_startup_error(None, &msg);
                msg
            })?;
            let data_root = PythonSidecar::resolve_data_root(default_dir).map_err(|e| {
                record_and_report_startup_error(None, &e);
                e
            })?;

            let lang_store = LanguageStore::load(&data_root);
            let update_checker = UpdateChecker::new(env!("CARGO_PKG_VERSION"));
            let sidecar = Arc::new(PythonSidecar::new(data_root.clone()));
            if let Err(err) = sidecar.start() {
                record_and_report_startup_error(Some(&data_root), &err);
                return Err(err.into());
            }

            app.manage(lang_store);
            app.manage(update_checker);
            app.manage(sidecar);
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            proxy::modport_request,
            proxy::modport_subscribe_sse,
            proxy::modport_unsubscribe_sse,
            native::modport_get_language,
            native::modport_set_language,
            native::modport_select_source_directory,
            native::modport_select_java_directory,
            native::modport_select_git_directory,
            native::modport_select_instances_directory,
            native::modport_open_java_download_page,
            native::modport_open_git_download_page,
            native::modport_open_workspace,
            native::modport_open_artifacts,
            native::modport_open_data_directory,
            native::modport_open_contribution_link,
            updates::modport_get_update_status,
            updates::modport_check_for_updates,
            updates::modport_open_update_download,
        ])
        .build(tauri::generate_context!())
        .expect("error while building ModPort Tauri application");

    app.run(|app_handle, event| {
        if let RunEvent::ExitRequested { api, .. } = event {
            if let Some(sidecar) = app_handle.try_state::<Arc<PythonSidecar>>() {
                match sidecar.request_exit() {
                    ExitDecision::Proceed => {}
                    ExitDecision::WaitForDrain => {
                        api.prevent_exit();
                    }
                    ExitDecision::StartDrain => {
                        api.prevent_exit();
                        if let Some(win) = app_handle.get_webview_window("main") {
                            let _ = win.hide();
                        }
                        let sidecar_clone = Arc::clone(sidecar.inner());
                        let handle_clone = app_handle.clone();
                        tauri::async_runtime::spawn(async move {
                            sidecar_clone.drain_and_shutdown(Duration::from_secs(30)).await;
                            handle_clone.exit(0);
                        });
                    }
                }
            }
        }
    });
}
