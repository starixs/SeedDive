//! Single-use native proof for background bound typing on Windows.
//! Pure validation and caret-mapping rules live at the top for offline tests;
//! the `#[cfg(windows)]` module reuses `private_click` window proofs, checks
//! UIA focus/selection/non-password ancestry, reads the narrow caret on the
//! verified window or its collapsed selection, and writes at most once via
//! `ValuePattern.SetValue` without retaining or logging plaintext.

use std::collections::hash_map::DefaultHasher;
use std::fmt;
use std::hash::{Hash, Hasher};
use std::time::Duration;

pub(crate) const MAX_BOUND_AGE: Duration = Duration::from_secs(5);
pub(crate) const MAX_TEXT_CHARS: usize = 16_384;
const MAX_TEXT_BYTES: usize = MAX_TEXT_CHARS * 4;
const CARET_EDIT_TOLERANCE: f64 = 2.0;

/// Local-only fingerprint of a field's value; never retains or prints plaintext.
#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) struct ValueFingerprint {
    pub(crate) byte_len: usize,
    utf16_len: usize,
    hash_a: u64,
    hash_b: u64,
}

impl fmt::Debug for ValueFingerprint {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ValueFingerprint")
            .field("byte_len", &self.byte_len)
            .field("utf16_len", &self.utf16_len)
            .finish()
    }
}

impl ValueFingerprint {
    pub(crate) fn of(text: &str) -> Self {
        let mut a = DefaultHasher::new();
        0x5354_4152_u64.hash(&mut a);
        text.len().hash(&mut a);
        text.as_bytes().hash(&mut a);

        let mut b = DefaultHasher::new();
        0x4449_5645_u64.hash(&mut b);
        for &byte in text.as_bytes().iter().rev() {
            byte.hash(&mut b);
        }

        Self {
            byte_len: text.len(),
            utf16_len: text.encode_utf16().count(),
            hash_a: a.finish(),
            hash_b: b.finish(),
        }
    }
}

pub(crate) fn is_expired(elapsed: Duration) -> bool {
    elapsed > MAX_BOUND_AGE
}

fn valid_mapping(region: [f64; 4], frame: [u32; 2]) -> bool {
    region.iter().all(|v| v.is_finite()) && region[2] > 0.0 && region[3] > 0.0 && frame[0] > 0 && frame[1] > 0
}

pub(crate) fn validate_click_point(
    region: [f64; 4],
    frame: [u32; 2],
    point: [f64; 2],
) -> Result<[i32; 2], &'static str> {
    if !valid_mapping(region, frame) || !point[0].is_finite() || !point[1].is_finite() {
        return Err("stale_target");
    }
    let [x, y] = point;
    if x < region[0] || x >= region[0] + region[2] || y < region[1] || y >= region[1] + region[3] {
        return Err("stale_target");
    }
    let (fx, fy) = (x.floor(), y.floor());
    let range = i32::MIN as f64..=i32::MAX as f64;
    if !range.contains(&fx) || !range.contains(&fy) {
        return Err("stale_target");
    }
    Ok([fx as i32, fy as i32])
}

pub(crate) fn validate_single_line_value(value: &str) -> Result<ValueFingerprint, &'static str> {
    if value.len() > MAX_TEXT_BYTES || value.chars().count() > MAX_TEXT_CHARS || value.contains(['\r', '\n', '\0']) {
        return Err("focus_unverified");
    }
    Ok(ValueFingerprint::of(value))
}

/// Some edit providers use an object replacement character for an empty
/// field and distinct endpoints for visually equivalent caret positions.
/// Require the text on both sides of the single caret to agree with Value.
fn at_value_end(value: &str, doc: &str, prefix: &str, suffix: &str, at_start: bool, childless: bool) -> bool {
    if !childless || prefix != value || value.contains('\u{fffc}') {
        return false;
    }
    if value.is_empty() && at_start && doc == "\u{fffc}" && suffix == doc {
        return true;
    }
    doc == value && suffix.is_empty()
}

pub(crate) fn validate_insert_text(current_bytes: usize, text: &str) -> Result<(), &'static str> {
    if text.is_empty()
        || text.chars().any(char::is_control)
        || current_bytes.saturating_add(text.len()) > MAX_TEXT_BYTES
    {
        return Err("bad_command");
    }
    Ok(())
}

