//! The opt-in File Explorer right-click entries.
//!
//! Everything lives under HKEY_CURRENT_USER\Software\Classes, so no administrator rights are
//! needed and nothing outside the current user's profile changes. Turning the option off deletes
//! exactly the keys listed in `entries()` and nothing else. On Windows 11 the entries appear under
//! "Show more options" (Shift+F10), because the new compact menu only lists packaged apps.

use std::path::Path;

/// File types that get "Convert to Searchable PDF with Sutra".
#[cfg_attr(not(windows), allow(dead_code))]
pub const SEARCHABLE_TYPES: &[&str] = &[".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"];

#[cfg_attr(not(windows), allow(dead_code))]
pub struct Entry {
    /// Key path below HKCU\Software\Classes.
    pub key: String,
    pub label: &'static str,
    pub command: String,
}

/// The keys Sutra owns. The verb key name starts with "Sutra." so it never collides with another app's.
#[cfg_attr(not(windows), allow(dead_code))]
pub fn entries(exe: &Path) -> Vec<Entry> {
    let exe = exe.to_string_lossy();
    let open = |arg: &str| format!("\"{exe}\" --open \"{arg}\"");
    let mut list = vec![
        Entry { key: r"Directory\shell\Sutra.Open".into(), label: "Open in Sutra", command: open("%1") },
        Entry { key: r"Directory\Background\shell\Sutra.Open".into(), label: "Open in Sutra", command: open("%V") },
    ];
    for ext in SEARCHABLE_TYPES {
        list.push(Entry {
            key: format!(r"SystemFileAssociations\{ext}\shell\Sutra.Searchable"),
            label: "Convert to Searchable PDF with Sutra",
            command: format!("\"{exe}\" --searchable \"%1\""),
        });
    }
    list
}

#[cfg(windows)]
mod imp {
    use super::{entries, Entry};
    use std::path::Path;
    use std::ptr::null_mut;
    use windows_sys::Win32::Foundation::{ERROR_FILE_NOT_FOUND, ERROR_SUCCESS};
    use windows_sys::Win32::System::Registry::{
        RegCloseKey, RegCreateKeyExW, RegDeleteTreeW, RegOpenKeyExW, RegSetValueExW, HKEY, HKEY_CURRENT_USER,
        KEY_READ, KEY_WRITE, REG_OPTION_NON_VOLATILE, REG_SZ,
    };
    use windows_sys::Win32::UI::Shell::{SHChangeNotify, SHCNE_ASSOCCHANGED, SHCNF_IDLIST};

    fn wide(s: &str) -> Vec<u16> {
        s.encode_utf16().chain(std::iter::once(0)).collect()
    }

    fn classes(key: &str) -> Vec<u16> {
        wide(&format!(r"Software\Classes\{key}"))
    }

    fn create(path: &[u16]) -> Result<HKEY, String> {
        let mut key: HKEY = null_mut();
        // SAFETY: valid null-terminated path; the key is closed by the caller.
        let rc = unsafe {
            RegCreateKeyExW(HKEY_CURRENT_USER, path.as_ptr(), 0, null_mut(), REG_OPTION_NON_VOLATILE, KEY_WRITE,
                null_mut(), &mut key, null_mut())
        };
        if rc == ERROR_SUCCESS { Ok(key) } else { Err(format!("Windows refused to add the menu entry (code {rc})")) }
    }

    fn set(key: HKEY, name: Option<&str>, value: &str) -> Result<(), String> {
        let name = name.map(wide);
        let data = wide(value);
        // SAFETY: data is a null-terminated UTF-16 buffer; the byte count includes the terminator.
        let rc = unsafe {
            RegSetValueExW(key, name.as_ref().map_or(std::ptr::null(), |n| n.as_ptr()), 0, REG_SZ,
                data.as_ptr().cast(), (data.len() * 2) as u32)
        };
        if rc == ERROR_SUCCESS { Ok(()) } else { Err(format!("Windows refused to write the menu entry (code {rc})")) }
    }

    fn write_entry(entry: &Entry, exe: &str) -> Result<(), String> {
        let verb = create(&classes(&entry.key))?;
        let result = set(verb, None, entry.label).and_then(|_| set(verb, Some("Icon"), &format!("\"{exe}\",0")));
        // SAFETY: key opened above.
        unsafe { RegCloseKey(verb) };
        result?;
        let command = create(&classes(&format!(r"{}\command", entry.key)))?;
        let result = set(command, None, &entry.command);
        unsafe { RegCloseKey(command) };
        result
    }

