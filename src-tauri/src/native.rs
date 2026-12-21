use crate::proxy::{forward_to_sidecar, is_valid_run_id};
use crate::python_sidecar::PythonSidecar;
use serde_json::{json, Value};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use tauri::{AppHandle, State};
use tauri_plugin_dialog::DialogExt;
use tauri_plugin_opener::OpenerExt;
use url::Url;

pub struct LanguageStore {
    settings_path: PathBuf,
    current: Mutex<String>,
}

impl LanguageStore {
    pub fn normalize(value: &str) -> String {
        let lower = value.trim().to_ascii_lowercase();
        if lower == "zh" || lower.starts_with("zh-") || lower.starts_with("zh_") {
            "zh-CN".to_string()
        } else {
            "en".to_string()
        }
    }

    #[cfg_attr(not(target_os = "macos"), allow(dead_code))]
    pub fn parse_macos_apple_languages(raw: &str) -> Option<String> {
        for line in raw.lines() {
            let trimmed = line.trim().trim_end_matches(',').trim();
            if trimmed.is_empty() || trimmed == "(" || trimmed == ")" {
                continue;
            }
            let unquoted = trimmed.trim_matches('"').trim();
            if !unquoted.is_empty() {
                return Some(unquoted.to_string());
            }
        }
        None
    }

    fn system_default_locale() -> String {
        #[cfg(windows)]
        {
            #[link(name = "kernel32")]
            extern "system" {
                fn GetUserDefaultLocaleName(lp_locale_name: *mut u16, cch_locale_name: i32) -> i32;
            }
            let mut buf = [0u16; 85];
            let written = unsafe { GetUserDefaultLocaleName(buf.as_mut_ptr(), buf.len() as i32) };
            if written > 1 {
                let slice = &buf[..(written as usize - 1)];
                let decoded = String::from_utf16_lossy(slice);
                if !decoded.trim().is_empty() {
                    return decoded;
                }
            }
        }
        #[cfg(target_os = "macos")]
        {
            if let Ok(output) = std::process::Command::new("/usr/bin/defaults")
                .args(["read", "-g", "AppleLanguages"])
                .output()
            {
                if output.status.success() {
                    if let Some(lang) = Self::parse_macos_apple_languages(
                        &String::from_utf8_lossy(&output.stdout),
                    ) {
                        return lang;
                    }
                }
            }
            if let Ok(output) = std::process::Command::new("/usr/bin/defaults")
                .args(["read", "-g", "AppleLocale"])
                .output()
            {
                if output.status.success() {
                    let decoded = String::from_utf8_lossy(&output.stdout).trim().to_string();
                    if !decoded.is_empty() {
                        return decoded;
                    }
                }
            }
        }
        "en".to_string()
    }

    pub fn load(data_root: &Path) -> Self {
        let settings_path = data_root.join("ui-settings.json");
        let os_locale = std::env::var("LC_ALL")
            .ok()
            .filter(|v| !v.is_empty())
            .or_else(|| std::env::var("LC_MESSAGES").ok().filter(|v| !v.is_empty()))
            .or_else(|| std::env::var("LANG").ok().filter(|v| !v.is_empty()))
            .unwrap_or_else(Self::system_default_locale);
        let mut initial = Self::normalize(&os_locale);
        if let Ok(meta) = fs::symlink_metadata(&settings_path) {
            if !meta.file_type().is_symlink() && meta.is_file() && meta.len() <= 4096 {
                if let Ok(raw) = fs::read_to_string(&settings_path) {
                    if let Ok(doc) = serde_json::from_str::<Value>(&raw) {
                        if let Some(lang) = doc.get("language").and_then(|v| v.as_str()) {
                            initial = Self::normalize(lang);
                        }
                    }
                }
            }
        }
        Self {
            settings_path,
            current: Mutex::new(initial),
        }
    }

    pub fn get(&self) -> String {
        self.current
            .lock()
            .map(|g| g.clone())
            .unwrap_or_else(|_| "zh-CN".to_string())
    }

    pub fn set(&self, language: &str) -> Result<String, String> {
        let normalized = Self::normalize(language);
        if let Ok(meta) = fs::symlink_metadata(&self.settings_path) {
            if meta.file_type().is_symlink() {
                return Err("ui-settings.json must not be a symbolic link".to_string());
            }
        }
        if let Some(parent) = self.settings_path.parent() {
            fs::create_dir_all(parent).map_err(|e| format!("Failed creating settings dir: {e}"))?;
        }
        let encoded = serde_json::to_string_pretty(&json!({ "language": normalized }))
            .map_err(|e| e.to_string())?;
        fs::write(&self.settings_path, encoded)
            .map_err(|e| format!("Failed saving ui-settings.json: {e}"))?;
        if let Ok(mut guard) = self.current.lock() {
            *guard = normalized.clone();
        }
        Ok(normalized)
    }
}

