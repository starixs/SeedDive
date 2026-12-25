//! Pure, OS-neutral local change detection ([`FrameGate`]) and encoding pacer
//! ([`FramePacer`]) for high-frequency (~30 FPS) local screen sampling with
//! capped (4 FPS) JPEG encoding and trailing recapture.
//!
//! Modeled after macOS PR #350:
//! - Sample locally at ~30 FPS (`LOCAL_SAMPLE_INTERVAL = 33 ms`) using a cheap
//!   256x160 3-plane color grid (`diff` without advancing baseline).
//! - Pace JPEG encoding and uploads to at most 4 FPS (`min_interval = 250 ms`),
//!   so continuous 30–60 FPS video/animations never saturate CPU or bandwidth.
//! - Record only a trailing recapture *intent* (`has_pending`) during cooldown
//!   (never cache unmasked raw pixels across callbacks); when cooldown expires,
//!   re-capture fresh pixels through current window filters and privacy guards.
//! - Separate post-action verification (`action_boundary`, allows unchanged
//!   frames once `captured_at >= posted_at`) from user/voice turn boundaries
//!   (`change_boundary`, flushes changed frames immediately).
//! - Heartbeats (`1.0 s`) never reset the `FrameGate` baseline so slow gradual
//!   changes accumulate and are eventually detected.

use std::time::{Duration, Instant};

/// Target local sampling period (~30 FPS) when high-frequency sampling is active.
pub const LOCAL_SAMPLE_INTERVAL: Duration = Duration::from_millis(33);
/// Minimum interval between encoded/uploaded frames (4 FPS max).
pub const DEFAULT_MIN_INTERVAL: Duration = Duration::from_millis(250);
/// Maximum time between frames on a completely static screen (1 Hz heartbeat).
pub const DEFAULT_HEARTBEAT: Duration = Duration::from_secs(1);

/// Grid dimensions and bounds for lossless per-tile pixel diff summaries.
pub const DIFF_TILE_COLS: usize = 32;
pub const DIFF_TILE_ROWS: usize = 32;
pub const DIFF_TILE_COUNT: usize = DIFF_TILE_COLS * DIFF_TILE_ROWS;
pub const MAX_DIFF_TILES: usize = 32;
/// Per-channel lossless RGB threshold (0..=255). Catches subtle 1px focus rings
/// while rejecting 1–2 LSB compositor dithering.
pub const PIXEL_DIFF_THRESHOLD: u8 = 12;

/// Lossless sparse 32x32 tile pixel-diff summary between two privacy-masked
/// frames in wire frame pixel coordinates.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PixelDiffSummary {
    /// Bounding box `[x, y, w, h]` of changed pixels, or `None` when unchanged.
    pub changed_rect: Option<[i64; 4]>,
    /// Up to `MAX_DIFF_TILES` changed 32x32 tiles sorted by changed pixel count
    /// descending: `[tile_idx, changed_px, max_delta, span_w, span_h]`.
    pub diff_tiles: Vec<[u32; 5]>,
    /// True when more than `MAX_DIFF_TILES` tiles changed (or on initial/resized frame).
    pub overflow: bool,
}

#[derive(Debug, Clone)]
struct BaselineBgra {
    width: u32,
    height: u32,
    data: Vec<u8>,
}

#[derive(Clone, Copy)]
struct TileAccum {
    count: u32,
    max_delta: u8,
    min_x: u32,
    max_x: u32,
    min_y: u32,
    max_y: u32,
}

impl TileAccum {
    const EMPTY: Self = Self {
        count: 0,
        max_delta: 0,
        min_x: u32::MAX,
        max_x: 0,
        min_y: u32::MAX,
        max_y: 0,
    };

    #[inline(always)]
    fn record(&mut self, x: u32, y: u32, delta: u8) {
        self.count += 1;
        if delta > self.max_delta {
            self.max_delta = delta;
        }
        if x < self.min_x {
            self.min_x = x;
        }
        if x > self.max_x {
            self.max_x = x;
        }
        if y < self.min_y {
            self.min_y = y;
        }
        if y > self.max_y {
            self.max_y = y;
        }
    }
}

/// Lossless 1:1 per-pixel diff engine over privacy-masked BGRA frames.
///
/// Unlike 32x32 mean pooling (which dilutes single digits or 1px focus rings
/// across ~2,040 pixels) or sparse point sampling (which can skip 1px borders),
/// this scans every pixel with a fast 2-pixel u64 skip path (~0.3-0.8 ms on
/// 1080p) and reports per-tile changed pixel counts and 2D spans.
#[derive(Debug, Clone)]
pub struct LosslessTileDiffer {
    threshold: u8,
    baseline: Option<BaselineBgra>,
}

impl Default for LosslessTileDiffer {
    fn default() -> Self {
        Self::new(PIXEL_DIFF_THRESHOLD)
    }
}

impl LosslessTileDiffer {
    pub fn new(threshold: u8) -> Self {
        Self {
            threshold: threshold.max(1),
            baseline: None,
        }
    }

    pub fn has_baseline(&self) -> bool {
        self.baseline.is_some()
    }

