//! Screen region capture for the quick bar.
//!
//! The capture overlay is a transparent window over one monitor. The user drags a box on it,
//! the overlay hides, and this module copies that box of the real screen into a PNG under
//! <data>\captures. The engine then reads the PNG with the offline OCR pipeline.

use std::fs;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

/// How many captures to keep. Older ones are deleted when a new one is saved.
const KEEP: usize = 20;

/// A rectangle in physical screen pixels (virtual-desktop coordinates).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ScreenRect {
    pub x: i32,
    pub y: i32,
    pub width: u32,
    pub height: u32,
}

impl ScreenRect {
    /// Converts a box drawn in an overlay (CSS pixels) into screen pixels.
    pub fn from_overlay(origin_x: i32, origin_y: i32, scale: f64, x: f64, y: f64, w: f64, h: f64) -> Option<Self> {
        if !(scale.is_finite() && scale > 0.0) || !(x.is_finite() && y.is_finite() && w.is_finite() && h.is_finite()) {
            return None;
        }
        let width = (w * scale).round();
        let height = (h * scale).round();
        if width < 4.0 || height < 4.0 || width > 16384.0 || height > 16384.0 {
            return None;
        }
        Some(Self {
            x: origin_x + (x * scale).round() as i32,
            y: origin_y + (y * scale).round() as i32,
            width: width as u32,
            height: height as u32,
        })
    }
}

/// Encodes tightly packed RGBA pixels as a PNG file.
pub fn write_png(path: &Path, width: u32, height: u32, rgba: &[u8]) -> Result<(), String> {
    if rgba.len() != (width as usize) * (height as usize) * 4 {
        return Err("Captured image has the wrong size".into());
    }
    let file = fs::File::create(path).map_err(|e| format!("Cannot save the capture: {e}"))?;
    let mut encoder = png::Encoder::new(std::io::BufWriter::new(file), width, height);
    encoder.set_color(png::ColorType::Rgba);
    encoder.set_depth(png::BitDepth::Eight);
    let mut writer = encoder.write_header().map_err(|e| format!("Cannot encode the capture: {e}"))?;
    writer.write_image_data(rgba).map_err(|e| format!("Cannot encode the capture: {e}"))?;
    writer.finish().map_err(|e| format!("Cannot encode the capture: {e}"))
}

/// Captures `rect` and saves it as <captures_dir>/capture-<millis>.png. Returns the file path.
pub fn capture_to_file(rect: ScreenRect, captures_dir: &Path) -> Result<PathBuf, String> {
    fs::create_dir_all(captures_dir).map_err(|e| format!("Cannot create {}: {e}", captures_dir.display()))?;
    let rgba = grab(rect)?;
    let millis = SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_millis()).unwrap_or(0);
    let path = captures_dir.join(format!("capture-{millis}.png"));
    write_png(&path, rect.width, rect.height, &rgba)?;
    prune(captures_dir, KEEP);
    Ok(path)
}

/// Keeps only the newest `keep` capture-*.png files.
pub fn prune(dir: &Path, keep: usize) {
    let Ok(entries) = fs::read_dir(dir) else { return };
    let mut files: Vec<PathBuf> = entries
        .filter_map(|e| e.ok().map(|e| e.path()))
        .filter(|p| {
            p.file_name()
                .and_then(|n| n.to_str())
                .is_some_and(|n| n.starts_with("capture-") && n.ends_with(".png"))
        })
        .collect();
    // Names carry the millisecond timestamp, so a string sort is a time sort for same-length names.
    files.sort_by_key(|p| {
        let name = p.file_name().and_then(|n| n.to_str()).unwrap_or_default().to_string();
        (name.len(), name)
    });
    if files.len() > keep {
        for old in &files[..files.len() - keep] {
            let _ = fs::remove_file(old);
        }
    }
}

