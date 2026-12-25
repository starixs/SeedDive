//! The OS seams. Each client implements these for its platform; `fakes`
//! implements them for tests on any OS.

use std::time::Instant;

use crate::plan::PlannedEvent;
use crate::privacy::{AxNode, CapturePlan, ProcessProbe, TargetBinding, WindowInfo};
use crate::protocol::{AxElement, DisplayInfo, Mode};

/// Conservative capture timestamp reported by a backend for its last
/// single-window frame.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FrameCaptureTime {
    /// This capture backend does not report per-frame capture timestamps.
    Unsupported,
    /// Conservative capture instant of the pixels returned by the last single-window grab.
    Known(Instant),
    /// The backend tracks frame timestamps, but the last frame's timestamp was
    /// unavailable, invalid, or in the future; never treat it as freshly captured.
    Unavailable,
}

/// Result of a cheap, zero-JPEG-encode local screen sample (`Capture::sample_change`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SampleResult {
    /// Backend does not support local zero-encode sampling; caller uses legacy cadence.
    Unsupported,
    /// No new OS frame arrived since the last check (0 GPU readback, 0 JPEG encode).
    Idle { captured_at: Option<Instant> },
    /// A new OS frame was sampled and compared against the committed baseline.
    Sampled {
        changed: bool,
        changed_rect: Option<[i64; 4]>,
        captured_at: Option<Instant>,
    },
}

/// One encoded frame.
#[derive(Debug, Clone)]
pub struct Frame {
    pub jpeg: Vec<u8>,
    pub width: u32,
    pub height: u32,
    /// The process the pixels came from: Some(binding) for a Private-mode
    /// frame built only from that process's windows, None for full screen.
    pub owner: Option<TargetBinding>,
    /// Optional lossless changed bounding box (`Some(vec![])` = unchanged heartbeat).
    pub changed_rect: Option<Vec<i64>>,
    /// Optional sparse 32x32 lossless changed tile summaries (`vision.pixel_diff`).
    pub diff_tiles: Option<Vec<[u32; 5]>>,
    /// Optional overflow flag when more than 32 tiles changed (`vision.pixel_diff`).
    pub diff_tile_overflow: Option<bool>,
}

pub trait Capture {
    /// Re-read the display layout before bounds are used for a frame
    /// (#748). Default: no-op for backends that already read live
    /// coordinates (X11) or cannot change (portal snapshots). The session
    /// calls this at the top of every capture cycle.
    fn refresh(&mut self) {}
    /// A desktop app can pin a specific monitor for the duration of the run.
    fn selected_display(&self) -> Option<u32> {
        None
    }
    fn verify_display(&self) -> Result<(), String> {
        Ok(())
    }
    fn displays(&self) -> Vec<DisplayInfo>;
    /// `[x, y, w, h]` of a display in global points.
    fn display_bounds(&self, display: u32) -> Option<[f64; 4]>;
    /// Top-level windows with their owning process (for Private mode).
    fn windows(&self) -> Vec<WindowInfo>;
    /// Windows for capture planning and rechecking in a bound input session.
    fn bound_capture_windows(&self) -> Vec<WindowInfo> {
        self.windows()
    }
    /// Capture what `plan` allows: its region, masked to `plan.keep` when set.
    /// Windows: Windows.Graphics.Capture (per window in Private mode).
    /// Linux: X11 per-window capture, or the ScreenCast portal on Wayland.
    fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String>;
    /// Non-blocking check for whether the OS capture stream has a newer frame
    /// ready since the last `grab`. Backends that support change-gated capture
    /// (Windows WGC) override this so the runner can push updates at up to 4 FPS
    /// while keeping a 1-second heartbeat when the screen is idle.
    fn has_pending_frame(&mut self) -> bool {
        false
    }
    /// Request a conservative capture time with this single-window frame.
    fn grab_with_time(&mut self, display: u32, plan: &CapturePlan) -> Result<(Frame, FrameCaptureTime), String> {
        self.grab(display, plan)
            .map(|frame| (frame, FrameCaptureTime::Unsupported))
    }
    /// True when this backend implements zero-encode local change sampling
    /// (`sample_change`). Defaults to `false`.
    fn supports_local_sampling(&self) -> bool {
        false
    }
    /// True when this backend populates lossless `diff_tiles` and `changed_rect`
    /// from privacy-masked raw pixels (`vision.pixel_diff`). Defaults to `false`.
    fn supports_pixel_diff(&self) -> bool {
        false
    }
    /// Lightweight local sample against the last committed baseline without
    /// running JPEG encoding. Backends that support high-frequency local
    /// sampling (e.g. Windows WGC at ~30 FPS) override this.
    fn sample_change(&mut self, _display: u32, _plan: &CapturePlan) -> Result<SampleResult, String> {
        Ok(SampleResult::Unsupported)
    }
    /// Commit the most recently grabbed frame's sample grid as the new baseline
    /// when a changed/initial frame was sent. Never called on unchanged heartbeats.
    fn commit_sent_frame(&mut self) {}
    /// Reset any local change-detection baseline (e.g. on scope/layout reset).
    fn reset_sampling(&mut self) {}
}