    pub fn reset(&mut self) {
        self.baseline = None;
    }

    /// Commit privacy-masked BGRA pixels as the new baseline ONLY after a
    /// changed or initial frame is sent (never on unchanged heartbeats).
    pub fn commit(&mut self, data: Vec<u8>, width: u32, height: u32) {
        let expected = (width as usize).saturating_mul(height as usize).saturating_mul(4);
        if width == 0 || height == 0 || data.len() < expected {
            self.baseline = None;
            return;
        }
        self.baseline = Some(BaselineBgra { width, height, data });
    }

    /// Compare `bgra` against the last committed baseline without advancing it.
    pub fn diff(&self, bgra: &[u8], width: u32, height: u32) -> PixelDiffSummary {
        let w = width as usize;
        let h = height as usize;
        let expected = w.saturating_mul(h).saturating_mul(4);
        if w == 0 || h == 0 || bgra.len() < expected {
            return PixelDiffSummary {
                changed_rect: None,
                diff_tiles: Vec::new(),
                overflow: false,
            };
        }
        let Some(prev) = self.baseline.as_ref() else {
            return PixelDiffSummary {
                changed_rect: Some([0, 0, i64::from(width), i64::from(height)]),
                diff_tiles: Vec::new(),
                overflow: true,
            };
        };
        if prev.width != width || prev.height != height || prev.data.len() < expected {
            return PixelDiffSummary {
                changed_rect: Some([0, 0, i64::from(width), i64::from(height)]),
                diff_tiles: Vec::new(),
                overflow: true,
            };
        }

        let mut col_map = Vec::with_capacity(w);
        for x in 0..w {
            col_map.push(((x * DIFF_TILE_COLS) / w).min(DIFF_TILE_COLS - 1) as u8);
        }

        let mut tiles = [TileAccum::EMPTY; DIFF_TILE_COUNT];
        let mut g_min_x = u32::MAX;
        let mut g_max_x = 0u32;
        let mut g_min_y = u32::MAX;
        let mut g_max_y = 0u32;
        let mut any_changed = false;
        let thresh = self.threshold;
        let row_bytes = w * 4;
        const RGB_PAIR_MASK: u64 = 0x00FF_FFFF_00FF_FFFF;

        for y in 0..h {
            let row_off = y * row_bytes;
            let cur_row = &bgra[row_off..row_off + row_bytes];
            let prev_row = &prev.data[row_off..row_off + row_bytes];
            let ty = ((y * DIFF_TILE_ROWS) / h).min(DIFF_TILE_ROWS - 1);
            let tile_row_base = ty * DIFF_TILE_COLS;
            let y_u32 = y as u32;

            let mut x = 0usize;
            while x + 1 < w {
                let off = x * 4;
                let ca = u64::from_le_bytes(cur_row[off..off + 8].try_into().unwrap());
                let pa = u64::from_le_bytes(prev_row[off..off + 8].try_into().unwrap());
                if ((ca ^ pa) & RGB_PAIR_MASK) != 0 {
                    for dx in 0..2usize {
                        let px_x = x + dx;
                        let p_off = px_x * 4;
                        let db = cur_row[p_off].abs_diff(prev_row[p_off]);
                        let dg = cur_row[p_off + 1].abs_diff(prev_row[p_off + 1]);
                        let dr = cur_row[p_off + 2].abs_diff(prev_row[p_off + 2]);
                        let delta = db.max(dg).max(dr);
                        if delta >= thresh {
                            let x_u32 = px_x as u32;
                            let idx = tile_row_base + col_map[px_x] as usize;
                            tiles[idx].record(x_u32, y_u32, delta);
                            any_changed = true;
                            if x_u32 < g_min_x {
                                g_min_x = x_u32;
                            }
                            if x_u32 > g_max_x {
                                g_max_x = x_u32;
                            }
                            if y_u32 < g_min_y {
                                g_min_y = y_u32;
                            }
                            if y_u32 > g_max_y {
                                g_max_y = y_u32;
                            }
                        }
                    }
                }
                x += 2;
            }
            if x < w {
                let p_off = x * 4;
                let db = cur_row[p_off].abs_diff(prev_row[p_off]);
                let dg = cur_row[p_off + 1].abs_diff(prev_row[p_off + 1]);
                let dr = cur_row[p_off + 2].abs_diff(prev_row[p_off + 2]);
                let delta = db.max(dg).max(dr);
                if delta >= thresh {
                    let x_u32 = x as u32;
                    let idx = tile_row_base + col_map[x] as usize;
                    tiles[idx].record(x_u32, y_u32, delta);
                    any_changed = true;
                    if x_u32 < g_min_x {
                        g_min_x = x_u32;
                    }
                    if x_u32 > g_max_x {
                        g_max_x = x_u32;
                    }
                    if y_u32 < g_min_y {
                        g_min_y = y_u32;
                    }
                    if y_u32 > g_max_y {
                        g_max_y = y_u32;
                    }
                }
            }
        }

        if !any_changed {
            return PixelDiffSummary {
                changed_rect: None,
                diff_tiles: Vec::new(),
                overflow: false,
            };
        }

        let mut out: Vec<[u32; 5]> = Vec::new();
        for (idx, acc) in tiles.iter().enumerate() {
            if acc.count > 0 {
                out.push([
                    idx as u32,
                    acc.count,
                    u32::from(acc.max_delta),
                    acc.max_x - acc.min_x + 1,
                    acc.max_y - acc.min_y + 1,
                ]);
            }
        }
        let overflow = out.len() > MAX_DIFF_TILES;
        out.sort_unstable_by(|a, b| b[1].cmp(&a[1]).then_with(|| a[0].cmp(&b[0])));
        out.truncate(MAX_DIFF_TILES);

        PixelDiffSummary {
            changed_rect: Some([
                i64::from(g_min_x),
                i64::from(g_min_y),
                i64::from(g_max_x - g_min_x + 1),
                i64::from(g_max_y - g_min_y + 1),
            ]),
            diff_tiles: out,
            overflow,
        }
    }
}

