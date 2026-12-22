//! The WebView paints the whole surface. Only switch mouse routing when the
//! pointer crosses the visible bar. No native window region clips the pixels.
use std::{sync::Mutex, time::Duration};
use tauri::{Emitter, Manager, State, WebviewWindow};
use windows::Win32::{
    Foundation::{HWND, POINT, RECT},
    UI::WindowsAndMessaging::{GetCursorPos, GetWindowRect, IsWindowVisible},
};

#[derive(Clone, Copy)]
struct Shape {
    bounds: [f64; 4],
    radius: f64,
}

impl Shape {
    fn contains(self, rect: RECT, point: POINT) -> bool {
        let w = f64::from(rect.right - rect.left);
        let h = f64::from(rect.bottom - rect.top);
        let [left, top, right, bottom] = self.bounds;
        let (l, t, r, b) = (left * w, top * h, right * w, bottom * h);
        let x = f64::from(point.x - rect.left) + 0.5;
        let y = f64::from(point.y - rect.top) + 0.5;
        if x < l || y < t || x >= r || y >= b {
            return false;
        }
        let radius = (self.radius * h).min((r - l) / 2.).min((b - t) / 2.);
        let dx = (radius - (x - l).min(r - x)).max(0.);
        let dy = (radius - (y - t).min(b - y)).max(0.);
        dx * dx + dy * dy <= radius * radius
    }
}

#[derive(Default)]
pub(crate) struct HitArea(Mutex<Option<Shape>>);

#[tauri::command]
pub(crate) fn island_shape(
    window: WebviewWindow,
    area: State<'_, HitArea>,
    bounds: [f64; 4],
    radius: f64,
) -> Result<(), &'static str> {
    if window.label() != "island" {
        return Err("Island only");
    }
    if !bounds.iter().all(|v| v.is_finite())
        || bounds[0] >= bounds[2]
        || bounds[1] >= bounds[3]
        || !(0.0..=0.5).contains(&radius)
    {
        return Err("Invalid island geometry");
    }
    *area.0.lock().map_err(|_| "Island unavailable")? = Some(Shape { bounds, radius });
    Ok(())
}

pub(crate) fn start(window: WebviewWindow) -> tauri::Result<()> {
    let handle = window.hwnd()?.0 as usize;
    std::thread::Builder::new().name("island-hit".into()).spawn(move || {
        let hwnd = HWND(handle as _);
        let area = window.state::<HitArea>();
        let mut previous = None;
        loop {
            // A click-through WebView gets no mousemove. Check locally so it
            // can become interactive again. No positions are emitted or saved.
            std::thread::sleep(Duration::from_millis(12));
            let Ok(snapshot) = area.0.lock().map(|v| *v) else { break };
            let Some(shape) = snapshot else { continue };
            let mut point = POINT::default();
            let mut rect = RECT::default();
            // SAFETY: these calls only inspect our window and fill stack values.
            unsafe {
                if GetWindowRect(hwnd, &mut rect).is_err() {
                    break;
                }
                if !IsWindowVisible(hwnd).as_bool() {
                    previous = None;
                    std::thread::sleep(Duration::from_millis(100));
                    continue;
                }
                if GetCursorPos(&mut point).is_err() {
                    continue;
                }
            }
            let inside = shape.contains(rect, point);
            if previous != Some(inside) && window.set_ignore_cursor_events(!inside).is_ok() {
                let _ = window.emit_to("island", "island-hover", inside);
                previous = Some(inside);
            }
        }
    })?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use windows::{
        Win32::UI::WindowsAndMessaging::{
            CreateWindowExW, DestroyWindow, GWL_EXSTYLE, GetWindowLongPtrW, SetWindowLongPtrW, WS_EX_LAYERED,
            WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW, WS_EX_TOPMOST, WS_EX_TRANSPARENT, WS_POPUP, WS_VISIBLE,
            WindowFromPoint,
        },
        core::w,
    };
    const SMALL: Shape = Shape {
        bounds: [186. / 540., 5. / 82., 354. / 540., 41. / 82.],
        radius: 11. / 82.,
    };
    const LARGE: Shape = Shape {
        bounds: [5. / 540., 5. / 82., 535. / 540., 75. / 82.],
        radius: 16. / 82.,
    };

    #[test]
    fn hit_area_follows_scale_and_negative_origins() {
        for scale in [1.0_f64, 1.25, 1.5, 1.75, 2.] {
            let px = |v: f64| (v * scale).round() as i32;
            let rect = RECT {
                left: -1920,
                top: -120,
                right: -1920 + px(540.),
                bottom: -120 + px(82.),
            };
            let at = |x, y| POINT {
                x: rect.left + px(x),
                y: rect.top + px(y),
            };
            assert!(SMALL.contains(rect, at(270., 23.)));
            assert!(!SMALL.contains(rect, at(186., 5.)));
            assert!(!SMALL.contains(rect, at(90., 23.)));
            assert!(LARGE.contains(rect, at(90., 23.)));
            assert!(!LARGE.contains(rect, at(5., 5.)));
        }
    }

    struct Fixture(HWND);
    impl Fixture {
        fn new(visible: bool) -> Self {
            let style = if visible { WS_POPUP | WS_VISIBLE } else { WS_POPUP };
            // Windows used only by this test. Never activate them or inject input.
            Self(unsafe {
                CreateWindowExW(
                    WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST,
                    w!("BUTTON"),
                    w!("StarDive test"),
                    style,
                    90,
                    120,
                    540,
                    82,
                    None,
                    None,
                    None,
                    None,
                )
                .unwrap()
            })
        }
    }
    impl Drop for Fixture {
        fn drop(&mut self) {
            unsafe {
                let _ = DestroyWindow(self.0);
            }
        }
    }

    #[test]
    #[ignore = "requires an interactive Windows desktop"]
    fn transparent_style_routes_to_lower_window() {
        let back = Fixture::new(true);
        let front = Fixture::new(true);
        let mut rect = RECT::default();
        unsafe {
            GetWindowRect(front.0, &mut rect).unwrap();
            let normal = GetWindowLongPtrW(front.0, GWL_EXSTYLE);
            // Mirror Tao’s Windows flags for set_ignore_cursor_events.
            let pass = normal | (WS_EX_TRANSPARENT | WS_EX_LAYERED).0 as isize;
            for (shape, x, y, expected) in [
                (SMALL, 270, 23, front.0),
                (SMALL, 90, 25, back.0),
                (LARGE, 90, 25, front.0),
                (SMALL, 90, 25, back.0),
                (SMALL, 270, 23, front.0),
                (SMALL, 186, 5, back.0),
            ] {
                let point = POINT {
                    x: rect.left + x,
                    y: rect.top + y,
                };
                let style = if shape.contains(rect, point) { normal } else { pass };
                SetWindowLongPtrW(front.0, GWL_EXSTYLE, style);
                assert_eq!(WindowFromPoint(point), expected);
            }
        }
    }
}
