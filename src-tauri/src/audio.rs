//! Native audio for the Aurora HUD: chimes and voice replies.
//!
//! * Chimes are the small WAVs in `sounds/` (each under 40 KB), bundled as resources.
//! * A voice reply is the WAV the engine renders (core/voice_output.py) in its cache folder.
//! * Playback uses winmm's PlaySoundW on a worker thread, so nothing is decoded in the webview
//!   and no audio thread exists while Sutra is quiet.
//! * While a reply plays, every other app's audio session is turned down to 35% through
//!   WASAPI (IAudioSessionManager2 / ISimpleAudioVolume) and restored afterwards: ducking.
//! * `stop()` ends playback at once (barge-in: the user spoke or pressed Esc). A generation
//!   counter makes queued items after the stop point never start.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

use tauri::{AppHandle, Manager};

static GENERATION: AtomicU64 = AtomicU64::new(0);

pub const CHIMES: [&str; 5] = ["listen", "processing", "needs_input", "success", "blocked"];

/// Where a chime lives: the bundled resources folder, or src-tauri/sounds in a dev build.
pub fn chime_path(app: &AppHandle, name: &str) -> Option<PathBuf> {
    if !CHIMES.contains(&name) {
        return None;
    }
    let file = format!("sounds/{name}.wav");
    let candidates = [
        app.path().resource_dir().ok().map(|d| d.join(&file)),
        Some(PathBuf::from(env!("CARGO_MANIFEST_DIR")).join(&file)),
    ];
    candidates.into_iter().flatten().find(|p| p.is_file())
}

/// A reply WAV must be a reply-*.wav file inside the engine's cache folder.
pub fn reply_allowed(data_dir: &Path, wav: &Path) -> bool {
    let Ok(cache) = data_dir.join("cache").canonicalize() else { return false };
    let Ok(file) = wav.canonicalize() else { return false };
    let name_ok = file
        .file_name()
        .and_then(|n| n.to_str())
        .map(|n| n.starts_with("reply-") && n.ends_with(".wav"))
        .unwrap_or(false);
    name_ok && file.starts_with(&cache)
}

/// Plays the files in order on a worker thread. `duck` turns other apps down meanwhile.
pub fn play(files: Vec<PathBuf>, duck: bool) {
    let gen = GENERATION.fetch_add(1, Ordering::SeqCst) + 1;
    platform::stop_now();
    std::thread::spawn(move || {
        let restore = if duck { platform::duck() } else { Vec::new() };
        for file in files {
            if GENERATION.load(Ordering::SeqCst) != gen {
                break;
            }
            platform::play_sync(&file);
        }
        platform::restore(restore);
    });
}

/// Barge-in: stop whatever is playing and drop the rest of the queue.
pub fn stop() {
    GENERATION.fetch_add(1, Ordering::SeqCst);
    platform::stop_now();
}

#[cfg(windows)]
mod platform {
    use std::os::windows::ffi::OsStrExt;
    use std::path::Path;

    use windows::core::{Interface, PCWSTR};
    use windows::Win32::Media::Audio::{
        eMultimedia, eRender, IAudioSessionControl2, IAudioSessionManager2, IMMDeviceEnumerator,
        ISimpleAudioVolume, MMDeviceEnumerator, PlaySoundW, SND_FILENAME, SND_NODEFAULT, SND_SYNC,
    };
    use windows::Win32::System::Com::{CoCreateInstance, CoInitializeEx, CoUninitialize, CLSCTX_ALL, COINIT_MULTITHREADED};

    const DUCK_LEVEL: f32 = 0.35;

    pub fn play_sync(file: &Path) {
        let wide: Vec<u16> = file.as_os_str().encode_wide().chain(Some(0)).collect();
        unsafe {
            let _ = PlaySoundW(PCWSTR(wide.as_ptr()), None, SND_FILENAME | SND_SYNC | SND_NODEFAULT);
        }
    }

    pub fn stop_now() {
        unsafe {
            let _ = PlaySoundW(PCWSTR::null(), None, Default::default());
        }
    }

