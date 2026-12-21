use crate::python_sidecar::PythonSidecar;
use futures_util::StreamExt;
use regex::Regex;
use reqwest::Client;
use serde::Serialize;
use serde_json::Value;
use std::sync::{Arc, OnceLock};
use std::time::Duration;
use tauri::{AppHandle, Emitter, State};

const MAX_BODY_DEFAULT: usize = 65_536;
const MAX_BODY_WIKI: usize = 2 * 1024 * 1024;
const MAX_BODY_CHAT: usize = 20 * 1024 * 1024;
const MAX_RESPONSE_BYTES: usize = 4 * 1024 * 1024;
const MAX_RESPONSE_CHAT_ATTACHMENT: usize = 8 * 1024 * 1024;

static GET_ALLOWLIST: OnceLock<Regex> = OnceLock::new();
static POST_ALLOWLIST: OnceLock<Regex> = OnceLock::new();
static RUN_ID_RE: OnceLock<Regex> = OnceLock::new();

fn get_allowlist() -> &'static Regex {
    GET_ALLOWLIST.get_or_init(|| {
        Regex::new(
            r"^/api/(bootstrap|runs|setup/(?:java|git)|model-settings|budget-settings|usage-summary|remote-monitor|runs/[A-Za-z0-9_-]{1,96}(?:/(?:artifact/[A-Za-z0-9_.-]{1,120}|invocations/[A-Za-z0-9_.-]{1,200}|chat-attachments/[a-f0-9]{32}))?|github/(status|login)|wiki/(?:distill(?:/[a-f0-9-]{8,64})?|contributions(?:/[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})?))$",
        )
        .expect("valid GET regex")
    })
}

fn post_allowlist() -> &'static Regex {
    POST_ALLOWLIST.get_or_init(|| {
        Regex::new(
            r"^/api/(repository|runs|setup(?:/(?:java|git)/(?:start|cancel|clear-custom)|/instances/clear-custom)?|model-settings(?:/probe)?|budget-settings|billing-settings(?:/fetch-prices)?|preferences|remote-monitor|cache/prune|runs/[A-Za-z0-9_-]{1,96}/(chat|cancel|rework)|github/login(?:/cancel)?|wiki/(distill|export|update|contributions/[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}(?:/submit(?:-json)?)?))$",
        )
        .expect("valid POST regex")
    })
}

pub fn is_valid_run_id(run_id: &str) -> bool {
    let re = RUN_ID_RE.get_or_init(|| Regex::new(r"^[A-Za-z0-9_-]{1,96}$").expect("valid run id regex"));
    re.is_match(run_id)
}

pub fn is_allowed_renderer_route(method: &str, path: &str) -> bool {
    if path.contains('?')
        || path.contains('#')
        || path.contains('%')
        || path.contains("..")
        || path.contains('\\')
        || path.bytes().any(|b| b < 32 || b == 127)
    {
        return false;
    }
    // Host-only endpoints are strictly excluded from renderer allowlist.
    if path == "/api/local-source"
        || path == "/api/local-java"
        || path == "/api/local-git"
        || path == "/api/local-instances"
    {
        return false;
    }
    match method {
        "GET" => get_allowlist().is_match(path),
        "POST" => post_allowlist().is_match(path),
        _ => false,
    }
}

#[cfg(test)]
pub fn loopback_client() -> Result<Client, String> {
    loopback_client_for_timeout(Duration::from_secs(120))
}

fn loopback_client_for_timeout(timeout: Duration) -> Result<Client, String> {
    Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(timeout)
        .build()
        .map_err(|e| format!("Failed to initialize HTTP client: {e}"))
}

pub fn format_sidecar_request_error(err: &reqwest::Error, language: &str) -> String {
    let is_zh = language.trim().to_ascii_lowercase().starts_with("zh");
    if err.is_timeout() {
        if is_zh {
            "本地服务请求超时（后台任务可能仍在执行，可在左侧项目列表查看状态）".to_string()
        } else {
            "Local service request timed out (background task may still be running; check project status in the sidebar)".to_string()
        }
    } else if err.is_connect() {
        if is_zh {
            "无法连接本地后台服务，请确认服务仍在运行并刷新重试".to_string()
        } else {
            "Unable to connect to local background service; verify service status and retry".to_string()
        }
    } else if is_zh {
        format!("本地服务请求异常：{err}")
    } else {
        format!("Local service request failed: {err}")
    }
}

