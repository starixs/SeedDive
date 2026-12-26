//! Cross-platform `32x32` privacy-masked tile grid downsampler, fine-grained change
//! detector (Plan A: pure Rust CPU), and Gate 3 `64x64` ROI patch mutation guard.
//!
//! Pixel & tile semantics align 1:1 with macOS `MetalTileDiffer` (PR #434) and
//! Python `src/freefall/skydive/vision.py`:
//! - Exact `32x32` RGB grid (`3072` raw bytes, `4096`-char Base64) + BT.601 luma
//!   `(r * 299 + g * 587 + b * 114 + 500) / 1000`.
//! - Coarse tile thresholds: luma delta >= 12, RGB max-channel delta >= 12.
//! - Fine-grained per-tile `max_delta` & `changed_pixels` against the committed
//!   baseline frame so tiny UI updates (calculator digits, checkboxes) are never
//!   washed out by a `32x32` tile mean.

/// Fixed Skydive tile grid columns (aligned with `vision.py` & `MetalTileDiff.swift`).
pub const TILE_GRID_COLS: usize = 32;
/// Fixed Skydive tile grid rows.
pub const TILE_GRID_ROWS: usize = 32;
/// Total tiles (`32 * 32 = 1024`).
pub const TILE_GRID_TILES: usize = TILE_GRID_COLS * TILE_GRID_ROWS;
/// Tightly packed RGB payload size (`1024 * 3 = 3072` bytes).
pub const TILE_GRID_RGB_BYTES: usize = TILE_GRID_TILES * 3;
/// Tightly packed BT.601 luma size (`1024` bytes).
pub const TILE_GRID_LUMA_BYTES: usize = TILE_GRID_TILES;

pub const DEFAULT_LUMA_THRESHOLD: u8 = 12;
pub const DEFAULT_RGB_THRESHOLD: u8 = 12;
/// Per-pixel channel delta counted toward fine-grained small-change detection.
pub const FINE_PIXEL_DELTA_THRESHOLD: u8 = 12;
/// Minimum per-tile peak pixel delta to flag a small UI change (e.g. calculator digit).
pub const FINE_TILE_MAX_DELTA_THRESHOLD: u8 = 24;
/// Minimum changed pixels inside a tile to avoid 1-2px subpixel/cursor noise.
pub const FINE_TILE_MIN_PIXELS: u32 = 4;
/// Maximum number of sparse fine-changed tile entries sent over the wire per frame.
pub const MAX_DIFF_TILES: usize = 32;
/// Protocol cap on per-tile changed bounding-box span width/height.
const MAX_DIFF_TILE_SPAN: u32 = 16_384;

/// Deterministically sort sparse `diff_tiles` by `(changed_px DESC, max_delta DESC, tile_idx ASC)`
/// and truncate to `MAX_DIFF_TILES`, returning `true` if more than `MAX_DIFF_TILES` tiles changed.
pub fn finalize_diff_tiles(raw: &mut Vec<[u32; 5]>) -> bool {
    raw.sort_unstable_by(|a, b| {
        b[1].cmp(&a[1])
            .then_with(|| b[2].cmp(&a[2]))
            .then_with(|| a[0].cmp(&b[0]))
    });
    let overflow = raw.len() > MAX_DIFF_TILES;
    if overflow {
        raw.truncate(MAX_DIFF_TILES);
    }
    overflow
}

/// Half-open pixel rectangle `[x0, x1) x [y0, y1)` in top-left frame pixel space.
#[repr(C)]
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct TilePixelRect {
    pub x0: i32,
    pub y0: i32,
    pub x1: i32,
    pub y1: i32,
}

impl TilePixelRect {
    pub const fn new(x0: i32, y0: i32, x1: i32, y1: i32) -> Self {
        Self { x0, y0, x1, y1 }
    }

    #[inline]
    pub const fn contains(&self, x: i32, y: i32) -> bool {
        x >= self.x0 && x < self.x1 && y >= self.y0 && y < self.y1
    }

    pub fn from_xywh(rect: [i32; 4], width: u32, height: u32) -> Option<Self> {
        let w = width as i32;
        let h = height as i32;
        let x0 = rect[0].clamp(0, w);
        let y0 = rect[1].clamp(0, h);
        let x1 = rect[0].saturating_add(rect[2]).clamp(0, w);
        let y1 = rect[1].saturating_add(rect[3]).clamp(0, h);
        (x1 > x0 && y1 > y0).then_some(Self { x0, y0, x1, y1 })
    }
}

