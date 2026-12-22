//! Private local build only. Never forward journal rows to a WebView or provider.
use serde_json::{Value, json};
use std::{fs::OpenOptions, io::Write, path::Path, sync::Mutex, time::SystemTime};

pub const ROOT: Option<&str> = option_env!("STARDIVE_PRIVATE_LOG_DIR");
static SERIAL: Mutex<()> = Mutex::new(());

pub fn now() -> u64 {
    SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64
}

fn valid(id: &str) -> bool {
    id.len() == 50
        && id.as_bytes()[..13].iter().all(u8::is_ascii_digit)
        && id.as_bytes()[13] == b'-'
        && id[14..].bytes().all(|b| b.is_ascii_hexdigit() || b == b'-')
}

pub fn append(id: &str, mut row: Value) -> bool {
    let Some(root) = ROOT else { return false };
    if !valid(id) || !row.is_object() {
        return false;
    }
    let ts = row["unix_ms"].as_u64().unwrap_or_else(now);
    row["unix_ms"] = json!(ts);
    row["elapsed_ms"] = json!(ts.saturating_sub(id[..13].parse().unwrap_or(ts)));
    row["session"] = json!(id);
    let Ok(mut line) = serde_json::to_vec(&row) else {
        return false;
    };
    line.push(b'\n');
    let Ok(_guard) = SERIAL.lock() else { return false };
    // The private directory is provisioned outside the package with user-only permissions.
    OpenOptions::new()
        .create(true)
        .append(true)
        .open(Path::new(root).join(format!("{id}.jsonl")))
        .and_then(|mut file| file.write_all(&line))
        .is_ok()
}

#[tauri::command]
pub fn journal_ui(window: tauri::WebviewWindow, id: String, stage: String, timestamp: u64, seq: u32) -> bool {
    if window.label() != "island"
        || !matches!(
            stage.as_str(),
            "recording_start"
                | "recording_stop"
                | "session_start"
                | "submitted"
                | "preview_visible"
                | "transcript_visible"
                | "answer_visible"
                | "failure_visible"
                | "action_visible"
        )
    {
        return false;
    }
    if stage.ends_with("_visible") && (!window.is_visible().unwrap_or(false) || window.is_minimized().unwrap_or(true)) {
        return false;
    }
    append(&id, json!({"event":stage,"unix_ms":timestamp,"seq":seq}))
}

#[cfg(test)]
mod tests {
    #[test]
    fn only_session_ids() {
        assert!(super::valid("1797924097074-00112233-4455-6677-8899-aabbccddeeff"));
        assert!(!super::valid("1797924097074-../12233-4455-6677-8899-aabbccddeeff"));
        assert!(!super::valid("bad"));
    }
}