#[cfg(windows)]
fn grab(rect: ScreenRect) -> Result<Vec<u8>, String> {
    use std::ptr::null_mut;
    use windows_sys::Win32::Graphics::Gdi::{
        BitBlt, CreateCompatibleBitmap, CreateCompatibleDC, DeleteDC, DeleteObject, GetDC, GetDIBits, ReleaseDC,
        SelectObject, BITMAPINFO, BITMAPINFOHEADER, BI_RGB, CAPTUREBLT, DIB_RGB_COLORS, SRCCOPY,
    };

    let (w, h) = (rect.width as i32, rect.height as i32);
    // SAFETY: plain GDI calls on handles created and released in this function.
    unsafe {
        let screen = GetDC(null_mut());
        if screen.is_null() {
            return Err("Windows refused access to the screen".into());
        }
        let memory = CreateCompatibleDC(screen);
        let bitmap = CreateCompatibleBitmap(screen, w, h);
        let previous = SelectObject(memory, bitmap);
        let copied = BitBlt(memory, 0, 0, w, h, screen, rect.x, rect.y, SRCCOPY | CAPTUREBLT);

        let mut info: BITMAPINFO = std::mem::zeroed();
        info.bmiHeader = BITMAPINFOHEADER {
            biSize: std::mem::size_of::<BITMAPINFOHEADER>() as u32,
            biWidth: w,
            biHeight: -h, // negative: rows top to bottom
            biPlanes: 1,
            biBitCount: 32,
            biCompression: BI_RGB,
            ..std::mem::zeroed()
        };
        let mut pixels = vec![0u8; (w as usize) * (h as usize) * 4];
        let rows = if copied != 0 {
            GetDIBits(memory, bitmap, 0, h as u32, pixels.as_mut_ptr().cast(), &mut info, DIB_RGB_COLORS)
        } else {
            0
        };

        SelectObject(memory, previous);
        DeleteObject(bitmap);
        DeleteDC(memory);
        ReleaseDC(null_mut(), screen);

        if rows != h {
            return Err("Windows could not copy that part of the screen".into());
        }
        // GDI gives BGRA with an undefined alpha byte.
        for px in pixels.chunks_exact_mut(4) {
            px.swap(0, 2);
            px[3] = 255;
        }
        Ok(pixels)
    }
}

#[cfg(not(windows))]
fn grab(_rect: ScreenRect) -> Result<Vec<u8>, String> {
    Err("Screen region capture is built for Windows. On this system, pick an image file instead.".into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn overlay_box_maps_to_screen_pixels() {
        let r = ScreenRect::from_overlay(-1920, 0, 1.5, 10.0, 20.0, 100.0, 50.0).unwrap();
        assert_eq!(r, ScreenRect { x: -1905, y: 30, width: 150, height: 75 });
        assert!(ScreenRect::from_overlay(0, 0, 1.0, 0.0, 0.0, 2.0, 50.0).is_none());
        assert!(ScreenRect::from_overlay(0, 0, f64::NAN, 0.0, 0.0, 20.0, 50.0).is_none());
    }

    #[test]
    fn png_roundtrip_and_prune() {
        let dir = std::env::temp_dir().join(format!("sutra-capture-test-{}", std::process::id()));
        fs::create_dir_all(&dir).unwrap();
        let rgba: Vec<u8> = (0..(4 * 3 * 4)).map(|i| i as u8).collect();
        let first = dir.join("capture-1000.png");
        write_png(&first, 4, 3, &rgba).unwrap();
        let decoder = png::Decoder::new(std::io::BufReader::new(fs::File::open(&first).unwrap()));
        let reader = decoder.read_info().unwrap();
        assert_eq!((reader.info().width, reader.info().height), (4, 3));
        for n in 1001..1005 {
            fs::write(dir.join(format!("capture-{n}.png")), b"x").unwrap();
        }
        fs::write(dir.join("keep-me.txt"), b"x").unwrap();
        prune(&dir, 2);
        let mut left: Vec<String> =
            fs::read_dir(&dir).unwrap().map(|e| e.unwrap().file_name().to_string_lossy().into_owned()).collect();
        left.sort();
        assert_eq!(left, vec!["capture-1003.png", "capture-1004.png", "keep-me.txt"]);
        fs::remove_dir_all(&dir).unwrap();
        assert!(write_png(&first, 5, 5, &rgba).is_err());
    }
}