/// Dense 256x160 sample grid (roughly 1 point every ~5 px on a 1280 px frame),
/// storing all three BGR/RGB color planes so isoluminant status changes
/// (e.g. red -> green indicator) are still detected.
#[derive(Debug, Clone)]
pub struct FrameGate {
    threshold: i16,
    last: Option<Vec<u8>>,
}

impl Default for FrameGate {
    fn default() -> Self {
        Self::new(Self::DEFAULT_THRESHOLD)
    }
}

impl FrameGate {
    pub const COLS: usize = 256;
    pub const ROWS: usize = 160;
    pub const DEFAULT_THRESHOLD: i16 = 6;

    pub fn new(threshold: i16) -> Self {
        Self {
            threshold: threshold.max(0),
            last: None,
        }
    }

    /// Sample a 3-plane color grid (`3 * COLS * ROWS` bytes) from packed 8-bit
    /// BGRA (or RGBA) pixels at cell centers. Alpha is ignored.
    pub fn sample_bgra(bgra: &[u8], width: u32, height: u32) -> Vec<u8> {
        Self::sample_bgra_region(bgra, width, height, [0, 0, width, height])
    }

    /// Zero-copy regional sampling directly from a full-size BGRA surface
    /// without allocating a cropped copy or downscaling. `region` is
    /// `[x, y, w, h]` clamped to `width x height`.
    pub fn sample_bgra_region(bgra: &[u8], width: u32, height: u32, region: [u32; 4]) -> Vec<u8> {
        let w = width as usize;
        let h = height as usize;
        let cells = Self::COLS * Self::ROWS;
        let mut out = vec![0u8; cells * 3];
        if w == 0 || h == 0 || bgra.len() < w * h * 4 {
            return out;
        }
        let rx = (region[0] as usize).min(w.saturating_sub(1));
        let ry = (region[1] as usize).min(h.saturating_sub(1));
        let rw = (region[2] as usize).min(w - rx);
        let rh = (region[3] as usize).min(h - ry);
        if rw == 0 || rh == 0 {
            return out;
        }
        let mut xs = [0usize; Self::COLS];
        for (c, slot) in xs.iter_mut().enumerate() {
            let px = rx + ((c * rw + rw / 2) / Self::COLS).min(rw - 1);
            *slot = px * 4;
        }
        let row_stride = w * 4;
        for r in 0..Self::ROWS {
            let py = ry + ((r * rh + rh / 2) / Self::ROWS).min(rh - 1);
            let row_base = py * row_stride;
            let cell_row = r * Self::COLS;
            for (c, &ox) in xs.iter().enumerate() {
                let off = row_base + ox;
                let idx = cell_row + c;
                out[idx] = bgra[off];
                out[idx + cells] = bgra[off + 1];
                out[idx + cells * 2] = bgra[off + 2];
            }
        }
        out
    }

    /// Compare `grid` against the last committed baseline WITHOUT advancing
    /// `last`. Returns `None` when unchanged, or `Some([x, y, w, h])` in
    /// `width x height` frame pixels when at least one cell moved by more than
    /// `threshold`.
    pub fn diff(&self, grid: &[u8], width: u32, height: u32) -> Option<[i64; 4]> {
        let Some(prev) = self.last.as_deref() else {
            return Some([0, 0, i64::from(width), i64::from(height)]);
        };
        if prev.len() != grid.len() || grid.is_empty() {
            return Some([0, 0, i64::from(width), i64::from(height)]);
        }
        let limit = self.threshold;
        let cols = Self::COLS;
        let rows = Self::ROWS;
        let cells = cols * rows;
        let mut min_c = usize::MAX;
        let mut min_r = usize::MAX;
        let mut max_c: isize = -1;
        let mut max_r: isize = -1;

        for (i, (&cur, &old)) in grid.iter().zip(prev.iter()).enumerate() {
            let delta = i16::from(cur) - i16::from(old);
            if delta > limit || delta < -limit {
                let cell = i % cells;
                let r = cell / cols;
                let c = cell % cols;
                if c < min_c {
                    min_c = c;
                }
                if c as isize > max_c {
                    max_c = c as isize;
                }
                if r < min_r {
                    min_r = r;
                }
                if r as isize > max_r {
                    max_r = r as isize;
                }
            }
        }
        if max_c < 0 || max_r < 0 {
            return None;
        }
        let cw = f64::from(width) / cols as f64;
        let rh = f64::from(height) / rows as f64;
        let x = (min_c as f64 * cw) as i64;
        let y = (min_r as f64 * rh) as i64;
        let right = ((max_c as usize + 1) as f64 * cw) as i64;
        let bottom = ((max_r as usize + 1) as f64 * rh) as i64;
        Some([x, y, (right - x).max(1), (bottom - y).max(1)])
    }

