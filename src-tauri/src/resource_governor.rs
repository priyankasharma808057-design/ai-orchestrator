//! Resource Governor (shell side): measures the machine once at launch and keeps the shell light.
//!
//! * RAM: GlobalMemoryStatusEx. Physical cores: GetLogicalProcessorInformation (one entry per
//!   physical core). Dedicated VRAM: the display adapters' `HardwareInformation.qwMemorySize`
//!   values in the registry, which every WDDM driver (NVIDIA, AMD, Intel) writes and which,
//!   unlike WMI's AdapterRAM, is not capped at 4 GB. An adapter with under 1 GB of dedicated
//!   memory is treated as integrated graphics.
//! * The result goes to the engine as SUTRA_HW_PROFILE (JSON); the engine's core/governor.py
//!   turns it into the Lite / Balanced / Performance profile and re-reads free RAM before
//!   each decision.
//! * WebView2 runs with `--renderer-process-limit=1`, and the shell trims its own working
//!   set (EmptyWorkingSet) whenever the main window is hidden or minimized.

use serde::Serialize;

/// Dedicated memory below this is shared/integrated graphics, not a usable GPU for -ngl.
const INTEGRATED_VRAM_MB: u64 = 1024;

/// Browser arguments for every WebView2 window. Tauri's own defaults are repeated because
/// setting additional arguments replaces them.
pub const WEBVIEW_ARGS: &str =
    "--disable-features=msWebOOUI,msPdfOOUI,msSmartScreenProtection --renderer-process-limit=1";

#[derive(Clone, Debug, Default, Serialize, PartialEq)]
pub struct HwProfile {
    pub total_ram_mb: u64,
    pub physical_cores: u32,
    pub vram_mb: u64,
    pub gpu_name: String,
    /// The profile the shell would pick; the engine makes the final call (it knows the settings).
    pub suggested: &'static str,
}

/// Same rule as engine/core/governor.py `pick()`.
pub fn suggest(total_ram_mb: u64, vram_mb: u64) -> &'static str {
    let ram_gb = total_ram_mb as f64 / 1024.0;
    let vram_gb = vram_mb as f64 / 1024.0;
    if ram_gb < 10.0 || vram_mb == 0 {
        "lite"
    } else if ram_gb >= 16.0 && vram_gb >= 6.0 {
        "performance"
    } else {
        "balanced"
    }
}

/// The best (largest) dedicated adapter, ignoring integrated graphics.
pub fn best_adapter(adapters: &[(String, u64)]) -> (String, u64) {
    adapters
        .iter()
        .filter(|(_, mb)| *mb >= INTEGRATED_VRAM_MB)
        .max_by_key(|(_, mb)| *mb)
        .cloned()
        .unwrap_or_default()
}

pub fn detect() -> HwProfile {
    let total_ram_mb = platform::total_ram_mb();
    let physical_cores = platform::physical_cores().max(1);
    let (gpu_name, vram_mb) = best_adapter(&platform::adapters());
    HwProfile { total_ram_mb, physical_cores, vram_mb, gpu_name, suggested: suggest(total_ram_mb, vram_mb) }
}

pub fn to_env(profile: &HwProfile) -> String {
    serde_json::to_string(profile).unwrap_or_else(|_| "{}".into())
}

/// Hands unused pages of the shell process back to Windows (no-op elsewhere).
pub fn trim_working_set() {
    platform::trim_working_set();
}

#[cfg(windows)]
mod platform {
    use std::mem::size_of;

    use windows_sys::Win32::Foundation::ERROR_SUCCESS;
    use windows_sys::Win32::System::Registry::{
        RegCloseKey, RegEnumKeyExW, RegOpenKeyExW, RegQueryValueExW, HKEY, HKEY_LOCAL_MACHINE, KEY_READ,
    };
    use windows_sys::Win32::System::ProcessStatus::K32EmptyWorkingSet;
    use windows_sys::Win32::System::SystemInformation::{
        GetLogicalProcessorInformation, GlobalMemoryStatusEx, RelationProcessorCore, MEMORYSTATUSEX,
        SYSTEM_LOGICAL_PROCESSOR_INFORMATION,
    };
    use windows_sys::Win32::System::Threading::GetCurrentProcess;

    const DISPLAY_CLASS: &str =
        "SYSTEM\\CurrentControlSet\\Control\\Class\\{4d36e968-e325-11ce-bfc1-08002be10318}";

    fn wide(s: &str) -> Vec<u16> {
        s.encode_utf16().chain(std::iter::once(0)).collect()
    }

    pub fn total_ram_mb() -> u64 {
        let mut status: MEMORYSTATUSEX = unsafe { std::mem::zeroed() };
        status.dwLength = size_of::<MEMORYSTATUSEX>() as u32;
        if unsafe { GlobalMemoryStatusEx(&mut status) } == 0 {
            return 0;
        }
        status.ullTotalPhys / (1024 * 1024)
    }

    pub fn physical_cores() -> u32 {
        let mut len: u32 = 0;
        unsafe { GetLogicalProcessorInformation(std::ptr::null_mut(), &mut len) };
        let count = len as usize / size_of::<SYSTEM_LOGICAL_PROCESSOR_INFORMATION>();
        if count == 0 {
            return std::thread::available_parallelism().map(|n| n.get() as u32).unwrap_or(1);
        }
        let mut buf: Vec<SYSTEM_LOGICAL_PROCESSOR_INFORMATION> = Vec::with_capacity(count);
        if unsafe { GetLogicalProcessorInformation(buf.as_mut_ptr(), &mut len) } == 0 {
            return std::thread::available_parallelism().map(|n| n.get() as u32).unwrap_or(1);
        }
        unsafe { buf.set_len(len as usize / size_of::<SYSTEM_LOGICAL_PROCESSOR_INFORMATION>()) };
        buf.iter().filter(|info| info.Relationship == RelationProcessorCore).count() as u32
    }

