//! Captured pixels to the frame that is sent, pure: D3D11 readback rows to a
//! packed BGRA image, the full-screen crop, the Private-mode composite (only
//! the target's own window captures on black, nothing else), downscaling,
//! and the 24-bit BGR rows the JPEG encoder takes.

use std::time::{Duration, Instant};

use freefall_client_core::backend::FrameCaptureTime;

/// Packed 8-bit BGRA, `width * 4` bytes per row.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Bgra {
    pub width: u32,
    pub height: u32,
    pub data: Vec<u8>,
}

/// Baseline long-edge cap for standard screens (1920x1080 stays native;
/// high-DPI logical downscaling never shrinks a capture below this floor).
pub const MAX_EDGE: u32 = 1920;

/// Upper bound on the longer edge for adaptive capture on 2K/4K/ultrawide
/// displays, aligned with the brain's high-resolution tier and well below the
/// 16 MP frame limit.
pub const ADAPTIVE_MAX_EDGE: u32 = 2560;

/// Upper bound on total pixels (~3.69 MP, i.e. 2560x1440) for adaptive capture.
pub const ADAPTIVE_MAX_PIXELS: u64 = 2560 * 1440;

/// Choose an adaptive long-edge cap for a captured image of `width x height`
/// physical pixels on a monitor with effective `dpi` (96 = 100% scaling).
///
/// - Never upscales small screens or private windows.
/// - Preserves 1:1 pixels on 1080p (including 125% DPI) and 2K @ 100%-125% DPI.
/// - Uses logical resolution at >=150% DPI (e.g. exact 2x2 half-size 1920x1080
///   on 4K@200%, 2560x1440 on 4K@150%, 2560x1440 on 5K@200%) without shrinking
///   below [`MAX_EDGE`].
/// - Caps huge 100%-DPI 4K/ultrawide monitors at [`ADAPTIVE_MAX_PIXELS`] and
///   [`ADAPTIVE_MAX_EDGE`].
pub fn adaptive_max_edge(width: u32, height: u32, dpi: u32) -> u32 {
    let long_edge = width.max(height);
    if width == 0 || height == 0 {
        return MAX_EDGE;
    }
    let mut target = long_edge.min(ADAPTIVE_MAX_EDGE);
    let pixels = width as u64 * height as u64;
    if pixels > ADAPTIVE_MAX_PIXELS {
        let scale = (ADAPTIVE_MAX_PIXELS as f64 / pixels as f64).sqrt();
        let area_long = (long_edge as f64 * scale).round().max(1.0) as u32;
        target = target.min(area_long);
    }
    if dpi >= 144 {
        let logical_long = ((long_edge as u64 * 96 + (dpi as u64 / 2)) / dpi as u64).max(1) as u32;
        target = target.min(logical_long.max(MAX_EDGE));
    }
    target.max(1)
}

/// Optional explicit cap from `STARDIVE_MAX_EDGE` (clamped to 320..=4096),
/// falling back to [`adaptive_max_edge`].
pub fn resolve_max_edge(width: u32, height: u32, dpi: u32, env_override: Option<&str>) -> u32 {
    if let Some(raw) = env_override
        && let Ok(edge) = raw.trim().parse::<u32>()
        && (320..=4096).contains(&edge)
    {
        return edge;
    }
    adaptive_max_edge(width, height, dpi)
}

/// Scale down until neither edge is over `max_edge` (box filter, aspect kept).
pub fn fit(src: Bgra, max_edge: u32) -> Bgra {
    let edge = max_edge.max(1);
    if src.height <= src.width.max(edge) || src.width == 0 {
        return downscale(src, edge);
    }
    // Fix the height directly. A narrow crop may already be one pixel wide.
    let width = ((src.width as u64 * edge as u64) / src.height as u64).max(1) as u32;
    resize(src, width, edge)
}

/// Whether a captured frame's content size has pixels to read. Windows
/// Graphics Capture sends 0x0 (or negative) sizes while a window is
/// minimized or being resized; such a frame is skipped.
pub fn has_pixels(width: i32, height: i32) -> bool {
    width > 0 && height > 0
}

const QPC_HNS_PER_SEC: i128 = 10_000_000;

/// Convert a WGC frame's `SystemRelativeTime` (100 ns QPC ticks) into a
/// conservative `Instant` lower bound using a `(now, qpc_now, qpc_freq)`
/// snapshot where `now` was sampled at or before `qpc_now`.
///
/// Returns `None` if any clock reading is non-positive, the frame timestamp is
/// in the future relative to `qpc_now`, or the elapsed age underflows `Instant`.
pub fn wgc_capture_instant(now: Instant, qpc_now: i64, qpc_freq: i64, system_relative_100ns: i64) -> Option<Instant> {
    if qpc_now <= 0 || qpc_freq <= 0 || system_relative_100ns <= 0 {
        return None;
    }
    let freq = qpc_freq as i128;
    let scaled_now = qpc_now as i128 * QPC_HNS_PER_SEC;
    let now_100ns_floor = scaled_now / freq;
    let frame_100ns = system_relative_100ns as i128;
    if frame_100ns > now_100ns_floor {
        return None;
    }
    let now_100ns_ceil = (scaled_now + (freq - 1)) / freq;
    let age_100ns = now_100ns_ceil - frame_100ns;
    let secs = u64::try_from(age_100ns / QPC_HNS_PER_SEC).ok()?;
    let nanos = ((age_100ns % QPC_HNS_PER_SEC) * 100) as u32;
    now.checked_sub(Duration::new(secs, nanos))
}

/// Whether `system_relative_100ns` is a valid positive WGC timestamp ahead of
/// `(qpc_now, qpc_freq)` that may be verified once later in the same grab.
pub fn wgc_is_leading(qpc_now: i64, qpc_freq: i64, system_relative_100ns: i64) -> bool {
    qpc_now > 0
        && qpc_freq > 0
        && system_relative_100ns > 0
        && (system_relative_100ns as i128) > (qpc_now as i128 * QPC_HNS_PER_SEC) / qpc_freq as i128
}