    /// Commit `grid` as the new baseline ONLY after a changed/initial frame
    /// has actually been sent. Never call on unchanged heartbeats.
    pub fn commit(&mut self, grid: Vec<u8>) {
        self.last = Some(grid);
    }

    /// Convenience helper: `diff` and immediately `commit` when changed.
    pub fn feed(&mut self, grid: Vec<u8>, width: u32, height: u32) -> Option<[i64; 4]> {
        let rect = self.diff(&grid, width, height)?;
        self.commit(grid);
        Some(rect)
    }

    pub fn has_baseline(&self) -> bool {
        self.last.is_some()
    }

    pub fn reset(&mut self) {
        self.last = None;
    }
}

/// Decision returned by [`FramePacer::on_sample`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Decision {
    /// Encode and send a freshly captured frame immediately.
    SendNow,
    /// Skip encoding now, remember a trailing recapture intent, and wake after
    /// the given remaining cooldown delay.
    DeferUntil(Duration),
    /// Skip encoding now; `clear_pending` indicates an earlier pending change
    /// has been superseded (e.g. pixels reverted back to baseline).
    Skip { clear_pending: bool },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Boundary {
    after: Option<Instant>,
}

impl Boundary {
    fn satisfied(self, captured: Option<Instant>) -> bool {
        match (self.after, captured) {
            (None, _) => true,
            (Some(_), None) => false,
            (Some(after), Some(time)) => time >= after,
        }
    }
}

/// Pure pacing state machine for 30 FPS local sampling + 4 FPS max encoding +
/// trailing recapture + dual action/change VIP boundaries.
#[derive(Debug, Clone)]
pub struct FramePacer {
    pub min_interval: Duration,
    pub heartbeat: Duration,
    change_boundary: Option<Boundary>,
    action_boundary: Option<Boundary>,
    has_pending: bool,
    pending_captured: Option<Instant>,
    last_sent: Option<Instant>,
    last_attempt: Option<Instant>,
}

impl Default for FramePacer {
    fn default() -> Self {
        Self::new(DEFAULT_MIN_INTERVAL, DEFAULT_HEARTBEAT)
    }
}

impl FramePacer {
    pub fn new(min_interval: Duration, heartbeat: Duration) -> Self {
        Self {
            min_interval,
            heartbeat,
            change_boundary: None,
            action_boundary: None,
            has_pending: false,
            pending_captured: None,
            last_sent: None,
            last_attempt: None,
        }
    }

    pub fn has_pending(&self) -> bool {
        self.has_pending
    }

    pub fn has_action_boundary(&self) -> bool {
        self.action_boundary.is_some()
    }

    /// Record a post-action boundary (`allow_unchanged = true`) or a user/voice
    /// boundary (`allow_unchanged = false`). Returns `true` when an already
    /// pending cooled-down change already satisfies the boundary and should be
    /// flushed immediately via a fresh recapture.
    pub fn note_boundary(&mut self, after: Option<Instant>, allow_unchanged: bool) -> bool {
        let incoming = Boundary { after };
        if self.has_pending && incoming.satisfied(self.pending_captured) {
            if self.change_boundary.is_some_and(|b| b.satisfied(self.pending_captured)) {
                self.change_boundary = None;
            }
            if self.action_boundary.is_some_and(|b| b.satisfied(self.pending_captured)) {
                self.action_boundary = None;
            }
            self.has_pending = false;
            self.pending_captured = None;
            return true;
        }
        if allow_unchanged {
            let prev = self.action_boundary.and_then(|b| b.after);
            self.action_boundary = Some(Boundary {
                after: later(prev, after),
            });
        } else {
            let prev = self.change_boundary.and_then(|b| b.after);
            self.change_boundary = Some(Boundary {
                after: later(prev, after),
            });
        }
        false
    }