/// Validate and map a screen caret `[left, top, width, height]` into
/// `(frame_rect [x, y, 1..=4, 1..=128], screen_bounds [l, t, r, b])`.
pub(crate) fn map_caret(
    screen_caret: [f64; 4],
    edit_bounds: [i32; 4],
    region: [f64; 4],
    frame: [u32; 2],
) -> Option<([u32; 4], [i32; 4])> {
    if !screen_caret.iter().all(|v| v.is_finite())
        || !valid_mapping(region, frame)
        || edit_bounds[2] <= edit_bounds[0]
        || edit_bounds[3] <= edit_bounds[1]
    {
        return None;
    }
    let [left, top, width, height] = screen_caret;
    if width < 0.0 || height <= 0.0 {
        return None;
    }
    if left < edit_bounds[0] as f64 - CARET_EDIT_TOLERANCE
        || left + width > edit_bounds[2] as f64 + CARET_EDIT_TOLERANCE
        || top < edit_bounds[1] as f64 - CARET_EDIT_TOLERANCE
        || top + height > edit_bounds[3] as f64 + CARET_EDIT_TOLERANCE
    {
        return None;
    }

    let (l, t, r, b) = (
        left.floor(),
        top.floor(),
        (left + width.max(1.0)).ceil(),
        (top + height).ceil(),
    );
    let range = i32::MIN as f64..=i32::MAX as f64;
    if ![l, t, r, b].iter().all(|v| range.contains(v)) {
        return None;
    }
    let screen = [l as i32, t as i32, r as i32, b as i32];
    if screen[2] <= screen[0] || screen[3] <= screen[1] {
        return None;
    }

    let sx = frame[0] as f64 / region[2];
    let sy = frame[1] as f64 / region[3];
    if !sx.is_finite() || !sy.is_finite() {
        return None;
    }
    let fx = ((left - region[0]) * sx).round() as i64;
    let fy = ((top - region[1]) * sy).round() as i64;
    let raw_fw = (width * sx).round() as i64;
    let fw = if raw_fw == 0 { 1 } else { raw_fw };
    let fh = (height * sy).round() as i64;

    if !(1..=4).contains(&fw) || !(1..=128).contains(&fh) {
        return None;
    }
    if fx < 0 || fy < 0 || fx > i64::from(frame[0]) - fw || fy > i64::from(frame[1]) - fh {
        return None;
    }
    Some(([fx as u32, fy as u32, fw as u32, fh as u32], screen))
}

pub(crate) fn point_in_rect(rect: [i32; 4], x: i32, y: i32) -> bool {
    rect[0] <= x && x < rect[2] && rect[1] <= y && y < rect[3]
}

pub(crate) fn rect_occluded(occluders: &[[i32; 4]], rect: [i32; 4]) -> bool {
    occluders
        .iter()
        .any(|o| o[0] < rect[2] && o[2] > rect[0] && o[1] < rect[3] && o[3] > rect[1])
}

#[cfg(windows)]
mod os {
    use std::ffi::c_void;
    use std::time::{Duration, Instant};

    use freefall_client_core::backend::BoundText;
    use freefall_client_core::plan::Mapping;
    use freefall_client_core::privacy::TargetBinding;
    use windows::Win32::Foundation::{HWND, POINT, RECT};
    use windows::Win32::System::Com::SAFEARRAY;
    use windows::Win32::System::Ole::{
        SafeArrayDestroy, SafeArrayGetDim, SafeArrayGetElement, SafeArrayGetElemsize, SafeArrayGetLBound,
        SafeArrayGetUBound, SafeArrayGetVartype,
    };
    use windows::Win32::System::Variant::{VARIANT, VT_R8};
    use windows::Win32::UI::Accessibility::{
        AccessibleObjectFromWindow, IAccessible, IUIAutomation, IUIAutomation2, IUIAutomationElement,
        IUIAutomationTextPattern, IUIAutomationTextRange, IUIAutomationValuePattern, TextPatternRangeEndpoint_End,
        TextPatternRangeEndpoint_Start, UIA_EditControlTypeId, UIA_GroupControlTypeId, UIA_PaneControlTypeId,
        UIA_TextControlTypeId, UIA_TextPatternId, UIA_ValuePatternId,
    };
    use windows::Win32::UI::WindowsAndMessaging::{
        CHILDID_SELF, GA_ROOT, GetAncestor, OBJID_CARET, WindowFromPhysicalPoint,
    };
    use windows::core::{BSTR, Interface};

    use super::{
        MAX_TEXT_BYTES, ValueFingerprint, at_value_end, is_expired, map_caret, point_in_rect, rect_occluded,
        validate_click_point, validate_insert_text, validate_single_line_value,
    };
    use crate::win::{input, monitor, private_click, probe};
    use crate::winlist::{self, BoundInk, PrivateWindowSnapshot};

    const MAX_ANCESTOR_DEPTH: usize = 128;
    const SETTLE_TIMEOUT: Duration = Duration::from_millis(300);
    const POLL_INTERVAL: Duration = Duration::from_millis(10);

    fn auto_focus_disabled(uia: &IUIAutomation) -> bool {
        // SAFETY: read-only property query on this thread's CUIAutomation8 instance.
        uia.cast::<IUIAutomation2>()
            .and_then(|o| unsafe { o.AutoSetFocus() })
            .is_ok_and(|enabled| !enabled.as_bool())
    }