#[derive(Debug, Clone, PartialEq)]
pub enum AxAction {
    Press,
    Focus,
    Insert(String),
}

/// An optional native identity. Kept in the client, never serialized.
#[derive(PartialEq, Eq)]
pub enum ElementSource {
    Untracked,
    Ambiguous,
    // A change to the allowed actions also invalidates an old table row.
    Object(String, String, &'static [&'static str]),
}

/// A local one-shot reference. Implementations never return the draft or
/// fall back to keystrokes, even when verification fails after a write.
pub trait BoundText {
    fn caret(&self) -> [u32; 4];
    fn valid(&self) -> bool;
    /// Return the instant of the actual write, before the synchronous readback.
    fn insert(self: Box<Self>, text: &str) -> Result<Instant, String>;
}

pub trait Accessibility {
    fn supports_bound_type(&self) -> bool {
        false
    }

    /// Bind only the focused edit at the global click point. No edit at the
    /// point is distinct from a known edit whose safety cannot be established.
    fn bind_text(
        &mut self,
        _target: TargetBinding,
        _mapping: crate::plan::Mapping,
        _point: [f64; 2],
    ) -> Result<Option<Box<dyn BoundText>>, String> {
        Ok(None)
    }

    /// Resolve a row against the most recent tree, including candidates
    /// beyond the numbered table. An ambiguous row is never actionable.
    fn element_source(&self, _element: &AxElement) -> ElementSource {
        ElementSource::Untracked
    }
    fn open_folder(&mut self, _target: TargetBinding, _element: &AxElement) -> Result<&'static str, String> {
        Err("stale_target".into())
    }
    /// Optional scoped inspection. No persistent element handles are granted for a screen query.
    fn inspect(
        &mut self,
        binding: Option<TargetBinding>,
        region: [f64; 4],
        frame: [u32; 2],
    ) -> Result<Inspection, String> {
        let Some(target) = binding else {
            return Ok(Inspection::default());
        };
        let tree = self.tree(target, region, frame)?;
        Ok(Inspection {
            elements: crate::privacy::element_table(&tree, target, frame).0,
            windows: vec![],
        })
    }

    /// The bound target's accessibility tree, rects in pixels of the frame
    /// that shows `region` at `frame` size. Reads only that process.
    /// Windows: UI Automation. Linux: AT-SPI.
    fn tree(&mut self, target: TargetBinding, region: [f64; 4], frame: [u32; 2]) -> Result<Vec<AxNode>, String>;
    /// Act on an element without the pointer (invoke, focus, set value).
    /// Returns the `observed.via` value: ax-press, ax-focus, ax-insert, ax-value.
    fn act(&mut self, target: TargetBinding, element: &AxElement, action: &AxAction) -> Result<&'static str, String>;
    /// Take the timestamp sampled immediately before the last actual UIA
    /// dispatch, clearing it so it cannot be reused by a later command.
    fn take_posted_at(&mut self) -> Option<Instant> {
        None
    }
}