    /// Decide whether a freshly sampled frame at `now` should be encoded/sent
    /// immediately, deferred for trailing recapture, or skipped.
    pub fn on_sample(&mut self, changed: bool, now: Instant, captured: Option<Instant>, after_hold: bool) -> Decision {
        if after_hold {
            self.change_boundary = None;
            self.action_boundary = None;
            self.has_pending = false;
            self.pending_captured = None;
            return Decision::SendNow;
        }
        let hit_action = self.action_boundary.is_some_and(|b| b.satisfied(captured));
        let hit_change = changed && self.change_boundary.is_some_and(|b| b.satisfied(captured));
        if hit_action || hit_change {
            self.clear_satisfied_boundaries(captured);
            self.has_pending = false;
            self.pending_captured = None;
            return Decision::SendNow;
        }
        let sent_elapsed = self
            .last_sent
            .map_or(Duration::MAX, |t| now.saturating_duration_since(t));
        let recent_attempt = later(self.last_sent, self.last_attempt);
        let pace_elapsed = recent_attempt.map_or(Duration::MAX, |t| now.saturating_duration_since(t));

        if changed {
            if pace_elapsed >= self.min_interval {
                self.clear_satisfied_boundaries(captured);
                self.has_pending = false;
                self.pending_captured = None;
                return Decision::SendNow;
            }
            self.has_pending = true;
            self.pending_captured = later(self.pending_captured, captured);
            let delay = self
                .min_interval
                .saturating_sub(pace_elapsed)
                .max(Duration::from_millis(1));
            return Decision::DeferUntil(delay);
        }

        if sent_elapsed >= self.heartbeat && pace_elapsed >= self.min_interval {
            self.clear_satisfied_boundaries(captured);
            self.has_pending = false;
            self.pending_captured = None;
            return Decision::SendNow;
        }

        let clear = self.has_pending;
        self.has_pending = false;
        self.pending_captured = None;
        Decision::Skip { clear_pending: clear }
    }

    /// Decide what to do on an idle poll (no new OS frame arrived from WGC).
    /// Unlike `on_sample(changed: false)`, an idle poll does NOT clear a
    /// pending trailing recapture intent — instead it flushes the trailing
    /// recapture once `min_interval` elapses!
    pub fn on_idle(&mut self, now: Instant, last_captured: Option<Instant>) -> Decision {
        let sent_elapsed = self
            .last_sent
            .map_or(Duration::MAX, |t| now.saturating_duration_since(t));
        let recent_attempt = later(self.last_sent, self.last_attempt);
        let pace_elapsed = recent_attempt.map_or(Duration::MAX, |t| now.saturating_duration_since(t));

        // 1) Trailing recapture due: an earlier change occurred during cooldown
        //    and the screen then went still -> recapture fresh pixels now.
        if self.has_pending {
            if pace_elapsed >= self.min_interval {
                let cap = later(self.pending_captured, last_captured);
                self.clear_satisfied_boundaries(cap);
                self.has_pending = false;
                self.pending_captured = None;
                return Decision::SendNow;
            }
            let delay = self
                .min_interval
                .saturating_sub(pace_elapsed)
                .max(Duration::from_millis(1));
            return Decision::DeferUntil(delay);
        }

        // 2) Post-action boundary satisfied by an unchanged idle window once
        //    its capture timestamp (or bounded post-action fallback) confirms
        //    no visual change occurred after the action.
        if let Some(b) = self.action_boundary
            && b.satisfied(last_captured)
        {
            self.clear_satisfied_boundaries(last_captured);
            return Decision::SendNow;
        }

        // 3) Regular heartbeat on a quiet screen.
        if sent_elapsed >= self.heartbeat && pace_elapsed >= self.min_interval {
            return Decision::SendNow;
        }

        Decision::Skip { clear_pending: false }
    }

    /// Time until the next scheduled flush (pending trailing recapture or
    /// heartbeat), used to bound the event loop's sleep timeout cleanly.
    pub fn next_due_in(&self, now: Instant) -> Option<Duration> {
        let recent_attempt = later(self.last_sent, self.last_attempt);
        let pace_elapsed = recent_attempt.map_or(Duration::MAX, |t| now.saturating_duration_since(t));
        if self.has_pending {
            return Some(self.min_interval.saturating_sub(pace_elapsed));
        }
        let sent_elapsed = self
            .last_sent
            .map_or(Duration::MAX, |t| now.saturating_duration_since(t));
        let hb_left = self.heartbeat.saturating_sub(sent_elapsed);
        let pace_left = self.min_interval.saturating_sub(pace_elapsed);
        Some(hb_left.max(pace_left))
    }

    /// Record that a frame was actually sent at `now` (captured at `captured`).
    pub fn note_sent(&mut self, now: Instant, captured: Option<Instant>) {
        self.last_sent = Some(now);
        self.last_attempt = Some(now);
        self.clear_satisfied_boundaries(captured);
        self.has_pending = false;
        self.pending_captured = None;
    }

    /// Record a capture/encode attempt (even if it failed or sent no frame)
    /// so we never spin in a tight loop on persistent errors.
    pub fn note_attempt(&mut self, now: Instant) {
        self.last_attempt = Some(now);
    }

    pub fn consume_idle_boundary(&mut self, captured: Option<Instant>) -> bool {
        if let Some(b) = self.action_boundary
            && b.satisfied(captured)
        {
            self.clear_satisfied_boundaries(captured);
            return true;
        }
        false
    }

    pub fn clear_pending(&mut self) {
        self.has_pending = false;
        self.pending_captured = None;
    }

    pub fn reset(&mut self) {
        self.change_boundary = None;
        self.action_boundary = None;
        self.has_pending = false;
        self.pending_captured = None;
        self.last_sent = None;
        self.last_attempt = None;
    }