    fn verify_window(
        target: TargetBinding,
        ink: Option<BoundInk>,
        pixel: POINT,
        expected: Option<(&PrivateWindowSnapshot, isize, [i32; 4])>,
    ) -> Result<(PrivateWindowSnapshot, isize), &'static str> {
        let snap = private_click::read_live_snapshot(target, ink).ok_or_else(|| {
            if monitor::motion_epoch().is_none() {
                "input: stopped"
            } else {
                "stale_target"
            }
        })?;
        let root = probe::hwnd(snap.hwnd);
        if !point_in_rect(snap.bounds, pixel.x, pixel.y)
            || winlist::is_occluded(&snap.occluders, pixel.x, pixel.y)
            || input::selected_monitor(root, Some(pixel)) != Some(snap.monitor)
        {
            return Err("stale_target");
        }
        // SAFETY: read-only physical hit test verified against the unique target root.
        let receiver = unsafe { WindowFromPhysicalPoint(pixel) };
        if !private_click::receiver_valid(receiver, root, target, pixel) {
            return Err("off_target_window");
        }
        let rx = receiver.0 as isize;
        if let Some((exp, exp_rx, caret_screen)) = expected
            && (!snap.same_identity(exp) || rx != exp_rx || rect_occluded(&snap.occluders, caret_screen))
        {
            return Err("stale_target");
        }
        Ok((snap, rx))
    }

    /// Take ownership of the UIA range result. Accept exactly one narrow
    /// rectangle, never an enclosing edit box or a union of multiple rows.
    unsafe fn take_selection_rect(array: *mut SAFEARRAY) -> Option<[f64; 4]> {
        if array.is_null() {
            return None;
        }
        // SAFETY: the caller transfers a UIA SAFEARRAY. Read four doubles
        // only after checking the array shape, variant type and element size.
        let rect = (|| unsafe {
            if SafeArrayGetDim(array) != 1
                || SafeArrayGetVartype(array).ok()? != VT_R8
                || SafeArrayGetElemsize(array) as usize != size_of::<f64>()
                || SafeArrayGetLBound(array, 1).ok()? != 0
                || SafeArrayGetUBound(array, 1).ok()? != 3
            {
                return None;
            }
            let mut rect = [0.0_f64; 4];
            for (i, v) in rect.iter_mut().enumerate() {
                SafeArrayGetElement(array, &(i as i32), std::ptr::from_mut(v).cast()).ok()?;
            }
            let [_, _, width, height] = rect;
            (rect.iter().all(|x| x.is_finite()) && (1.0..=4.0).contains(&width) && (1.0..=128.0).contains(&height))
                .then_some(rect)
        })();
        // SAFETY: this is the single release, including on malformed results.
        unsafe { SafeArrayDestroy(array) }.ok()?;
        rect
    }

    #[test]
    fn selection_requires_one_real_caret_rectangle() {
        use windows::Win32::System::Ole::{SafeArrayCreateVector, SafeArrayPutElement};
        use windows::Win32::System::Variant::VT_I4;
        fn parse(entries: &[f64]) -> Option<[f64; 4]> {
            // SAFETY: build an owned double vector and transfer it once.
            unsafe {
                let ptr = SafeArrayCreateVector(VT_R8, 0, entries.len() as u32);
                assert!(!ptr.is_null());
                for (i, v) in entries.iter().enumerate() {
                    SafeArrayPutElement(ptr, &(i as i32), std::ptr::from_ref(v).cast()).unwrap();
                }
                take_selection_rect(ptr)
            }
        }
        let caret = [188.0, 973.0, 1.0, 29.0];
        assert_eq!(parse(&caret), Some(caret));
        assert_eq!(parse(&[]), None);
        assert_eq!(parse(&caret.repeat(2)), None);
        for bad in [
            [142.0, 973.0, 1024.0, 67.0],
            [188.0, 973.0, 0.0, 29.0],
            [188.0, 973.0, 1.0, 129.0],
            [f64::NAN, 973.0, 1.0, 29.0],
        ] {
            assert_eq!(parse(&bad), None);
        }
        // SAFETY: the parser owns these arrays, including rejected variants.
        unsafe {
            assert_eq!(take_selection_rect(SafeArrayCreateVector(VT_I4, 0, 4)), None);
            assert_eq!(take_selection_rect(SafeArrayCreateVector(VT_R8, 1, 4)), None);
        }
    }

    fn read_caret(root: HWND, selection: Option<&IUIAutomationTextRange>) -> Option<[f64; 4]> {
        if root.0.is_null() {
            return None;
        }
        // SAFETY: read-only MSAA query on the verified bound root HWND.
        unsafe {
            let mut raw: *mut c_void = std::ptr::null_mut();
            AccessibleObjectFromWindow(root, OBJID_CARET.0 as u32, &IAccessible::IID, &mut raw).ok()?;
            if raw.is_null() {
                return None;
            }
            let acc = IAccessible::from_raw(raw);
            let (mut left, mut top, mut width, mut height) = (0i32, 0i32, -1i32, -1i32);
            acc.accLocation(
                &mut left,
                &mut top,
                &mut width,
                &mut height,
                &VARIANT::from(CHILDID_SELF as i32),
            )
            .ok()?;
            // After SetValue an IME can leave a successful but all-zero
            // OBJID_CARET. Only then consult the verified end of a nonempty
            // edit. A failed query or incompatible MSAA location stays final.
            if (left, top, width, height) == (0, 0, 0, 0) {
                return take_selection_rect(selection?.GetBoundingRectangles().ok()?);
            }
            (width >= 0 && height > 0).then_some([left as f64, top as f64, width as f64, height as f64])
        }
    }

    fn rect_array(r: RECT) -> [i32; 4] {
        [r.left, r.top, r.right, r.bottom]
    }

    enum HitEdit {
        NotEdit,
        Edit {
            element: IUIAutomationElement,
            enabled: bool,
        },
    }

    /// Single bounded `RawViewWalker` climb from `leaf` to `host`: verifies
    /// same PID and non-password at every node, promotes `Text` leaves inside
    /// an `Edit` through passive containers, and rejects nested edits.
    fn walk_to_host(
        uia: &IUIAutomation,
        leaf: &IUIAutomationElement,
        host: &IUIAutomationElement,
        pid: u32,
    ) -> Result<HitEdit, &'static str> {
        // SAFETY: read-only UIA queries on the bound process's element tree.
        unsafe {
            let walker = uia.RawViewWalker().map_err(|_| "focus_unverified")?;
            let leaf_kind = leaf.CurrentControlType().map_err(|_| "focus_unverified")?;
            let mut may_promote = leaf_kind == UIA_EditControlTypeId || leaf_kind == UIA_TextControlTypeId;
            let mut edit: Option<IUIAutomationElement> = None;
            let mut enabled = true;
            let mut current = leaf.clone();

            for depth in 0..MAX_ANCESTOR_DEPTH {
                if current.CurrentProcessId().ok().map(|p| p as u32) != Some(pid) {
                    return Err("off_target_window");
                }
                if !current.CurrentIsPassword().is_ok_and(|b| !b.as_bool()) {
                    return Err("secure_target");
                }
                let kind = current.CurrentControlType().map_err(|_| "focus_unverified")?;
                if !current.CurrentIsEnabled().is_ok_and(|b| b.as_bool()) {
                    enabled = false;
                }
                if kind == UIA_EditControlTypeId {
                    if edit.is_some() {
                        return Err("focus_unverified");
                    }
                    if may_promote {
                        edit = Some(current.clone());
                    }
                } else if edit.is_none()
                    && depth > 0
                    && ![UIA_TextControlTypeId, UIA_GroupControlTypeId, UIA_PaneControlTypeId].contains(&kind)
                {
                    may_promote = false;
                }
                if uia.CompareElements(&current, host).is_ok_and(|b| b.as_bool()) {
                    return Ok(match edit {
                        Some(element) => HitEdit::Edit { element, enabled },
                        None => HitEdit::NotEdit,
                    });
                }
                current = walker.GetParentElement(&current).map_err(|_| {
                    if edit.is_some() {
                        "focus_unverified"
                    } else {
                        "stale_target"
                    }
                })?;
            }
            Err(if edit.is_some() {
                "focus_unverified"
            } else {
                "stale_target"
            })
        }
    }

    struct EditText {
        value_digest: ValueFingerprint,
        value: String,
        verified: bool,
        selection: Option<IUIAutomationTextRange>,
    }

    fn writable_value_pattern(edit: &IUIAutomationElement) -> Result<IUIAutomationValuePattern, &'static str> {
        // SAFETY: read-only ValuePattern check on a verified non-password Edit.
        unsafe {
            let pat = edit
                .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                .map_err(|_| "focus_unverified")?;
            if pat.CurrentIsReadOnly().map(|b| b.as_bool()).unwrap_or(true) {
                return Err("focus_unverified");
            }
            Ok(pat)
        }
    }

    /// Read the control's value and the document independently. A collapsed
    /// caret must leave the full value on its left and no text on its right.
    fn read_edit_text(edit: &IUIAutomationElement, check_selection: bool) -> Result<EditText, &'static str> {
        const UNVERIFIED: &str = "focus_unverified";
        let val_pat = writable_value_pattern(edit)?;
        let decode =
            |s: windows::core::Result<BSTR>| String::try_from(s.map_err(|_| UNVERIFIED)?).map_err(|_| UNVERIFIED);
        // SAFETY: read-only queries and private range copies on a verified non-password Edit.
        unsafe {
            let value = decode(val_pat.CurrentValue())?;
            let value_digest = validate_single_line_value(&value)?;
            let text = edit
                .GetCurrentPatternAs::<IUIAutomationTextPattern>(UIA_TextPatternId)
                .map_err(|_| UNVERIFIED)?;
            let doc = text.DocumentRange().map_err(|_| UNVERIFIED)?;
            let limit = MAX_TEXT_BYTES as i32 + 1;
            let body = decode(doc.GetText(limit))?;
            let childless = doc
                .GetChildren()
                .and_then(|children| children.Length())
                .map_err(|_| UNVERIFIED)?
                == 0;
            let mut result = EditText {
                value_digest,
                value,
                verified: false,
                selection: None,
            };
            result.verified = if check_selection {
                let selections = text.GetSelection().map_err(|_| UNVERIFIED)?;
                if selections.Length().map_err(|_| UNVERIFIED)? != 1 {
                    // Asynchronous clicks can leave the previous selection in
                    // place briefly. Only bind() may wait for a collapsed caret.
                    return Ok(result);
                }
                let sel = selections.GetElement(0).map_err(|_| UNVERIFIED)?;
                let start = TextPatternRangeEndpoint_Start;
                let end = TextPatternRangeEndpoint_End;
                if sel.CompareEndpoints(start, &sel, end).map_err(|_| UNVERIFIED)? != 0
                    || !decode(sel.GetText(1))?.is_empty()
                {
                    return Ok(result);
                }
                let left = doc.Clone().map_err(|_| UNVERIFIED)?;
                let right = doc.Clone().map_err(|_| UNVERIFIED)?;
                left.MoveEndpointByRange(end, &sel, start).map_err(|_| UNVERIFIED)?;
                right.MoveEndpointByRange(start, &sel, end).map_err(|_| UNVERIFIED)?;
                let at_start = sel.CompareEndpoints(start, &doc, start).map_err(|_| UNVERIFIED)? == 0;
                let verified = at_value_end(
                    &result.value,
                    &body,
                    &decode(left.GetText(limit))?,
                    &decode(right.GetText(limit))?,
                    at_start,
                    childless,
                );
                if verified && !result.value.is_empty() {
                    result.selection = Some(sel);
                }
                verified
            } else {
                childless && body == result.value
            };
            Ok(result)
        }
    }

    /// Confirm in one `ElementFromPoint` + `walk_to_host` that `pixel` still
    /// hits `edit` with valid same-PID, non-password, enabled ancestry, and
    /// return `(edit_bounds, has_focus)`.
    fn confirm_bound_edit(
        uia: &IUIAutomation,
        pixel: POINT,
        host: &IUIAutomationElement,
        edit: &IUIAutomationElement,
        pid: u32,
    ) -> Result<([i32; 4], bool), &'static str> {
        // SAFETY: read-only UIA queries on the bound target element.
        unsafe {
            let leaf = uia.ElementFromPoint(pixel).map_err(|_| "stale_target")?;
            match walk_to_host(uia, &leaf, host, pid)? {
                HitEdit::Edit { element, enabled: true } => {
                    if !uia.CompareElements(&element, edit).is_ok_and(|b| b.as_bool()) {
                        return Err("stale_target");
                    }
                }
                HitEdit::Edit { enabled: false, .. } => return Err("element_disabled"),
                HitEdit::NotEdit => return Err("stale_target"),
            }
            if !edit.CurrentControlType().is_ok_and(|k| k == UIA_EditControlTypeId) {
                return Err("focus_unverified");
            }
            let bounds = rect_array(edit.CurrentBoundingRectangle().map_err(|_| "stale_target")?);
            let focused = edit.CurrentHasKeyboardFocus().is_ok_and(|b| b.as_bool());
            Ok((bounds, focused))
        }
    }

    pub(in crate::win) fn bind(
        uia: &IUIAutomation,
        target: TargetBinding,
        mapping: Mapping,
        point: [f64; 2],
    ) -> Result<Option<Box<dyn BoundText>>, String> {
        let bound_at = Instant::now();
        if !auto_focus_disabled(uia) {
            return Err("stale_target".into());
        }
        let [px, py] = validate_click_point(mapping.region, mapping.frame, point).map_err(str::to_string)?;
        let pixel = POINT { x: px, y: py };
        let epoch = monitor::motion_epoch().ok_or("input: stopped")?;
        if private_click::any_takeover_key_down() || probe::start_time(target.pid) != Some(target.start_time) {
            return Err("stale_target".into());
        }

        // Probe the hit leaf first so non-edit clicks keep old behavior (`Ok(None)`).
        // SAFETY: read-only physical hit test and UIA ElementFromPoint.
        let hit_hwnd = unsafe { WindowFromPhysicalPoint(pixel) };
        if !input::owned_by(hit_hwnd, target) {
            return Err("off_target_window".into());
        }
        // SAFETY: read-only ancestor query on a verified target window.
        let hit_root = unsafe { GetAncestor(hit_hwnd, GA_ROOT) };
        let (owner_pid, inner_hwnd) = probe::owner_of(hit_root);
        if owner_pid != target.pid {
            return Err("off_target_window".into());
        }
        // SAFETY: read-only UIA queries on the auto-focus-disabled UIA instance.
        let (host, edit) = unsafe {
            let host = uia
                .ElementFromHandle(probe::hwnd(inner_hwnd))
                .map_err(|_| "focus_unverified")?;
            let leaf = uia.ElementFromPoint(pixel).map_err(|_| "focus_unverified")?;
            match walk_to_host(uia, &leaf, &host, target.pid).map_err(str::to_string)? {
                HitEdit::NotEdit => return Ok(None),
                HitEdit::Edit { enabled: false, .. } => return Err("element_disabled".into()),
                HitEdit::Edit { element, enabled: true } => (host, element),
            }
        };

        // Edit hit: fail closed from here on (never `Ok(None)`).
        let ink = private_click::desktop_ink();
        let deadline = bound_at + SETTLE_TIMEOUT;
        loop {
            let (snap, rx) = verify_window(target, ink, pixel, None).map_err(str::to_string)?;
            if snap.epoch != epoch || snap.hwnd != hit_root.0 as isize || rx != hit_hwnd.0 as isize {
                return Err("stale_target".into());
            }
            let (edit_bounds, focused) =
                confirm_bound_edit(uia, pixel, &host, &edit, target.pid).map_err(str::to_string)?;
            if !point_in_rect(edit_bounds, px, py) {
                return Err("stale_target".into());
            }

            if focused {
                let text = read_edit_text(&edit, true).map_err(str::to_string)?;
                if text.verified
                    && let Some(raw_caret) = read_caret(probe::hwnd(snap.hwnd), text.selection.as_ref())
                    && let Some((caret, caret_screen)) =
                        map_caret(raw_caret, edit_bounds, mapping.region, mapping.frame)
                {
                    if rect_occluded(&snap.occluders, caret_screen) {
                        return Err("stale_target".into());
                    }
                    return Ok(Some(Box::new(WinBoundText {
                        uia: uia.clone(),
                        edit,
                        host,
                        mapping,
                        ink,
                        bound_at,
                        expected_window: PrivateWindowSnapshot {
                            occluders: Vec::new(),
                            ..snap
                        },
                        receiver: rx,
                        pixel,
                        edit_bounds,
                        caret,
                        caret_screen,
                        value_digest: text.value_digest,
                    })));
                }
            }

            if Instant::now() >= deadline {
                return Err("focus_unverified".into());
            }
            std::thread::sleep(POLL_INTERVAL);
        }
    }

    enum ReadMode {
        /// Check that the target and its insertion point are still unchanged.
        Current,
        /// Post-write readback: verifies both `ValuePattern` and `DocumentRange.GetText` match.
        Readback(ValueFingerprint),
    }

    struct WinBoundText {
        uia: IUIAutomation,
        edit: IUIAutomationElement,
        host: IUIAutomationElement,
        mapping: Mapping,
        ink: Option<BoundInk>,
        bound_at: Instant,
        expected_window: PrivateWindowSnapshot,
        receiver: isize,
        pixel: POINT,
        edit_bounds: [i32; 4],
        caret: [u32; 4],
        caret_screen: [i32; 4],
        value_digest: ValueFingerprint,
    }

    impl WinBoundText {
        /// Only readback may return None while the target is updating.
        fn verify(&self, mode: ReadMode) -> Result<Option<String>, &'static str> {
            let is_readback = matches!(mode, ReadMode::Readback(_));
            if !is_readback && is_expired(Instant::now().saturating_duration_since(self.bound_at)) {
                return Err("stale_target");
            }
            if !auto_focus_disabled(&self.uia) {
                return Err("stale_target");
            }
            let target = self.expected_window.target;
            let (snap, _) = verify_window(
                target,
                self.ink,
                self.pixel,
                Some((&self.expected_window, self.receiver, self.caret_screen)),
            )?;
            let (bounds, focused) = confirm_bound_edit(&self.uia, self.pixel, &self.host, &self.edit, target.pid)?;
            if !focused {
                return Err("focus_unverified");
            }
            if !is_readback && bounds != self.edit_bounds {
                return Err("stale_target");
            }

            match mode {
                ReadMode::Current => {
                    let text = read_edit_text(&self.edit, true)?;
                    if !text.verified {
                        return Err("focus_unverified");
                    }
                    if text.value_digest != self.value_digest {
                        return Err("stale_target");
                    }
                    let raw_caret =
                        read_caret(probe::hwnd(snap.hwnd), text.selection.as_ref()).ok_or("focus_unverified")?;
                    let (mapped, _) = map_caret(raw_caret, bounds, self.mapping.region, self.mapping.frame)
                        .ok_or("focus_unverified")?;
                    if mapped != self.caret {
                        return Err("stale_target");
                    }
                    Ok(Some(text.value))
                }
                ReadMode::Readback(expected_digest) => {
                    let text = read_edit_text(&self.edit, false)?;
                    Ok((text.verified && text.value_digest == expected_digest).then_some(text.value))
                }
            }
        }
    }

    impl BoundText for WinBoundText {
        fn caret(&self) -> [u32; 4] {
            self.caret
        }

        fn valid(&self) -> bool {
            matches!(self.verify(ReadMode::Current), Ok(Some(_)))
        }

        fn insert(self: Box<Self>, text: &str) -> Result<Instant, String> {
            let this = *self;
            validate_insert_text(this.value_digest.byte_len, text).map_err(str::to_string)?;
            let current = this
                .verify(ReadMode::Current)
                .map_err(str::to_string)?
                .ok_or("focus_unverified")?;
            let expected = format!("{current}{text}");
            drop(current);
            let expected_digest = validate_single_line_value(&expected).map_err(str::to_string)?;

            // Complete the UIA queries before the final takeover and expiry checks.
            let pat = writable_value_pattern(&this.edit).map_err(str::to_string)?;
            let text = BSTR::from(expected.as_str());
            let target = this.expected_window.target;
            if !auto_focus_disabled(&this.uia)
                || probe::start_time(target.pid) != Some(target.start_time)
                || private_click::any_takeover_key_down()
                || monitor::motion_epoch() != Some(this.expected_window.epoch)
                || is_expired(Instant::now().saturating_duration_since(this.bound_at))
            {
                return Err(if monitor::motion_epoch().is_none() {
                    "input: stopped".into()
                } else {
                    "stale_target".into()
                });
            }
            crate::win::interrupt::check()?;
            let posted_at = Instant::now();
            // SAFETY: single SetValue call on the verified, auto-focus-disabled UIA element.
            let write_res = unsafe { pat.SetValue(&text) };
            drop(text);
            drop(expected);
            if write_res.is_err() {
                return Err("focus_unverified".into());
            }

            let deadline = Instant::now() + SETTLE_TIMEOUT;
            loop {
                crate::win::interrupt::check()?;
                match this
                    .verify(ReadMode::Readback(expected_digest))
                    .map_err(str::to_string)?
                {
                    Some(_) => return Ok(posted_at),
                    None if Instant::now() >= deadline => return Err("focus_unverified".into()),
                    None => std::thread::sleep(POLL_INTERVAL),
                }
            }
        }
    }
}

