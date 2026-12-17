//! Phase 5 desktop pieces: the tray icon and its mini dashboard, the floating companion (HUD),
//! the Alt+Space quick bar, the screen-region capture overlay, launch requests from the
//! Explorer menu, and the panic stop that works even when the main window is busy.
//!
//! Every extra window loads the same UI bundle; the UI picks what to draw from the window label.

use std::io::{Read, Write};
use std::net::TcpStream;
use std::path::PathBuf;
use std::str::FromStr;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::time::Duration;

use serde::Serialize;
use tauri::menu::{CheckMenuItem, Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, Manager, PhysicalPosition, PhysicalSize, Rect, WebviewUrl, WebviewWindow, WebviewWindowBuilder};
use tauri_plugin_global_shortcut::{GlobalShortcutExt, Shortcut, ShortcutState};

use crate::capture::{self, ScreenRect};
use crate::explorer::{self, LaunchRequest};
use crate::{AppState, EngineInfo};

pub const TRAY_TOOLTIP: &str = "Sutra — Local AI Orchestrator";
pub const DEFAULT_HOTKEY: &str = "Alt+Space";
/// Used when another app already owns Alt+Space.
pub const FALLBACK_HOTKEY: &str = "Ctrl+Alt+Space";

pub const HUD: &str = "hud";
pub const QUICKBAR: &str = "quickbar";
pub const TRAY: &str = "tray";
pub const CAPTURE: &str = "capture";

/// Desktop state that lives next to the engine state.
#[derive(Default)]
pub struct DesktopState {
    pub hotkey: Mutex<Option<String>>,
    /// What the hotkey opens: "aurora" (default) or "quickbar".
    pub hotkey_target: Mutex<Option<String>>,
    pub launch: Mutex<Vec<LaunchRequest>>,
    pub hud_item: Mutex<Option<CheckMenuItem<tauri::Wry>>>,
    /// Set once the quick bar or the companion has been placed. After that their position is
    /// the user's: showing them again keeps wherever they were dragged, unless it is off-screen.
    pub quickbar_placed: AtomicBool,
    pub hud_placed: AtomicBool,
}

struct Overlay {
    label: &'static str,
    title: &'static str,
    width: f64,
    height: f64,
    focused: bool,
}

const OVERLAYS: [Overlay; 4] = [
    Overlay { label: HUD, title: "Sutra companion", width: 360.0, height: 128.0, focused: false },
    Overlay { label: crate::aurora::AURORA, title: "Sutra", width: crate::aurora::WIDTH, height: crate::aurora::HEIGHT, focused: false },
    Overlay { label: QUICKBAR, title: "Sutra quick bar", width: 720.0, height: 480.0, focused: true },
    Overlay { label: TRAY, title: "Sutra status", width: 340.0, height: 470.0, focused: true },
];

fn overlay_builder<'a>(app: &'a AppHandle, label: &'a str, title: &str) -> WebviewWindowBuilder<'a, tauri::Wry, AppHandle> {
    WebviewWindowBuilder::new(app, label, WebviewUrl::App("index.html".into()))
        .title(title)
        .decorations(false)
        .transparent(true)
        .shadow(false)
        .always_on_top(true)
        .skip_taskbar(true)
        .resizable(false)
        .visible(false)
        .additional_browser_args(crate::resource_governor::WEBVIEW_ARGS)
}

/// Creates the hidden overlay windows once at startup, so showing them later is instant.
pub fn create_overlays(app: &AppHandle) -> tauri::Result<()> {
    for o in OVERLAYS {
        overlay_builder(app, o.label, o.title).inner_size(o.width, o.height).focused(o.focused).build()?;
    }
    place_hud(app);
    crate::aurora::configure(app);
    Ok(())
}

fn window(app: &AppHandle, label: &str) -> Result<WebviewWindow, String> {
    app.get_webview_window(label).ok_or_else(|| format!("The {label} window is not open"))
}

