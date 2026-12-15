//! The Aurora HUD: a frameless, transparent, always-on-top pill at the top centre of the screen.
//!
//! * 440 x 58 logical pixels at rest; it grows downward for chips, the inline input, the
//!   Send / Cancel pill, the summary card and the report drawer (`aurora_resize`).
//! * WS_EX_NOACTIVATE + WS_EX_TOOLWINDOW: showing or clicking it never steals focus from the app
//!   the user is typing in. When the inline input needs the keyboard, the UI asks for
//!   `aurora_set_interactive(true)` and gets focus for that moment only.
//! * Alt+Space summons it (Settings > Voice & Controls can send the hotkey to the quick bar instead).
//! * Native audio (chimes, voice replies with ducking, barge-in) lives in audio.rs.
//! * After the user confirms a dictated message, `aurora_paste` and `aurora_press` type into the
//!   app in front (WhatsApp). Only text the user dictated and saw, and only Enter or Esc.

use std::path::PathBuf;

use tauri::{AppHandle, Emitter, Manager, PhysicalPosition, PhysicalSize, WebviewWindow};

use crate::audio;

pub const AURORA: &str = "aurora";
pub const WIDTH: f64 = 440.0;
pub const HEIGHT: f64 = 58.0;
const MAX_HEIGHT: f64 = 620.0;
const TOP_MARGIN: f64 = 14.0;
const MAX_PASTE_CHARS: usize = 4000;

fn window(app: &AppHandle) -> Result<WebviewWindow, String> {
    app.get_webview_window(AURORA).ok_or_else(|| "The Aurora HUD is not open".to_string())
}

/// Top centre of the monitor under the mouse (where the user is looking), below its work-area top.
pub fn place(app: &AppHandle) {
    let Ok(win) = window(app) else { return };
    let monitor = app
        .cursor_position()
        .ok()
        .and_then(|p| app.monitor_from_point(p.x, p.y).ok().flatten())
        .or_else(|| app.primary_monitor().ok().flatten());
    let (Some(m), Ok(size)) = (monitor, win.outer_size()) else { return };
    let area = m.work_area();
    let x = area.position.x + (area.size.width as i32 - size.width as i32) / 2;
    let y = area.position.y + (TOP_MARGIN * m.scale_factor()) as i32;
    let _ = win.set_position(PhysicalPosition::new(x, y));
}

/// Called once after the window is built: no activation, no taskbar or Alt+Tab entry.
pub fn configure(app: &AppHandle) {
    if let Ok(win) = window(app) {
        platform::set_no_activate(&win, true);
    }
    place(app);
}

/// Shows the pill without taking focus and tells it which state to open in.
pub fn summon(app: &AppHandle, state: &str) {
    let Ok(win) = window(app) else { return };
    place(app);
    platform::show_no_activate(&win);
    let _ = win.emit("aurora://summon", state.to_string());
}

#[tauri::command]
pub fn aurora_show(app: AppHandle, state: Option<String>) {
    summon(&app, state.as_deref().unwrap_or("listening"));
}

#[tauri::command]
pub fn aurora_hide(app: AppHandle) {
    if let Ok(win) = window(&app) {
        platform::set_no_activate(&win, true);
        let _ = win.hide();
        let _ = win.set_size(tauri::LogicalSize::new(WIDTH, HEIGHT));
    }
    audio::stop();
}

/// Grows or shrinks the pill, keeping it centred at the top.
#[tauri::command]
pub fn aurora_resize(app: AppHandle, width: f64, height: f64) -> Result<(), String> {
    let win = window(&app)?;
    let w = width.clamp(WIDTH, 560.0);
    let h = height.clamp(HEIGHT, MAX_HEIGHT);
    let scale = win.scale_factor().unwrap_or(1.0);
    let old = win.outer_size().unwrap_or(PhysicalSize::new((WIDTH * scale) as u32, (HEIGHT * scale) as u32));
    let pos = win.outer_position().unwrap_or(PhysicalPosition::new(0, 0));
    let new_w = (w * scale) as i32;
    win.set_size(tauri::LogicalSize::new(w, h)).map_err(|e| e.to_string())?;
    let x = pos.x + (old.width as i32 - new_w) / 2;
    let _ = win.set_position(PhysicalPosition::new(x, pos.y));
    Ok(())
}