pub async fn forward_to_sidecar(
    sidecar: &PythonSidecar,
    method: &str,
    path: &str,
    body: Option<Value>,
    language: &str,
    allow_host_local_source: bool,
) -> Result<Value, String> {
    let is_host_local = allow_host_local_source
        && method == "POST"
        && (path == "/api/local-source"
            || path == "/api/local-java"
            || path == "/api/local-git"
            || path == "/api/local-instances");
    if !is_host_local && !is_allowed_renderer_route(method, path) {
        return Err("Unsupported application request".to_string());
    }

    let _guard = sidecar.acquire_in_flight()?;
    let port = sidecar.port()?;
    let url = format!("http://127.0.0.1:{port}{path}");
    let timeout = if path == "/api/setup" {
        Duration::from_secs(600)
    } else {
        Duration::from_secs(120)
    };
    let client = loopback_client_for_timeout(timeout)?;

    let mut req = match method {
        "GET" => client.get(&url),
        "POST" => client.post(&url),
        _ => return Err("Unsupported HTTP method".to_string()),
    };

    req = req
        .header("Authorization", format!("Bearer {}", sidecar.token()))
        .header("Accept-Language", language);

    if method == "POST" {
        let encoded = serde_json::to_vec(&body.unwrap_or_else(|| serde_json::json!({})))
            .map_err(|e| format!("Failed to serialize request body: {e}"))?;
        let limit = if path.starts_with("/api/runs/") && path.ends_with("/chat") {
            MAX_BODY_CHAT
        } else if path.starts_with("/api/wiki/contributions/") {
            MAX_BODY_WIKI
        } else {
            MAX_BODY_DEFAULT
        };
        if encoded.len() > limit {
            return Err("Request body exceeds size limit".to_string());
        }
        req = req
            .header("Content-Type", "application/json")
            .body(encoded);
    }

    let resp = req
        .send()
        .await
        .map_err(|e| format_sidecar_request_error(&e, language))?;
    let status = resp.status();

    let max_resp = if path.contains("/chat-attachments/") {
        MAX_RESPONSE_CHAT_ATTACHMENT
    } else {
        MAX_RESPONSE_BYTES
    };
    let mut bytes = Vec::new();
    let mut stream = resp.bytes_stream();
    while let Some(chunk) = stream.next().await {
        let chunk = chunk.map_err(|e| format!("Failed reading response stream: {e}"))?;
        if bytes.len() + chunk.len() > max_resp {
            return Err("Application response exceeds its limit".to_string());
        }
        bytes.extend_from_slice(&chunk);
    }

    let parsed: Value = serde_json::from_slice(&bytes)
        .map_err(|_| format!("The service returned an unreadable response ({})", status.as_u16()))?;

    if status.is_client_error() || status.is_server_error() {
        let message = parsed
            .get("error")
            .and_then(|v| v.as_str())
            .map(|s| s.to_string())
            .unwrap_or_else(|| format!("Request failed ({})", status.as_u16()));
        return Err(message);
    }
    Ok(parsed)
}

#[tauri::command]
pub async fn modport_request(
    sidecar: State<'_, Arc<PythonSidecar>>,
    method: String,
    path: String,
    body: Option<Value>,
    language: Option<String>,
) -> Result<Value, String> {
    let lang = language.unwrap_or_else(|| "zh-CN".to_string());
    forward_to_sidecar(&sidecar, &method, &path, body, &lang, false).await
}

#[derive(Debug, Clone, Serialize)]
struct SseEventPayload {
    subscription_id: String,
    event: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    data: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    status: Option<String>,
}