/// Bottom-right corner of the primary monitor's work area, above the taskbar.
fn place_hud(app: &AppHandle) {
    let (Some(hud), Ok(Some(monitor))) = (app.get_webview_window(HUD), app.primary_monitor()) else { return };
    let scale = monitor.scale_factor();
    let area = monitor.work_area();
    let size = hud.outer_size().unwrap_or(PhysicalSize::new((360.0 * scale) as u32, (128.0 * scale) as u32));
    let margin = (20.0 * scale) as i32;
    let x = area.position.x + area.size.width as i32 - size.width as i32 - margin;
    let y = area.position.y + area.size.height as i32 - size.height as i32 - margin;
    let _ = hud.set_position(PhysicalPosition::new(x, y));
}

/// True when at least a 48 px square of the window's top-left area sits on some monitor's work
/// area, so the user can still see and grab it. A monitor unplugged since the last drag fails this.
fn on_screen(app: &AppHandle, win: &WebviewWindow) -> bool {
    let (Ok(pos), Ok(monitors)) = (win.outer_position(), app.available_monitors()) else { return false };
    let grab = (48.0 * win.scale_factor().unwrap_or(1.0)) as i32;
    monitors.iter().any(|m| {
        let a = m.work_area();
        let (left, top) = (a.position.x, a.position.y);
        let (right, bottom) = (left + a.size.width as i32, top + a.size.height as i32);
        pos.x + grab > left && pos.x < right - grab / 2 && pos.y >= top - grab / 2 && pos.y + grab < bottom
    })
}

/// Brings the main window to the front and keeps it there.
///
/// Windows refuses to give the foreground to a process that is not already in front, and the
/// tray menu (or the tray panel being hidden) hands activation back to the previous app a moment
/// later, which used to bury the window about a second after "Open Sutra". So the tray panel and
/// quick bar are hidden first, and the window is pinned on top briefly while it takes focus.
/// The main window is never hidden on focus loss: only Close ends it, and minimize keeps it.
pub fn show_main(app: &AppHandle) {
    for label in [TRAY, QUICKBAR] {
        if let Some(w) = app.get_webview_window(label) {
            let _ = w.hide();
        }
    }
    let Some(main) = app.get_webview_window("main") else { return };
    let _ = main.unminimize();
    let _ = main.show();
    let _ = main.set_always_on_top(true);
    let _ = main.set_focus();
    let main = main.clone();
    std::thread::spawn(move || {
        std::thread::sleep(Duration::from_millis(250));
        let _ = main.set_focus();
        let _ = main.set_always_on_top(false);
    });
}

/// Puts the quick bar at the top centre of the monitor under the mouse.
fn center_quickbar(app: &AppHandle, bar: &WebviewWindow) {
    let monitor = app
        .cursor_position()
        .ok()
        .and_then(|p| app.monitor_from_point(p.x, p.y).ok().flatten())
        .or_else(|| app.primary_monitor().ok().flatten());
    if let (Some(m), Ok(size)) = (monitor, bar.outer_size()) {
        let area = m.work_area();
        let x = area.position.x + (area.size.width as i32 - size.width as i32) / 2;
        let y = area.position.y + (area.size.height as f64 * 0.18) as i32;
        let _ = bar.set_position(PhysicalPosition::new(x, y));
    }
}

/// Shows the quick bar centred near the top of the monitor under the mouse, or hides it.
pub fn toggle_quickbar(app: &AppHandle) {
    let Some(bar) = app.get_webview_window(QUICKBAR) else { return };
    if bar.is_visible().unwrap_or(false) {
        let _ = bar.hide();
        return;
    }
    show_quickbar(app);
}

pub fn show_quickbar(app: &AppHandle) {
    let Some(bar) = app.get_webview_window(QUICKBAR) else { return };
    let state = app.state::<DesktopState>();
    // Top centre the first time (or when its last spot is off-screen); after that, where the user left it.
    if !state.quickbar_placed.swap(true, Ordering::SeqCst) || !on_screen(app, &bar) {
        center_quickbar(app, &bar);
    }
    let _ = bar.show();
    let _ = bar.set_focus();
    let _ = bar.emit("quickbar://shown", ());
}

/// Double-clicking the quick bar's edge puts it back at the top centre.
#[tauri::command]
pub fn desktop_reset_quickbar_position(app: AppHandle) {
    if let Some(bar) = app.get_webview_window(QUICKBAR) {
        center_quickbar(&app, &bar);
        app.state::<DesktopState>().quickbar_placed.store(true, Ordering::SeqCst);
    }
}

