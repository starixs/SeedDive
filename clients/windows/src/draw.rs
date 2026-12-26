//! OS-neutral StarDive drawing board, Mac-parity geometry, colors, and lifecycle.
//!
//! 1:1 Rust port of `app/Sources/FreefallCore/Draw.swift` and
//! `app/Sources/FreefallCore/DrawGeometry.swift`, shared by the pure-native
//! Windows DirectComposition + Direct2D/DirectWrite overlay and unit-tested on
//! any OS.

use std::f32::consts::PI;

use serde_json::Value;

pub const MAX_ON_SCREEN: usize = 24;
pub const MAX_KEPT: usize = 8;
pub const DEFAULT_LIFE_S: f64 = 6.0;
pub const DEFAULT_DRAW_TIME_S: f64 = 0.45;
pub const FADE_IN_S: f64 = 0.15;
pub const FADE_OUT_S: f64 = 0.80;
pub const MIN_ALPHA_BYTE: u8 = 0x40;

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Pt {
    pub x: f32,
    pub y: f32,
}

impl Pt {
    pub const fn new(x: f32, y: f32) -> Self {
        Self { x, y }
    }
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct RectF {
    pub x: f32,
    pub y: f32,
    pub w: f32,
    pub h: f32,
}

impl RectF {
    pub const fn new(x: f32, y: f32, w: f32, h: f32) -> Self {
        Self { x, y, w, h }
    }

    pub fn min_x(self) -> f32 {
        self.x
    }
    pub fn min_y(self) -> f32 {
        self.y
    }
    pub fn max_x(self) -> f32 {
        self.x + self.w
    }
    pub fn max_y(self) -> f32 {
        self.y + self.h
    }
    pub fn mid_x(self) -> f32 {
        self.x + self.w * 0.5
    }
    pub fn mid_y(self) -> f32 {
        self.y + self.h * 0.5
    }

    pub fn inset_by(self, dx: f32, dy: f32) -> Self {
        Self::new(
            self.x + dx,
            self.y + dy,
            (self.w - 2.0 * dx).max(0.0),
            (self.h - 2.0 * dy).max(0.0),
        )
    }

    pub fn offset_by(self, dx: f32, dy: f32) -> Self {
        Self::new(self.x + dx, self.y + dy, self.w, self.h)
    }

    pub fn contains(self, p: Pt) -> bool {
        p.x >= self.min_x() && p.x <= self.max_x() && p.y >= self.min_y() && p.y <= self.max_y()
    }

    pub fn intersects(self, other: Self) -> bool {
        self.min_x() <= other.max_x()
            && self.max_x() >= other.min_x()
            && self.min_y() <= other.max_y()
            && self.max_y() >= other.min_y()
    }
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Rgba {
    pub r: f32,
    pub g: f32,
    pub b: f32,
    pub a: f32,
}

impl Rgba {
    pub const fn new(r: f32, g: f32, b: f32, a: f32) -> Self {
        Self { r, g, b, a }
    }

    pub const fn from_rgb24(rgb: u32, a: f32) -> Self {
        Self {
            r: ((rgb >> 16) & 0xFF) as f32 / 255.0,
            g: ((rgb >> 8) & 0xFF) as f32 / 255.0,
            b: (rgb & 0xFF) as f32 / 255.0,
            a,
        }
    }