#[tauri::command]
pub async fn modport_subscribe_sse(
    app: AppHandle,
    sidecar: State<'_, Arc<PythonSidecar>>,
    run_id: String,
    language: Option<String>,
) -> Result<String, String> {
    if !is_valid_run_id(&run_id) {
        return Err("Invalid run identifier".to_string());
    }
    let port = sidecar.port()?;
    let token = sidecar.token().to_string();
    let lang = language.unwrap_or_else(|| "zh-CN".to_string());
    let sub_id = uuid::Uuid::new_v4().to_string();
    let sub_id_for_task = sub_id.clone();

    let handle = tokio::spawn(async move {
        let url = format!("http://127.0.0.1:{port}/api/runs/{run_id}/events");
        let client = match Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .build()
        {
            Ok(c) => c,
            Err(_) => return,
        };

        loop {
            let response = client
                .get(&url)
                .header("Authorization", format!("Bearer {token}"))
                .header("Accept-Language", &lang)
                .header("Accept", "text/event-stream")
                .send()
                .await;

            match response {
                Ok(resp) if resp.status().is_success() => {
                    let _ = app.emit(
                        "modport:sse",
                        SseEventPayload {
                            subscription_id: sub_id_for_task.clone(),
                            event: "status".to_string(),
                            data: None,
                            status: Some("connected".to_string()),
                        },
                    );
                    let mut stream = resp.bytes_stream();
                    let mut byte_buf: Vec<u8> = Vec::new();
                    let mut current_event = String::from("message");
                    let mut current_data = String::new();

                    while let Some(item) = stream.next().await {
                        let Ok(chunk) = item else { break };
                        byte_buf.extend_from_slice(&chunk);
                        while let Some(newline_pos) = byte_buf.iter().position(|&b| b == b'\n') {
                            let mut raw_line = byte_buf.drain(..=newline_pos).collect::<Vec<u8>>();
                            while matches!(raw_line.last(), Some(b'\n' | b'\r')) {
                                raw_line.pop();
                            }
                            let line = String::from_utf8_lossy(&raw_line);

                            if line.is_empty() {
                                if !current_data.is_empty() {
                                    if let Ok(parsed) = serde_json::from_str::<Value>(&current_data) {
                                        let _ = app.emit(
                                            "modport:sse",
                                            SseEventPayload {
                                                subscription_id: sub_id_for_task.clone(),
                                                event: current_event.clone(),
                                                data: Some(parsed),
                                                status: None,
                                            },
                                        );
                                    }
                                    current_data.clear();
                                }
                                current_event = String::from("message");
                            } else if line.starts_with(':') {
                                // SSE keepalive comment
                            } else if let Some(ev) = line.strip_prefix("event:") {
                                current_event = ev.trim().to_string();
                            } else if let Some(dat) = line.strip_prefix("data:") {
                                if !current_data.is_empty() {
                                    current_data.push('\n');
                                }
                                current_data.push_str(dat.trim_start());
                            }
                        }
                    }
                }
                _ => {}
            }

            let _ = app.emit(
                "modport:sse",
                SseEventPayload {
                    subscription_id: sub_id_for_task.clone(),
                    event: "status".to_string(),
                    data: None,
                    status: Some("reconnecting".to_string()),
                },
            );
            tokio::time::sleep(Duration::from_secs(2)).await;
        }
    });

    sidecar.register_sse_task(sub_id.clone(), handle.abort_handle());
    Ok(sub_id)
}

