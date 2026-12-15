use chrono::Utc;
use futures_util::StreamExt;
use regex::Regex;
use reqwest::Client;
use serde::{Deserialize, Serialize};
use std::cmp::Ordering;
use std::sync::{Mutex, OnceLock};
use std::time::Duration;
use tauri::{AppHandle, State};
use tauri_plugin_opener::OpenerExt;

pub const RELEASE_ENDPOINT: &str = "https://api.github.com/repos/FlightDan/ModPort/releases/latest";
pub const MAX_RESPONSE_BYTES: usize = 1024 * 1024;
const CHECK_TIMEOUT_SECS: u64 = 10;

static SEMVER_RE: OnceLock<Regex> = OnceLock::new();

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StableVersion {
    pub version: String,
    pub parts: [u64; 3],
}

pub fn parse_stable_version(value: &str) -> Option<StableVersion> {
    if value.len() > 128 {
        return None;
    }
    let re = SEMVER_RE.get_or_init(|| {
        Regex::new(r"^v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$")
            .expect("valid semver regex")
    });
    let caps = re.captures(value)?;
    let major = caps.get(1)?.as_str().parse::<u64>().ok()?;
    let minor = caps.get(2)?.as_str().parse::<u64>().ok()?;
    let patch = caps.get(3)?.as_str().parse::<u64>().ok()?;
    Some(StableVersion {
        version: format!("{major}.{minor}.{patch}"),
        parts: [major, minor, patch],
    })
}

pub fn compare_stable_versions(left: &str, right: &str) -> Result<Ordering, String> {
    let a = parse_stable_version(left).ok_or_else(|| "invalid_version".to_string())?;
    let b = parse_stable_version(right).ok_or_else(|| "invalid_version".to_string())?;
    Ok(a.parts.cmp(&b.parts))
}