/// Which backend computed a [`TileDiffSummary`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TileDiffBackendKind {
    Cpu,
    D3d11Gpu,
}

impl TileDiffBackendKind {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Cpu => "cpu",
            Self::D3d11Gpu => "gpu",
        }
    }
}

/// Output of one privacy-masked `32x32` tile reduction + coarse & fine frame diff pass.
#[derive(Debug, Clone, PartialEq)]
pub struct TileDiffSummary {
    /// Tightly packed `32x32` RGB bytes (`3072` bytes).
    pub rgb: Vec<u8>,
    /// BT.601 luma bytes (`1024` bytes), matching Pillow `convert("L")` and Swift Metal.
    pub luma: Vec<u8>,
    /// Per-tile peak pixel channel delta (`1024` bytes) against committed baseline.
    pub tile_max_delta: Vec<u8>,
    /// Fraction of `32x32` luma tiles differing by >= `DEFAULT_LUMA_THRESHOLD` (`0.0..=1.0`).
    pub luma_change_ratio: f64,
    /// Fraction of `32x32` RGB tiles with max channel delta >= `DEFAULT_RGB_THRESHOLD` (`0.0..=1.0`).
    pub rgb_change_ratio: f64,
    /// Global maximum pixel channel delta across all unmasked pixels.
    pub max_delta: u8,
    /// Number of tiles that triggered the fine-grained small-change detector.
    pub fine_changed_tiles: u32,
    /// True when initial frame, coarse tile diff, or fine-grained small-change triggered.
    pub changed: bool,
    /// Tight `[x, y, w, h]` pixel bounding box of changed tiles, or `None` when unchanged.
    pub changed_rect: Option<[i64; 4]>,
    /// Up to `MAX_DIFF_TILES` sparse changed 32x32 tile summaries sorted by `changed_px` descending:
    /// `[tile_idx, changed_px, max_delta, span_w, span_h]`.
    pub diff_tiles: Vec<[u32; 5]>,
    /// True when more than `MAX_DIFF_TILES` tiles changed (or on initial/resized frame).
    pub diff_tile_overflow: bool,
    pub backend: TileDiffBackendKind,
}

impl TileDiffSummary {
    /// Standard RFC 4648 Base64 of the `3072`-byte RGB grid (exact `4096` ASCII chars).
    pub fn base64_rgb(&self) -> String {
        encode_base64(&self.rgb)
    }

    /// Clone the `32x32` RGB/Luma payload as an unchanged heartbeat frame (`0.0` diff ratios).
    pub fn as_unchanged(&self) -> Self {
        Self {
            rgb: self.rgb.clone(),
            luma: self.luma.clone(),
            tile_max_delta: vec![0u8; TILE_GRID_TILES],
            luma_change_ratio: 0.0,
            rgb_change_ratio: 0.0,
            max_delta: 0,
            fine_changed_tiles: 0,
            changed: false,
            changed_rect: None,
            diff_tiles: Vec::new(),
            diff_tile_overflow: false,
            backend: self.backend,
        }
    }
}

/// Pure-Rust standard Base64 encoder (avoids extra workspace crates).
pub fn encode_base64(bytes: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(bytes.len().div_ceil(3) * 4);
    let mut i = 0;
    while i + 3 <= bytes.len() {
        let n = ((bytes[i] as u32) << 16) | ((bytes[i + 1] as u32) << 8) | (bytes[i + 2] as u32);
        out.push(TABLE[((n >> 18) & 0x3F) as usize] as char);
        out.push(TABLE[((n >> 12) & 0x3F) as usize] as char);
        out.push(TABLE[((n >> 6) & 0x3F) as usize] as char);
        out.push(TABLE[(n & 0x3F) as usize] as char);
        i += 3;
    }
    let rem = bytes.len() - i;
    if rem == 1 {
        let n = (bytes[i] as u32) << 16;
        out.push(TABLE[((n >> 18) & 0x3F) as usize] as char);
        out.push(TABLE[((n >> 12) & 0x3F) as usize] as char);
        out.push('=');
        out.push('=');
    } else if rem == 2 {
        let n = ((bytes[i] as u32) << 16) | ((bytes[i + 1] as u32) << 8);
        out.push(TABLE[((n >> 18) & 0x3F) as usize] as char);
        out.push(TABLE[((n >> 12) & 0x3F) as usize] as char);
        out.push(TABLE[((n >> 6) & 0x3F) as usize] as char);
        out.push('=');
    }
    out
}