    /// Turns every other process's audio session down; returns what to restore.
    pub fn duck() -> Vec<(ISimpleAudioVolume, f32)> {
        let mut out = Vec::new();
        unsafe {
            let com = CoInitializeEx(None, COINIT_MULTITHREADED).is_ok();
            let _ = (|| -> windows::core::Result<()> {
                let devices: IMMDeviceEnumerator = CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL)?;
                let device = devices.GetDefaultAudioEndpoint(eRender, eMultimedia)?;
                let manager: IAudioSessionManager2 = device.Activate(CLSCTX_ALL, None)?;
                let sessions = manager.GetSessionEnumerator()?;
                let me = std::process::id();
                for i in 0..sessions.GetCount()? {
                    let Ok(control) = sessions.GetSession(i) else { continue };
                    let Ok(control2) = control.cast::<IAudioSessionControl2>() else { continue };
                    let pid = control2.GetProcessId().unwrap_or(0);
                    if pid == me || pid == 0 {
                        continue; // our own sounds and the system sounds session stay as they are
                    }
                    let Ok(volume) = control.cast::<ISimpleAudioVolume>() else { continue };
                    let Ok(level) = volume.GetMasterVolume() else { continue };
                    if volume.SetMasterVolume(level * DUCK_LEVEL, std::ptr::null()).is_ok() {
                        out.push((volume, level));
                    }
                }
                Ok(())
            })();
            if com && out.is_empty() {
                CoUninitialize();
            }
        }
        out
    }

    pub fn restore(list: Vec<(ISimpleAudioVolume, f32)>) {
        if list.is_empty() {
            return;
        }
        unsafe {
            for (volume, level) in &list {
                let _ = volume.SetMasterVolume(*level, std::ptr::null());
            }
            drop(list);
            CoUninitialize();
        }
    }
}

#[cfg(not(windows))]
mod platform {
    use std::path::Path;
    use std::process::Command;
    use std::sync::Mutex;

    static CHILD: Mutex<Option<std::process::Child>> = Mutex::new(None);

    pub fn play_sync(file: &Path) {
        // Development fallback: aplay (Linux) or afplay (macOS) when present.
        let player = if cfg!(target_os = "macos") { "afplay" } else { "aplay" };
        let Ok(child) = Command::new(player).arg("-q").arg(file).spawn() else { return };
        *CHILD.lock().expect("audio state poisoned") = Some(child);
        loop {
            let mut guard = CHILD.lock().expect("audio state poisoned");
            match guard.as_mut().map(|c| c.try_wait()) {
                Some(Ok(None)) => {}
                _ => {
                    *guard = None;
                    return;
                }
            }
            drop(guard);
            std::thread::sleep(std::time::Duration::from_millis(20));
        }
    }

    pub fn stop_now() {
        if let Some(child) = CHILD.lock().expect("audio state poisoned").as_mut() {
            let _ = child.kill();
        }
    }

    pub fn duck() -> Vec<()> {
        Vec::new()
    }

    pub fn restore(_list: Vec<()>) {}
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reply_path_must_be_a_reply_wav_in_the_cache() {
        let dir = std::env::temp_dir().join(format!("sutra-audio-test-{}", std::process::id()));
        let cache = dir.join("cache");
        std::fs::create_dir_all(&cache).unwrap();
        let ok = cache.join("reply-abc.wav");
        let other = cache.join("secret.wav");
        let outside = dir.join("reply-x.wav");
        for f in [&ok, &other, &outside] {
            std::fs::write(f, b"RIFF").unwrap();
        }
        assert!(reply_allowed(&dir, &ok));
        assert!(!reply_allowed(&dir, &other));
        assert!(!reply_allowed(&dir, &outside));
        assert!(!reply_allowed(&dir, &cache.join("reply-missing.wav")));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn chime_files_are_small() {
        let dir = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("sounds");
        for name in CHIMES {
            let len = std::fs::metadata(dir.join(format!("{name}.wav"))).unwrap().len();
            assert!(len < 40_000, "{name}.wav is {len} bytes");
        }
    }
}