#[cfg(windows)]
pub(super) use os::bind;

#[cfg(test)]
mod tests {
    use super::*;

    const REGION: [f64; 4] = [100.0, 50.0, 1280.0, 800.0];
    const FRAME: [u32; 2] = [1280, 800];
    const EDIT_BOUNDS: [i32; 4] = [200, 100, 500, 140];

    #[test]
    fn click_point_validation_enforces_region_and_finiteness() {
        assert_eq!(validate_click_point(REGION, FRAME, [250.9, 120.2]), Ok([250, 120]));
        assert_eq!(validate_click_point(REGION, FRAME, [100.0, 50.0]), Ok([100, 50]));
        for bad in [[99.9, 50.0], [1380.0, 50.0], [f64::NAN, 120.0], [f64::INFINITY, 120.0]] {
            assert_eq!(validate_click_point(REGION, FRAME, bad), Err("stale_target"));
        }
        assert_eq!(
            validate_click_point([0.0, 0.0, 0.0, 100.0], FRAME, [0.0, 0.0]),
            Err("stale_target")
        );
        assert_eq!(
            validate_click_point(REGION, [0, 800], [250.0, 120.0]),
            Err("stale_target")
        );
    }

    #[test]
    fn caret_mapping_and_occlusion_enforce_real_narrow_caret_bounds() {
        // Zero-width collapsed caret promotes to 1; scaled 2x downscale maps cleanly.
        assert_eq!(
            map_caret([280.2, 110.4, 0.0, 20.1], EDIT_BOUNDS, REGION, FRAME),
            Some(([180, 60, 1, 20], [280, 110, 282, 131]))
        );
        assert_eq!(
            map_caret([280.0, 110.0, 2.0, 40.0], [200, 100, 500, 160], REGION, [640, 400]).map(|(c, _)| c),
            Some([90, 30, 1, 20])
        );
        // Real Chrome Win11 evidence: MSAA OBJID_CARET [142, 973, 1, 29] with
        // frame origin [3, 724] -> [139, 249, 1, 29]; full UIA box 1024x67 rejected.
        let chrome_edit = [140, 954, 1164, 1021];
        let chrome_region = [3.0, 724.0, 1280.0, 800.0];
        assert_eq!(
            map_caret([142.0, 973.0, 1.0, 29.0], chrome_edit, chrome_region, FRAME).map(|(c, _)| c),
            Some([139, 249, 1, 29])
        );
        assert_eq!(
            map_caret([140.0, 954.0, 1024.0, 67.0], chrome_edit, chrome_region, FRAME),
            None
        );
        // Boundary acceptance (4x128) and rejections (width>4, height 0/>128, negative, outside edit/frame).
        assert_eq!(
            map_caret([280.0, 110.0, 4.0, 128.0], [200, 100, 500, 260], REGION, FRAME).map(|(c, _)| c),
            Some([180, 60, 4, 128])
        );
        for bad in [
            [280.0, 110.0, 5.0, 20.0],
            [280.0, 110.0, 1.0, 0.0],
            [280.0, 110.0, 1.0, 129.0],
            [280.0, 110.0, -1.0, 20.0],
            [520.0, 110.0, 1.0, 20.0],
            [1380.0, 110.0, 0.0, 20.0],
        ] {
            assert_eq!(
                map_caret(bad, [200, 100, 500, 260], REGION, FRAME),
                None,
                "must reject {bad:?}"
            );
        }
        // A zero-width caret can still scale to an overflowing offset.
        for span in [1e-300, f64::MIN_POSITIVE] {
            assert_eq!(
                map_caret(
                    [280.0, 110.0, 0.0, 20.0],
                    EDIT_BOUNDS,
                    [100.0, 50.0, span, 800.0],
                    FRAME
                ),
                None
            );
        }
        // Occlusion overlap and half-open bounds.
        let screen = [280, 110, 282, 131];
        assert!(rect_occluded(&[[270, 100, 281, 140]], screen));
        assert!(!rect_occluded(&[[270, 100, 280, 140]], screen));
        assert!(point_in_rect([10, 20, 30, 40], 10, 20));
        assert!(!point_in_rect([10, 20, 30, 40], 30, 20));
    }