#[inline]
pub const fn rgb_to_bt601_luma(r: u8, g: u8, b: u8) -> u8 {
    (((r as u32) * 299 + (g as u32) * 587 + (b as u32) * 114 + 500) / 1000) as u8
}

#[inline]
fn pixel_masked(x: i32, y: i32, redacted: &[TilePixelRect], allowed: Option<&[TilePixelRect]>) -> bool {
    if let Some(allow) = allowed
        && !allow.iter().any(|r| r.contains(x, y))
    {
        return true;
    }
    redacted.iter().any(|r| r.contains(x, y))
}

/// Compute `32x32` privacy-masked RGB/luma tile grid and fine-grained per-pixel diff
/// directly over a tightly packed top-down BGRA buffer (`width * height * 4` bytes).
#[allow(clippy::too_many_arguments)]
pub fn compute_cpu_tile_diff(
    bgra: &[u8],
    width: u32,
    height: u32,
    redacted: &[TilePixelRect],
    allowed: Option<&[TilePixelRect]>,
    prev_bgra: Option<&[u8]>,
    baseline_rgb: Option<&[u8]>,
    baseline_luma: Option<&[u8]>,
) -> TileDiffSummary {
    let w = width as usize;
    let h = height as usize;
    let mut rgb = vec![0u8; TILE_GRID_RGB_BYTES];
    let mut luma = vec![0u8; TILE_GRID_LUMA_BYTES];
    let mut tile_max_delta = vec![0u8; TILE_GRID_TILES];

    if w == 0 || h == 0 || bgra.len() < w * h * 4 {
        return TileDiffSummary {
            rgb,
            luma,
            tile_max_delta,
            luma_change_ratio: 1.0,
            rgb_change_ratio: 1.0,
            max_delta: 255,
            fine_changed_tiles: TILE_GRID_TILES as u32,
            changed: true,
            changed_rect: (width > 0 && height > 0).then_some([0, 0, i64::from(width), i64::from(height)]),
            diff_tiles: Vec::new(),
            diff_tile_overflow: true,
            backend: TileDiffBackendKind::Cpu,
        };
    }

    let has_baseline = baseline_rgb.is_some_and(|b| b.len() == TILE_GRID_RGB_BYTES)
        && baseline_luma.is_some_and(|b| b.len() == TILE_GRID_LUMA_BYTES);
    let prev_pixels = prev_bgra.filter(|p| p.len() >= w * h * 4);
    let has_masks = !redacted.is_empty() || allowed.is_some();
    let stride = w * 4;

    let mut luma_changed = 0u32;
    let mut rgb_changed = 0u32;
    let mut fine_changed_tiles = 0u32;
    let mut global_max_delta = 0u8;
    let mut raw_diff_tiles: Vec<[u32; 5]> = Vec::new();

    let mut min_gx = usize::MAX;
    let mut min_gy = usize::MAX;
    let mut max_gx = 0usize;
    let mut max_gy = 0usize;
    let mut any_tile_changed = false;

    for gy in 0..TILE_GRID_ROWS {
        let y0 = (gy * h) / TILE_GRID_ROWS;
        let y1 = (((gy + 1) * h) / TILE_GRID_ROWS).max(y0 + 1).min(h);
        for gx in 0..TILE_GRID_COLS {
            let x0 = (gx * w) / TILE_GRID_COLS;
            let x1 = (((gx + 1) * w) / TILE_GRID_COLS).max(x0 + 1).min(w);

            let mut sr = 0u64;
            let mut sg = 0u64;
            let mut sb = 0u64;
            let mut peak_delta = 0u8;
            let mut fine_pixels = 0u32;
            let mut min_px = usize::MAX;
            let mut max_px = 0usize;
            let mut min_py = usize::MAX;
            let mut max_py = 0usize;

            if !has_masks {
                if let Some(prev) = prev_pixels {
                    for py in y0..y1 {
                        let row = py * stride;
                        for px in x0..x1 {
                            let o = row + px * 4;
                            let cb = bgra[o];
                            let cg = bgra[o + 1];
                            let cr = bgra[o + 2];
                            sb += cb as u64;
                            sg += cg as u64;
                            sr += cr as u64;

                            let db = cb.abs_diff(prev[o]);
                            let dg = cg.abs_diff(prev[o + 1]);
                            let dr = cr.abs_diff(prev[o + 2]);
                            let d = dr.max(dg).max(db);
                            if d > peak_delta {
                                peak_delta = d;
                            }
                            if d >= FINE_PIXEL_DELTA_THRESHOLD {
                                fine_pixels += 1;
                                if px < min_px {
                                    min_px = px;
                                }
                                if px > max_px {
                                    max_px = px;
                                }
                                if py < min_py {
                                    min_py = py;
                                }
                                if py > max_py {
                                    max_py = py;
                                }
                            }
                        }
                    }
                } else {
                    for py in y0..y1 {
                        let row = py * stride;
                        for px in x0..x1 {
                            let o = row + px * 4;
                            sb += bgra[o] as u64;
                            sg += bgra[o + 1] as u64;
                            sr += bgra[o + 2] as u64;
                        }
                    }
                }
            } else {
                for py in y0..y1 {
                    let row = py * stride;
                    let py_i = py as i32;
                    for px in x0..x1 {
                        if pixel_masked(px as i32, py_i, redacted, allowed) {
                            continue;
                        }
                        let o = row + px * 4;
                        let cb = bgra[o];
                        let cg = bgra[o + 1];
                        let cr = bgra[o + 2];
                        sb += cb as u64;
                        sg += cg as u64;
                        sr += cr as u64;

                        if let Some(prev) = prev_pixels {
                            let db = cb.abs_diff(prev[o]);
                            let dg = cg.abs_diff(prev[o + 1]);
                            let dr = cr.abs_diff(prev[o + 2]);
                            let d = dr.max(dg).max(db);
                            if d > peak_delta {
                                peak_delta = d;
                            }
                            if d >= FINE_PIXEL_DELTA_THRESHOLD {
                                fine_pixels += 1;
                                if px < min_px {
                                    min_px = px;
                                }
                                if px > max_px {
                                    max_px = px;
                                }
                                if py < min_py {
                                    min_py = py;
                                }
                                if py > max_py {
                                    max_py = py;
                                }
                            }
                        }
                    }
                }
            }

            let count = ((x1 - x0) * (y1 - y0)) as u64;
            let half = count / 2;
            let r = ((sr + half) / count).min(255) as u8;
            let g = ((sg + half) / count).min(255) as u8;
            let b = ((sb + half) / count).min(255) as u8;
            let l = rgb_to_bt601_luma(r, g, b);

            let idx = gy * TILE_GRID_COLS + gx;
            let o = idx * 3;
            rgb[o] = r;
            rgb[o + 1] = g;
            rgb[o + 2] = b;
            luma[idx] = l;
            tile_max_delta[idx] = peak_delta;
            if peak_delta > global_max_delta {
                global_max_delta = peak_delta;
            }

            if has_baseline {
                let bl = baseline_luma.unwrap()[idx];
                let brgb = baseline_rgb.unwrap();
                let l_diff = l.abs_diff(bl) >= DEFAULT_LUMA_THRESHOLD;
                let c_diff = r
                    .abs_diff(brgb[o])
                    .max(g.abs_diff(brgb[o + 1]))
                    .max(b.abs_diff(brgb[o + 2]))
                    >= DEFAULT_RGB_THRESHOLD;
                let fine_diff = peak_delta >= FINE_TILE_MAX_DELTA_THRESHOLD && fine_pixels >= FINE_TILE_MIN_PIXELS;

                if l_diff {
                    luma_changed += 1;
                }
                if c_diff {
                    rgb_changed += 1;
                }
                if fine_diff {
                    fine_changed_tiles += 1;
                }
                if l_diff || c_diff || fine_diff {
                    any_tile_changed = true;
                    min_gx = min_gx.min(gx);
                    min_gy = min_gy.min(gy);
                    max_gx = max_gx.max(gx);
                    max_gy = max_gy.max(gy);
                    if fine_pixels > 0 && max_px >= min_px && max_py >= min_py {
                        let span_w = ((max_px - min_px + 1) as u32).clamp(1, MAX_DIFF_TILE_SPAN);
                        let span_h = ((max_py - min_py + 1) as u32).clamp(1, MAX_DIFF_TILE_SPAN);
                        raw_diff_tiles.push([idx as u32, fine_pixels, u32::from(peak_delta), span_w, span_h]);
                    }
                }
            }
        }
    }

    if !has_baseline {
        return TileDiffSummary {
            rgb,
            luma,
            tile_max_delta,
            luma_change_ratio: 1.0,
            rgb_change_ratio: 1.0,
            max_delta: 255,
            fine_changed_tiles: TILE_GRID_TILES as u32,
            changed: true,
            changed_rect: Some([0, 0, i64::from(width), i64::from(height)]),
            diff_tiles: Vec::new(),
            diff_tile_overflow: true,
            backend: TileDiffBackendKind::Cpu,
        };
    }

    let diff_tile_overflow = finalize_diff_tiles(&mut raw_diff_tiles);

    let changed_rect = if any_tile_changed {
        let rx0 = ((min_gx * w) / TILE_GRID_COLS) as i64;
        let ry0 = ((min_gy * h) / TILE_GRID_ROWS) as i64;
        let rx1 = (((max_gx + 1) * w) / TILE_GRID_COLS).min(w) as i64;
        let ry1 = (((max_gy + 1) * h) / TILE_GRID_ROWS).min(h) as i64;
        Some([rx0, ry0, (rx1 - rx0).max(1), (ry1 - ry0).max(1)])
    } else {
        None
    };

    TileDiffSummary {
        rgb,
        luma,
        tile_max_delta,
        luma_change_ratio: f64::from(luma_changed) / TILE_GRID_TILES as f64,
        rgb_change_ratio: f64::from(rgb_changed) / TILE_GRID_TILES as f64,
        max_delta: global_max_delta,
        fine_changed_tiles,
        changed: any_tile_changed,
        changed_rect,
        diff_tiles: raw_diff_tiles,
        diff_tile_overflow,
        backend: TileDiffBackendKind::Cpu,
    }
}