    pub const fn with_alpha(self, a: f32) -> Self {
        Self { a, ..self }
    }
}

/// Exact Mac `DrawColor` sRGB palette (`DrawGeometry.swift`).
pub fn palette_color(name: Option<&str>) -> Rgba {
    let raw = match name {
        Some(s) if !s.trim().is_empty() => s.trim(),
        _ => return Rgba::from_rgb24(0xFF9500, 1.0), // Mac brand orange default
    };
    if let Some(hex) = raw.strip_prefix('#') {
        if hex.len() == 6 {
            if let Ok(v) = u32::from_str_radix(hex, 16) {
                return Rgba::from_rgb24(v, 1.0);
            }
        } else if hex.len() == 8 {
            if let Ok(v) = u32::from_str_radix(hex, 16) {
                let a = ((v & 0xFF) as u8).max(MIN_ALPHA_BYTE) as f32 / 255.0;
                return Rgba::from_rgb24(v >> 8, a);
            }
        }
    }
    let rgb = match raw.to_ascii_lowercase().as_str() {
        "red" | "crimson" | "rose" => 0xFF3B30,
        "orange" | "amber" => 0xFF9500,
        "yellow" | "gold" => 0xFFCC00,
        "green" | "emerald" => 0x34C759,
        "mint" => 0x00C7BE,
        "teal" => 0x30B0C7,
        "cyan" => 0x32ADE6,
        "blue" | "sky" => 0x007AFF,
        "indigo" => 0x5856D6,
        "purple" | "violet" | "magenta" => 0xAF52DE,
        "pink" => 0xFF2D55,
        "brown" => 0xA2845E,
        "gray" | "grey" => 0x8E8E93,
        "white" => 0xFFFFFF,
        "black" => 0x000000,
        _ => 0xFF9500,
    };
    Rgba::from_rgb24(rgb, 1.0)
}

/// Catmull-Rom smoothing: one cubic Bezier segment per point pair, passing
/// strictly through every point (mirror of `Smooth.segments` in Mac).
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct CubicSeg {
    pub c1: Pt,
    pub c2: Pt,
    pub end: Pt,
}

pub fn catmull_rom_segments(pts: &[Pt]) -> Vec<CubicSeg> {
    if pts.len() < 2 {
        return Vec::new();
    }
    let mut out = Vec::with_capacity(pts.len() - 1);
    for i in 0..(pts.len() - 1) {
        let p0 = pts[i.saturating_sub(1)];
        let p1 = pts[i];
        let p2 = pts[i + 1];
        let p3 = pts[(i + 2).min(pts.len() - 1)];
        let c1 = Pt::new(p1.x + (p2.x - p0.x) / 6.0, p1.y + (p2.y - p0.y) / 6.0);
        let c2 = Pt::new(p2.x - (p3.x - p1.x) / 6.0, p2.y - (p3.y - p1.y) / 6.0);
        out.push(CubicSeg { c1, c2, end: p2 });
    }
    out
}

/// Mac `DrawGeometry.arrowControl`: quadratic Bezier control point bending
/// upward on screen (`min(d * 0.2, 80)`), or `None` when `straight`.
pub fn arrow_control(a: Pt, b: Pt, straight: bool) -> Option<Pt> {
    if straight {
        return None;
    }
    let dx = b.x - a.x;
    let dy = b.y - a.y;
    let d = dx.hypot(dy);
    if d <= 1.0 {
        return None;
    }
    let mut nx = -dy / d;
    let mut ny = dx / d;
    if ny > 0.0 || (ny == 0.0 && nx > 0.0) {
        nx = -nx;
        ny = -ny;
    }
    let bend = (d * 0.2).min(80.0);
    Some(Pt::new((a.x + b.x) * 0.5 + nx * bend, (a.y + b.y) * 0.5 + ny * bend))
}

/// Direction (radians) the arrow head points along the end of the curve.
pub fn head_angle(a: Pt, b: Pt, control: Option<Pt>) -> f32 {
    let from = control.unwrap_or(a);
    (b.y - from.y).atan2(b.x - from.x)
}

/// Four-point swallowtail arrowhead polygon `[tip, left, notch, right]`
/// mirroring Mac `DrawGeometry.headCorners` + `DrawRenderer.head`.
pub fn swallowtail_head(a: Pt, b: Pt, straight: bool, width: f32) -> [Pt; 4] {
    let ctrl = arrow_control(a, b, straight);
    let angle = head_angle(a, b, ctrl);
    let size = 11.0 + width * 1.6;
    let spread = PI / 7.0;
    let left = Pt::new(b.x - (angle - spread).cos() * size, b.y - (angle - spread).sin() * size);
    let right = Pt::new(b.x - (angle + spread).cos() * size, b.y - (angle + spread).sin() * size);
    let notch = Pt::new(b.x - angle.cos() * size * 0.62, b.y - angle.sin() * size * 0.62);
    [b, left, notch, right]
}

/// Where the segment from `from` to `center` enters rectangle `r`.
pub fn edge_point(r: RectF, from: Pt, center: Pt) -> Pt {
    let dx = from.x - center.x;
    let dy = from.y - center.y;
    if dx == 0.0 && dy == 0.0 {
        return center;
    }
    let tx = if dx == 0.0 {
        f32::INFINITY
    } else {
        (r.w * 0.5) / dx.abs()
    };
    let ty = if dy == 0.0 {
        f32::INFINITY
    } else {
        (r.h * 0.5) / dy.abs()
    };
    let t = tx.min(ty).min(1.0);
    Pt::new(center.x + dx * t, center.y + dy * t)
}

/// Mac `DrawGeometry.arrowToElement`: comes in from an available corner and
/// stops `6px` short of the element's edge.
pub fn arrow_to_element(el: RectF, bounds: RectF, reach: f32) -> (Pt, Pt) {
    let c = Pt::new(el.mid_x(), el.mid_y());
    let dirs = [(-1.0f32, -1.0f32), (1.0, -1.0), (-1.0, 1.0), (1.0, 1.0)];
    let safe = bounds.inset_by(12.0, 12.0);
    let mut start = Pt::new(el.min_x() - reach, el.min_y() - reach * 0.6);
    for (dx, dy) in dirs {
        let sx = (if dx < 0.0 { el.min_x() } else { el.max_x() }) + dx * reach;
        let sy = (if dy < 0.0 { el.min_y() } else { el.max_y() }) + dy * reach * 0.6;
        let cand = Pt::new(sx, sy);
        if safe.contains(cand) {
            start = cand;
            break;
        }
    }
    let end = edge_point(el.inset_by(-6.0, -6.0), start, c);
    (start, end)
}

pub fn polyline_length(pts: &[Pt]) -> f32 {
    pts.windows(2).map(|w| (w[1].x - w[0].x).hypot(w[1].y - w[0].y)).sum()
}

pub fn polyline_duration(pts: &[Pt], speed: f32) -> f64 {
    let len = polyline_length(pts) as f64;
    (len / (speed.max(1.0) as f64)).clamp(0.2, 6.0)
}

pub fn bounding_rect(pts: &[Pt]) -> RectF {
    let Some(first) = pts.first().copied() else {
        return RectF::new(0.0, 0.0, 0.0, 0.0);
    };
    let (mut min_x, mut min_y, mut max_x, mut max_y) = (first.x, first.y, first.x, first.y);
    for p in pts.iter().skip(1) {
        min_x = min_x.min(p.x);
        min_y = min_y.min(p.y);
        max_x = max_x.max(p.x);
        max_y = max_y.max(p.y);
    }
    RectF::new(min_x, min_y, max_x - min_x, max_y - min_y)
}

/// Sample a polyline or curved path into dense segments so we can cleanly trim
/// any shape to `progress` in `0.0..=1.0` (Mac `trimmedPath(from: 0, to: k)`).
pub fn trim_polyline(pts: &[Pt], k: f32) -> Vec<Pt> {
    if pts.len() < 2 || k >= 0.999 {
        return pts.to_vec();
    }
    if k <= 0.001 {
        return vec![pts[0]];
    }
    let total = polyline_length(pts);
    if total <= 0.0 {
        return vec![pts[0]];
    }
    let mut left = total * k.clamp(0.0, 1.0);
    let mut out = vec![pts[0]];
    for seg in pts.windows(2) {
        let d = (seg[1].x - seg[0].x).hypot(seg[1].y - seg[0].y);
        if d <= 0.0 {
            continue;
        }
        if left >= d {
            out.push(seg[1]);
            left -= d;
        } else {
            let t = left / d;
            out.push(Pt::new(
                seg[0].x + (seg[1].x - seg[0].x) * t,
                seg[0].y + (seg[1].y - seg[0].y) * t,
            ));
            break;
        }
    }
    out
}

/// Evaluate quadratic Bezier `a -> ctrl -> b` at parameter `t` in `0..=1`.
pub fn quad_bezier_point(a: Pt, ctrl: Pt, b: Pt, t: f32) -> Pt {
    let u = 1.0 - t;
    Pt::new(
        u * u * a.x + 2.0 * u * t * ctrl.x + t * t * b.x,
        u * u * a.y + 2.0 * u * t * ctrl.y + t * t * b.y,
    )
}

/// Subdivide quadratic Bezier `[0, k]` via De Casteljau so curved arrows draw
/// smoothly from tail to tip without tessellation artifacts.
pub fn trim_quad_bezier(a: Pt, ctrl: Pt, b: Pt, k: f32) -> (Pt, Pt, Pt) {
    let t = k.clamp(0.0, 1.0);
    let q0 = Pt::new(a.x + (ctrl.x - a.x) * t, a.y + (ctrl.y - a.y) * t);
    let end = quad_bezier_point(a, ctrl, b, t);
    (a, q0, end)
}

/// Sample a rounded rectangle clockwise starting top-left for smooth draw-on.
pub fn sample_rounded_rect(r: RectF, radius: f32) -> Vec<Pt> {
    let rad = radius.min(r.w * 0.5).min(r.h * 0.5).max(0.0);
    let steps = 8usize;
    let mut pts = Vec::with_capacity(steps * 4 + 5);
    let corners = [
        (r.max_x() - rad, r.min_y() + rad, -PI * 0.5, 0.0),
        (r.max_x() - rad, r.max_y() - rad, 0.0, PI * 0.5),
        (r.min_x() + rad, r.max_y() - rad, PI * 0.5, PI),
        (r.min_x() + rad, r.min_y() + rad, PI, PI * 1.5),
    ];
    pts.push(Pt::new(r.min_x() + rad, r.min_y()));
    for (cx, cy, a0, a1) in corners {
        for i in 0..=steps {
            let a = a0 + (a1 - a0) * (i as f32 / steps as f32);
            pts.push(Pt::new(cx + rad * a.cos(), cy + rad * a.sin()));
        }
    }
    pts.push(Pt::new(r.min_x() + rad, r.min_y()));
    pts
}

/// Sample an ellipse starting at 12 o'clock clockwise (Mac `DrawItem.path`).
pub fn sample_ellipse_clockwise(r: RectF, segments: usize) -> Vec<Pt> {
    let cx = r.mid_x();
    let cy = r.mid_y();
    let rx = (r.w * 0.5).max(1.0);
    let ry = (r.h * 0.5).max(1.0);
    let n = segments.max(24);
    let mut pts = Vec::with_capacity(n + 1);
    for i in 0..=n {
        let a = -PI * 0.5 + 2.0 * PI * (i as f32 / n as f32);
        pts.push(Pt::new(cx + rx * a.cos(), cy + ry * a.sin()));
    }
    pts
}

/// Sample Catmull-Rom cubic Bezier segments into a polyline for arc-length trimming.
pub fn sample_catmull_rom(pts: &[Pt], steps_per_seg: usize) -> Vec<Pt> {
    if pts.len() < 2 {
        return pts.to_vec();
    }
    let segs = catmull_rom_segments(pts);
    let n = steps_per_seg.max(4);
    let mut out = Vec::with_capacity(segs.len() * n + 1);
    out.push(pts[0]);
    for (idx, s) in segs.iter().enumerate() {
        let p0 = pts[idx];
        for step in 1..=n {
            let t = step as f32 / n as f32;
            let u = 1.0 - t;
            let x = u * u * u * p0.x + 3.0 * u * u * t * s.c1.x + 3.0 * u * t * t * s.c2.x + t * t * t * s.end.x;
            let y = u * u * u * p0.y + 3.0 * u * u * t * s.c1.y + 3.0 * u * t * t * s.c2.y + t * t * t * s.end.y;
            out.push(Pt::new(x, y));
        }
    }
    out
}

/// Mac `DrawMetrics.labelAnchor` (top-center of the pill) — prefers the side
/// of a shape (least intrusive on vertical lists/forms), then below, then above.
pub fn label_anchor_rect(item: &DrawItem, pill_w: f32, pill_h: f32, bounds: RectF) -> RectF {
    let p = &item.rect;
    let anchor = match item.shape.as_str() {
        "label" => {
            if item.on_element {
                if p.min_x() - pill_w - 16.0 >= bounds.min_x() {
                    Pt::new(p.min_x() - pill_w * 0.5 - 10.0, p.mid_y() - pill_h * 0.5)
                } else if p.max_x() + pill_w + 16.0 < bounds.max_x() {
                    Pt::new(p.max_x() + pill_w * 0.5 + 10.0, p.mid_y() - pill_h * 0.5)
                } else if item.anchor.y + pill_h < bounds.max_y() - 6.0 {
                    item.anchor
                } else {
                    Pt::new(p.mid_x(), p.min_y() - pill_h - 8.0)
                }
            } else {
                item.anchor
            }
        }
        "arrow" | "line" => {
            let a = item.points.first().copied().unwrap_or(item.anchor);
            let b = item.points.last().copied().unwrap_or(item.anchor);
            if a.y <= b.y {
                Pt::new(a.x, a.y - pill_h - 8.0)
            } else {
                Pt::new(a.x, a.y + 8.0)
            }
        }
        "step" => {
            let badge_half = 14.0;
            let left_cx = item.anchor.x - badge_half - 6.0 - pill_w * 0.5;
            if left_cx - pill_w * 0.5 >= bounds.min_x() + 8.0 {
                Pt::new(left_cx, item.anchor.y - pill_h * 0.5)
            } else {
                Pt::new(
                    item.anchor.x + badge_half + 6.0 + pill_w * 0.5,
                    item.anchor.y - pill_h * 0.5,
                )
            }
        }
        _ => {
            let side_cx = p.max_x() + 10.0 + pill_w * 0.5;
            if side_cx + pill_w * 0.5 <= bounds.max_x() - 8.0 {
                Pt::new(side_cx, p.mid_y() - pill_h * 0.5)
            } else {
                let below_y = p.max_y() + 8.0;
                if below_y + pill_h + 8.0 > bounds.max_y() {
                    Pt::new(p.mid_x(), p.min_y() - pill_h - 8.0)
                } else {
                    Pt::new(p.mid_x(), below_y)
                }
            }
        }
    };
    let x = (anchor.x - pill_w * 0.5).clamp(
        bounds.min_x() + 6.0,
        (bounds.max_x() - 6.0 - pill_w).max(bounds.min_x() + 6.0),
    );
    let y = anchor.y.clamp(
        bounds.min_y() + 6.0,
        (bounds.max_y() - 6.0 - pill_h).max(bounds.min_y() + 6.0),
    );
    RectF::new(x, y, pill_w, pill_h)
}

/// Mac `OverlayGeometry.placeCard`: right of anchor -> left -> below -> clamped.
pub fn place_card(
    card_w: f32,
    card_h: f32,
    anchor: Option<RectF>,
    bounds: RectF,
    margin: f32,
    top_inset: f32,
) -> RectF {
    let area = RectF::new(
        bounds.min_x() + margin,
        bounds.min_y() + top_inset,
        (bounds.w - 2.0 * margin).max(card_w),
        (bounds.h - top_inset - margin).max(card_h),
    );
    let mut r = if let Some(a) = anchor {
        let cands = [
            RectF::new(a.max_x() + 14.0, a.min_y(), card_w, card_h),
            RectF::new(a.min_x() - 14.0 - card_w, a.min_y(), card_w, card_h),
            RectF::new(a.min_x(), a.max_y() + 14.0, card_w, card_h),
        ];
        cands
            .into_iter()
            .find(|c| area.contains(Pt::new(c.min_x(), c.min_y())) && area.contains(Pt::new(c.max_x(), c.min_y())))
            .unwrap_or(cands[0])
    } else {
        RectF::new(area.max_x() - card_w, area.min_y(), card_w, card_h)
    };
    r.x = r.x.clamp(area.min_x(), (area.max_x() - card_w).max(area.min_x()));
    r.y = r.y.clamp(area.min_y(), (area.max_y() - card_h).max(area.min_y()));
    r
}

#[derive(Debug, Clone)]
pub struct RawDrawEvent {
    pub event: Option<String>,
    pub id: Option<String>,
    pub shape: String,
    pub args: Value,
    pub region: Option<[f64; 4]>,
    pub width: Option<f64>,
    pub height: Option<f64>,
}

fn canonical_shape(raw: &str) -> String {
    match raw.trim().to_ascii_lowercase().as_str() {
        "rect" | "rectangle" => "box".to_string(),
        "oval" => "ellipse".to_string(),
        "polyline" => "stroke".to_string(),
        "highlighter" => "marker".to_string(),
        "badge" => "step".to_string(),
        "eraser" => "erase".to_string(),
        "callout" => "card".to_string(),
        "point_at" => "point".to_string(),
        other => other.to_string(),
    }
}

fn absolute_points(args: &Value) -> Option<&Vec<Value>> {
    args.get("pts").or_else(|| args.get("points")).and_then(Value::as_array)
}

fn point(x: &Value, y: &Value) -> Option<Pt> {
    let p = Pt::new(x.as_f64()? as f32, y.as_f64()? as f32);
    (p.x.is_finite() && p.y.is_finite()).then_some(p)
}

fn has_xy(args: &Value) -> bool {
    point(&args["x"], &args["y"]).is_some()
}

fn has_segment(args: &Value) -> bool {
    let (pairs, mut origin) = if let Some(points) = absolute_points(args) {
        (points, None)
    } else if let Some(moves) = args["moves"].as_array().filter(|_| has_xy(args)) {
        // Relative moves need at least one nonzero delta.
        (moves, Some(Pt::new(0.0, 0.0)))
    } else {
        return false;
    };
    let mut moved = false;
    for pair in pairs {
        let Some(p) = point(&pair[0], &pair[1]) else {
            return false;
        };
        moved |= *origin.get_or_insert(p) != p;
    }
    moved
}

fn has_rect(args: &Value) -> bool {
    has_xy(args) && point(&args["w"], &args["h"]).is_some_and(|size| size.x > 0.0 && size.y > 0.0)
}

impl RawDrawEvent {
    /// The desktop pipe always supplies a capture surface. Only the standalone
    /// renderer may use a default canvas. A clear has no projection to validate.
    pub fn from_desktop(v: &Value) -> Result<Self, String> {
        let event = Self::from_value(v)?;
        if event.shape != "clear" {
            let dimension = |n: f64| (1.0..=32768.0).contains(&n);
            let valid = event.region.is_some_and(|[x, y, w, h]| {
                dimension(w)
                    && dimension(h)
                    && x >= i32::MIN as f64
                    && x + w <= i32::MAX as f64
                    && y >= i32::MIN as f64
                    && y + h <= i32::MAX as f64
            });
            if !valid || !event.width.is_some_and(dimension) || !event.height.is_some_and(dimension) {
                return Err("invalid drawing surface".into());
            }
        }
        Ok(event)
    }