    #[test]
    fn empty_edit_sentinel_must_be_the_only_object_and_not_a_draft() {
        let marker = "\u{fffc}";
        assert!(at_value_end("", "", "", "", true, true));
        assert!(at_value_end("", marker, "", marker, true, true));
        assert!(!at_value_end("", marker, "", marker, true, false));
        assert!(!at_value_end("", marker, "", marker, false, true));
        assert!(!at_value_end("", marker, "", "", true, true));
        assert!(!at_value_end(marker, marker, marker, "", false, true));
        assert!(!at_value_end("", "\u{200b}", "", "\u{200b}", true, true));
    }

    #[test]
    fn collapsed_range_needs_the_exact_draft_before_the_caret_and_nothing_after() {
        let text = "湖心🌕";
        assert!(at_value_end(text, text, text, "", false, true));
        assert!(!at_value_end(text, text, "湖心", "🌕", false, true));
        assert!(!at_value_end(text, text, text, "x", false, true));
        assert!(!at_value_end(text, "湖心🌕 ", text, "", false, true));
        assert!(!at_value_end(text, text, text, "", false, false));
        assert!(!at_value_end(text, text, "湖心", "", false, true));
    }

    #[test]
    fn value_fingerprint_and_single_line_rules_never_expose_plaintext() {
        let d1 = validate_single_line_value("hello 世界").unwrap();
        let d2 = validate_single_line_value("hello 世界!").unwrap();
        assert_ne!(d1, d2);
        assert!(!format!("{d1:?}").contains("hello"));
        assert!(!format!("{d1:?}").contains("世界"));

        assert!(validate_single_line_value("").is_ok());
        for bad in ["a\nb", "a\rb", "a\0b"] {
            assert_eq!(validate_single_line_value(bad), Err("focus_unverified"));
        }
        assert!(validate_insert_text(5, " world").is_ok());
        for bad in ["", "a\nb", "a\rb", "a\tb"] {
            assert_eq!(validate_insert_text(5, bad), Err("bad_command"));
        }
        assert_eq!(validate_insert_text(MAX_TEXT_BYTES, "a"), Err("bad_command"));
        assert!(!is_expired(MAX_BOUND_AGE));
        assert!(is_expired(MAX_BOUND_AGE + Duration::from_millis(1)));
    }
}