#[derive(Default)]
pub struct Inspection {
    pub windows: Vec<[i64; 4]>,
    pub elements: Vec<AxElement>,
}

pub trait Input {
    fn supports_private_click(&self) -> bool {
        false
    }

    /// Record the physical window for this private frame before the grab.
    fn observe_private_frame(&mut self, _target: TargetBinding, _region: [f64; 4], _seq: u32) {}

    fn reset_private_frames(&mut self) {}

    /// Keep the bound field on its native window. No fallback to screen input.
    fn post_native_background(
        &mut self,
        _events: &[PlannedEvent],
        _target: TargetBinding,
    ) -> Result<&'static str, String> {
        Err("focus_unverified".into())
    }

    /// Verify the original receiver through the latest shared frame and post once.
    fn guarded_click(
        &mut self,
        _events: &[PlannedEvent],
        _target: TargetBinding,
        _source: u32,
        _latest: u32,
    ) -> Result<&'static str, String> {
        Err("stale_target".into())
    }

    fn supports_guarded_keys(&self) -> bool {
        false
    }

    /// Record the exact keyboard receiver for the next private frame. Never persist across targets.
    fn observe_receiver(&mut self, _target: TargetBinding, _region: [f64; 4]) {}

    fn guarded_arrow(&mut self, _events: &[PlannedEvent], _target: TargetBinding) -> Result<&'static str, String> {
        Err("stale_target".into())
    }

    /// Only called for an owner-authorized full-display Drive session.
    /// Success requires a verified foreground window, never just a launch receipt.
    fn open_app(&mut self, _name: &str) -> Result<(), String> {
        Err("unsupported_app".into())
    }

    /// Read only the window bound by the latest successful activation.
    fn open_state(&self) -> &'static str {
        "unknown"
    }

    /// Resolve a screen point to a single process for a background batch.
    /// Backends without this capability require an explicit private binding.
    fn screen_background(&self) -> bool {
        false
    }
    /// `input_backend` in session.create.
    fn name(&self) -> &'static str;
    /// Post events. Background mode delivers to `target` only (no pointer
    /// takeover); drive mode posts system input. Returns `observed.via`.
    fn post(
        &mut self,
        events: &[PlannedEvent],
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String>;
    /// Keys and buttons the agent holds down now (`plan::Held::names`). A
    /// backend that posts system input tracks them, leaves them out of its
    /// "user holds a modifier" check, and lets go of them in `release_all`.
    fn held(&self) -> Vec<String> {
        Vec::new()
    }
    /// Let go of everything the agent holds; returns what was released. The
    /// session calls it on Esc twice, user takeover, a failed post, `release
    /// all` and exit. A backend whose post fails part way through also
    /// releases before returning the error.
    fn release_all(&mut self) -> Result<Vec<String>, String> {
        Ok(Vec::new())
    }
    /// Let go as a stop does (Esc twice, takeover, a failed post, exit): a
    /// held mouse button first goes back to where it went down
    /// (`Held::let_go_events`), so the control it was dragged onto does not
    /// fire. Backends that hold a button override it.
    fn let_go(&mut self) -> Result<Vec<String>, String> {
        self.release_all()
    }
    /// Take the timestamp sampled immediately before the last actual OS/UIA
    /// input dispatch, clearing it so it cannot be reused by a later command.
    fn take_posted_at(&mut self) -> Option<Instant> {
        None
    }
}

/// Every OS seam a client needs, boxed so the session is OS-neutral.
pub struct Backends {
    pub capture: Box<dyn Capture>,
    pub ax: Box<dyn Accessibility>,
    pub input: Box<dyn Input>,
    pub probe: Box<dyn ProcessProbe>,
}