    unsafe fn query(key: HKEY, name: &str) -> Option<Vec<u8>> {
        let wname = wide(name);
        let mut size: u32 = 0;
        let mut kind: u32 = 0;
        if RegQueryValueExW(key, wname.as_ptr(), std::ptr::null(), &mut kind, std::ptr::null_mut(), &mut size)
            != ERROR_SUCCESS
            || size == 0
        {
            return None;
        }
        let mut data = vec![0u8; size as usize];
        if RegQueryValueExW(key, wname.as_ptr(), std::ptr::null(), &mut kind, data.as_mut_ptr(), &mut size)
            != ERROR_SUCCESS
        {
            return None;
        }
        data.truncate(size as usize);
        Some(data)
    }

    fn text(data: &[u8]) -> String {
        let words: Vec<u16> = data.chunks_exact(2).map(|c| u16::from_le_bytes([c[0], c[1]])).collect();
        String::from_utf16_lossy(&words).trim_end_matches('\0').trim().to_string()
    }

    /// (adapter name, dedicated MB) for every display adapter the drivers registered.
    pub fn adapters() -> Vec<(String, u64)> {
        let mut out = Vec::new();
        unsafe {
            let mut class: HKEY = std::ptr::null_mut();
            if RegOpenKeyExW(HKEY_LOCAL_MACHINE, wide(DISPLAY_CLASS).as_ptr(), 0, KEY_READ, &mut class)
                != ERROR_SUCCESS
            {
                return out;
            }
            for index in 0..32u32 {
                let mut name = [0u16; 64];
                let mut len = name.len() as u32;
                if RegEnumKeyExW(
                    class,
                    index,
                    name.as_mut_ptr(),
                    &mut len,
                    std::ptr::null(),
                    std::ptr::null_mut(),
                    std::ptr::null_mut(),
                    std::ptr::null_mut(),
                ) != ERROR_SUCCESS
                {
                    break;
                }
                let sub = String::from_utf16_lossy(&name[..len as usize]);
                if !sub.chars().all(|c| c.is_ascii_digit()) {
                    continue; // "Properties" and similar
                }
                let mut key: HKEY = std::ptr::null_mut();
                if RegOpenKeyExW(class, wide(&sub).as_ptr(), 0, KEY_READ, &mut key) != ERROR_SUCCESS {
                    continue;
                }
                let bytes = query(key, "HardwareInformation.qwMemorySize")
                    .filter(|d| d.len() >= 8)
                    .map(|d| u64::from_le_bytes(d[..8].try_into().unwrap_or([0; 8])))
                    .or_else(|| {
                        query(key, "HardwareInformation.MemorySize").and_then(|d| match d.len() {
                            8.. => Some(u64::from_le_bytes(d[..8].try_into().unwrap_or([0; 8]))),
                            4..=7 => Some(u32::from_le_bytes(d[..4].try_into().unwrap_or([0; 4])) as u64),
                            _ => None,
                        })
                    })
                    .unwrap_or(0);
                let desc = query(key, "DriverDesc").map(|d| text(&d)).unwrap_or_default();
                RegCloseKey(key);
                if bytes > 0 {
                    out.push((desc, bytes / (1024 * 1024)));
                }
            }
            RegCloseKey(class);
        }
        out
    }

    pub fn trim_working_set() {
        unsafe {
            K32EmptyWorkingSet(GetCurrentProcess());
        }
    }
}

#[cfg(not(windows))]
mod platform {
    pub fn total_ram_mb() -> u64 {
        std::fs::read_to_string("/proc/meminfo")
            .ok()
            .and_then(|s| {
                s.lines()
                    .find(|l| l.starts_with("MemTotal:"))
                    .and_then(|l| l.split_whitespace().nth(1).and_then(|kb| kb.parse::<u64>().ok()))
            })
            .map(|kb| kb / 1024)
            .unwrap_or(0)
    }

    pub fn physical_cores() -> u32 {
        std::thread::available_parallelism().map(|n| n.get() as u32).unwrap_or(1)
    }

    pub fn adapters() -> Vec<(String, u64)> {
        Vec::new()
    }

    pub fn trim_working_set() {}
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn suggestion_matches_the_engine_rule() {
        assert_eq!(suggest(8 * 1024, 6 * 1024), "lite");
        assert_eq!(suggest(32 * 1024, 0), "lite");
        assert_eq!(suggest(12 * 1024, 6 * 1024), "balanced");
        assert_eq!(suggest(32 * 1024, 3 * 1024), "balanced");
        assert_eq!(suggest(16 * 1024, 6 * 1024), "performance");
    }

    #[test]
    fn integrated_graphics_is_ignored() {
        let adapters = vec![("Intel UHD".to_string(), 128), ("RTX 4060".to_string(), 8188)];
        assert_eq!(best_adapter(&adapters), ("RTX 4060".to_string(), 8188));
        assert_eq!(best_adapter(&[("Intel Iris Xe".to_string(), 512)]), (String::new(), 0));
    }

    #[test]
    fn detection_runs() {
        let p = detect();
        assert!(p.physical_cores >= 1);
        assert!(to_env(&p).contains("total_ram_mb"));
    }
}