pub fn validate_contribution_url(value: &str) -> Result<String, String> {
    let parsed = Url::parse(value).map_err(|_| "Unsupported external link".to_string())?;
    let wiki_path = "/FlightDan/modport-wiki-for-agents";
    if parsed.scheme() != "https"
        || parsed.host_str() != Some("github.com")
        || parsed.port().is_some()
        || !parsed.username().is_empty()
        || parsed.password().is_some()
        || parsed.query().is_some()
        || parsed.fragment().is_some()
    {
        return Err("Unsupported external link".to_string());
    }
    let path = parsed.path();
    let is_pr = path
        .strip_prefix(&format!("{wiki_path}/pull/"))
        .map(|num| !num.is_empty() && !num.starts_with('0') && num.bytes().all(|b| b.is_ascii_digit()))
        .unwrap_or(false);
    if path == "/login/device" || path == wiki_path || is_pr {
        Ok(parsed.to_string())
    } else {
        Err("Unsupported external link".to_string())
    }
}

#[tauri::command]
pub fn modport_get_language(lang_store: State<'_, LanguageStore>) -> String {
    lang_store.get()
}

#[tauri::command]
pub fn modport_set_language(
    lang_store: State<'_, LanguageStore>,
    language: String,
) -> Result<String, String> {
    lang_store.set(&language)
}

#[tauri::command]
pub async fn modport_select_source_directory(
    app: AppHandle,
    sidecar: State<'_, Arc<PythonSidecar>>,
    lang_store: State<'_, LanguageStore>,
    language: Option<String>,
) -> Result<Value, String> {
    let (tx, rx) = tokio::sync::oneshot::channel();
    app.dialog().file().pick_folder(move |folder| {
        let _ = tx.send(folder);
    });
    let picked = rx.await.map_err(|_| "Folder selection cancelled".to_string())?;
    let Some(file_path) = picked else {
        return Ok(json!({ "cancelled": true }));
    };
    let path_buf = file_path
        .into_path()
        .map_err(|_| "Selected folder path is not a local filesystem directory".to_string())?;
    let lang = language.unwrap_or_else(|| lang_store.get());
    forward_to_sidecar(
        &sidecar,
        "POST",
        "/api/local-source",
        Some(json!({ "path": path_buf.to_string_lossy() })),
        &lang,
        true,
    )
    .await
}

#[tauri::command]
pub async fn modport_select_java_directory(
    app: AppHandle,
    sidecar: State<'_, Arc<PythonSidecar>>,
    lang_store: State<'_, LanguageStore>,
    language: Option<String>,
) -> Result<Value, String> {
    let (tx, rx) = tokio::sync::oneshot::channel();
    app.dialog().file().pick_folder(move |folder| {
        let _ = tx.send(folder);
    });
    let picked = rx.await.map_err(|_| "Folder selection cancelled".to_string())?;
    let Some(file_path) = picked else {
        return Ok(json!({ "cancelled": true }));
    };
    let path_buf = file_path
        .into_path()
        .map_err(|_| "Selected folder path is not a local filesystem directory".to_string())?;
    let lang = language.unwrap_or_else(|| lang_store.get());
    forward_to_sidecar(
        &sidecar,
        "POST",
        "/api/local-java",
        Some(json!({ "path": path_buf.to_string_lossy() })),
        &lang,
        true,
    )
    .await
}

#[tauri::command]
pub async fn modport_select_git_directory(
    app: AppHandle,
    sidecar: State<'_, Arc<PythonSidecar>>,
    lang_store: State<'_, LanguageStore>,
    language: Option<String>,
) -> Result<Value, String> {
    let (tx, rx) = tokio::sync::oneshot::channel();
    app.dialog().file().pick_folder(move |folder| {
        let _ = tx.send(folder);
    });
    let picked = rx.await.map_err(|_| "Folder selection cancelled".to_string())?;
    let Some(file_path) = picked else {
        return Ok(json!({ "cancelled": true }));
    };
    let path_buf = file_path
        .into_path()
        .map_err(|_| "Selected folder path is not a local filesystem directory".to_string())?;
    let lang = language.unwrap_or_else(|| lang_store.get());
    forward_to_sidecar(
        &sidecar,
        "POST",
        "/api/local-git",
        Some(json!({ "path": path_buf.to_string_lossy() })),
        &lang,
        true,
    )
    .await
}