    fn clear_satisfied_boundaries(&mut self, captured: Option<Instant>) {
        if self.action_boundary.is_some_and(|b| b.satisfied(captured)) {
            self.action_boundary = None;
        }
        if self.change_boundary.is_some_and(|b| b.satisfied(captured)) {
            self.change_boundary = None;
        }
    }
}

fn later(a: Option<Instant>, b: Option<Instant>) -> Option<Instant> {
    match (a, b) {
        (Some(x), Some(y)) => Some(x.max(y)),
        (Some(x), None) | (None, Some(x)) => Some(x),
        (None, None) => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn solid_bgra(w: u32, h: u32, b: u8, g: u8, r: u8) -> Vec<u8> {
        let mut out = Vec::with_capacity((w * h * 4) as usize);
        for _ in 0..(w * h) {
            out.extend_from_slice(&[b, g, r, 255]);
        }
        out
    }

    fn paint_patch(buf: &mut [u8], w: u32, rect: [u32; 4], bgr: [u8; 3]) {
        for y in rect[1]..(rect[1] + rect[3]) {
            for x in rect[0]..(rect[0] + rect[2]) {
                let off = ((y * w + x) * 4) as usize;
                buf[off] = bgr[0];
                buf[off + 1] = bgr[1];
                buf[off + 2] = bgr[2];
            }
        }
    }

    #[test]
    fn frame_gate_detects_small_and_isoluminant_color_changes_without_advancing_on_diff() {
        let (w, h) = (1280, 800);
        let mut gate = FrameGate::default();
        let base = solid_bgra(w, h, 80, 80, 80);
        let g0 = FrameGate::sample_bgra(&base, w, h);
        // First diff reports full frame but does NOT commit baseline yet.
        assert_eq!(gate.diff(&g0, w, h), Some([0, 0, 1280, 800]));
        assert!(!gate.has_baseline());
        gate.commit(g0);
        assert_eq!(gate.diff(&FrameGate::sample_bgra(&base, w, h), w, h), None);

        // Small 10x10 patch at (600, 300) changes color.
        let mut changed = base.clone();
        paint_patch(&mut changed, w, [600, 300, 10, 10], [20, 180, 20]);
        let g1 = FrameGate::sample_bgra(&changed, w, h);
        let rect = gate.diff(&g1, w, h).expect("small patch must be detected");
        assert!(rect[0] <= 610 && rect[0] + rect[2] >= 600);
        assert!(rect[1] <= 310 && rect[1] + rect[3] >= 300);

        // Isoluminant red vs green status indicator: same approximate luma (~76),
        // completely different RGB channels -> detected by 3-plane grid!
        let red_bg = solid_bgra(w, h, 0, 0, 255);
        gate.commit(FrameGate::sample_bgra(&red_bg, w, h));
        let mut green_patch = red_bg.clone();
        paint_patch(&mut green_patch, w, [100, 100, 16, 16], [0, 129, 0]);
        assert!(
            gate.diff(&FrameGate::sample_bgra(&green_patch, w, h), w, h).is_some(),
            "3-plane grid must catch isoluminant red->green flip"
        );
    }

    #[test]
    fn gradual_change_accumulates_across_heartbeats_because_heartbeat_does_not_commit() {
        let (w, h) = (640, 400);
        let mut gate = FrameGate::new(6);
        let base = solid_bgra(w, h, 50, 50, 50);
        gate.commit(FrameGate::sample_bgra(&base, w, h));

        // Frame drifts by +3 per heartbeat (below threshold=6 each step).
        let step1 = solid_bgra(w, h, 53, 53, 53);
        let g1 = FrameGate::sample_bgra(&step1, w, h);
        assert_eq!(gate.diff(&g1, w, h), None);
        // Heartbeat fires here, does NOT call gate.commit(g1)!

        let step2 = solid_bgra(w, h, 56, 56, 56);
        let g2 = FrameGate::sample_bgra(&step2, w, h);
        assert_eq!(gate.diff(&g2, w, h), None); // delta == 6 (not > 6)

        let step3 = solid_bgra(w, h, 59, 59, 59);
        let g3 = FrameGate::sample_bgra(&step3, w, h);
        assert!(
            gate.diff(&g3, w, h).is_some(),
            "cumulative +9 drift must trigger once > threshold"
        );
    }

    #[test]
    fn continuous_30fps_video_encodes_at_most_4_immediate_plus_1_trailing_recapture() {
        let mut pacer = FramePacer::new(Duration::from_millis(250), Duration::from_secs(1));
        let t0 = Instant::now();
        let mut immediate_sends = 0usize;
        let mut trailing_sends = 0usize;

        // Simulate 1 full second of 30 FPS continuous changes (e.g. video playback).
        for i in 0..30u64 {
            let now = t0 + Duration::from_millis(i * 33);
            match pacer.on_sample(true, now, Some(now), false) {
                Decision::SendNow => {
                    immediate_sends += 1;
                    pacer.note_sent(now, Some(now));
                }
                Decision::DeferUntil(_) => {}
                Decision::Skip { .. } => panic!("changed frame must never skip"),
            }
        }
        // Video stops at t=957ms; at cooldown expiry, trailing recapture fires once!
        assert_eq!(immediate_sends, 4, "1s of 30fps video must cap at 4 immediate encodes");
        assert!(
            pacer.has_pending(),
            "last change during final cooldown must remain pending"
        );

        let after_cooldown = t0 + Duration::from_millis(1060);
        assert_eq!(
            pacer.on_idle(after_cooldown, Some(t0 + Duration::from_millis(957))),
            Decision::SendNow
        );
        trailing_sends += 1;
        pacer.note_sent(after_cooldown, Some(after_cooldown));
        assert_eq!(trailing_sends, 1);
        assert!(!pacer.has_pending());
    }

    #[test]
    fn post_action_boundary_bypasses_cooldown_only_for_frames_captured_at_or_after_action() {
        let mut pacer = FramePacer::new(Duration::from_millis(250), Duration::from_secs(1));
        let t0 = Instant::now();

        // Send initial frame at t=0.
        assert_eq!(pacer.on_sample(true, t0, Some(t0), false), Decision::SendNow);
        pacer.note_sent(t0, Some(t0));

        // Action posted at t=40ms (well inside 250ms cooldown).
        let posted = t0 + Duration::from_millis(40);
        assert!(!pacer.note_boundary(Some(posted), true));

        // Stale frame captured BEFORE action (t=30ms) must NOT satisfy action boundary.
        let stale_cap = t0 + Duration::from_millis(30);
        assert!(matches!(
            pacer.on_sample(false, t0 + Duration::from_millis(45), Some(stale_cap), false),
            Decision::Skip { .. }
        ));

        // Fresh frame captured AFTER action (t=50ms) bypasses 250ms cooldown IMMEDIATELY,
        // even when screen did not visually change (`changed = false`)!
        let fresh_cap = t0 + Duration::from_millis(50);
        assert_eq!(
            pacer.on_sample(false, t0 + Duration::from_millis(60), Some(fresh_cap), false),
            Decision::SendNow
        );
        pacer.note_sent(t0 + Duration::from_millis(60), Some(fresh_cap));
        assert!(!pacer.has_action_boundary());
    }

    #[test]
    fn user_boundary_flushes_pending_change_immediately_but_ignores_unchanged_frames() {
        let mut pacer = FramePacer::new(Duration::from_millis(250), Duration::from_secs(1));
        let t0 = Instant::now();
        pacer.note_sent(t0, Some(t0));

        // Screen changes at t=80ms -> deferred inside cooldown.
        let t80 = t0 + Duration::from_millis(80);
        assert!(matches!(
            pacer.on_sample(true, t80, Some(t80), false),
            Decision::DeferUntil(_)
        ));
        assert!(pacer.has_pending());

        // User boundary with `after = None` immediately flushes the already-pending change!
        assert!(pacer.note_boundary(None, false));
        assert!(!pacer.has_pending());

        // A change_boundary armed without pending does NOT fire on unchanged frames.
        assert!(!pacer.note_boundary(Some(t0 + Duration::from_millis(90)), false));
        assert_eq!(
            pacer.on_sample(
                false,
                t0 + Duration::from_millis(100),
                Some(t0 + Duration::from_millis(100)),
                false
            ),
            Decision::Skip { clear_pending: false }
        );
        // Once a changed frame arrives after 90ms, it bypasses cooldown immediately.
        assert_eq!(
            pacer.on_sample(
                true,
                t0 + Duration::from_millis(110),
                Some(t0 + Duration::from_millis(110)),
                false
            ),
            Decision::SendNow
        );
    }

    #[test]
    fn idle_screen_sends_only_1hz_heartbeats() {
        let mut pacer = FramePacer::new(Duration::from_millis(250), Duration::from_secs(1));
        let t0 = Instant::now();
        pacer.note_sent(t0, Some(t0));

        let mut heartbeats = 0usize;
        for step in 1..=90u64 {
            let now = t0 + Duration::from_millis(step * 33);
            if pacer.on_idle(now, Some(t0)) == Decision::SendNow {
                heartbeats += 1;
                pacer.note_sent(now, Some(t0));
            }
        }
        // ~2.97s elapsed -> exactly 2 heartbeats (~1s and ~2s).
        assert_eq!(heartbeats, 2);
    }

    #[test]
    fn lossless_tile_differ_catches_single_digit_and_1px_focus_ring() {
        let (w, h) = (1920u32, 1080u32);
        let base = solid_bgra(w, h, 240, 240, 240);
        let mut differ = LosslessTileDiffer::default();

        // First frame has no baseline -> full rect with overflow.
        let first = differ.diff(&base, w, h);
        assert_eq!(first.changed_rect, Some([0, 0, 1920, 1080]));
        assert!(first.overflow);
        differ.commit(base.clone(), w, h);

        // Identical frame -> unchanged.
        let same = differ.diff(&base, w, h);
        assert_eq!(same.changed_rect, None);
        assert!(same.diff_tiles.is_empty());
        assert!(!same.overflow);

        // Sub-threshold noise (delta 6 < 12) and alpha-only change -> ignored.
        let mut noisy = base.clone();
        for x in 100..120 {
            let off = (100 * w as usize + x) * 4;
            noisy[off] = 234; // delta 6
            noisy[off + 3] = 0; // alpha change
        }
        assert_eq!(differ.diff(&noisy, w, h).changed_rect, None);

        // Tiny single digit "1" (12x36 px) on 1920x1080 -> caught in 1-2 tiles.
        let mut digit = base.clone();
        paint_patch(&mut digit, w, [400, 120, 12, 36], [20, 20, 20]);
        let res = differ.diff(&digit, w, h);
        assert_eq!(res.changed_rect, Some([400, 120, 12, 36]));
        assert!(!res.overflow);
        let total_px: u32 = res.diff_tiles.iter().map(|t| t[1]).sum();
        assert_eq!(total_px, 12 * 36);
        assert!(res.diff_tiles.iter().all(|t| t[2] == 220));

        // Subtle 1px focus border (200x32 perimeter, delta=18) -> caught cleanly.
        let mut focus = base.clone();
        let border = [222, 232, 240]; // delta 18 in B channel
        paint_patch(&mut focus, w, [500, 400, 200, 1], border);
        paint_patch(&mut focus, w, [500, 431, 200, 1], border);
        paint_patch(&mut focus, w, [500, 400, 1, 32], border);
        paint_patch(&mut focus, w, [699, 400, 1, 32], border);
        let ring = differ.diff(&focus, w, h);
        assert_eq!(ring.changed_rect, Some([500, 400, 200, 32]));
        assert!(!ring.overflow);
        let ring_px: u32 = ring.diff_tiles.iter().map(|t| t[1]).sum();
        assert_eq!(ring_px, 200 * 2 + 30 * 2);
        assert!(ring.diff_tiles.iter().all(|t| t[2] == 18));
    }

    #[test]
    fn lossless_tile_differ_caps_overflow_and_resets_on_resize() {
        let (w, h) = (320u32, 320u32);
        let base = solid_bgra(w, h, 0, 0, 0);
        let mut differ = LosslessTileDiffer::default();
        differ.commit(base.clone(), w, h);

        // Paint 40 distinct tiles with varying pixel counts.
        let mut many = base.clone();
        for t in 0..40u32 {
            let col = t % 32;
            let row = t / 32;
            let side = if t == 39 { 6 } else { 2 };
            paint_patch(&mut many, w, [col * 10 + 1, row * 10 + 1, side, side], [200, 200, 200]);
        }
        let res = differ.diff(&many, w, h);
        assert!(res.overflow);
        assert_eq!(res.diff_tiles.len(), MAX_DIFF_TILES);
        // Tile 39 had 36 px and must sort first.
        assert_eq!(res.diff_tiles[0][0], 39);
        assert_eq!(res.diff_tiles[0][1], 36);

        // Resize triggers full-rect overflow without panicking.
        let smaller = solid_bgra(160, 160, 0, 0, 0);
        let resized = differ.diff(&smaller, 160, 160);
        assert_eq!(resized.changed_rect, Some([0, 0, 160, 160]));
        assert!(resized.overflow);
    }

    #[test]
    fn frame_gate_and_lossless_differ_commit_independently_for_gradual_drift() {
        // Fix #4 regression: a localized pixel_diff change must not cause FrameGate
        // to commit its baseline when gate_changed is false, preserving gradual drift
        // accumulation across heartbeats.
        let (w, h) = (320u32, 320u32);
        let base = solid_bgra(w, h, 100, 100, 100);
        let mut gate = FrameGate::new(6);
        let mut differ = LosslessTileDiffer::default();
        gate.commit(FrameGate::sample_bgra(&base, w, h));
        differ.commit(base.clone(), w, h);

        // Step 1: whole screen drifts +4 (below FrameGate threshold 6), while a 1px mark
        // between FrameGate sample centers changes +40 (caught by LosslessTileDiffer only).
        let mut step1 = solid_bgra(w, h, 104, 104, 104);
        paint_patch(&mut step1, w, [0, 0, 1, 1], [144, 144, 144]);
        let g1 = FrameGate::sample_bgra(&step1, w, h);
        let gate_changed_1 = gate.diff(&g1, w, h).is_some();
        let pixel_changed_1 = differ.diff(&step1, w, h).changed_rect.is_some();
        assert!(!gate_changed_1);
        assert!(pixel_changed_1);
        // Commit each baseline strictly on its own change flag.
        if gate_changed_1 {
            gate.commit(g1);
        }
        if pixel_changed_1 {
            differ.commit(step1, w, h);
        }

        // Step 2: whole screen drifts another +4 (total +8 > 6 vs original baseline).
        // Because FrameGate did not commit on step 1, it catches the cumulative drift!
        let step2 = solid_bgra(w, h, 108, 108, 108);
        let g2 = FrameGate::sample_bgra(&step2, w, h);
        assert!(gate.diff(&g2, w, h).is_some());
    }
}