/// Stateful Plan A (CPU) `32x32` tile differ with explicit baseline commit semantics
/// (heartbeats never advance the committed baseline).
#[derive(Default)]
pub struct CpuTileDiffer {
    baseline_dims: Option<(u32, u32)>,
    baseline_bgra: Option<Vec<u8>>,
    baseline_rgb: Option<Vec<u8>>,
    baseline_luma: Option<Vec<u8>>,
    pending_bgra: Option<(u32, u32, Vec<u8>)>,
    pending_summary: Option<TileDiffSummary>,
}

impl CpuTileDiffer {
    pub fn new() -> Self {
        Self::default()
    }

    /// Evaluate `bgra` against the committed baseline without advancing it.
    pub fn evaluate(
        &mut self,
        bgra: &[u8],
        width: u32,
        height: u32,
        redacted: &[TilePixelRect],
        allowed: Option<&[TilePixelRect]>,
    ) -> TileDiffSummary {
        let same_dims = self.baseline_dims == Some((width, height));
        let prev_bgra = if same_dims { self.baseline_bgra.as_deref() } else { None };
        let prev_rgb = if same_dims { self.baseline_rgb.as_deref() } else { None };
        let prev_luma = if same_dims { self.baseline_luma.as_deref() } else { None };
        let summary = compute_cpu_tile_diff(bgra, width, height, redacted, allowed, prev_bgra, prev_rgb, prev_luma);
        if summary.changed || self.baseline_rgb.is_none() {
            self.pending_bgra = Some((width, height, bgra.to_vec()));
            self.pending_summary = Some(summary.clone());
        }
        summary
    }