    pub fn from_value(v: &Value) -> Result<Self, String> {
        let obj = v
            .as_object()
            .ok_or_else(|| "draw event must be a JSON object".to_string())?;
        let shape = canonical_shape(arg_str(v, "shape").ok_or("missing draw shape")?);
        let args = &v["args"];
        let element = args.get("element").filter(|el| el.is_object());
        let anchored = || element.map_or_else(|| has_xy(args), has_rect);
        let body = || {
            arg_str(args, "text")
                .or_else(|| arg_str(args, "label"))
                .is_some_and(|s| !s.trim().is_empty())
        };
        let valid = match shape.as_str() {
            "clear" => true,
            "erase" => arg_str(args, "id").or_else(|| arg_str(args, "name")).is_some() || has_rect(args),
            "box" | "highlight" | "ellipse" => has_rect(element.unwrap_or(args)),
            "circle" | "ring" | "point" | "step" => anchored(),
            "label" | "text" | "card" => body() && anchored(),
            "answer" => {
                body() && (element.is_none() && args.get("x").is_none() && args.get("y").is_none() || anchored())
            }
            "arrow" if element.is_some() => anchored(),
            "line" | "arrow" => {
                element.is_none()
                    && point(&args["x1"], &args["y1"])
                        .zip(point(&args["x2"], &args["y2"]))
                        .is_some_and(|(a, b)| a != b)
            }
            "pen" | "stroke" | "marker" => element.is_none() && has_segment(args),
            _ => return Err("unsupported draw shape".into()),
        };
        if !valid {
            return Err(format!("invalid draw arguments for {shape}"));
        }
        let region = obj.get("region").and_then(Value::as_array).and_then(|a| {
            if a.len() >= 4 {
                Some([a[0].as_f64()?, a[1].as_f64()?, a[2].as_f64()?, a[3].as_f64()?])
            } else {
                None
            }
        });
        Ok(Self {
            event: obj.get("event").and_then(Value::as_str).map(str::to_string),
            id: obj.get("id").and_then(Value::as_str).map(str::to_string),
            shape,
            args: args.clone(),
            region,
            width: obj.get("width").and_then(Value::as_f64),
            height: obj.get("height").and_then(Value::as_f64),
        })
    }