/// Verify a leading WGC timestamp once against a later `(now, qpc_now, qpc_freq)`
/// reading in the same grab, bounded by the first-grab `upper_bound`.
pub fn wgc_recheck_capture_instant(
    upper_bound: Instant,
    now: Instant,
    qpc_now: i64,
    qpc_freq: i64,
    system_relative_100ns: i64,
) -> Option<Instant> {
    if now < upper_bound {
        return None;
    }
    wgc_capture_instant(now, qpc_now, qpc_freq, system_relative_100ns).map(|at| at.min(upper_bound))
}

pub const FIRST_FRAME_POLL: Duration = Duration::from_millis(10);

/// Only a fresh clock sample can resolve a lead. Sleeping itself proves nothing.
pub fn wgc_resolve_lead(
    bound: Instant,
    rel: i64,
    (fetched_at, fetch, freq): (Instant, i64, i64),
    now: Instant,
    (counter, rate): (i64, i64),
    wait: impl FnOnce(Duration) -> Option<(Instant, i64, i64)>,
) -> Option<Instant> {
    if fetch <= 0 || fetched_at < bound || now < fetched_at || counter < fetch || rate != freq {
        return None;
    }
    if !wgc_is_leading(counter, freq, rel) {
        return wgc_recheck_capture_instant(bound, now, counter, freq, rel);
    }
    // Keep the fractional QPC tick until the final round up to nanoseconds.
    let gap = rel as i128 * freq as i128 - counter as i128 * QPC_HNS_PER_SEC;
    let nanos = u128::try_from(gap).ok()?.checked_mul(100)?.div_ceil(freq as u128);
    if nanos > FIRST_FRAME_POLL.as_nanos() {
        return None;
    }
    let (later, ticks, rate) = wait(Duration::from_nanos(nanos as u64))?;
    if later < now || rate != freq {
        return None;
    }
    wgc_recheck_capture_instant(bound, later, ticks, freq, rel)
}

/// Resolve the single-window capture timestamp for a private grab.
/// Non-single-window plans report `Unsupported`; a single-window plan needs
/// exactly one captured window with a known timestamp, otherwise `Unavailable`.
pub fn single_window_capture_time(
    plan_windows: Option<u32>,
    captured: impl IntoIterator<Item = Option<Instant>>,
) -> FrameCaptureTime {
    if plan_windows != Some(1) {
        return FrameCaptureTime::Unsupported;
    }
    let mut iter = captured.into_iter();
    match (iter.next(), iter.next()) {
        (Some(Some(at)), None) => FrameCaptureTime::Known(at),
        _ => FrameCaptureTime::Unavailable,
    }
}

impl Bgra {
    pub fn black(width: u32, height: u32) -> Bgra {
        let mut data = vec![0u8; width as usize * height as usize * 4];
        for px in data.chunks_exact_mut(4) {
            px[3] = 255;
        }
        Bgra { width, height, data }
    }

    /// Rows of a mapped staging texture (`row_pitch` bytes apart, padded).
    pub fn from_rows(width: u32, height: u32, row_pitch: usize, src: &[u8]) -> Result<Bgra, String> {
        let row = width as usize * 4;
        if row_pitch < row || src.len() < row_pitch * (height as usize).saturating_sub(1) + row {
            return Err("capture: short texture readback".into());
        }
        let mut data = Vec::with_capacity(row * height as usize);
        for y in 0..height as usize {
            data.extend_from_slice(&src[y * row_pitch..y * row_pitch + row]);
        }
        Ok(Bgra { width, height, data })
    }

    fn px(&self, x: u32, y: u32) -> &[u8] {
        let i = (y as usize * self.width as usize + x as usize) * 4;
        &self.data[i..i + 4]
    }
}

fn clamp_rect(r: [f64; 4], w: u32, h: u32) -> Option<[u32; 4]> {
    let x0 = r[0].floor().max(0.0) as i64;
    let y0 = r[1].floor().max(0.0) as i64;
    let x1 = ((r[0] + r[2]).ceil() as i64).min(w as i64);
    let y1 = ((r[1] + r[3]).ceil() as i64).min(h as i64);
    (x1 > x0 && y1 > y0).then_some([x0 as u32, y0 as u32, (x1 - x0) as u32, (y1 - y0) as u32])
}

/// The part of `src` (whose top-left pixel is at global `origin`) inside
/// `region` (global pixels).
pub fn crop(src: &Bgra, origin: [f64; 2], region: [f64; 4]) -> Result<Bgra, String> {
    let local = [region[0] - origin[0], region[1] - origin[1], region[2], region[3]];
    let [x, y, w, h] = clamp_rect(local, src.width, src.height).ok_or("capture: region outside the display")?;
    let mut data = Vec::with_capacity(w as usize * h as usize * 4);
    for row in y..y + h {
        let start = (row as usize * src.width as usize + x as usize) * 4;
        data.extend_from_slice(&src.data[start..start + w as usize * 4]);
    }
    Ok(Bgra {
        width: w,
        height: h,
        data,
    })
}

/// One captured window of the target: its pixels and where they sit
/// (global pixels, top-left), and the parts of it the plan keeps.
pub struct Layer<'a> {
    pub image: &'a Bgra,
    pub origin: [f64; 2],
    pub keep: [f64; 4],
}

