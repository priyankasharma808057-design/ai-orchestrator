//! Launches and supervises the Python engine sidecar.
//!
//! The engine binds its own OS-assigned port (no race between picking and binding)
//! and reports it on stdout as `SUTRA_READY {"port": N}`. The per-launch session
//! token travels in the child's environment, never on the command line.
//!
//! On Windows the engine is placed in a Job Object with
//! JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: if this process exits or crashes, Windows
//! closes the job handle and kills the engine and everything it spawned
//! (llama-server.exe, terminal commands). Elsewhere, the engine exits when its
//! stdin pipe closes.

use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant};

const READY_TIMEOUT: Duration = Duration::from_secs(45);

pub struct Sidecar {
    child: Child,
    #[cfg(windows)]
    _job: job::Job,
}

impl Sidecar {
    pub fn spawn(app_dir: &Path, data_dir: &Path, token: &str, hw_profile: &str) -> Result<(Self, u16), String> {
        let (program, args) = engine_command(app_dir, data_dir)?;
        let mut cmd = Command::new(&program);
        cmd.args(&args)
            .current_dir(data_dir)
            .env("SUTRA_APP_DIR", app_dir)
            .env("SUTRA_DATA_DIR", data_dir)
            .env("SUTRA_TOKEN", token)
            .env("SUTRA_HW_PROFILE", hw_profile)
            .env("SUTRA_PARENT_WATCH", "stdin")
            .env("PYTHONUNBUFFERED", "1")
            .env("PYTHONIOENCODING", "utf-8")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null());
        if cfg!(debug_assertions) {
            cmd.env("SUTRA_DEV", "1").stderr(Stdio::inherit());
        }
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            const CREATE_NO_WINDOW: u32 = 0x0800_0000;
            cmd.creation_flags(CREATE_NO_WINDOW);
        }

        #[cfg(windows)]
        let job = job::Job::kill_on_close()?;
        let mut child = cmd
            .spawn()
            .map_err(|e| format!("Could not start the engine ({}): {e}", program.display()))?;
        // The engine spawns nothing until it has served a request, so assigning right
        // after spawn covers every grandchild.
        #[cfg(windows)]
        if let Err(e) = job.assign(&child) {
            let _ = child.kill();
            return Err(e);
        }

        let stdout = child.stdout.take().ok_or("engine stdout unavailable")?;
        let (tx, rx) = mpsc::channel::<Result<u16, String>>();
        thread::Builder::new()
            .name("engine-stdout".into())
            .spawn(move || {
                let mut tx = Some(tx);
                for line in BufReader::new(stdout).lines().map_while(Result::ok) {
                    if let Some(json) = line.strip_prefix("SUTRA_READY ") {
                        let port = serde_json::from_str::<serde_json::Value>(json)
                            .ok()
                            .and_then(|v| v.get("port")?.as_u64())
                            .and_then(|p| u16::try_from(p).ok())
                            .ok_or_else(|| format!("Malformed engine handshake: {line}"));
                        if let Some(tx) = tx.take() {
                            let _ = tx.send(port);
                        }
                    } else if let Some(json) = line.strip_prefix("SUTRA_FATAL ") {
                        let msg = serde_json::from_str::<serde_json::Value>(json)
                            .ok()
                            .and_then(|v| v.get("message")?.as_str().map(String::from))
                            .unwrap_or_else(|| json.to_string());
                        if let Some(tx) = tx.take() {
                            let _ = tx.send(Err(msg));
                        }
                    }
                    // Keep draining so the engine never blocks on a full pipe.
                }
            })
            .map_err(|e| format!("Could not start the engine reader: {e}"))?;

        let mut sidecar = Sidecar {
            child,
            #[cfg(windows)]
            _job: job,
        };
        match rx.recv_timeout(READY_TIMEOUT) {
            Ok(Ok(port)) => Ok((sidecar, port)),
            Ok(Err(e)) => {
                sidecar.shutdown();
                Err(e)
            }
            Err(_) => {
                let status = sidecar.child.try_wait().ok().flatten();
                sidecar.shutdown();
                Err(match status {
                    Some(s) => format!("The engine exited during startup ({s}). See %LOCALAPPDATA%\\Sutra\\logs\\engine.log."),
                    None => "The engine did not report ready within 45 seconds.".into(),
                })
            }
        }
    }

    /// Closing stdin asks the engine to exit; it is killed if it hasn't within 3 seconds.
    pub fn shutdown(&mut self) {
        drop(self.child.stdin.take());
        let deadline = Instant::now() + Duration::from_secs(3);
        while Instant::now() < deadline {
            if let Ok(Some(_)) = self.child.try_wait() {
                return;
            }
            thread::sleep(Duration::from_millis(50));
        }
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

/// Resolution order: <app>/bin/engine.exe (Nuitka build), then <app>/engine/main.py run by
/// SUTRA_PYTHON, the repository's .venv, the data folder's venv, or python on PATH.
fn engine_command(root: &Path, data_dir: &Path) -> Result<(PathBuf, Vec<String>), String> {
    let compiled = root.join("bin").join(if cfg!(windows) { "engine.exe" } else { "engine" });
    if compiled.is_file() {
        return Ok((compiled, vec![]));
    }
    let script = root.join("engine").join("main.py");
    if !script.is_file() {
        return Err(format!(
            "Engine not found. Expected {} or {}.",
            compiled.display(),
            script.display()
        ));
    }
    let venv_python = |venv: PathBuf| {
        if cfg!(windows) {
            venv.join("Scripts").join("python.exe")
        } else {
            venv.join("bin").join("python3")
        }
    };
    let candidates = [venv_python(root.join(".venv")), venv_python(data_dir.join("venv"))];
    let python = std::env::var_os("SUTRA_PYTHON")
        .map(PathBuf::from)
        .or_else(|| candidates.into_iter().find(|p| p.is_file()))
        .unwrap_or_else(|| PathBuf::from(if cfg!(windows) { "python" } else { "python3" }));
    Ok((python, vec!["-I".into(), "-u".into(), script.to_string_lossy().into_owned()]))
}

#[cfg(windows)]
mod job {
    use std::ffi::c_void;
    use std::os::windows::io::AsRawHandle;
    use std::process::Child;
    use windows_sys::Win32::Foundation::{CloseHandle, HANDLE};
    use windows_sys::Win32::System::JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation, SetInformationJobObject,
        JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    };

    pub struct Job(HANDLE);

    // The handle is only used for assignment and closed on drop.
    unsafe impl Send for Job {}
    unsafe impl Sync for Job {}

    impl Job {
        pub fn kill_on_close() -> Result<Self, String> {
            unsafe {
                let handle = CreateJobObjectW(std::ptr::null(), std::ptr::null());
                if handle.is_null() {
                    return Err(format!("CreateJobObjectW failed: {}", std::io::Error::last_os_error()));
                }
                let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
                info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
                let ok = SetInformationJobObject(
                    handle,
                    JobObjectExtendedLimitInformation,
                    &info as *const _ as *const c_void,
                    std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
                );
                if ok == 0 {
                    let err = std::io::Error::last_os_error();
                    CloseHandle(handle);
                    return Err(format!("SetInformationJobObject failed: {err}"));
                }
                Ok(Job(handle))
            }
        }

        pub fn assign(&self, child: &Child) -> Result<(), String> {
            let ok = unsafe { AssignProcessToJobObject(self.0, child.as_raw_handle() as HANDLE) };
            if ok == 0 {
                return Err(format!("AssignProcessToJobObject failed: {}", std::io::Error::last_os_error()));
            }
            Ok(())
        }
    }

    impl Drop for Job {
        fn drop(&mut self) {
            unsafe {
                CloseHandle(self.0);
            }
        }
    }
}