#[tauri::command]
pub async fn modport_select_instances_directory(
    app: AppHandle,
    sidecar: State<'_, Arc<PythonSidecar>>,
    lang_store: State<'_, LanguageStore>,
    language: Option<String>,
) -> Result<Value, String> {
    let (tx, rx) = tokio::sync::oneshot::channel();
    app.dialog().file().pick_folder(move |folder| {
        let _ = tx.send(folder);
    });
    let picked = rx.await.map_err(|_| "Folder selection cancelled".to_string())?;
    let Some(file_path) = picked else {
        return Ok(json!({ "cancelled": true }));
    };
    let path_buf = file_path
        .into_path()
        .map_err(|_| "Selected folder path is not a local filesystem directory".to_string())?;
    let lang = language.unwrap_or_else(|| lang_store.get());
    forward_to_sidecar(
        &sidecar,
        "POST",
        "/api/local-instances",
        Some(json!({ "path": path_buf.to_string_lossy() })),
        &lang,
        true,
    )
    .await
}

pub fn java_download_url_for_mirror(mirror: Option<&str>) -> &'static str {
    match mirror.unwrap_or("adoptium") {
        "tuna" => "https://mirrors.tuna.tsinghua.edu.cn/Adoptium/21/jdk/",
        _ => "https://adoptium.net/temurin/releases/?version=21",
    }
}

#[tauri::command]
pub fn modport_open_java_download_page(
    app: AppHandle,
    mirror: Option<String>,
) -> Result<Value, String> {
    let url = java_download_url_for_mirror(mirror.as_deref());
    app.opener()
        .open_url(url, None::<&str>)
        .map_err(|e| format!("Could not open Java download page: {e}"))?;
    Ok(json!({ "opened": true }))
}

pub fn git_download_url_for_mirror(mirror: Option<&str>) -> &'static str {
    match mirror.unwrap_or("github") {
        "npmmirror" => "https://registry.npmmirror.com/-/binary/git-for-windows/",
        "huaweicloud" => "https://repo.huaweicloud.com/git-for-windows/",
        _ => "https://git-scm.com/downloads",
    }
}

#[tauri::command]
pub fn modport_open_git_download_page(
    app: AppHandle,
    mirror: Option<String>,
) -> Result<Value, String> {
    let url = git_download_url_for_mirror(mirror.as_deref());
    app.opener()
        .open_url(url, None::<&str>)
        .map_err(|e| format!("Could not open Git download page: {e}"))?;
    Ok(json!({ "opened": true }))
}

#[tauri::command]
pub async fn modport_open_workspace(
    app: AppHandle,
    sidecar: State<'_, Arc<PythonSidecar>>,
    lang_store: State<'_, LanguageStore>,
    instance_id: String,
) -> Result<Value, String> {
    if !is_valid_run_id(&instance_id) {
        return Err("Invalid instance ID".to_string());
    }
    let run = forward_to_sidecar(
        &sidecar,
        "GET",
        &format!("/api/runs/{instance_id}"),
        None,
        &lang_store.get(),
        false,
    )
    .await?;
    let ws_path = run
        .get("workspace")
        .and_then(|w| w.get("path"))
        .and_then(|p| p.as_str())
        .ok_or_else(|| "Workspace path is not available for this instance".to_string())?;
    let pb = PathBuf::from(ws_path);
    if !pb.is_absolute() || !pb.is_dir() {
        return Err("Workspace path must be an existing absolute directory".to_string());
    }
    app.opener()
        .open_path(pb.to_string_lossy().to_string(), None::<&str>)
        .map_err(|e| format!("Could not open workspace: {e}"))?;
    Ok(json!({ "opened": true }))
}

#[tauri::command]
pub async fn modport_open_artifacts(
    app: AppHandle,
    sidecar: State<'_, Arc<PythonSidecar>>,
    lang_store: State<'_, LanguageStore>,
    instance_id: String,
) -> Result<Value, String> {
    if !PythonSidecar::is_valid_instance_id(&instance_id) {
        return Err("Invalid instance ID".to_string());
    }
    let run = forward_to_sidecar(
        &sidecar,
        "GET",
        &format!("/api/runs/{instance_id}"),
        None,
        &lang_store.get(),
        false,
    )
    .await?;
    let hinted = run.get("artifacts_dir").and_then(|v| v.as_str());
    let artifacts = sidecar.artifacts_dir(&instance_id, hinted)?;
    app.opener()
        .open_path(artifacts.to_string_lossy().to_string(), None::<&str>)
        .map_err(|e| format!("Could not open artifacts directory: {e}"))?;
    Ok(json!({ "opened": true }))
}