/// true: the inline input may take the keyboard; false: back to never-activate.
#[tauri::command]
pub fn aurora_set_interactive(app: AppHandle, interactive: bool) -> Result<(), String> {
    let win = window(&app)?;
    platform::set_no_activate(&win, !interactive);
    if interactive {
        win.set_focus().map_err(|e| e.to_string())?;
    }
    Ok(())
}

/// Plays a chime (listen, processing, needs_input, success, blocked).
#[tauri::command]
pub fn aurora_chime(app: AppHandle, name: String) -> Result<(), String> {
    let path = audio::chime_path(&app, &name).ok_or_else(|| format!("There is no chime called {name}"))?;
    audio::play(vec![path], false);
    Ok(())
}

/// Plays an optional chime, then a voice reply rendered by the engine, with other apps ducked.
#[tauri::command]
pub fn aurora_play_reply(app: AppHandle, path: String, chime: Option<String>) -> Result<(), String> {
    let data_dir = crate::desktop::data_dir(&app)?;
    let wav = PathBuf::from(&path);
    if !audio::reply_allowed(&data_dir, &wav) {
        return Err("Sutra only plays replies it rendered itself".into());
    }
    let mut files = Vec::new();
    if let Some(c) = chime.as_deref().and_then(|c| audio::chime_path(&app, c)) {
        files.push(c);
    }
    files.push(wav);
    audio::play(files, true);
    Ok(())
}

/// Barge-in: stop speaking now.
#[tauri::command]
pub fn aurora_stop_audio() {
    audio::stop();
}

/// Pastes dictated text into the app in front (via the clipboard and Ctrl+V), then restores
/// the clipboard. The HUD never has focus here, so the target is the user's own window.
#[tauri::command]
pub fn aurora_paste(text: String) -> Result<(), String> {
    if text.is_empty() || text.chars().count() > MAX_PASTE_CHARS {
        return Err("Nothing to paste, or the text is too long".into());
    }
    platform::paste(&text)
}

/// Presses Enter (send) or Escape in the app in front. No other keys.
#[tauri::command]
pub fn aurora_press(key: String) -> Result<(), String> {
    match key.as_str() {
        "enter" | "escape" => platform::press(&key),
        _ => Err(format!("Sutra does not press {key}")),
    }
}

#[cfg(windows)]
mod platform {
    use std::thread::sleep;
    use std::time::Duration;