    /// Convert a wire `ink.draw` event into a local [`RawDrawEvent`], supporting
    /// `coord_space = "norm_1000"` (`ink.norm1000` capability) by mapping `0..1000`
    /// directly onto the target monitor's physical geometry `region`.
    pub fn from_ink_draw(
        ink: &freefall_client_core::protocol::InkDraw,
        region: [f64; 4],
        frame: Option<[u32; 2]>,
    ) -> Result<Self, String> {
        let mut args = match &ink.params {
            Value::Object(map) => map.clone(),
            _ => serde_json::Map::new(),
        };
        if let Some(color) = &ink.color {
            args.entry("color").or_insert_with(|| Value::String(color.clone()));
        }
        if let Some(ttl_ms) = ink.ttl_ms {
            args.entry("ttl_ms").or_insert_with(|| Value::from(ttl_ms));
            args.entry("life")
                .or_insert_with(|| Value::from((ttl_ms as f64 / 1000.0).max(0.2)));
        }
        if let Some(id) = &ink.id {
            args.entry("id").or_insert_with(|| Value::String(id.clone()));
        }
        let is_norm1000 = ink.coord_space.as_deref() == Some("norm_1000");
        let (width, height) = if is_norm1000 {
            (1000.0, 1000.0)
        } else if let Some([fw, fh]) = frame {
            (f64::from(fw.max(1)), f64::from(fh.max(1)))
        } else {
            (region[2].max(1.0), region[3].max(1.0))
        };
        let payload = serde_json::json!({
            "event": "draw",
            "id": ink.id,
            "shape": ink.shape,
            "args": Value::Object(args),
            "region": region,
            "width": width,
            "height": height,
        });
        Self::from_desktop(&payload)
    }
}

#[derive(Debug, Clone)]
pub struct DrawItem {
    /// Board-local identity, independent of caller IDs and erase targets.
    pub seq: u64,
    pub id: String,
    pub name: Option<String>,
    pub shape: String,
    pub color: Rgba,
    pub stroke_width: f32,
    pub keep: bool,
    pub straight: bool,
    pub on_element: bool,
    pub has_anchor: bool,
    pub label: Option<String>,
    pub text: Option<String>,
    pub step_n: Option<i64>,
    pub rect: RectF,
    pub anchor: Pt,
    pub points: Vec<Pt>,
    pub start_s: f64,
    pub draw_time_s: f64,
    pub until_s: f64,
    pub window_id: Option<u64>,
}

impl DrawItem {
    pub fn is_ink_or_stroke(&self) -> bool {
        matches!(self.shape.as_str(), "pen" | "marker" | "stroke")
    }