    /// Seed baseline from an externally computed summary (e.g. seamless GPU -> CPU fallback).
    pub fn seed_baseline(&mut self, width: u32, height: u32, bgra: Vec<u8>, rgb: Vec<u8>, luma: Vec<u8>) {
        self.baseline_dims = Some((width, height));
        self.baseline_bgra = Some(bgra);
        self.baseline_rgb = Some(rgb);
        self.baseline_luma = Some(luma);
        self.pending_bgra = None;
        self.pending_summary = None;
    }

    /// Commit the most recent changed evaluation as the new baseline.
    pub fn commit(&mut self) {
        if let Some(summary) = self.pending_summary.take() {
            self.baseline_rgb = Some(summary.rgb);
            self.baseline_luma = Some(summary.luma);
        }
        if let Some((w, h, bgra)) = self.pending_bgra.take() {
            self.baseline_dims = Some((w, h));
            self.baseline_bgra = Some(bgra);
        }
    }

    pub fn reset(&mut self) {
        self.baseline_dims = None;
        self.baseline_bgra = None;
        self.baseline_rgb = None;
        self.baseline_luma = None;
        self.pending_bgra = None;
        self.pending_summary = None;
    }
}

/// Gate 3 (`<0.5 ms`): compare a `64x64` (`radius = 32`) BGRA patch centered at `(cx, cy)`
/// between the source frame and the latest live frame, with blinking text-caret immunity.
///
/// Returns `true` when the target region materially mutated (e.g. popup appeared or
/// layout shifted underneath the target point).
pub fn roi_patch_mutated(
    source_bgra: &[u8],
    latest_bgra: &[u8],
    width: u32,
    height: u32,
    cx: i32,
    cy: i32,
    radius: u32,
) -> bool {
    let w = width as usize;
    let h = height as usize;
    if w == 0 || h == 0 || source_bgra.len() < w * h * 4 || latest_bgra.len() < w * h * 4 {
        return false;
    }
    let r = radius.max(1) as i32;
    let x0 = (cx - r).clamp(0, width as i32 - 1) as usize;
    let y0 = (cy - r).clamp(0, height as i32 - 1) as usize;
    let x1 = (cx + r).clamp(1, width as i32) as usize;
    let y1 = (cy + r).clamp(1, height as i32) as usize;
    if x1 <= x0 || y1 <= y0 {
        return false;
    }

    let stride = w * 4;
    let total = ((x1 - x0) * (y1 - y0)) as u64;
    let mut changed = 0u64;
    let mut sum_delta = 0u64;
    let mut min_x = usize::MAX;
    let mut max_x = 0usize;
    let mut min_y = usize::MAX;
    let mut max_y = 0usize;

    for py in y0..y1 {
        let row = py * stride;
        for px in x0..x1 {
            let o = row + px * 4;
            let l1 = rgb_to_bt601_luma(source_bgra[o + 2], source_bgra[o + 1], source_bgra[o]);
            let l2 = rgb_to_bt601_luma(latest_bgra[o + 2], latest_bgra[o + 1], latest_bgra[o]);
            let d = l1.abs_diff(l2) as u64;
            sum_delta += d;
            if d >= 16 {
                changed += 1;
                min_x = min_x.min(px);
                max_x = max_x.max(px);
                min_y = min_y.min(py);
                max_y = max_y.max(py);
            }
        }
    }

    if changed == 0 {
        return false;
    }
    // Blinking text-caret immunity: a narrow vertical bar (<= 4 px wide, <= 36 px tall)
    // inside a text field should never veto a click.
    let span_w = max_x - min_x + 1;
    let span_h = max_y - min_y + 1;
    if span_w <= 4 && span_h <= 36 && changed <= 144 {
        return false;
    }
    let ratio = changed as f64 / total as f64;
    let mean_delta = sum_delta as f64 / total as f64;
    ratio >= 0.08 || mean_delta >= 12.0
}