/// Private mode: a black frame of `region`, with each layer's own pixels
/// painted inside its `keep` rect, bottom layer first. Pixels from anything
/// but these per-window captures never enter it.
pub fn composite(region: [f64; 4], layers: &[Layer]) -> Bgra {
    let w = region[2].round().max(1.0) as u32;
    let h = region[3].round().max(1.0) as u32;
    let mut out = Bgra::black(w, h);
    for l in layers {
        let local = [l.keep[0] - region[0], l.keep[1] - region[1], l.keep[2], l.keep[3]];
        let Some([x, y, kw, kh]) = clamp_rect(local, w, h) else {
            continue;
        };
        // Find contiguous source columns, then reuse each span across rows.
        let src_x = |ox: u32| region[0] + ox as f64 - l.origin[0];
        let mut ox = x;
        while ox < x + kw {
            let gx = src_x(ox);
            if !(0.0..l.image.width as f64).contains(&gx) {
                ox += 1;
                continue;
            }
            let sx = gx as u32;
            // Usually one run. With fractional origins the global-to-window
            // calculation can repeat or skip a column at a rounding boundary.
            let limit = (x + kw - ox).min(l.image.width - sx);
            let len = (1..limit).find(|&i| src_x(ox + i) as u32 != sx + i).unwrap_or(limit);
            let bytes = len as usize * 4;
            for oy in y..y + kh {
                let gy = region[1] + oy as f64 - l.origin[1];
                if !(0.0..l.image.height as f64).contains(&gy) {
                    continue;
                }
                let s = (gy as usize * l.image.width as usize + sx as usize) * 4;
                let d = (oy as usize * w as usize + ox as usize) * 4;
                let src = &l.image.data[s..s + bytes];
                let dst = &mut out.data[d..d + bytes];
                for (to, from) in dst.chunks_exact_mut(4).zip(src.chunks_exact(4)) {
                    to[..3].copy_from_slice(&from[..3]); // keep the frame opaque
                }
            }
            ox += len;
        }
    }
    out
}

// At 3840x2160 or 2160x3840 the default cap gives exact 2x2 boxes. Add all four
// samples before dividing so the box filter rounds only once.
fn half_size(src: &Bgra, width: u32, height: u32) -> Bgra {
    let mut data = vec![0u8; width as usize * height as usize * 4];
    let stride = src.width as usize * 4;
    for (y, row) in data.chunks_exact_mut(width as usize * 4).enumerate() {
        let start = 2 * y * stride;
        let (top, bottom) = src.data[start..start + 2 * stride].split_at(stride);
        let boxes = top.chunks_exact(8).zip(bottom.chunks_exact(8));
        for ((a, b), pixel) in boxes.zip(row.chunks_exact_mut(4)) {
            for c in 0..4 {
                let sum = a[c] as u16 + a[c + 4] as u16 + b[c] as u16 + b[c + 4] as u16;
                pixel[c] = (sum / 4) as u8;
            }
        }
    }
    Bgra { width, height, data }
}

/// Scale down to at most `max_width` wide (box filter), keeping the aspect.
pub fn downscale(src: Bgra, max_width: u32) -> Bgra {
    if src.width <= max_width {
        return src;
    }
    let w = max_width;
    let h = ((src.height as u64 * w as u64) / src.width as u64).max(1) as u32;
    resize(src, w, h)
}

// Round shared box edges to the nearest pixel boundary, keeping exact
// ties on the lower side. Flooring both edges can exclude the pixel at
// the box centre, where Mapping::to_global puts a click. For example,
// shrinking 4 pixels to 3 should sample [0], [1, 2], [3].
fn box_edge(i: u32, source: u32, target: u32) -> u64 {
    (i as u64 * source as u64 + (target as u64 - 1) / 2) / target as u64
}

fn resize(src: Bgra, w: u32, h: u32) -> Bgra {
    if src.width as u64 == 2 * w as u64 && src.height as u64 == 2 * h as u64 {
        return half_size(&src, w, h);
    }
    let mut data = vec![0u8; w as usize * h as usize * 4];
    for y in 0..h {
        let y0 = box_edge(y, src.height, h);
        let y1 = box_edge(y + 1, src.height, h);
        for x in 0..w {
            let x0 = box_edge(x, src.width, w);
            let x1 = box_edge(x + 1, src.width, w);
            let mut acc = [0u64; 4];
            for sy in y0..y1 {
                for sx in x0..x1 {
                    let p = src.px(sx as u32, sy as u32);
                    for c in 0..4 {
                        acc[c] += p[c] as u64;
                    }
                }
            }
            let n = (y1 - y0) * (x1 - x0);
            let i = (y as usize * w as usize + x as usize) * 4;
            for c in 0..4 {
                data[i + c] = (acc[c] / n) as u8;
            }
        }
    }
    Bgra {
        width: w,
        height: h,
        data,
    }
}

/// 24-bit BGR rows (GUID_WICPixelFormat24bppBGR), each padded to 4 bytes.
/// Returns the stride and the buffer.
pub fn to_bgr24(src: &Bgra) -> (u32, Vec<u8>) {
    let stride = (src.width as usize * 3).div_ceil(4) * 4;
    let mut out = vec![0u8; stride * src.height as usize];
    for y in 0..src.height as usize {
        for x in 0..src.width as usize {
            let s = (y * src.width as usize + x) * 4;
            let d = y * stride + x * 3;
            out[d..d + 3].copy_from_slice(&src.data[s..s + 3]);
        }
    }
    (stride as u32, out)
}