    /// Mac `DrawItem.opacity(at:)`: 0.15s fade-in, hold, 0.8s fade-out.
    pub fn opacity(&self, t: f64) -> f32 {
        let in_k = ((t - self.start_s) / FADE_IN_S).clamp(0.0, 1.0);
        let out_k = if self.until_s.is_infinite() {
            1.0
        } else {
            ((self.until_s + FADE_OUT_S - t) / FADE_OUT_S).clamp(0.0, 1.0)
        };
        (in_k * out_k) as f32
    }

    /// Mac `DrawItem.progress(at:reduceMotion:)`: linear for ink/stroke, cubic
    /// ease-out for shapes.
    pub fn progress(&self, t: f64, reduce_motion: bool) -> f32 {
        if reduce_motion || self.draw_time_s <= 0.0 {
            return 1.0;
        }
        let u = ((t - self.start_s) / self.draw_time_s).clamp(0.0, 1.0);
        if self.is_ink_or_stroke() {
            u as f32
        } else {
            (1.0 - (1.0 - u).powi(3)) as f32
        }
    }

    pub fn gone(&self, t: f64) -> bool {
        !self.until_s.is_infinite() && t > self.until_s + FADE_OUT_S
    }

    pub fn is_animating(&self, t: f64, reduce_motion: bool) -> bool {
        if self.gone(t) {
            return false;
        }
        let drawing = !reduce_motion && t < self.start_s + self.draw_time_s;
        let fading_in = t < self.start_s + FADE_IN_S;
        let fading_out = !self.until_s.is_infinite() && t >= self.until_s;
        drawing || fading_in || fading_out
    }

    pub fn offset_by(&mut self, dx: f32, dy: f32) {
        self.rect = self.rect.offset_by(dx, dy);
        self.anchor = Pt::new(self.anchor.x + dx, self.anchor.y + dy);
        for p in &mut self.points {
            p.x += dx;
            p.y += dy;
        }
    }
}

#[derive(Debug, Default, Clone)]
pub struct DrawBoard {
    pub items: Vec<DrawItem>,
    pub region: [f32; 4],
    next_seq: u64,
}

impl DrawBoard {
    pub fn new(region: [f32; 4]) -> Self {
        Self {
            items: Vec::new(),
            region,
            next_seq: 1,
        }
    }

    pub fn bounds(&self) -> RectF {
        let w = if self.region[2] > 0.0 { self.region[2] } else { 1920.0 };
        let h = if self.region[3] > 0.0 { self.region[3] } else { 1080.0 };
        RectF::new(0.0, 0.0, w, h)
    }

    pub fn apply(&mut self, ev: &RawDrawEvent) {
        self.apply_at(ev, 0.0);
    }