#[cfg(test)]
mod tests {
    use super::*;

    fn solid_bgra(w: u32, h: u32, r: u8, g: u8, b: u8) -> Vec<u8> {
        let mut buf = vec![0u8; (w * h * 4) as usize];
        for px in buf.chunks_exact_mut(4) {
            px[0] = b;
            px[1] = g;
            px[2] = r;
            px[3] = 255;
        }
        buf
    }

    #[test]
    fn cpu_tile_differ_matches_bt601_base64_and_detects_tiny_calculator_change() {
        let (w, h) = (1920u32, 1080u32);
        let base = solid_bgra(w, h, 40, 80, 120);
        let mut differ = CpuTileDiffer::new();

        let first = differ.evaluate(&base, w, h, &[], None);
        assert!(first.changed);
        assert!(first.diff_tile_overflow);
        assert!(first.diff_tiles.is_empty());
        assert_eq!(first.rgb.len(), TILE_GRID_RGB_BYTES);
        assert_eq!(first.luma.len(), TILE_GRID_LUMA_BYTES);
        assert_eq!(first.base64_rgb().len(), 4096);
        assert_eq!(first.luma[0], rgb_to_bt601_luma(40, 80, 120));
        differ.commit();

        // Identical frame is strictly unchanged.
        let same = differ.evaluate(&base, w, h, &[], None);
        assert!(!same.changed);
        assert!(!same.diff_tile_overflow);
        assert!(same.diff_tiles.is_empty());
        assert_eq!(same.luma_change_ratio, 0.0);
        assert_eq!(same.rgb_change_ratio, 0.0);
        assert_eq!(same.max_delta, 0);
        assert_eq!(same.changed_rect, None);

        // Paint a tiny 6x6 bright digit stroke strictly inside one 60x33 tile (mean shifts < 4,
        // so coarse 32x32 mean is washed out, yet fine_changed_tiles & diff_tiles catch it cleanly!).
        let mut tiny = base.clone();
        for py in 110..116 {
            for px in 200..206 {
                let o = (py * w as usize + px) * 4;
                tiny[o] = 250;
                tiny[o + 1] = 250;
                tiny[o + 2] = 250;
            }
        }
        let small = differ.evaluate(&tiny, w, h, &[], None);
        assert!(small.changed);
        assert_eq!(small.luma_change_ratio, 0.0, "coarse mean was washed out");
        assert!(small.max_delta >= 130);
        assert_eq!(small.fine_changed_tiles, 1);
        assert!(small.changed_rect.is_some());
        assert!(!small.diff_tile_overflow);
        assert_eq!(small.diff_tiles.len(), 1);
        let [tidx, px_cnt, delta, sw, sh] = small.diff_tiles[0];
        assert_eq!(tidx, 3 * 32 + 3); // x=200..206 -> col 3, y=110..116 -> row 3
        assert_eq!(px_cnt, 36);
        assert_eq!(delta, 210);
        assert_eq!((sw, sh), (6, 6));

        // Sub-threshold 2px noise (below FINE_TILE_MIN_PIXELS=4) must keep changed==false
        // AND emit empty diff_tiles so baseline-commit and wire diff_tiles never diverge.
        let mut sub_noise = base.clone();
        for px in 200..202 {
            let o = (110 * w as usize + px) * 4;
            sub_noise[o] = 250;
            sub_noise[o + 1] = 250;
            sub_noise[o + 2] = 250;
        }
        let noise_res = differ.evaluate(&sub_noise, w, h, &[], None);
        assert!(!noise_res.changed);
        assert!(noise_res.diff_tiles.is_empty());
        assert!(!noise_res.diff_tile_overflow);
    }

