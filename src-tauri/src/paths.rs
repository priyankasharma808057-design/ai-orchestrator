//! Where Sutra lives on disk.
//!
//! - App folder: the folder that holds Sutra.exe and the bundled engine (bin/engine.exe).
//!   In a debug build (`tauri dev`) it is the repository root, so engine/main.py is found.
//! - Data folder: %LOCALAPPDATA%\Sutra on Windows (SUTRA_DATA_DIR overrides it). Everything
//!   Sutra writes goes here: sutra.db, models\, quarantine\, macros\, bin\, logs\.

use std::fs;
use std::path::{Path, PathBuf};

const MAX_SAFE_DATA_LEN: usize = 80;
pub const APP_NAME: &str = "Sutra";

pub struct SutraPaths {
    pub app_dir: PathBuf,
    pub data_dir: PathBuf,
    pub warnings: Vec<String>,
}

pub fn resolve() -> Result<SutraPaths, String> {
    let app_dir = app_dir()?;
    let data_dir = data_dir()?;
    fs::create_dir_all(&data_dir).map_err(|e| {
        format!("Cannot create the Sutra data folder {}: {e}. Set SUTRA_DATA_DIR to a folder you own.", data_dir.display())
    })?;
    probe_writable(&data_dir)?;

    let mut warnings = Vec::new();
    let len = data_dir.to_string_lossy().chars().count();
    if len > MAX_SAFE_DATA_LEN {
        warnings.push(format!(
            "The Sutra data folder path is {len} characters long. Over {MAX_SAFE_DATA_LEN} characters can hit \
             Windows' 260-character path limit; set SUTRA_DATA_DIR to a shorter folder such as C:\\SutraData."
        ));
    }
    Ok(SutraPaths { app_dir, data_dir, warnings })
}

fn app_dir() -> Result<PathBuf, String> {
    if let Ok(explicit) = std::env::var("SUTRA_APP_DIR") {
        return Ok(PathBuf::from(explicit));
    }
    if cfg!(debug_assertions) {
        if let Some(repo) = Path::new(env!("CARGO_MANIFEST_DIR")).parent() {
            return Ok(repo.to_path_buf());
        }
    }
    let exe = std::env::current_exe().map_err(|e| format!("Cannot locate Sutra.exe: {e}"))?;
    exe.parent().map(Path::to_path_buf).ok_or_else(|| "Sutra.exe has no parent folder".into())
}

fn data_dir() -> Result<PathBuf, String> {
    if let Some(explicit) = std::env::var_os("SUTRA_DATA_DIR") {
        return Ok(PathBuf::from(explicit));
    }
    let base = if cfg!(windows) {
        std::env::var_os("LOCALAPPDATA").map(PathBuf::from).or_else(|| {
            std::env::var_os("USERPROFILE").map(|home| PathBuf::from(home).join("AppData").join("Local"))
        })
    } else if cfg!(target_os = "macos") {
        std::env::var_os("HOME").map(|home| PathBuf::from(home).join("Library").join("Application Support"))
    } else {
        std::env::var_os("XDG_DATA_HOME")
            .map(PathBuf::from)
            .or_else(|| std::env::var_os("HOME").map(|home| PathBuf::from(home).join(".local").join("share")))
    };
    base.map(|b| b.join(APP_NAME))
        .ok_or_else(|| "Cannot find your local app data folder. Set SUTRA_DATA_DIR.".into())
}

fn probe_writable(dir: &Path) -> Result<(), String> {
    let probe = dir.join(format!(".write-probe-{}", std::process::id()));
    fs::write(&probe, b"ok")
        .and_then(|_| fs::remove_file(&probe))
        .map_err(|e| format!("The Sutra data folder is not writable ({}): {e}", dir.display()))
}