#[tauri::command]
pub fn modport_open_data_directory(
    app: AppHandle,
    sidecar: State<'_, Arc<PythonSidecar>>,
) -> Result<Value, String> {
    if !sidecar.data_root.is_dir() {
        return Err("Data directory is unavailable".to_string());
    }
    app.opener()
        .open_path(sidecar.data_root.to_string_lossy().to_string(), None::<&str>)
        .map_err(|e| format!("Could not open data directory: {e}"))?;
    Ok(json!({ "opened": true }))
}

#[tauri::command]
pub fn modport_open_contribution_link(app: AppHandle, url: String) -> Result<Value, String> {
    let safe = validate_contribution_url(&url)?;
    app.opener()
        .open_url(safe, None::<&str>)
        .map_err(|e| format!("Could not open link: {e}"))?;
    Ok(json!({ "opened": true }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn contribution_url_allowlist_blocks_untrusted_origins_and_queries() {
        assert!(validate_contribution_url("https://github.com/login/device").is_ok());
        assert!(validate_contribution_url("https://github.com/FlightDan/modport-wiki-for-agents").is_ok());
        assert!(validate_contribution_url("https://github.com/FlightDan/modport-wiki-for-agents/pull/12").is_ok());

        assert!(validate_contribution_url("https://github.com/FlightDan/modport-wiki-for-agents/pull/0").is_err());
        assert!(validate_contribution_url("https://github.com/login/device?next=evil").is_err());
        assert!(validate_contribution_url("http://github.com/login/device").is_err());
        assert!(validate_contribution_url("https://evil.example/login/device").is_err());
    }

    #[test]
    fn java_download_url_allowlist_maps_known_mirrors_only() {
        assert_eq!(
            java_download_url_for_mirror(Some("tuna")),
            "https://mirrors.tuna.tsinghua.edu.cn/Adoptium/21/jdk/"
        );
        assert_eq!(
            java_download_url_for_mirror(Some("adoptium")),
            "https://adoptium.net/temurin/releases/?version=21"
        );
        assert_eq!(
            java_download_url_for_mirror(Some("https://evil.example")),
            "https://adoptium.net/temurin/releases/?version=21"
        );
    }

    #[test]
    fn git_download_url_allowlist_maps_known_mirrors_only() {
        assert_eq!(
            git_download_url_for_mirror(Some("npmmirror")),
            "https://registry.npmmirror.com/-/binary/git-for-windows/"
        );
        assert_eq!(
            git_download_url_for_mirror(Some("huaweicloud")),
            "https://repo.huaweicloud.com/git-for-windows/"
        );
        assert_eq!(
            git_download_url_for_mirror(Some("github")),
            "https://git-scm.com/downloads"
        );
        assert_eq!(
            git_download_url_for_mirror(Some("https://evil.example")),
            "https://git-scm.com/downloads"
        );
    }

    #[test]
    fn language_store_normalizes_and_rejects_symlink() {
        assert_eq!(LanguageStore::normalize("zh-Hant"), "zh-CN");
        assert_eq!(LanguageStore::normalize("zh"), "zh-CN");
        assert_eq!(LanguageStore::normalize("en-US"), "en");
        assert_eq!(LanguageStore::normalize("fr-FR"), "en");
        assert_eq!(
            LanguageStore::parse_macos_apple_languages("(\n    \"zh-Hans-CN\",\n    \"en-US\"\n)\n"),
            Some("zh-Hans-CN".to_string())
        );
        assert_eq!(
            LanguageStore::normalize(
                &LanguageStore::parse_macos_apple_languages("(\n    \"zh-Hans-CN\"\n)").unwrap()
            ),
            "zh-CN"
        );

        #[cfg(unix)]
        {
            let tmp = std::env::temp_dir().join(format!("modport-lang-test-{}", uuid::Uuid::new_v4()));
            fs::create_dir_all(&tmp).unwrap();
            let target = tmp.join("outside.json");
            fs::write(&target, "{}").unwrap();
            std::os::unix::fs::symlink(&target, tmp.join("ui-settings.json")).unwrap();
            let store = LanguageStore::load(&tmp);
            assert!(store.set("en").is_err());
            let _ = fs::remove_dir_all(&tmp);
        }
    }
}