    #[test]
    fn privacy_redaction_masks_secure_fields_out_of_tile_grid() {
        let (w, h) = (320u32, 320u32);
        let frame = solid_bgra(w, h, 200, 100, 50);
        let redact = [TilePixelRect::new(0, 0, 10, 10)];
        let res = compute_cpu_tile_diff(&frame, w, h, &redact, None, None, None, None);
        // Tile (0,0) covers [0,10)x[0,10), completely redacted -> strictly black (0,0,0).
        assert_eq!(&res.rgb[0..3], &[0, 0, 0]);
        assert_eq!(res.luma[0], 0);
        // Tile (1,0) is unmasked -> (200, 100, 50).
        assert_eq!(&res.rgb[3..6], &[200, 100, 50]);
    }

    #[test]
    fn roi_patch_mutated_vetoes_popup_and_ignores_blinking_caret() {
        let (w, h) = (200u32, 200u32);
        let base = solid_bgra(w, h, 240, 240, 240);

        // Blinking 2x18 text caret at center (100,100) must NOT veto.
        let mut caret = base.clone();
        for py in 91..109 {
            for px in 100..102 {
                let o = (py * w as usize + px) * 4;
                caret[o] = 10;
                caret[o + 1] = 10;
                caret[o + 2] = 10;
            }
        }
        assert!(!roi_patch_mutated(&base, &caret, w, h, 100, 100, 32));

        // Popup dialog covering 40x40 around (100,100) MUST veto.
        let mut popup = base.clone();
        for py in 80..120 {
            for px in 80..120 {
                let o = (py * w as usize + px) * 4;
                popup[o] = 20;
                popup[o + 1] = 20;
                popup[o + 2] = 20;
            }
        }
        assert!(roi_patch_mutated(&base, &popup, w, h, 100, 100, 32));
    }
}