fn toggle_tray_popover(app: &AppHandle, icon: Rect) {
    let Some(pop) = app.get_webview_window(TRAY) else { return };
    if pop.is_visible().unwrap_or(false) {
        let _ = pop.hide();
        return;
    }
    let pos: PhysicalPosition<i32> = icon.position.to_physical(1.0);
    let icon_size: PhysicalSize<u32> = icon.size.to_physical(1.0);
    if let (Ok(Some(m)), Ok(size)) = (app.monitor_from_point(pos.x as f64, pos.y as f64), pop.outer_size()) {
        let area = m.work_area();
        let gap = (8.0 * m.scale_factor()) as i32;
        let (w, h) = (size.width as i32, size.height as i32);
        let left = area.position.x;
        let right = area.position.x + area.size.width as i32;
        let top = area.position.y;
        let bottom = area.position.y + area.size.height as i32;
        let x = (pos.x + icon_size.width as i32 / 2 - w / 2).clamp(left + gap, (right - w - gap).max(left));
        // Taskbar at the top: open below the icon; otherwise above it.
        let y = if pos.y < top { top + gap } else { (pos.y - h - gap).clamp(top + gap, (bottom - h - gap).max(top)) };
        let _ = pop.set_position(PhysicalPosition::new(x, y));
    }
    let _ = pop.show();
    let _ = pop.set_focus();
    let _ = pop.emit("tray://shown", ());
}

pub fn set_hud_visible(app: &AppHandle, visible: bool) {
    if let Some(hud) = app.get_webview_window(HUD) {
        if visible {
            let placed = app.state::<DesktopState>().hud_placed.swap(true, Ordering::SeqCst);
            if !placed || !on_screen(app, &hud) {
                place_hud(app);
            }
            let _ = hud.show();
        } else {
            let _ = hud.hide();
        }
    }
    if let Some(item) = app.state::<DesktopState>().hud_item.lock().expect("desktop state poisoned").as_ref() {
        let _ = item.set_checked(visible);
    }
}

/// The tray icon. Left click opens the mini dashboard; the menu has the essentials.
pub fn create_tray(app: &AppHandle) -> tauri::Result<()> {
    let open = MenuItem::with_id(app, "open", "Open Sutra", true, None::<&str>)?;
    let quick = MenuItem::with_id(app, "quick", "Quick bar", true, None::<&str>)?;
    let hud = CheckMenuItem::with_id(app, "hud", "Floating companion", true, false, None::<&str>)?;
    let panic = MenuItem::with_id(app, "panic", "Panic stop: halt all work", true, None::<&str>)?;
    let quit = MenuItem::with_id(app, "quit", "Quit Sutra", true, None::<&str>)?;
    let sep1 = PredefinedMenuItem::separator(app)?;
    let sep2 = PredefinedMenuItem::separator(app)?;
    let menu = Menu::with_items(app, &[&open, &quick, &hud, &sep1, &panic, &sep2, &quit])?;
    *app.state::<DesktopState>().hud_item.lock().expect("desktop state poisoned") = Some(hud);

    let mut builder = TrayIconBuilder::with_id("sutra")
        .tooltip(TRAY_TOOLTIP)
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| match event.id().as_ref() {
            "open" => show_main(app),
            "quick" => show_quickbar(app),
            "hud" => {
                let visible = app.get_webview_window(HUD).and_then(|w| w.is_visible().ok()).unwrap_or(false);
                set_hud_visible(app, !visible);
                let _ = app.emit("hud://visibility", !visible);
            }
            "panic" => {
                let app = app.clone();
                std::thread::spawn(move || {
                    let outcome = panic_stop_blocking(&app);
                    let _ = app.emit("panic://result", outcome);
                });
            }
            "quit" => app.exit(0),
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click { button: MouseButton::Left, button_state: MouseButtonState::Up, rect, .. } = event {
                toggle_tray_popover(tray.app_handle(), rect);
            } else if let TrayIconEvent::DoubleClick { button: MouseButton::Left, .. } = event {
                show_main(tray.app_handle());
            }
        });
    if let Some(icon) = app.default_window_icon() {
        builder = builder.icon(icon.clone());
    }
    builder.build(app)?;
    Ok(())
}

