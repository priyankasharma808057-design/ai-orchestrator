//! Portable APP_ROOT: the folder that holds AI-Orchestrator.exe. Everything the app
//! writes (data/, models/, bin/) lives under it, so the install is one movable folder.

use std::fs;
use std::path::{Path, PathBuf};

const MAX_SAFE_ROOT_LEN: usize = 80;

pub struct AppRoot {
    pub root: PathBuf,
    pub warnings: Vec<String>,
}

pub fn resolve() -> Result<AppRoot, String> {
    let root = locate()?;
    let data = root.join("data");
    fs::create_dir_all(&data)
        .map_err(|e| format!("Cannot create {}: {e}. Move the app to a folder you own, e.g. C:\\AI-Orchestrator.", data.display()))?;
    probe_writable(&data)?;

    let mut warnings = Vec::new();
    let root_str = root.to_string_lossy();
    if root_str.chars().count() > MAX_SAFE_ROOT_LEN {
        warnings.push(format!(
            "The app folder path is {} characters long. Over {MAX_SAFE_ROOT_LEN} characters can hit Windows' \
             260-character path limit; consider moving it closer to the drive root.",
            root_str.chars().count()
        ));
    }
    if under_protected_folder(&root) {
        warnings.push("The app is inside a Windows-protected folder (Program Files). Extract it to a folder you own.".into());
    }
    Ok(AppRoot { root, warnings })
}

fn locate() -> Result<PathBuf, String> {
    if let Ok(explicit) = std::env::var("ORCH_APP_ROOT") {
        return Ok(PathBuf::from(explicit));
    }
    // `tauri dev` runs from target/debug; use the repository root so dev data
    // stays out of the build folder and engine/main.py is found.
    if cfg!(debug_assertions) {
        if let Some(repo) = Path::new(env!("CARGO_MANIFEST_DIR")).parent() {
            return Ok(repo.to_path_buf());
        }
    }
    let exe = std::env::current_exe().map_err(|e| format!("Cannot locate the app executable: {e}"))?;
    exe.parent()
        .map(Path::to_path_buf)
        .ok_or_else(|| "The app executable has no parent folder".into())
}

fn probe_writable(dir: &Path) -> Result<(), String> {
    let probe = dir.join(format!(".write-probe-{}", std::process::id()));
    fs::write(&probe, b"ok")
        .and_then(|_| fs::remove_file(&probe))
        .map_err(|e| format!("The app folder is not writable ({}): {e}. Extract it to a folder you own, e.g. C:\\AI-Orchestrator.", dir.display()))
}

fn under_protected_folder(root: &Path) -> bool {
    let norm = |p: &str| p.replace('/', "\\").trim_end_matches('\\').to_lowercase() + "\\";
    let root = norm(&root.to_string_lossy());
    ["ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "SystemRoot"]
        .iter()
        .filter_map(|v| std::env::var(v).ok())
        .any(|dir| root.starts_with(&norm(&dir)))
}