    use tauri::WebviewWindow;
    use windows_sys::Win32::Foundation::{HANDLE, HWND};
    use windows_sys::Win32::System::DataExchange::{
        CloseClipboard, EmptyClipboard, GetClipboardData, IsClipboardFormatAvailable, OpenClipboard, SetClipboardData,
    };
    use windows_sys::Win32::System::Memory::{GlobalAlloc, GlobalLock, GlobalSize, GlobalUnlock, GMEM_MOVEABLE};
    use windows_sys::Win32::System::Ole::CF_UNICODETEXT;
    use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
        SendInput, INPUT, INPUT_0, INPUT_KEYBOARD, KEYBDINPUT, KEYEVENTF_KEYUP, VIRTUAL_KEY, VK_CONTROL, VK_ESCAPE,
        VK_RETURN,
    };
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        GetWindowLongPtrW, SetWindowLongPtrW, ShowWindow, GWL_EXSTYLE, SW_SHOWNOACTIVATE, WS_EX_NOACTIVATE,
        WS_EX_TOOLWINDOW,
    };

    const VK_V: VIRTUAL_KEY = 0x56;

    fn hwnd(win: &WebviewWindow) -> Option<HWND> {
        win.hwnd().ok().map(|h| h.0 as HWND)
    }

    pub fn set_no_activate(win: &WebviewWindow, on: bool) {
        let Some(h) = hwnd(win) else { return };
        unsafe {
            let style = GetWindowLongPtrW(h, GWL_EXSTYLE);
            let flags = (WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW) as isize;
            let next = if on { style | flags } else { (style & !(WS_EX_NOACTIVATE as isize)) | WS_EX_TOOLWINDOW as isize };
            SetWindowLongPtrW(h, GWL_EXSTYLE, next);
        }
    }

    pub fn show_no_activate(win: &WebviewWindow) {
        match hwnd(win) {
            Some(h) => unsafe {
                ShowWindow(h, SW_SHOWNOACTIVATE);
            },
            None => {
                let _ = win.show();
            }
        }
    }

    fn key(vk: VIRTUAL_KEY, up: bool) -> INPUT {
        INPUT {
            r#type: INPUT_KEYBOARD,
            Anonymous: INPUT_0 {
                ki: KEYBDINPUT { wVk: vk, wScan: 0, dwFlags: if up { KEYEVENTF_KEYUP } else { 0 }, time: 0, dwExtraInfo: 0 },
            },
        }
    }

    fn send(inputs: &[INPUT]) -> Result<(), String> {
        let sent = unsafe { SendInput(inputs.len() as u32, inputs.as_ptr(), std::mem::size_of::<INPUT>() as i32) };
        if sent as usize == inputs.len() {
            Ok(())
        } else {
            Err("Windows blocked the keystroke (the app in front may be running as administrator)".into())
        }
    }

    fn open_clipboard() -> Result<(), String> {
        for _ in 0..10 {
            if unsafe { OpenClipboard(std::ptr::null_mut()) } != 0 {
                return Ok(());
            }
            sleep(Duration::from_millis(30));
        }
        Err("Another app is holding the clipboard".into())
    }

    fn read_text() -> Option<Vec<u16>> {
        unsafe {
            if IsClipboardFormatAvailable(CF_UNICODETEXT as u32) == 0 {
                return None;
            }
            let handle = GetClipboardData(CF_UNICODETEXT as u32);
            if handle.is_null() {
                return None;
            }
            let ptr = GlobalLock(handle) as *const u16;
            if ptr.is_null() {
                return None;
            }
            let max = GlobalSize(handle) / 2;
            let mut out = Vec::new();
            for i in 0..max {
                let c = *ptr.add(i);
                out.push(c);
                if c == 0 {
                    break;
                }
            }
            GlobalUnlock(handle);
            Some(out)
        }
    }

    fn write_text(wide: &[u16]) -> Result<(), String> {
        unsafe {
            EmptyClipboard();
            let bytes = wide.len() * 2;
            let mem = GlobalAlloc(GMEM_MOVEABLE, bytes);
            if mem.is_null() {
                return Err("Out of memory for the clipboard".into());
            }
            let ptr = GlobalLock(mem) as *mut u16;
            std::ptr::copy_nonoverlapping(wide.as_ptr(), ptr, wide.len());
            GlobalUnlock(mem);
            if SetClipboardData(CF_UNICODETEXT as u32, mem as HANDLE).is_null() {
                return Err("Windows refused the clipboard text".into());
            }
        }
        Ok(())
    }

    pub fn paste(text: &str) -> Result<(), String> {
        let wide: Vec<u16> = text.encode_utf16().chain(Some(0)).collect();
        open_clipboard()?;
        let previous = read_text();
        let written = write_text(&wide);
        unsafe { CloseClipboard() };
        written?;
        send(&[key(VK_CONTROL, false), key(VK_V, false), key(VK_V, true), key(VK_CONTROL, true)])?;
        // Give the target app time to read the clipboard before the old text comes back.
        std::thread::spawn(move || {
            sleep(Duration::from_millis(600));
            if open_clipboard().is_ok() {
                if let Some(old) = previous {
                    let _ = write_text(&old);
                }
                unsafe { CloseClipboard() };
            }
        });
        Ok(())
    }

    pub fn press(name: &str) -> Result<(), String> {
        let vk = if name == "enter" { VK_RETURN } else { VK_ESCAPE };
        send(&[key(vk, false), key(vk, true)])
    }
}

#[cfg(not(windows))]
mod platform {
    use tauri::WebviewWindow;

    pub fn set_no_activate(_win: &WebviewWindow, _on: bool) {}

    pub fn show_no_activate(win: &WebviewWindow) {
        let _ = win.show();
    }

    pub fn paste(_text: &str) -> Result<(), String> {
        Err("Typing into other apps is only available on Windows".into())
    }

    pub fn press(_name: &str) -> Result<(), String> {
        Err("Pressing keys in other apps is only available on Windows".into())
    }
}