/// Registers the quick bar hotkey. Falls back to Ctrl+Alt+Space when the default is taken.
pub fn register_hotkey(app: &AppHandle, wanted: &str) -> Result<String, String> {
    let wanted = wanted.trim();
    let wanted = if wanted.is_empty() { DEFAULT_HOTKEY } else { wanted };
    let shortcut = Shortcut::from_str(wanted).map_err(|e| format!("\"{wanted}\" is not a key combination Sutra understands: {e}"))?;
    let shortcuts = app.global_shortcut();
    let state = app.state::<DesktopState>();
    let mut current = state.hotkey.lock().expect("desktop state poisoned");
    if let Some(old) = current.take() {
        if let Ok(old) = Shortcut::from_str(&old) {
            let _ = shortcuts.unregister(old);
        }
    }
    let attempt = |s: Shortcut| {
        shortcuts.on_shortcut(s, |app, _shortcut, event| {
            if event.state == ShortcutState::Pressed {
                let target = app.state::<DesktopState>().hotkey_target.lock().expect("desktop state poisoned").clone();
                if target.as_deref() == Some("quickbar") {
                    toggle_quickbar(app);
                } else {
                    crate::aurora::summon(app, "listening");
                }
            }
        })
    };
    match attempt(shortcut) {
        Ok(()) => {
            *current = Some(wanted.to_string());
            Ok(wanted.to_string())
        }
        Err(first) if wanted.eq_ignore_ascii_case(DEFAULT_HOTKEY) => {
            let fallback = Shortcut::from_str(FALLBACK_HOTKEY).map_err(|e| e.to_string())?;
            attempt(fallback).map_err(|e| format!("Neither {DEFAULT_HOTKEY} nor {FALLBACK_HOTKEY} is free: {first}; {e}"))?;
            *current = Some(FALLBACK_HOTKEY.to_string());
            Ok(FALLBACK_HOTKEY.to_string())
        }
        Err(e) => Err(format!("Another app already uses {wanted}: {e}")),
    }
}

// --- talking to the engine without the UI --------------------------------------------------

fn engine_address(app: &AppHandle) -> Option<(u16, String)> {
    match &*app.state::<AppState>().engine.lock().expect("engine state poisoned") {
        EngineInfo::Ready { port, token, .. } => Some((*port, token.clone())),
        _ => None,
    }
}

/// A minimal HTTP/1.1 POST to the engine on 127.0.0.1. Returns (status, body).
pub fn engine_post(port: u16, token: &str, path: &str) -> Result<(u16, String), String> {
    let mut stream = TcpStream::connect(("127.0.0.1", port)).map_err(|e| format!("The engine is not answering: {e}"))?;
    stream.set_read_timeout(Some(Duration::from_secs(20))).ok();
    stream.set_write_timeout(Some(Duration::from_secs(5))).ok();
    let request = format!(
        "POST {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nX-Sutra-Token: {token}\r\nContent-Type: application/json\r\n\
         Content-Length: 2\r\nConnection: close\r\n\r\n{{}}"
    );
    stream.write_all(request.as_bytes()).map_err(|e| format!("Could not reach the engine: {e}"))?;
    let mut raw = Vec::new();
    stream.read_to_end(&mut raw).map_err(|e| format!("The engine did not answer: {e}"))?;
    parse_response(&raw)
}

fn parse_response(raw: &[u8]) -> Result<(u16, String), String> {
    let text = String::from_utf8_lossy(raw);
    let (head, body) = text.split_once("\r\n\r\n").ok_or("The engine sent a broken answer")?;
    let status = head
        .lines()
        .next()
        .and_then(|line| line.split_whitespace().nth(1))
        .and_then(|code| code.parse::<u16>().ok())
        .ok_or("The engine sent a broken answer")?;
    let chunked = head.lines().any(|l| l.to_ascii_lowercase().starts_with("transfer-encoding:") && l.to_ascii_lowercase().contains("chunked"));
    let body = if chunked { dechunk(body) } else { body.to_string() };
    Ok((status, body))
}