pub fn validated_release_url(value: &str, tag: &str) -> Option<String> {
    parse_stable_version(tag)?;
    let expected = format!("https://github.com/FlightDan/ModPort/releases/tag/{tag}");
    if value == expected {
        Some(expected)
    } else {
        None
    }
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct UpdateStatus {
    pub status: String,
    pub current_version: String,
    pub latest_version: Option<String>,
    pub release_url: Option<String>,
    pub checked_at: Option<String>,
    pub error_code: Option<String>,
}

#[derive(Debug, Deserialize)]
struct GitHubRelease {
    tag_name: Option<String>,
    html_url: Option<String>,
    draft: Option<bool>,
    prerelease: Option<bool>,
}

pub struct UpdateChecker {
    state: Mutex<UpdateStatus>,
}

impl UpdateChecker {
    pub fn new(current_version: &str) -> Self {
        Self {
            state: Mutex::new(UpdateStatus {
                status: "idle".to_string(),
                current_version: current_version.to_string(),
                latest_version: None,
                release_url: None,
                checked_at: None,
                error_code: None,
            }),
        }
    }

    pub fn get_status(&self) -> UpdateStatus {
        self.state.lock().unwrap_or_else(|e| e.into_inner()).clone()
    }

    pub fn get_download_url(&self) -> Option<String> {
        let st = self.get_status();
        if st.status == "available" {
            st.release_url
        } else {
            None
        }
    }

    pub async fn check(&self) -> UpdateStatus {
        let current_version = {
            let mut guard = self.state.lock().unwrap_or_else(|e| e.into_inner());
            guard.status = "checking".to_string();
            guard.error_code = None;
            guard.current_version.clone()
        };

        let result = Self::fetch_and_evaluate(&current_version).await;
        let now = Utc::now().to_rfc3339();
        let mut guard = self.state.lock().unwrap_or_else(|e| e.into_inner());
        match result {
            Ok((is_newer, latest, release_url)) => {
                guard.status = if is_newer { "available" } else { "current" }.to_string();
                guard.latest_version = Some(latest);
                guard.release_url = Some(release_url);
                guard.checked_at = Some(now);
                guard.error_code = None;
            }
            Err(code) => {
                guard.status = "error".to_string();
                guard.latest_version = None;
                guard.release_url = None;
                guard.checked_at = Some(now);
                guard.error_code = Some(code);
            }
        }
        guard.clone()
    }

    async fn fetch_and_evaluate(current_version: &str) -> Result<(bool, String, String), String> {
        parse_stable_version(current_version).ok_or_else(|| "invalid_version".to_string())?;
        let client = Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .timeout(Duration::from_secs(CHECK_TIMEOUT_SECS))
            .build()
            .map_err(|_| "offline".to_string())?;

        let resp = client
            .get(RELEASE_ENDPOINT)
            .header("Accept", "application/vnd.github+json")
            .header("X-GitHub-Api-Version", "2022-11-28")
            .header("User-Agent", "ModPort-Desktop-Update-Check")
            .send()
            .await
            .map_err(|e| if e.is_timeout() { "timeout" } else { "offline" }.to_string())?;

        let status = resp.status().as_u16();
        if status != 200 {
            let code = match status {
                404 => "no_releases",
                403 | 429 => "rate_limited",
                _ => "http_error",
            };
            return Err(code.to_string());
        }

        let mut bytes = Vec::new();
        let mut stream = resp.bytes_stream();
        while let Some(chunk) = stream.next().await {
            let chunk = chunk.map_err(|_| "offline".to_string())?;
            if bytes.len() + chunk.len() > MAX_RESPONSE_BYTES {
                return Err("response_too_large".to_string());
            }
            bytes.extend_from_slice(&chunk);
        }

        let release: GitHubRelease =
            serde_json::from_slice(&bytes).map_err(|_| "invalid_release".to_string())?;
        let tag = release.tag_name.as_deref().ok_or_else(|| "invalid_release".to_string())?;
        let html = release.html_url.as_deref().ok_or_else(|| "invalid_release".to_string())?;
        let latest = parse_stable_version(tag).ok_or_else(|| "invalid_release".to_string())?;
        let release_url =
            validated_release_url(html, tag).ok_or_else(|| "invalid_release".to_string())?;
        if release.draft != Some(false) || release.prerelease != Some(false) {
            return Err("invalid_release".to_string());
        }
        let newer = compare_stable_versions(&latest.version, current_version)? == Ordering::Greater;
        Ok((newer, latest.version, release_url))
    }
}

#[tauri::command]
pub fn modport_get_update_status(checker: State<'_, UpdateChecker>) -> UpdateStatus {
    checker.get_status()
}

#[tauri::command]
pub async fn modport_check_for_updates(checker: State<'_, UpdateChecker>) -> Result<UpdateStatus, String> {
    Ok(checker.check().await)
}

#[tauri::command]
pub fn modport_open_update_download(
    app: AppHandle,
    checker: State<'_, UpdateChecker>,
) -> Result<serde_json::Value, String> {
    let Some(url) = checker.get_download_url() else {
        return Ok(serde_json::json!({ "opened": false }));
    };
    app.opener()
        .open_url(url, None::<&str>)
        .map_err(|e| format!("Could not open release page: {e}"))?;
    Ok(serde_json::json!({ "opened": true }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn semver_parsing_and_release_url_validation() {
        assert_eq!(compare_stable_versions("2.1.0", "2.0.0").unwrap(), Ordering::Greater);
        assert_eq!(compare_stable_versions("v2.0.0+build.1", "2.0.0").unwrap(), Ordering::Equal);
        assert!(parse_stable_version("2.0.0-rc.1").is_none());
        assert!(parse_stable_version("02.0.0").is_none());

        assert_eq!(
            validated_release_url("https://github.com/FlightDan/ModPort/releases/tag/v2.1.0", "v2.1.0"),
            Some("https://github.com/FlightDan/ModPort/releases/tag/v2.1.0".to_string())
        );
        assert!(
            validated_release_url("https://evil.example/FlightDan/ModPort/releases/tag/v2.1.0", "v2.1.0").is_none()
        );
        assert!(
            validated_release_url("https://github.com/FlightDan/ModPort/releases/tag/v2.1.0?x=1", "v2.1.0").is_none()
        );
    }
}