    pub fn apply_at(&mut self, ev: &RawDrawEvent, now_s: f64) -> Option<u64> {
        if let Some(reg) = ev.region {
            if reg[2] > 0.0 && reg[3] > 0.0 {
                let next = reg.map(|n| n as f32);
                if self.region != next {
                    // Old ink belongs to its original private surface.
                    self.items.clear();
                    self.region = next;
                }
            }
        }
        let shape = canonical_shape(&ev.shape);

        if shape == "clear" {
            self.items.clear();
            return None;
        }
        if shape == "erase" {
            if let Some(name) = arg_str(&ev.args, "id").or_else(|| arg_str(&ev.args, "name")) {
                let target = name.trim_start_matches('@');
                self.items
                    .retain(|it| it.name.as_deref() != Some(target) && it.id != target);
            } else if ev.args.get("w").is_some() && ev.args.get("h").is_some() {
                let bounds = self.bounds();
                let (sx, sy) = scale_factors(bounds, ev.width, ev.height);
                let er = RectF::new(
                    arg_f32(&ev.args, "x") * sx,
                    arg_f32(&ev.args, "y") * sy,
                    arg_f32(&ev.args, "w") * sx,
                    arg_f32(&ev.args, "h") * sy,
                );
                self.items
                    .retain(|it| !(it.rect.inset_by(-2.0, -2.0).intersects(er) || er.contains(it.anchor)));
            }
            return None;
        }

        let bounds = self.bounds();
        let (sx, sy) = scale_factors(bounds, ev.width, ev.height);
        let s_avg = (sx + sy) * 0.5;

        let name = arg_str(&ev.args, "id")
            .or_else(|| arg_str(&ev.args, "name"))
            .or_else(|| arg_str(&ev.args, "tag"))
            .map(|s| s.trim_start_matches('@').to_string());
        let seq = self.next_seq;
        self.next_seq += 1;
        let id = ev.id.clone().unwrap_or_else(|| format!("item-{seq}"));

        let default_width = match shape.as_str() {
            "marker" => 16.0,
            "arrow" | "stroke" | "pen" => 3.5,
            _ => 3.0,
        };
        let stroke_width = (arg_f32_opt(&ev.args, "width").unwrap_or(default_width) * s_avg).clamp(1.5, 48.0);
        let color = palette_color(arg_str(&ev.args, "color"));
        let keep = ev.args.get("keep").and_then(|v| v.as_bool()).unwrap_or(false) || shape == "answer";
        let straight = ev.args.get("straight").and_then(|v| v.as_bool()).unwrap_or(false);
        let label = arg_str(&ev.args, "label").map(str::to_string);
        let text = arg_str(&ev.args, "text").map(str::to_string);
        let step_n = ev.args.get("n").and_then(|v| v.as_i64());
        let speed = parse_speed(&ev.args) * s_avg;

        let mut on_element = false;
        let mut has_anchor = true;
        let mut points = Vec::new();
        let (rect, anchor) = if let Some(el_obj) = ev.args.get("element").and_then(|v| v.as_object()) {
            on_element = true;
            let el = RectF::new(
                el_obj.get("x").and_then(|v| v.as_f64()).unwrap_or(0.0) as f32 * sx,
                el_obj.get("y").and_then(|v| v.as_f64()).unwrap_or(0.0) as f32 * sy,
                el_obj.get("w").and_then(|v| v.as_f64()).unwrap_or(0.0) as f32 * sx,
                el_obj.get("h").and_then(|v| v.as_f64()).unwrap_or(0.0) as f32 * sy,
            );
            match shape.as_str() {
                "box" | "highlight" => {
                    let r = el.inset_by(-4.0, -4.0);
                    (r, Pt::new(r.mid_x(), r.max_y()))
                }
                "ellipse" => {
                    let r = el.inset_by(-10.0, -8.0);
                    (r, Pt::new(r.mid_x(), r.max_y()))
                }
                "circle" => {
                    let rad = el.w.hypot(el.h) * 0.5 + 4.0;
                    let r = RectF::new(el.mid_x() - rad, el.mid_y() - rad, 2.0 * rad, 2.0 * rad);
                    (r, Pt::new(r.mid_x(), r.max_y()))
                }
                "arrow" => {
                    let (a, b) = arrow_to_element(el, bounds, 90.0 * s_avg);
                    points.push(a);
                    points.push(b);
                    (bounding_rect(&points), a)
                }
                "step" => {
                    let p = Pt::new(el.min_x() - 4.0, el.mid_y());
                    (RectF::new(p.x - 13.0, p.y - 13.0, 26.0, 26.0), p)
                }
                "label" => (el, Pt::new(el.mid_x(), el.max_y() + 6.0)),
                "card" | "answer" => (el, Pt::new(el.max_x() + 12.0, el.min_y())),
                _ => (el, Pt::new(el.mid_x(), el.mid_y())),
            }
        } else {
            let x = arg_f32(&ev.args, "x") * sx;
            let y = arg_f32(&ev.args, "y") * sy;
            let w = arg_f32(&ev.args, "w") * sx;
            let h = arg_f32(&ev.args, "h") * sy;
            let r = arg_f32(&ev.args, "r") * s_avg;
            let x1 = arg_f32(&ev.args, "x1") * sx;
            let y1 = arg_f32(&ev.args, "y1") * sy;
            let x2 = arg_f32(&ev.args, "x2") * sx;
            let y2 = arg_f32(&ev.args, "y2") * sy;

            // Accept both `pts` (windows_ui.py) and `points` (generic JSON).
            if let Some(arr) = absolute_points(&ev.args) {
                for p in arr {
                    if let Some(pair) = p.as_array() {
                        if pair.len() >= 2 {
                            let px = pair[0].as_f64().unwrap_or(0.0) as f32 * sx;
                            let py = pair[1].as_f64().unwrap_or(0.0) as f32 * sy;
                            points.push(Pt::new(px, py));
                        }
                    }
                }
            } else if let Some(moves) = ev.args.get("moves").and_then(|v| v.as_array()) {
                let mut cx = x;
                let mut cy = y;
                points.push(Pt::new(cx, cy));
                for m in moves {
                    if let Some(pair) = m.as_array() {
                        if pair.len() >= 2 {
                            cx += pair[0].as_f64().unwrap_or(0.0) as f32 * sx;
                            cy += pair[1].as_f64().unwrap_or(0.0) as f32 * sy;
                            points.push(Pt::new(cx, cy));
                        }
                    }
                }
            }

            match shape.as_str() {
                "box" | "highlight" | "ellipse" => {
                    // Mac DrawGeometry corner-alignment (-half pixel).
                    let rr = RectF::new(x - sx * 0.5, y - sy * 0.5, w, h);
                    (rr, Pt::new(rr.mid_x(), rr.max_y()))
                }
                "circle" | "ring" | "point" => {
                    let rad = if r > 2.0 { r } else { 24.0 * s_avg };
                    let rr = RectF::new(x - rad, y - rad, 2.0 * rad, 2.0 * rad);
                    (rr, Pt::new(x, y))
                }
                "line" | "arrow" => {
                    points.clear();
                    let a = Pt::new(x1, y1);
                    let b = Pt::new(x2, y2);
                    points.push(a);
                    points.push(b);
                    (bounding_rect(&points), a)
                }
                "pen" | "stroke" | "marker" => {
                    let rr = bounding_rect(&points);
                    (rr, points.first().copied().unwrap_or(Pt::new(x, y)))
                }
                "answer" if ev.args.get("x").is_none() && ev.args.get("y").is_none() => {
                    has_anchor = false;
                    (RectF::new(0.0, 0.0, 0.0, 0.0), Pt::new(0.0, 0.0))
                }
                _ => (RectF::new(x - 13.0, y - 13.0, 26.0, 26.0), Pt::new(x, y)),
            }
        };

        let draw_time_s = if matches!(shape.as_str(), "pen" | "marker" | "stroke") {
            polyline_duration(&points, speed)
        } else {
            DEFAULT_DRAW_TIME_S
        };
        let until_s = if keep {
            f64::INFINITY
        } else {
            now_s + draw_time_s + DEFAULT_LIFE_S
        };

        if let Some(ref nm) = name {
            self.items.retain(|it| it.name.as_deref() != Some(nm.as_str()));
        }

        self.items.push(DrawItem {
            seq,
            id,
            name,
            shape,
            color,
            stroke_width,
            keep,
            straight,
            on_element,
            has_anchor,
            label,
            text,
            step_n,
            rect,
            anchor,
            points,
            start_s: now_s,
            draw_time_s,
            until_s,
            window_id: None,
        });

        self.enforce_limits();
        Some(seq)
    }

