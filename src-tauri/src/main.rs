// Release builds are GUI apps: no console window.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod audio;
mod aurora;
mod capture;
mod desktop;
mod explorer;
mod paths;
mod resource_governor;
mod sidecar;

use std::sync::Mutex;

use serde::Serialize;
use tauri::{AppHandle, Emitter, Manager, RunEvent, WindowEvent};

use desktop::DesktopState;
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
    hardware: resource_governor::HwProfile,
}

#[tauri::command]
fn hw_profile(state: tauri::State<'_, AppState>) -> resource_governor::HwProfile {
    state.hardware.clone()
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
        let hw = resource_governor::to_env(&app.state::<AppState>().hardware);
        let (child, port) = Sidecar::spawn(&dirs.app_dir, &dirs.data_dir, &token, &hw)?;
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
        // Must be registered first: a second launch hands over its arguments and exits.
        .plugin(tauri_plugin_single_instance::init(|app, args, _cwd| {
            desktop::show_main(app);
            desktop::queue_launch(app, args);
        }))
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_global_shortcut::Builder::new().build())
        .manage(AppState {
            engine: Mutex::new(EngineInfo::Starting),
            sidecar: Mutex::new(None),
            hardware: resource_governor::detect(),
        })
        .manage(DesktopState::default())
        .invoke_handler(tauri::generate_handler![
            engine_info,
            hw_profile,
            desktop::desktop_show_main,
            desktop::desktop_quit,
            desktop::desktop_show_quickbar,
            desktop::desktop_set_hud_visible,
            desktop::desktop_set_hotkey,
            desktop::desktop_hotkey,
            desktop::desktop_panic,
            desktop::desktop_take_launch_requests,
            desktop::desktop_explorer_menu,
            desktop::desktop_set_explorer_menu,
            desktop::desktop_start_capture,
            desktop::desktop_capture_region,
            desktop::desktop_cancel_capture,
            desktop::desktop_set_hotkey_target,
            desktop::desktop_reset_quickbar_position,
            aurora::aurora_show,
            aurora::aurora_hide,
            aurora::aurora_resize,
            aurora::aurora_set_interactive,
            aurora::aurora_chime,
            aurora::aurora_play_reply,
            aurora::aurora_stop_audio,
            aurora::aurora_paste,
            aurora::aurora_press,
        ])
        .setup(|app| {
            let handle = app.handle().clone();
            desktop::create_overlays(&handle)?;
            desktop::create_tray(&handle)?;
            // The UI re-registers the user's chosen hotkey once settings load.
            if let Err(e) = desktop::register_hotkey(&handle, desktop::DEFAULT_HOTKEY) {
                eprintln!("Quick bar hotkey: {e}");
            }
            desktop::queue_launch(&handle, std::env::args().collect());

            let engine_handle = handle.clone();
            std::thread::spawn(move || {
                let info = start_engine(&engine_handle);
                *engine_handle.state::<AppState>().engine.lock().expect("engine state poisoned") = info.clone();
                let _ = engine_handle.emit("engine://status", info);
            });
            Ok(())
        })
        .on_window_event(|window, event| {
            // The overlays are hidden, never closed, so closing the main window must end the app.
            if window.label() == "main" {
                match event {
                    WindowEvent::CloseRequested { .. } => window.app_handle().exit(0),
                    // Losing focus never hides the main window: the user closes or minimizes it.
                    WindowEvent::Focused(_) => {}
                    // Minimized: give the shell's idle pages back to Windows.
                    WindowEvent::Resized(_) if window.is_minimized().unwrap_or(false) => {
                        resource_governor::trim_working_set()
                    }
                    _ => {}
                }
            }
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
