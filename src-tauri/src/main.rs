// Release builds are GUI apps: no console window.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod paths;
mod sidecar;

use std::sync::Mutex;

use serde::Serialize;
use tauri::{AppHandle, Emitter, Manager, RunEvent};

use sidecar::Sidecar;

/// What the UI needs to reach the engine. The token is generated fresh on every launch.
#[derive(Clone, Serialize)]
#[serde(tag = "status", rename_all = "lowercase")]
enum EngineInfo {
    Starting,
    Ready { port: u16, token: String, data_dir: String, warnings: Vec<String> },
    Failed { error: String },
}

struct AppState {
    engine: Mutex<EngineInfo>,
    sidecar: Mutex<Option<Sidecar>>,
}

#[tauri::command]
fn engine_info(state: tauri::State<'_, AppState>) -> EngineInfo {
    state.engine.lock().expect("engine state poisoned").clone()
}

fn session_token() -> Result<String, String> {
    let mut bytes = [0u8; 32];
    getrandom::getrandom(&mut bytes).map_err(|e| format!("No secure randomness available: {e}"))?;
    Ok(bytes.iter().map(|b| format!("{b:02x}")).collect())
}

fn start_engine(app: &AppHandle) -> EngineInfo {
    let launch = || -> Result<EngineInfo, String> {
        let dirs = paths::resolve()?;
        let token = session_token()?;
        let (child, port) = Sidecar::spawn(&dirs.app_dir, &dirs.data_dir, &token)?;
        *app.state::<AppState>().sidecar.lock().expect("sidecar state poisoned") = Some(child);
        Ok(EngineInfo::Ready {
            port,
            token,
            data_dir: dirs.data_dir.to_string_lossy().into_owned(),
            warnings: dirs.warnings,
        })
    };
    launch().unwrap_or_else(|error| EngineInfo::Failed { error })
}

fn main() {
    tauri::Builder::default()
        // Must be registered first: a second launch focuses the running window and exits.
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.unminimize();
                let _ = window.show();
                let _ = window.set_focus();
            }
        }))
        .plugin(tauri_plugin_dialog::init())
        .manage(AppState { engine: Mutex::new(EngineInfo::Starting), sidecar: Mutex::new(None) })
        .invoke_handler(tauri::generate_handler![engine_info])
        .setup(|app| {
            let handle = app.handle().clone();
            std::thread::spawn(move || {
                let info = start_engine(&handle);
                *handle.state::<AppState>().engine.lock().expect("engine state poisoned") = info.clone();
                let _ = handle.emit("engine://status", info);
            });
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("failed to build Sutra")
        .run(|app, event| {
            if let RunEvent::Exit = event {
                if let Some(mut engine) = app.state::<AppState>().sidecar.lock().expect("sidecar state poisoned").take() {
                    engine.shutdown();
                }
            }
        });
}