    pub fn expire(&mut self, t: f64) -> bool {
        let before = self.items.len();
        self.items.retain(|it| !it.gone(t));
        self.items.len() != before
    }

    pub fn any_animating(&self, t: f64, reduce_motion: bool) -> bool {
        self.items.iter().any(|it| it.is_animating(t, reduce_motion))
    }

    pub fn has_expiring(&self) -> bool {
        self.items.iter().any(|it| !it.until_s.is_infinite())
    }

    pub fn move_window(&mut self, window_id: u64, dx: f32, dy: f32) -> usize {
        let mut count = 0;
        for it in &mut self.items {
            if it.window_id == Some(window_id) && !it.on_element {
                it.offset_by(dx, dy);
                count += 1;
            }
        }
        count
    }

    pub fn drop_window(&mut self, window_id: u64) -> usize {
        let before = self.items.len();
        self.items.retain(|it| it.window_id != Some(window_id));
        before - self.items.len()
    }

    fn enforce_limits(&mut self) {
        while self.items.iter().filter(|it| it.keep).count() > MAX_KEPT {
            if let Some(pos) = self.items.iter().position(|it| it.keep) {
                self.items.remove(pos);
            } else {
                break;
            }
        }
        while self.items.len() > MAX_ON_SCREEN {
            if let Some(pos) = self.items.iter().position(|it| !it.keep) {
                self.items.remove(pos);
            } else {
                self.items.remove(0);
            }
        }
    }
}

fn scale_factors(bounds: RectF, src_w: Option<f64>, src_h: Option<f64>) -> (f32, f32) {
    let sw = src_w.filter(|v| *v > 0.0).unwrap_or(bounds.w as f64) as f32;
    let sh = src_h.filter(|v| *v > 0.0).unwrap_or(bounds.h as f64) as f32;
    (bounds.w / sw, bounds.h / sh)
}

fn parse_speed(args: &Value) -> f32 {
    if let Some(s) = args.get("speed") {
        if let Some(n) = s.as_f64() {
            return (n as f32).clamp(50.0, 4000.0);
        }
        if let Some(preset) = s.as_str() {
            return match preset.to_ascii_lowercase().as_str() {
                "slow" => 300.0,
                "fast" => 1600.0,
                _ => 700.0,
            };
        }
    }
    700.0
}

fn arg_str<'a>(v: &'a Value, key: &str) -> Option<&'a str> {
    v.get(key).and_then(|x| x.as_str()).filter(|s| !s.is_empty())
}

fn arg_f32_opt(v: &Value, key: &str) -> Option<f32> {
    v.get(key).and_then(|x| x.as_f64()).map(|n| n as f32)
}

