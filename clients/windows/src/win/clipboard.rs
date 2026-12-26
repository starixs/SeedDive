//! Publish only a crop from the exact, already shared frame. Never accept remote image bytes.
use crate::frame::{self, Bgra};
use windows::Win32::{
    Foundation::{GlobalFree, HANDLE},
    System::{
        DataExchange::{CloseClipboard, EmptyClipboard, OpenClipboard, SetClipboardData},
        Memory::{GMEM_MOVEABLE, GlobalAlloc, GlobalLock, GlobalUnlock},
        Ole::CF_DIB,
    },
    UI::WindowsAndMessaging::{CreateWindowExW, DestroyWindow, HWND_MESSAGE, WINDOW_EX_STYLE, WINDOW_STYLE},
};
use windows::core::w;

fn dib(src: &Bgra, [x, y, w, h]: [u32; 4]) -> Option<Vec<u8>> {
    if w == 0 || h == 0 || x.checked_add(w)? > src.width || y.checked_add(h)? > src.height {
        return None;
    }
    let image = frame::crop(src, [0., 0.], [x, y, w, h].map(f64::from)).ok()?;
    // BITMAPINFOHEADER, 32-bit BI_RGB, negative height = top-down packed rows.
    let mut bytes = Vec::with_capacity(40 + image.data.len());
    for n in [
        40,
        w as i32,
        -(h as i32),
        1 | (32 << 16),
        0,
        image.data.len() as i32,
        0,
        0,
        0,
        0,
    ] {
        bytes.extend(n.to_le_bytes());
    }
    bytes.extend(image.data);
    Some(bytes)
}

pub(super) fn copy(src: &Bgra, area: [u32; 4]) -> Result<(), String> {
    let bytes = dib(src, area).ok_or("bad_command: invalid crop")?;
    // SAFETY: allocate and populate before opening. A message-only owner avoids
    // focus changes. The clipboard owns the movable block only after success.
    unsafe {
        let owner = CreateWindowExW(
            WINDOW_EX_STYLE::default(),
            w!("STATIC"),
            None,
            WINDOW_STYLE::default(),
            0,
            0,
            0,
            0,
            Some(HWND_MESSAGE),
            None,
            None,
            None,
        )
        .map_err(|_| "clipboard_unavailable")?;
        let result = (|| {
            let mem = GlobalAlloc(GMEM_MOVEABLE, bytes.len()).ok()?;
            let ptr = GlobalLock(mem);
            if !ptr.is_null() {
                std::ptr::copy_nonoverlapping(bytes.as_ptr(), ptr.cast(), bytes.len());
                let _ = GlobalUnlock(mem);
                if OpenClipboard(Some(owner)).is_ok() {
                    let ok = EmptyClipboard().is_ok() && SetClipboardData(CF_DIB.0 as u32, Some(HANDLE(mem.0))).is_ok();
                    let _ = CloseClipboard();
                    if ok {
                        return Some(());
                    }
                }
            }
            let _ = GlobalFree(Some(mem));
            None
        })();
        let _ = DestroyWindow(owner);
        result.ok_or_else(|| "clipboard_unavailable".into())
    }
}

#[test]
fn clipboard_is_a_bounded_top_down_crop() {
    let image = Bgra {
        width: 3,
        height: 2,
        data: (0..24).collect(),
    };
    let bytes = dib(&image, [1, 0, 2, 2]).unwrap();
    assert_eq!(&bytes[8..12], &(-2i32).to_le_bytes());
    assert_eq!(
        &bytes[40..],
        &[4, 5, 6, 7, 8, 9, 10, 11, 16, 17, 18, 19, 20, 21, 22, 23]
    );
    for r in [[0, 0, 0, 1], [2, 1, 2, 1], [u32::MAX, 0, 1, 1]] {
        assert!(dib(&image, r).is_none());
    }
}