/// Why Windows.Graphics.Capture cannot start, or None when it can (public
/// #1266, from public #1013). `session`: this process's Windows session id;
/// `supported`: what `GraphicsCaptureSession::IsSupported` returned. The
/// check's own error is kept: it used to read as "not supported", which on
/// Windows 11 sent people looking at their Windows version. Session 0 (an
/// SSH or service logon) has no desktop to capture.
pub fn capture_unavailable(session: Option<u32>, supported: Result<bool, String>) -> Option<String> {
    if session == Some(0) {
        return Some(
            "capture: this process runs in Windows session 0 (an SSH or service logon), which has no desktop \
             to capture. Run stardive-windows from a signed-in desktop session, or use --fake"
                .into(),
        );
    }
    match supported {
        Ok(true) => None,
        Ok(false) => Some(
            "capture: Windows says screen capture (Windows.Graphics.Capture) is not available in this session. \
             It needs Windows 10 1903 or later and a desktop with a display driver: a remote, virtual or \
             locked-down session (no GPU or Basic Display Adapter only, capture blocked by policy) can turn it \
             off. Run stardive-windows from the signed-in desktop of this PC, or use --fake to check the rest"
                .into(),
        ),
        Err(e) => Some(format!(
            "capture: the Windows.Graphics.Capture check failed: {e}. Run stardive-windows from the signed-in \
             desktop of this PC, and include this line if you report it"
        )),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn capture_in_session_zero_names_the_session_not_the_windows_version() {
        let why = capture_unavailable(Some(0), Err("the specified service is not installed".into())).unwrap();
        assert!(why.contains("session 0"), "{why}");
        assert!(!why.contains("1903"), "{why}");
    }

    #[test]
    fn capture_reports_the_real_error_and_what_to_try() {
        assert_eq!(capture_unavailable(Some(7), Ok(true)), None);
        assert_eq!(capture_unavailable(None, Ok(true)), None);
        let off = capture_unavailable(Some(7), Ok(false)).unwrap();
        assert!(
            off.contains("not available in this session") && off.contains("--fake"),
            "{off}"
        );
        let why = capture_unavailable(Some(7), Err("Class not registered (0x80040154)".into())).unwrap();
        assert!(
            why.contains("0x80040154") && why.contains("check failed") && !why.contains("1903"),
            "{why}"
        );
        // A session id that cannot be read does not count as session 0.
        assert!(capture_unavailable(None, Ok(false)).unwrap().contains("not available"));
    }

    #[test]
    fn empty_capture_frames_have_no_pixels() {
        assert!(!has_pixels(0, 720));
        assert!(!has_pixels(1280, 0));
        assert!(!has_pixels(-1, -1));
        assert!(has_pixels(1280, 720));
    }

    #[test]
    fn fit_caps_the_height_of_portrait_frames() {
        // Capping only the width left the longer edge over the limit.
        for ((w, h), want) in [
            ((2160, 3840), (1080, 1920)), // was 1920x3413
            ((1600, 2560), (1200, 1920)), // was sent as it is
            ((1920, 2880), (1280, 1920)), // was sent as it is
            ((1, 2160), (1, 1920)),       // width cannot shrink any further
            ((2, 4096), (1, 1920)),
            ((1001, 3000), (640, 1920)), // round only the short edge
        ] {
            let out = fit(Bgra::black(w, h), MAX_EDGE);
            assert_eq!((out.width, out.height), want, "{w}x{h}");
        }
        // Landscape frames keep the size the width cap gave them.
        for ((w, h), want) in [
            ((3840, 2160), (1920, 1080)),
            ((3440, 1440), (1920, 803)),
            ((1920, 1080), (1920, 1080)),
            ((1080, 1920), (1080, 1920)),
        ] {
            let out = fit(Bgra::black(w, h), MAX_EDGE);
            assert_eq!((out.width, out.height), want, "{w}x{h}");
        }
    }

    #[test]
    fn fit_averages_rows_even_when_the_width_cannot_shrink() {
        let mut strip = Bgra::black(1, 4);
        for (i, px) in strip.data.chunks_exact_mut(4).enumerate() {
            px[0] = 20 * i as u8;
        }
        let out = fit(strip, 2);
        assert_eq!((out.width, out.height), (1, 2));
        assert_eq!(out.data, [10, 0, 0, 255, 50, 0, 0, 255]);
    }

    #[test]
    fn fit_keeps_both_edges_within_the_cap_and_the_aspect() {
        for w in 1..=40 {
            for h in 1..=40 {
                let src = Bgra::black(w, h);
                let out = fit(src.clone(), 16);
                let got = format!("{w}x{h} -> {}x{}", out.width, out.height);
                if w.max(h) <= 16 {
                    assert_eq!(out, src, "{got}");
                    continue;
                }
                if h <= w {
                    assert_eq!(out, downscale(src, 16), "{got}");
                }
                assert_eq!(out.width.max(out.height), 16, "{got}");
                assert!(out.width.min(out.height) >= 1, "{got}");
                let skew = (out.width * h).abs_diff(out.height * w);
                assert!(skew <= w.max(h), "{got}");
            }
        }
    }

    /// Frame pixel -> global point, the way the session maps a click on
    /// the frame it sent (`Mapping` in the core).
    fn click(region: [f64; 4], out: &Bgra, px: i64, py: i64) -> (f64, f64) {
        freefall_client_core::plan::Mapping {
            region,
            frame: [out.width, out.height],
        }
        .to_global(px, py)
        .unwrap()
    }

    #[test]
    fn fitted_pixels_include_the_desktop_pixel_a_click_reaches() {
        // A one-pixel mark on a QHD display, in both orientations. At 4:3
        // the centre of output pixel 1000 lands exactly on source pixel 1334.
        for (w, h, x, y) in [(2560, 1, 1000, 0), (1, 2560, 0, 1000)] {
            let mut src = Bgra::black(w, h);
            let region = [-2560.0, -1440.0, w as f64, h as f64];
            let (gx, gy) = click(region, &fit(src.clone(), MAX_EDGE), x, y);
            let sx = (gx.floor() - region[0]) as u32;
            let sy = (gy.floor() - region[1]) as u32;
            src.data[((sy * w + sx) * 4) as usize] = 240;
            let out = fit(src, MAX_EDGE);
            assert_eq!(out.px(x as u32, y as u32)[0], 120, "{w}x{h}");
        }
    }

    #[test]
    fn clicks_on_a_fitted_portrait_frame_land_on_both_axes() {
        // A 2160x3840 portrait monitor to the right of a 1920-wide one.
        let region = [1920.0, 0.0, 2160.0, 3840.0];
        let old = downscale(Bgra::black(2160, 3840), MAX_EDGE);
        assert_eq!((old.width, old.height), (1920, 3413));
        let out = fit(Bgra::black(2160, 3840), MAX_EDGE);
        assert_eq!((out.width, out.height), (1080, 1920));
        // Each frame pixel covers 2x2 screen pixels; its centre is +1.
        assert_eq!(click(region, &out, 0, 0), (1921.0, 1.0));
        assert_eq!(click(region, &out, 540, 960), (1920.0 + 1081.0, 1921.0));
        assert_eq!(click(region, &out, 1079, 1919), (1920.0 + 2159.0, 3839.0));
        // The bottom row of the frame reaches the bottom of the monitor,
        // and a point past the frame is refused rather than clamped.
        let map = freefall_client_core::plan::Mapping {
            region,
            frame: [out.width, out.height],
        };
        assert!(map.to_global(0, 1920).is_err());
        assert!(map.to_global(1080, 0).is_err());
        // A narrow crop that does not divide evenly keeps each axis on
        // its own scale: the last pixel still lands inside the region.
        let region = [0.0, 0.0, 1001.0, 3000.0];
        let out = fit(Bgra::black(1001, 3000), MAX_EDGE);
        assert_eq!((out.width, out.height), (640, 1920));
        let (x, y) = click(region, &out, 639, 1919);
        assert!((998.0..1001.0).contains(&x) && (2997.0..3000.0).contains(&y), "{x},{y}");
    }

    #[test]
    fn clicks_on_a_landscape_frame_map_as_before() {
        // Landscape frames are fitted exactly as the width-only cap did.
        let region = [0.0, 0.0, 3840.0, 2160.0];
        let out = fit(Bgra::black(3840, 2160), MAX_EDGE);
        assert_eq!(out, downscale(Bgra::black(3840, 2160), MAX_EDGE));
        assert_eq!((out.width, out.height), (1920, 1080));
        assert_eq!(click(region, &out, 0, 0), (1.0, 1.0));
        assert_eq!(click(region, &out, 960, 540), (1921.0, 1081.0));
        assert_eq!(click(region, &out, 1919, 1079), (3839.0, 2159.0));
        // A 1920x1080 screen is sent as it is: one frame pixel per point.
        let region = [-1920.0, 0.0, 1920.0, 1080.0];
        let out = fit(Bgra::black(1920, 1080), MAX_EDGE);
        assert_eq!((out.width, out.height), (1920, 1080));
        assert_eq!(click(region, &out, 100, 200), (-1820.0 + 0.5, 200.5));
    }

    fn solid(w: u32, h: u32, bgr: [u8; 3]) -> Bgra {
        let mut b = Bgra::black(w, h);
        for px in b.data.chunks_exact_mut(4) {
            px[..3].copy_from_slice(&bgr);
        }
        b
    }

    #[test]
    fn readback_strips_row_padding() {
        let mut rows = vec![0u8; 2 * 16];
        rows[..8].copy_from_slice(&[1, 2, 3, 4, 5, 6, 7, 8]);
        rows[16..24].copy_from_slice(&[9, 10, 11, 12, 13, 14, 15, 16]);
        let b = Bgra::from_rows(2, 2, 16, &rows).unwrap();
        assert_eq!(b.data, (1..=16).collect::<Vec<u8>>());
        assert!(Bgra::from_rows(2, 2, 4, &rows).is_err());
        assert!(Bgra::from_rows(2, 3, 16, &rows).is_err());
    }

    #[test]
    fn crop_takes_the_region_from_a_display_with_an_origin() {
        let mut d = solid(4, 2, [0, 0, 0]);
        let (x, y, width) = (3, 1, 4);
        d.data[(y * width + x) * 4] = 77; // pixel (3, 1)
        let c = crop(&d, [-4.0, 0.0], [-1.0, 1.0, 1.0, 1.0]).unwrap();
        assert_eq!((c.width, c.height, c.data[0]), (1, 1, 77));
        assert!(crop(&d, [0.0, 0.0], [10.0, 10.0, 5.0, 5.0]).is_err());
    }

    #[test]
    fn composite_holds_only_the_target_windows_on_black() {
        let red = solid(4, 4, [0, 0, 255]);
        let blue = solid(4, 4, [255, 0, 0]);
        // Region 10x6 at (100, 100). Red window at (101, 101), blue at (104, 102) on top of it.
        let layers = [
            Layer {
                image: &red,
                origin: [101.0, 101.0],
                keep: [101.0, 101.0, 4.0, 4.0],
            },
            Layer {
                image: &blue,
                origin: [104.0, 102.0],
                keep: [104.0, 102.0, 4.0, 4.0],
            },
        ];
        let out = composite([100.0, 100.0, 10.0, 6.0], &layers);
        let at = |x: usize, y: usize| out.data[(y * 10 + x) * 4..(y * 10 + x) * 4 + 3].to_vec();
        assert_eq!((out.width, out.height), (10, 6));
        assert_eq!(at(0, 0), vec![0, 0, 0], "padding is black");
        assert_eq!(at(1, 1), vec![0, 0, 255]);
        assert_eq!(at(4, 2), vec![255, 0, 0], "upper window wins");
        assert_eq!(at(9, 0), vec![0, 0, 0]);
        // A keep rect larger than the capture: the uncaptured part stays black.
        let small = solid(1, 1, [9, 9, 9]);
        let out = composite(
            [0.0, 0.0, 3.0, 1.0],
            &[Layer {
                image: &small,
                origin: [0.0, 0.0],
                keep: [0.0, 0.0, 3.0, 1.0],
            }],
        );
        assert_eq!(&out.data[..3], &[9, 9, 9]);
        assert_eq!(&out.data[4..7], &[0, 0, 0]);
    }

    #[test]
    fn composite_keeps_lower_pixels_outside_the_upper_capture() {
        let region = [-3.0, -1.0, 5.0, 3.0];
        let lower = solid(5, 3, [9, 7, 8]);
        let mut upper = solid(3, 2, [0, 7, 8]);
        for (i, pixel) in upper.data.chunks_exact_mut(4).enumerate() {
            pixel[0] = i as u8 + 1;
            pixel[3] = 0;
        }
        // The upper window's keep rect is larger than its captured pixels.
        let layers = [
            Layer {
                image: &lower,
                origin: [-3.0, -1.0],
                keep: region,
            },
            Layer {
                image: &upper,
                origin: [-2.0, -1.0],
                keep: region,
            },
        ];
        let out = composite(region, &layers);
        let expected = [9, 1, 2, 3, 9, 9, 4, 5, 6, 9, 9, 9, 9, 9, 9];
        let pixels: Vec<_> = expected.into_iter().flat_map(|blue| [blue, 7, 8, 255]).collect();
        assert_eq!(out.data, pixels);
    }

    #[test]
    fn composite_keeps_the_pixel_mapping_at_fractional_origins() {
        let mut image = solid(7, 1, [0, 0, 0]);
        for (i, pixel) in image.data.chunks_exact_mut(4).enumerate() {
            pixel[0] = i as u8 + 1;
        }
        let layer = Layer {
            image: &image,
            origin: [0.1, 0.0],
            keep: [1.1, 0.0, 5.0, 1.0],
        };
        // At x=4, (0.1 + 4) - 0.1 rounds just below 4, repeating column 3.
        let out = composite([0.1, 0.0, 7.0, 1.0], &[layer]);
        let blue: Vec<_> = out.data.chunks_exact(4).map(|p| p[0]).collect();
        assert_eq!(blue, [0, 2, 3, 4, 4, 6, 0]);
    }

    /// The per-pixel compositor `composite` replaced: one window lookup per
    /// pixel. The column runs must give the same bytes.
    fn composite_per_pixel(region: [f64; 4], layers: &[Layer]) -> Bgra {
        let w = region[2].round().max(1.0) as u32;
        let h = region[3].round().max(1.0) as u32;
        let mut out = Bgra::black(w, h);
        for l in layers {
            let local = [l.keep[0] - region[0], l.keep[1] - region[1], l.keep[2], l.keep[3]];
            let Some([x, y, kw, kh]) = clamp_rect(local, w, h) else {
                continue;
            };
            for oy in y..y + kh {
                for ox in x..x + kw {
                    let gx = region[0] + ox as f64 - l.origin[0];
                    let gy = region[1] + oy as f64 - l.origin[1];
                    if gx < 0.0 || gy < 0.0 || gx >= l.image.width as f64 || gy >= l.image.height as f64 {
                        continue;
                    }
                    let src = l.image.px(gx as u32, gy as u32);
                    let i = (oy as usize * w as usize + ox as usize) * 4;
                    out.data[i..i + 3].copy_from_slice(&src[..3]);
                }
            }
        }
        out
    }

    struct Rng(u64);

    impl Rng {
        fn next(&mut self) -> u64 {
            self.0 ^= self.0 << 13;
            self.0 ^= self.0 >> 7;
            self.0 ^= self.0 << 17;
            self.0
        }

        /// A whole number in [-span, span] plus a fraction. Region and
        /// origins share these fractions, so global-to-window positions land
        /// just below or above whole columns as often as they do on screen.
        fn coord(&mut self, span: u64) -> f64 {
            const FRACTIONS: [f64; 8] = [0.0, 0.0, 0.1, 0.2, 0.25, 0.3, 0.7, 0.9];
            let whole = (self.next() % (2 * span + 1)) as f64 - span as f64;
            whole + FRACTIONS[(self.next() % 8) as usize]
        }
    }

    #[test]
    fn composite_matches_the_per_pixel_mapping_on_random_layouts() {
        let mut r = Rng(0x9e37_79b9_7f4a_7c15);
        for _ in 0..2_000 {
            let region = [
                r.coord(50),
                r.coord(50),
                r.coord(30).abs() + 1.0,
                r.coord(20).abs() + 1.0,
            ];
            let images: Vec<Bgra> = (0..1 + r.next() % 3)
                .map(|_| {
                    let (w, h) = (1 + r.next() % 40, 1 + r.next() % 30);
                    let data = (0..w * h * 4).map(|_| r.next() as u8).collect();
                    Bgra {
                        width: w as u32,
                        height: h as u32,
                        data,
                    }
                })
                .collect();
            let layers: Vec<Layer> = images
                .iter()
                .map(|image| Layer {
                    image,
                    origin: [r.coord(60), r.coord(60)],
                    keep: [r.coord(60), r.coord(60), r.coord(45).abs(), r.coord(45).abs()],
                })
                .collect();
            assert_eq!(
                composite(region, &layers).data,
                composite_per_pixel(region, &layers).data,
                "region {region:?}"
            );
        }
    }

    #[test]
    fn downscale_keeps_aspect_and_averages() {
        let mut b = solid(4, 2, [0, 0, 0]);
        b.data[0] = 200; // (0,0) blue 200
        let d = downscale(b.clone(), 2);
        assert_eq!((d.width, d.height), (2, 1));
        assert_eq!(d.data[0], 50, "four pixels averaged");
        assert_eq!(downscale(b.clone(), 1920), b, "small frames untouched");
    }

    #[test]
    fn half_size_averages_all_four_channels_once_per_box() {
        let mut src = Bgra::black(4, 4);
        for (i, pixel) in src.data.chunks_exact_mut(4).enumerate() {
            let v = i as u8;
            pixel.copy_from_slice(&[v, 255 - v, 255, v * 13]);
        }
        // First blue box sums to 1 + 11. Averaging each row first would give 2.
        src.data[5 * 4] = 7;
        let small = downscale(src, 2);
        assert_eq!((small.width, small.height), (2, 2));
        assert_eq!(
            small.data,
            [3, 252, 255, 32, 4, 250, 255, 58, 10, 244, 255, 136, 12, 242, 255, 162]
        );
    }

    #[test]
    fn almost_half_size_includes_the_last_row_and_column() {
        for (w, h, expected) in [(3, 4, 63), (4, 5, 42), (5, 5, 28)] {
            let mut src = Bgra::black(w, h);
            let last = src.data.len() - 4;
            src.data[last] = 255;
            let small = downscale(src, 2);
            assert_eq!((small.width, small.height), (2, 2));
            assert_eq!(small.data[12], expected);
        }
    }

    #[test]
    fn fit_averages_exact_portrait_boxes_but_keeps_an_odd_edge() {
        // Height sets the cap. The odd-width case has a three-pixel
        // last column, even though the height halves exactly.
        for (width, expected) in [(4, [63, 32, 1, 255]), (5, [42, 21, 0, 255])] {
            let mut src = Bgra::black(width, 6);
            let last = src.data.len() - 4;
            src.data[last..].copy_from_slice(&[255, 128, 4, 255]);
            let out = fit(src, 3);
            assert_eq!((out.width, out.height), (2, 3));
            assert_eq!(&out.data[20..], &expected);
        }
    }

    #[test]
    fn bgr24_rows_are_padded_to_four_bytes() {
        let (stride, buf) = to_bgr24(&solid(3, 2, [1, 2, 3]));
        assert_eq!(stride, 12);
        assert_eq!(&buf[..9], &[1, 2, 3, 1, 2, 3, 1, 2, 3]);
        assert_eq!(buf.len(), 24);
    }

    #[test]
    fn wgc_capture_instant_computes_conservative_bound_and_rejects_invalid_times() {
        let now = Instant::now();
        let freq_10m = 10_000_000i64;

        // 68 ms and 49 ms older than `now` (exact 10 MHz QPC).
        let qpc_now = 500 * freq_10m;
        let rel_68ms_ago = qpc_now - 680_000;
        let t68 = wgc_capture_instant(now, qpc_now, freq_10m, rel_68ms_ago).unwrap();
        assert_eq!(now.duration_since(t68), Duration::from_millis(68));

        let rel_49ms_ago = qpc_now - 490_000;
        let t49 = wgc_capture_instant(now, qpc_now, freq_10m, rel_49ms_ago).unwrap();
        assert_eq!(now.duration_since(t49), Duration::from_millis(49));

        // Exact current tick returns `now` without falsely rejecting as future.
        assert_eq!(wgc_capture_instant(now, qpc_now, freq_10m, qpc_now), Some(now));

        // Non-10MHz frequency rounds `now` up by at most 100 ns (conservative lower bound),
        // and large uptime values do not overflow 64-bit arithmetic.
        let freq_3m = 3_000_000i64;
        let big_qpc = 100 * 86_400 * freq_3m + 1; // 100 days + 1/3 us
        let floor_100ns = ((big_qpc as i128 * 10_000_000) / freq_3m as i128) as i64;
        let t_non10 = wgc_capture_instant(now, big_qpc, freq_3m, floor_100ns - 250_000).unwrap();
        assert_eq!(now.duration_since(t_non10), Duration::from_nanos(25_000_100));

        // Future, zero, negative, and invalid frequency readings must be rejected.
        assert_eq!(wgc_capture_instant(now, qpc_now, freq_10m, qpc_now + 1), None);
        assert_eq!(wgc_capture_instant(now, big_qpc, freq_3m, floor_100ns + 1), None);
        assert_eq!(wgc_capture_instant(now, qpc_now, freq_10m, 0), None);
        assert_eq!(wgc_capture_instant(now, qpc_now, freq_10m, -100), None);
        assert_eq!(wgc_capture_instant(now, 0, freq_10m, 100), None);
        assert_eq!(wgc_capture_instant(now, -1, freq_10m, 100), None);
        assert_eq!(wgc_capture_instant(now, qpc_now, 0, 100), None);
        assert_eq!(wgc_capture_instant(now, qpc_now, -1, 100), None);
    }

    #[test]
    fn single_window_capture_time_requires_one_known_window_timestamp() {
        let t = Instant::now();
        assert_eq!(
            single_window_capture_time(Some(1), [Some(t)]),
            FrameCaptureTime::Known(t)
        );
        assert_eq!(
            single_window_capture_time(Some(1), [None]),
            FrameCaptureTime::Unavailable
        );
        assert_eq!(single_window_capture_time(Some(1), []), FrameCaptureTime::Unavailable);
        assert_eq!(
            single_window_capture_time(Some(1), [Some(t), Some(t)]),
            FrameCaptureTime::Unavailable
        );
        assert_eq!(
            single_window_capture_time(Some(2), [Some(t), Some(t)]),
            FrameCaptureTime::Unsupported
        );
        assert_eq!(
            single_window_capture_time(None, [Some(t)]),
            FrameCaptureTime::Unsupported
        );
    }

    #[test]
    fn wgc_waits_only_for_remaining_lead_and_requires_real_progress() {
        let bound = Instant::now();
        let now = bound + Duration::from_millis(2);
        let freq = 10_000_000;
        let rel = 500 * freq;
        let fetch = (bound, rel - 110_000, freq);
        let resolve = |gap, after| {
            wgc_resolve_lead(bound, rel, fetch, now, (rel - gap, freq), |delay| {
                assert_eq!(delay, Duration::from_nanos(gap as u64 * 100));
                after
            })
        };
        for gap in [43_550, 67_300, 100_000] {
            let later = now + Duration::from_millis(10);
            assert_eq!(resolve(gap, Some((later, rel, freq))), Some(bound));
            for bad in [
                None,
                Some((later, rel - 1, freq)),
                Some((bound, rel, freq)),
                Some((later, rel, freq + 1)),
            ] {
                assert_eq!(resolve(gap, bad), None);
            }
        }
        for (gap, expected) in [(0, Some(bound)), (100_001, None)] {
            assert_eq!(
                wgc_resolve_lead(bound, rel, fetch, now, (rel - gap, freq), |_| panic!("unexpected wait")),
                expected
            );
        }
        for invalid in [
            (now, 0, freq),
            (now, rel - 1, freq),
            (now + Duration::from_nanos(1), rel - 3, freq),
        ] {
            assert_eq!(
                wgc_resolve_lead(bound, rel, invalid, now, (rel - 2, freq), |_| panic!("clock rollback")),
                None
            );
        }
        // One tick at 3 MHz takes 333 1/3 ns.
        assert_eq!(
            wgc_resolve_lead(
                bound,
                10_000_000,
                (bound, 2_999_998, 3_000_000),
                now,
                (2_999_999, 3_000_000),
                |delay| {
                    assert_eq!(delay, Duration::from_nanos(334));
                    Some((now + delay, 3_000_000, 3_000_000))
                }
            ),
            Some(bound)
        );
    }

    #[test]
    fn wgc_leading_recheck_bounds_and_rejections() {
        let freq_10m = 10_000_000i64;
        let grab_started = Instant::now();
        let fetch_now = grab_started + Duration::from_micros(300);
        let qpc_fetch = 500 * freq_10m;

        // Real Windows 11 Chrome WGC leads (in 100 ns ticks): unresolved at -1 tick,
        // resolved at exact or later tick without advancing past first-grab upper bound.
        for lead_100ns in [1_576i64, 9_050, 23_120, 37_270, 80_840] {
            let rel = qpc_fetch + lead_100ns;
            assert_eq!(wgc_capture_instant(fetch_now, qpc_fetch, freq_10m, rel), None);
            assert!(wgc_is_leading(qpc_fetch, freq_10m, rel));

            for (recheck_qpc, want) in [
                (rel - 1, FrameCaptureTime::Unavailable),
                (rel, FrameCaptureTime::Known(grab_started)),
                (qpc_fetch + 120_000, FrameCaptureTime::Known(grab_started)),
            ] {
                let got = wgc_recheck_capture_instant(
                    grab_started,
                    grab_started + Duration::from_millis(12),
                    recheck_qpc,
                    freq_10m,
                    rel,
                );
                assert_eq!(single_window_capture_time(Some(1), [got]), want);
            }
        }

        // Non-10MHz +100 ns lead resolves once QPC advances by one tick.
        let freq_3m = 3_000_000i64;
        let qpc_3m = 100 * 86_400 * freq_3m + 1;
        let floor_100ns = ((qpc_3m as i128 * 10_000_000) / freq_3m as i128) as i64;
        assert!(wgc_is_leading(qpc_3m, freq_3m, floor_100ns + 1));
        assert_eq!(
            wgc_recheck_capture_instant(
                grab_started,
                grab_started + Duration::from_millis(2),
                qpc_3m + 1,
                freq_3m,
                floor_100ns + 1,
            ),
            Some(grab_started)
        );

        // Preemption between Instant::now() and QPC stays conservative (< upper_bound).
        let rel = qpc_fetch + 23_120;
        let recheck_now = grab_started + Duration::from_millis(5);
        let preempt_qpc = qpc_fetch + 250_000;
        if let Some(earlier) = wgc_capture_instant(recheck_now, preempt_qpc, freq_10m, rel) {
            assert!(earlier < grab_started);
            assert_eq!(
                wgc_recheck_capture_instant(grab_started, recheck_now, preempt_qpc, freq_10m, rel),
                Some(earlier)
            );
        }

        // Non-leading or invalid readings never qualify as leading or valid rechecks.
        for (qpc, freq, ts) in [
            (qpc_fetch, freq_10m, qpc_fetch),
            (qpc_fetch, freq_10m, qpc_fetch - 1),
            (qpc_fetch, freq_10m, 0),
            (qpc_fetch, freq_10m, -100),
            (0, freq_10m, 100),
            (-1, freq_10m, 100),
            (qpc_fetch, 0, 100),
            (qpc_fetch, -1, 100),
        ] {
            assert!(!wgc_is_leading(qpc, freq, ts));
        }
        for (now, qpc, freq) in [
            (grab_started, qpc_fetch, freq_10m),
            (grab_started, 0, freq_10m),
            (grab_started, qpc_fetch + 50_000, 0),
        ] {
            assert_eq!(wgc_recheck_capture_instant(grab_started, now, qpc, freq, rel), None);
        }
        if let Some(earlier) = grab_started.checked_sub(Duration::from_millis(1)) {
            assert_eq!(
                wgc_recheck_capture_instant(grab_started, earlier, qpc_fetch + 50_000, freq_10m, rel),
                None
            );
        }
    }

    #[test]
    fn adaptive_resolution_scales_by_dpi_and_pixel_budget() {
        // Small and 1080p screens stay 1:1 native (including 125% DPI).
        assert_eq!(adaptive_max_edge(1366, 768, 96), 1366);
        assert_eq!(adaptive_max_edge(1920, 1080, 96), 1920);
        assert_eq!(adaptive_max_edge(1920, 1080, 120), 1920);
        assert_eq!(adaptive_max_edge(1080, 1920, 96), 1920);

        // 2K @ 100%-125% keeps full 2560x1440; @ 150% drops cleanly to 1920.
        assert_eq!(adaptive_max_edge(2560, 1440, 96), 2560);
        assert_eq!(adaptive_max_edge(2560, 1440, 120), 2560);
        assert_eq!(adaptive_max_edge(2560, 1440, 144), 1920);

        // 4K: @200% hits exact 2x2 half-size 1920; @150% and @100% cap at 2560.
        assert_eq!(adaptive_max_edge(3840, 2160, 192), 1920);
        assert_eq!(adaptive_max_edge(3840, 2160, 144), 2560);
        assert_eq!(adaptive_max_edge(3840, 2160, 96), 2560);

        // Ultrawide & 5K cap cleanly within 2560 long edge / 3.69 MP.
        assert_eq!(adaptive_max_edge(3440, 1440, 96), 2560);
        assert_eq!(adaptive_max_edge(5120, 2880, 192), 2560);

        // Small private window on 4K@200% stays untouched native size.
        assert_eq!(adaptive_max_edge(418, 675, 192), 675);

        // Env override takes precedence when valid, ignored when out of range.
        assert_eq!(resolve_max_edge(3840, 2160, 192, Some("1280")), 1280);
        assert_eq!(resolve_max_edge(3840, 2160, 192, Some("99999")), 1920);
        assert_eq!(resolve_max_edge(3840, 2160, 192, None), 1920);
    }
}