fn dechunk(body: &str) -> String {
    let mut out = String::new();
    let mut rest = body;
    while let Some((size_line, after)) = rest.split_once("\r\n") {
        let Ok(size) = usize::from_str_radix(size_line.trim().split(';').next().unwrap_or("0"), 16) else { break };
        if size == 0 || after.len() < size {
            break;
        }
        out.push_str(&after[..size]);
        rest = after[size..].trim_start_matches("\r\n");
    }
    out
}

#[derive(Clone, Serialize)]
pub struct PanicOutcome {
    ok: bool,
    detail: String,
}

pub fn panic_stop_blocking(app: &AppHandle) -> PanicOutcome {
    let Some((port, token)) = engine_address(app) else {
        return PanicOutcome { ok: false, detail: "The engine is not running, so nothing is working.".into() };
    };
    match engine_post(port, &token, "/api/panic") {
        Ok((200, body)) => PanicOutcome { ok: true, detail: body },
        Ok((status, body)) => PanicOutcome { ok: false, detail: format!("The engine answered {status}: {body}") },
        Err(e) => PanicOutcome { ok: false, detail: e },
    }
}

// --- commands the UI calls ----------------------------------------------------------------

pub(crate) fn data_dir(app: &AppHandle) -> Result<PathBuf, String> {
    match &*app.state::<AppState>().engine.lock().expect("engine state poisoned") {
        EngineInfo::Ready { data_dir, .. } => Ok(PathBuf::from(data_dir)),
        _ => Err("Sutra is still starting".into()),
    }
}

/// The first-run screen's Quit button: closes every window and stops the engine (same as the tray's Quit).
#[tauri::command]
pub fn desktop_quit(app: AppHandle) {
    app.exit(0);
}

#[tauri::command]
pub fn desktop_show_main(app: AppHandle) {
    show_main(&app);
}

#[tauri::command]
pub fn desktop_show_quickbar(app: AppHandle) {
    show_quickbar(&app);
}

#[tauri::command]
pub fn desktop_set_hud_visible(app: AppHandle, visible: bool) {
    set_hud_visible(&app, visible);
}

#[tauri::command]
pub fn desktop_set_hotkey(app: AppHandle, hotkey: String) -> Result<String, String> {
    register_hotkey(&app, &hotkey)
}

/// "aurora" (the HUD listens) or "quickbar" (the typed quick bar).
#[tauri::command]
pub fn desktop_set_hotkey_target(app: AppHandle, target: String) -> Result<String, String> {
    if target != "aurora" && target != "quickbar" {
        return Err("The hotkey opens either aurora or quickbar".into());
    }
    *app.state::<DesktopState>().hotkey_target.lock().expect("desktop state poisoned") = Some(target.clone());
    Ok(target)
}

#[tauri::command]
pub fn desktop_hotkey(app: AppHandle) -> Option<String> {
    app.state::<DesktopState>().hotkey.lock().expect("desktop state poisoned").clone()
}

#[tauri::command]
pub async fn desktop_panic(app: AppHandle) -> PanicOutcome {
    tauri::async_runtime::spawn_blocking(move || panic_stop_blocking(&app))
        .await
        .unwrap_or(PanicOutcome { ok: false, detail: "Panic stop could not run".into() })
}

#[tauri::command]
pub fn desktop_take_launch_requests(app: AppHandle) -> Vec<LaunchRequest> {
    std::mem::take(&mut *app.state::<DesktopState>().launch.lock().expect("desktop state poisoned"))
}

fn exe_path() -> Result<PathBuf, String> {
    std::env::current_exe().map_err(|e| format!("Cannot locate Sutra.exe: {e}"))
}

#[tauri::command]
pub fn desktop_explorer_menu() -> bool {
    exe_path().map(|exe| explorer::enabled(&exe)).unwrap_or(false)
}

#[tauri::command]
pub fn desktop_set_explorer_menu(enabled: bool) -> Result<bool, String> {
    let exe = exe_path()?;
    explorer::set_enabled(&exe, enabled)?;
    Ok(explorer::enabled(&exe))
}