fn arg_f32(v: &Value, key: &str) -> f32 {
    arg_f32_opt(v, key).unwrap_or(0.0)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn desktop_ink_requires_its_own_surface_and_does_not_move_old_annotations() {
        let mut wire = json!({"shape":"point_at","args":{"x":0,"y":0},"width":640,"height":360});
        assert!(RawDrawEvent::from_desktop(&wire).is_err());
        for bad in [
            json!([0, 0, 0, 100]),
            json!([0, 0, 32769, 200]),
            json!([2147483647, 0, 2, 2]),
        ] {
            wire["region"] = bad;
            assert!(RawDrawEvent::from_desktop(&wire).is_err());
        }
        let mut board = DrawBoard::default();
        wire["region"] = json!([-1280, 0, 1280, 720]);
        let first = RawDrawEvent::from_desktop(&wire).unwrap();
        board.apply(&first);
        board.apply(&first);
        assert_eq!(board.items.len(), 2);
        wire["region"] = json!([0, 0, 1280, 720]);
        board.apply(&RawDrawEvent::from_desktop(&wire).unwrap());
        assert_eq!(board.items.len(), 1);
        wire["width"] = json!(0);
        assert!(RawDrawEvent::from_desktop(&wire).is_err());
        board.apply(&RawDrawEvent::from_desktop(&json!({"shape":"clear"})).unwrap());
        assert!(board.items.is_empty());
    }

    #[test]
    fn decode_point_at_uses_point_geometry_at_zero() {
        let mut board = DrawBoard::default();
        for shape in ["point", "point_at"] {
            board.apply(&RawDrawEvent::from_value(&json!({"shape":shape,"args":{"x":0,"y":0}})).unwrap());
        }
        assert_eq!(board.items[1].shape, "point");
        assert_eq!(board.items[1].rect, board.items[0].rect);
    }

    #[test]
    fn decode_rejects_undrawable_events() {
        for event in [
            json!({"shape":"text","args":{"x":0,"y":0}}),
            json!({"shape":"answer","args":{"text":" "}}),
            json!({"shape":"erase","args":{}}),
            json!({"shape":"eraser","args":{"id":false}}),
            json!({"shape":"erase","args":{"x":0,"y":0,"w":1}}),
            json!({"shape":"unknown","args":{"x":0,"y":0}}),
            json!({"shape":"rect","args":{"x":0,"y":0,"w":10}}),
            json!({"shape":"line","args":{"x1":0,"y1":0,"x2":1}}),
            json!({"shape":"stroke","args":{"pts":[[0,0],[1,null]]}}),
            json!({"shape":"stroke","args":{"pts":[[0,0]]}}),
            json!({"shape":"line","args":{"x1":0,"y1":0,"x2":0,"y2":0}}),
            json!({"shape":"pen","args":{"x":0,"y":0,"moves":[[0,0]]}}),
        ] {
            assert!(RawDrawEvent::from_value(&event).is_err(), "{event}");
        }
    }

    #[test]
    fn decode_accepts_renderable_alternatives() {
        for event in [
            json!({"shape":"rect","args":{"x":0,"y":0,"w":10,"h":8}}),
            json!({"shape":"arrow","args":{"element":{"x":0,"y":0,"w":10,"h":8}}}),
            json!({"shape":"answer","args":{"label":"ok"}}),
            json!({"shape":"line","args":{"x1":0,"y1":0,"x2":1,"y2":0}}),
            json!({"shape":"polyline","args":{"points":[[0,0],[1,0]]}}),
            json!({"shape":"highlighter","args":{"x":0,"y":0,"moves":[[0,1]]}}),
            json!({"shape":"eraser","args":{"name":"note"}}),
            json!({"shape":"clear"}),
        ] {
            RawDrawEvent::from_value(&event).unwrap();
        }
    }

    #[test]
    fn maps_model_space_to_monitor_pixels_and_expands_pen_moves() {
        let mut board = DrawBoard::new([0.0, 0.0, 1920.0, 1080.0]);
        let ev = RawDrawEvent {
            event: Some("draw".into()),
            id: Some("p1".into()),
            shape: "pen".into(),
            args: json!({
                "x": 640,
                "y": 360,
                "moves": [[10, -20], [-10, 40]],
                "color": "red",
                "width": 4,
                "keep": true
            }),
            region: Some([0.0, 0.0, 1920.0, 1080.0]),
            width: Some(1280.0),
            height: Some(720.0),
        };
        board.apply_at(&ev, 1.0);
        assert_eq!(board.items.len(), 1);
        let item = &board.items[0];
        assert_eq!(item.points.len(), 3);
        assert!((item.points[0].x - 960.0).abs() < 0.1);
        assert!((item.points[0].y - 540.0).abs() < 0.1);
        assert!((item.points[1].x - 975.0).abs() < 0.1);
        assert!((item.points[1].y - 510.0).abs() < 0.1);
    }

    #[test]
    fn catmull_rom_passes_through_every_point() {
        let pts = vec![Pt::new(0.0, 0.0), Pt::new(100.0, 50.0), Pt::new(200.0, 0.0)];
        let segs = catmull_rom_segments(&pts);
        assert_eq!(segs.len(), 2);
        assert_eq!(segs[0].end, pts[1]);
        assert_eq!(segs[1].end, pts[2]);
    }

    #[test]
    fn arrow_control_bends_upward_and_honors_straight() {
        let a = Pt::new(100.0, 300.0);
        let b = Pt::new(500.0, 300.0);
        assert!(arrow_control(a, b, true).is_none());
        let ctrl = arrow_control(a, b, false).unwrap();
        assert!((ctrl.x - 300.0).abs() < 0.1);
        assert!(ctrl.y < 300.0); // bends up the screen
        assert!((300.0 - ctrl.y - 80.0).abs() < 0.1); // capped at 80
    }

    #[test]
    fn arrow_to_element_picks_available_corner_and_stops_outside_edge() {
        let bounds = RectF::new(0.0, 0.0, 1920.0, 1080.0);
        let el = RectF::new(400.0, 300.0, 120.0, 40.0);
        let (start, end) = arrow_to_element(el, bounds, 90.0);
        assert!(bounds.contains(start));
        assert!(!el.contains(end)); // stops 6px outside element edge
    }

    #[test]
    fn mac_color_palette_and_hex_alpha_floor() {
        let c = palette_color(Some("#11223310"));
        assert!((c.a - (MIN_ALPHA_BYTE as f32 / 255.0)).abs() < 0.001);
        let red = palette_color(Some("red"));
        assert!((red.r - 1.0).abs() < 0.01);
    }

    #[test]
    fn lifecycle_fade_progress_and_expiry_match_mac() {
        let mut board = DrawBoard::new([0.0, 0.0, 1920.0, 1080.0]);
        board.apply_at(
            &RawDrawEvent {
                event: None,
                id: Some("b1".into()),
                shape: "box".into(),
                args: json!({"x": 100, "y": 100, "w": 200, "h": 120}),
                region: Some([0.0, 0.0, 1920.0, 1080.0]),
                width: Some(1920.0),
                height: Some(1080.0),
            },
            10.0,
        );
        let it = &board.items[0];
        assert!(it.opacity(10.0) < 0.01);
        assert!((it.opacity(10.5) - 1.0).abs() < 0.01);
        assert!(it.progress(10.2, false) > 0.5); // cubic ease-out
        assert!((it.progress(10.5, false) - 1.0).abs() < 0.01);
        assert!(!it.gone(16.5));
        assert!(board.expire(18.0));
        assert!(board.items.is_empty());
    }

    #[test]
    fn supports_named_erase_and_stroke_pts() {
        let mut board = DrawBoard::new([0.0, 0.0, 1920.0, 1080.0]);
        board.apply_at(
            &RawDrawEvent {
                event: None,
                id: None,
                shape: "stroke".into(),
                args: json!({"id": "s1", "pts": [[10, 20], [50, 80], [90, 40]], "keep": true}),
                region: Some([0.0, 0.0, 1920.0, 1080.0]),
                width: Some(1920.0),
                height: Some(1080.0),
            },
            0.0,
        );
        assert_eq!(board.items.len(), 1);
        assert_eq!(board.items[0].points.len(), 3);
        board.apply_at(
            &RawDrawEvent {
                event: None,
                id: None,
                shape: "erase".into(),
                args: json!({"id": "@s1"}),
                region: None,
                width: None,
                height: None,
            },
            0.1,
        );
        assert!(board.items.is_empty());
    }

    #[test]
    fn norm1000_maps_directly_to_monitor_physical_pixels() {
        let ink = freefall_client_core::protocol::InkDraw {
            shape: "rect".into(),
            params: json!({"x": 250, "y": 500, "w": 500, "h": 250, "label": "Save"}),
            frame_seq: Some(7),
            coord_space: Some("norm_1000".into()),
            frame_ts: Some(12.5),
            epoch: Some(3),
            color: Some("#16a34a".into()),
            ttl_ms: Some(4000),
            id: Some("n1".into()),
        };
        let ev = RawDrawEvent::from_ink_draw(&ink, [1920.0, 0.0, 2560.0, 1440.0], Some([1280, 720])).unwrap();
        assert_eq!(ev.width, Some(1000.0));
        assert_eq!(ev.height, Some(1000.0));
        let mut board = DrawBoard::new([1920.0, 0.0, 2560.0, 1440.0]);
        board.apply_at(&ev, 1.0);
        assert_eq!(board.items.len(), 1);
        let r = board.items[0].rect;
        // 250/1000 * 2560 = 640 (minus 0.5*sx corner alignment = 638.72),
        // 500/1000 * 1440 = 720 (minus 0.5*sy corner alignment = 719.28), w = 1280, h = 360.
        assert!((r.x - (640.0 - 1.28)).abs() < 0.05);
        assert!((r.y - (720.0 - 0.72)).abs() < 0.05);
        assert!((r.w - 1280.0).abs() < 0.05);
        assert!((r.h - 360.0).abs() < 0.05);
    }
}