#[tauri::command]
pub async fn modport_unsubscribe_sse(
    sidecar: State<'_, Arc<PythonSidecar>>,
    subscription_id: String,
) -> Result<bool, String> {
    Ok(sidecar.abort_sse_task(&subscription_id))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn route_allowlist_permits_valid_desktop_routes_and_blocks_traversal_and_host_only() {
        assert!(is_allowed_renderer_route("GET", "/api/bootstrap"));
        assert!(is_allowed_renderer_route("GET", "/api/runs"));
        let detail = "/api/runs/desktop-0123456789abcdef0123456789abcdef/invocations/supervisor-1234";
        assert!(is_allowed_renderer_route("GET", detail));
        assert!(!is_allowed_renderer_route("POST", detail));
        assert!(!is_allowed_renderer_route("GET", &format!("{detail}/../other")));
        assert!(is_allowed_renderer_route("GET", "/api/runs/desktop-0123456789abcdef0123456789abcdef"));
        assert!(is_allowed_renderer_route(
            "GET",
            "/api/runs/desktop-0123456789abcdef0123456789abcdef/artifact/manifest-alignment-report.json"
        ));
        assert!(is_allowed_renderer_route(
            "GET",
            "/api/runs/desktop-0123456789abcdef0123456789abcdef/chat-attachments/0123456789abcdef0123456789abcdef"
        ));
        assert!(!is_allowed_renderer_route(
            "GET",
            "/api/runs/desktop-0123456789abcdef0123456789abcdef/chat-attachments/not-hex.png"
        ));
        assert!(is_allowed_renderer_route("GET", "/api/setup/java"));
        assert!(is_allowed_renderer_route("GET", "/api/setup/git"));
        assert!(is_allowed_renderer_route("POST", "/api/setup"));
        assert!(is_allowed_renderer_route("POST", "/api/setup/java/start"));
        assert!(is_allowed_renderer_route("POST", "/api/setup/java/cancel"));
        assert!(is_allowed_renderer_route("POST", "/api/setup/java/clear-custom"));
        assert!(is_allowed_renderer_route("POST", "/api/setup/git/start"));
        assert!(is_allowed_renderer_route("POST", "/api/setup/git/cancel"));
        assert!(is_allowed_renderer_route("POST", "/api/setup/git/clear-custom"));
        assert!(is_allowed_renderer_route("POST", "/api/setup/instances/clear-custom"));
        assert!(is_allowed_renderer_route("POST", "/api/runs"));
        assert!(is_allowed_renderer_route("POST", "/api/model-settings/probe"));
        assert!(is_allowed_renderer_route("POST", "/api/billing-settings/fetch-prices"));
        assert!(is_allowed_renderer_route("POST", "/api/runs/desktop-0123456789abcdef0123456789abcdef/rework"));
        assert!(is_allowed_renderer_route("POST", "/api/runs/desktop-0123456789abcdef0123456789abcdef/cancel"));
        assert!(is_allowed_renderer_route("GET", "/api/wiki/distill"));
        assert!(is_allowed_renderer_route("GET", "/api/wiki/distill/0123456789abcdef0123456789abcdef"));
        assert!(is_allowed_renderer_route("POST", "/api/wiki/distill"));
        assert!(is_allowed_renderer_route(
            "POST",
            "/api/wiki/contributions/01234567-89ab-cdef-0123-456789abcdef/submit-json"
        ));

        // Host-only local path endpoints MUST be blocked from renderer proxy
        assert!(!is_allowed_renderer_route("POST", "/api/local-source"));
        assert!(!is_allowed_renderer_route("POST", "/api/local-java"));
        assert!(!is_allowed_renderer_route("POST", "/api/local-git"));
        assert!(!is_allowed_renderer_route("POST", "/api/local-instances"));
        // Query strings, fragments, percent encoding, traversal, and other HTTP methods MUST be blocked
        assert!(!is_allowed_renderer_route("GET", "/api/bootstrap?foo=1"));
        assert!(!is_allowed_renderer_route("GET", "/api/bootstrap#hash"));
        assert!(!is_allowed_renderer_route("GET", "/api/runs/..%2fetc"));
        assert!(!is_allowed_renderer_route("GET", "/api/runs/../model-settings"));
        assert!(!is_allowed_renderer_route("DELETE", "/api/runs"));
        assert!(!is_allowed_renderer_route("GET", "/api/runs/demo/cancel"));
    }

    #[tokio::test]
    async fn format_sidecar_error_distinguishes_connect_and_timeout_by_locale() {
        // Trigger a real timeout against a local non-responding TCP listener
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.expect("bind");
        let addr = listener.local_addr().expect("addr");
        let slow_client = loopback_client_for_timeout(Duration::from_millis(60)).expect("client");
        let timeout_err = slow_client
            .get(format!("http://{addr}/api/runs"))
            .send()
            .await
            .expect_err("must timeout");
        assert!(timeout_err.is_timeout());
        assert!(format_sidecar_request_error(&timeout_err, "zh-CN").contains("本地服务请求超时"));
        assert!(format_sidecar_request_error(&timeout_err, "en").contains("timed out"));

        // Drop listener and trigger a connect failure
        drop(listener);
        let conn_err = slow_client
            .get(format!("http://{addr}/api/runs"))
            .send()
            .await
            .expect_err("must fail connect");
        if conn_err.is_connect() {
            assert!(format_sidecar_request_error(&conn_err, "zh-CN").contains("无法连接本地后台服务"));
            assert!(format_sidecar_request_error(&conn_err, "en").contains("Unable to connect"));
        }
    }
}