    fn exists(key: &str) -> bool {
        let mut handle: HKEY = null_mut();
        let path = classes(key);
        // SAFETY: read-only open of a key we may have created; closed right away.
        let rc = unsafe { RegOpenKeyExW(HKEY_CURRENT_USER, path.as_ptr(), 0, KEY_READ, &mut handle) };
        if rc == ERROR_SUCCESS {
            unsafe { RegCloseKey(handle) };
            true
        } else {
            false
        }
    }

    pub fn enabled(exe: &Path) -> bool {
        entries(exe).iter().all(|e| exists(&format!(r"{}\command", e.key)))
    }

    pub fn set_enabled(exe: &Path, on: bool) -> Result<(), String> {
        let list = entries(exe);
        if on {
            let exe_text = exe.to_string_lossy().into_owned();
            for entry in &list {
                write_entry(entry, &exe_text)?;
            }
        } else {
            for entry in &list {
                let path = classes(&entry.key);
                // SAFETY: deletes only Sutra's own verb key and its command subkey.
                let rc = unsafe { RegDeleteTreeW(HKEY_CURRENT_USER, path.as_ptr()) };
                if rc != ERROR_SUCCESS && rc != ERROR_FILE_NOT_FOUND {
                    return Err(format!("Windows refused to remove the menu entry (code {rc})"));
                }
            }
        }
        // Tell Explorer to reload its menus.
        unsafe { SHChangeNotify(SHCNE_ASSOCCHANGED as i32, SHCNF_IDLIST, std::ptr::null(), std::ptr::null()) };
        Ok(())
    }
}

#[cfg(windows)]
pub use imp::{enabled, set_enabled};

#[cfg(not(windows))]
pub fn enabled(_exe: &Path) -> bool {
    false
}

#[cfg(not(windows))]
pub fn set_enabled(_exe: &Path, _on: bool) -> Result<(), String> {
    Err("The File Explorer menu is a Windows feature.".into())
}

/// A request that came from the command line, e.g. from the Explorer menu.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize)]
#[serde(tag = "kind", rename_all = "lowercase")]
pub enum LaunchRequest {
    Open { path: String },
    Searchable { path: String },
}

/// Reads `--open <path>` and `--searchable <path>` from a launch's arguments (argv[0] included).
pub fn parse_args<I: IntoIterator<Item = String>>(args: I) -> Vec<LaunchRequest> {
    let mut out = Vec::new();
    let mut it = args.into_iter().skip(1);
    while let Some(arg) = it.next() {
        let make: fn(String) -> LaunchRequest = match arg.as_str() {
            "--open" => |path| LaunchRequest::Open { path },
            "--searchable" => |path| LaunchRequest::Searchable { path },
            _ => continue,
        };
        if let Some(path) = it.next() {
            let path = path.trim().trim_matches('"').trim_end_matches(['\\', '/']).to_string();
            // "C:\" loses its slash above; put it back for drive roots.
            let path = if path.len() == 2 && path.ends_with(':') { format!("{path}\\") } else { path };
            if !path.is_empty() && !path.starts_with("--") {
                out.push(make(path));
            }
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(list: &[&str]) -> Vec<String> {
        list.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn parses_explorer_arguments() {
        assert_eq!(
            parse_args(args(&["Sutra.exe", "--open", "C:\\Code\\site\\", "--searchable", "\"D:\\scan.pdf\""])),
            vec![
                LaunchRequest::Open { path: "C:\\Code\\site".into() },
                LaunchRequest::Searchable { path: "D:\\scan.pdf".into() },
            ]
        );
        assert_eq!(parse_args(args(&["Sutra.exe", "--open", "C:\\"])), vec![LaunchRequest::Open { path: "C:\\".into() }]);
        assert!(parse_args(args(&["Sutra.exe", "--open"])).is_empty());
        assert!(parse_args(args(&["Sutra.exe", "--open", "--searchable"])).is_empty());
        assert!(parse_args(args(&["Sutra.exe", "C:\\x"])).is_empty());
    }

    #[test]
    fn menu_entries_quote_the_exe_and_argument() {
        let list = entries(Path::new("C:\\Program Files\\Sutra\\Sutra.exe"));
        assert_eq!(list.len(), 2 + SEARCHABLE_TYPES.len());
        assert_eq!(list[0].command, "\"C:\\Program Files\\Sutra\\Sutra.exe\" --open \"%1\"");
        assert_eq!(list[1].command, "\"C:\\Program Files\\Sutra\\Sutra.exe\" --open \"%V\"");
        assert!(list.iter().all(|e| e.key.contains("\\shell\\Sutra.")));
        assert!(list[2].label.contains("Searchable PDF with Sutra"));
    }
}