/// Opens the region-capture overlay over the monitor under the mouse.
#[tauri::command]
pub fn desktop_start_capture(app: AppHandle) -> Result<(), String> {
    if let Some(old) = app.get_webview_window(CAPTURE) {
        let _ = old.close();
    }
    let cursor = app.cursor_position().map_err(|e| e.to_string())?;
    let monitor = app
        .monitor_from_point(cursor.x, cursor.y)
        .ok()
        .flatten()
        .or_else(|| app.primary_monitor().ok().flatten())
        .ok_or("No monitor found")?;
    if let Some(bar) = app.get_webview_window(QUICKBAR) {
        let _ = bar.hide();
    }
    let scale = monitor.scale_factor();
    let pos = monitor.position();
    let size = monitor.size();
    let overlay = overlay_builder(&app, CAPTURE, "Sutra capture")
        .position(pos.x as f64 / scale, pos.y as f64 / scale)
        .inner_size(size.width as f64 / scale, size.height as f64 / scale)
        .focused(true)
        .build()
        .map_err(|e| e.to_string())?;
    // Logical placement can be off by a pixel on mixed-DPI setups; pin the physical rect.
    let _ = overlay.set_position(*pos);
    let _ = overlay.set_size(*size);
    let _ = overlay.show();
    let _ = overlay.set_focus();
    Ok(())
}

#[derive(Clone, Serialize)]
pub struct CaptureDone {
    path: String,
}

/// Called by the overlay with the box the user drew, in the overlay's CSS pixels.
#[tauri::command]
pub async fn desktop_capture_region(app: AppHandle, x: f64, y: f64, width: f64, height: f64) -> Result<String, String> {
    let overlay = window(&app, CAPTURE)?;
    let origin = overlay.inner_position().map_err(|e| e.to_string())?;
    let scale = overlay.scale_factor().map_err(|e| e.to_string())?;
    let rect = ScreenRect::from_overlay(origin.x, origin.y, scale, x, y, width, height)
        .ok_or("Draw a bigger box: it needs to be at least a few pixels each way")?;
    let _ = overlay.hide();
    let captures = data_dir(&app)?.join("captures");
    // Give the compositor a moment to remove the overlay before copying the screen.
    let result = tauri::async_runtime::spawn_blocking(move || {
        std::thread::sleep(Duration::from_millis(150));
        capture::capture_to_file(rect, &captures)
    })
    .await
    .map_err(|e| e.to_string())?;
    let _ = overlay.close();
    show_quickbar(&app);
    let path = result?.to_string_lossy().into_owned();
    let _ = app.emit_to(QUICKBAR, "capture://done", CaptureDone { path: path.clone() });
    Ok(path)
}

#[tauri::command]
pub fn desktop_cancel_capture(app: AppHandle) {
    if let Some(overlay) = app.get_webview_window(CAPTURE) {
        let _ = overlay.close();
    }
    show_quickbar(&app);
}

/// Hands launch arguments (first launch or a second instance) to the main window.
pub fn queue_launch(app: &AppHandle, args: Vec<String>) {
    let requests = explorer::parse_args(args);
    if requests.is_empty() {
        return;
    }
    app.state::<DesktopState>().launch.lock().expect("desktop state poisoned").extend(requests);
    let _ = app.emit_to("main", "launch://request", ());
    show_main(app);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_plain_and_chunked_answers() {
        let plain = b"HTTP/1.1 200 OK\r\ncontent-length: 11\r\n\r\n{\"ok\":true}";
        assert_eq!(parse_response(plain).unwrap(), (200, "{\"ok\":true}".to_string()));
        let chunked = b"HTTP/1.1 403 Forbidden\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n";
        assert_eq!(parse_response(chunked).unwrap(), (403, "hello world".to_string()));
        assert!(parse_response(b"garbage").is_err());
    }

    #[test]
    fn posts_to_a_local_server() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = std::thread::spawn(move || {
            let (mut sock, _) = listener.accept().unwrap();
            let mut buf = [0u8; 1024];
            let n = sock.read(&mut buf).unwrap();
            let req = String::from_utf8_lossy(&buf[..n]).into_owned();
            sock.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}").unwrap();
            req
        });
        let (status, body) = engine_post(port, "tok", "/api/panic").unwrap();
        let req = server.join().unwrap();
        assert_eq!((status, body.as_str()), (200, "{}"));
        assert!(req.starts_with("POST /api/panic HTTP/1.1\r\n"));
        assert!(req.contains("X-Sutra-Token: tok\r\n"));
    }
}
