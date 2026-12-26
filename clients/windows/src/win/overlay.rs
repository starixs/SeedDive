//! Pure-native Windows zero-focus screen overlay using Win32 + DirectComposition
//! with Direct3D 11, Direct2D and DirectWrite for 1:1 visual and behavioral parity
//! to macOS `OverlayPanel` + `DrawLayer.swift`.
//!
//! - Zero WebView2 / browser / HTML / Canvas.
//! - Window layer: `WS_EX_NOREDIRECTIONBITMAP | WS_EX_LAYERED | WS_EX_TRANSPARENT |
//!   WS_EX_NOACTIVATE | WS_EX_TOPMOST | WS_EX_TOOLWINDOW`, shown strictly via
//!   `SetWindowPos(HWND_TOPMOST, ..., SWP_NOACTIVATE | SWP_SHOWWINDOW)`.
//! - Capture exclusion: `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`.
//! - Visual parity with Mac `DrawLayer.swift`:
//!   - Two-tone silhouette 3-pass strokes (dark shadow -> crisp white outline ->
//!     vibrant color), readable over both light and dark apps.
//!   - Catmull-Rom cubic Bezier smoothing (`AddBezier`) for `pen`/`stroke`/`marker`.
//!   - Curved upward quadratic Bezier arrows (`AddQuadraticBezier`) + 4-point
//!     swallowtail arrowheads.
//!   - Clockwise 12-o'clock circle/ellipse draw-on + rounded-rect draw-on.
//!   - Mac-style smart non-overlapping pill/card placement + card connector line.
//!   - Real 60Hz `DirectComposition` animation loop (`progress` & `opacity`).

use std::num::NonZeroIsize;
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant};

use windows::Win32::Foundation::{D2DERR_RECREATE_TARGET, HWND, LPARAM, LRESULT, POINT, WPARAM};
use windows::Win32::Graphics::Direct2D::Common::{
    D2D_RECT_F, D2D_SIZE_F, D2D1_ALPHA_MODE_PREMULTIPLIED, D2D1_BEZIER_SEGMENT, D2D1_COLOR_F, D2D1_FIGURE_BEGIN_FILLED,
    D2D1_FIGURE_BEGIN_HOLLOW, D2D1_FIGURE_END_CLOSED, D2D1_FIGURE_END_OPEN, D2D1_PIXEL_FORMAT,
};
use windows::Win32::Graphics::Direct2D::{
    D2D1_ANTIALIAS_MODE_PER_PRIMITIVE, D2D1_ARC_SEGMENT, D2D1_ARC_SIZE_SMALL, D2D1_BITMAP_OPTIONS_CANNOT_DRAW,
    D2D1_BITMAP_OPTIONS_TARGET, D2D1_BITMAP_PROPERTIES1, D2D1_CAP_STYLE_ROUND, D2D1_DEVICE_CONTEXT_OPTIONS_NONE,
    D2D1_DRAW_TEXT_OPTIONS_ENABLE_COLOR_FONT, D2D1_ELLIPSE, D2D1_FACTORY_TYPE_SINGLE_THREADED, D2D1_LINE_JOIN_ROUND,
    D2D1_QUADRATIC_BEZIER_SEGMENT, D2D1_ROUNDED_RECT, D2D1_STROKE_STYLE_PROPERTIES1, D2D1_SWEEP_DIRECTION_CLOCKWISE,
    D2D1_TEXT_ANTIALIAS_MODE_GRAYSCALE, D2D1CreateFactory, ID2D1Device, ID2D1DeviceContext, ID2D1Factory1,
    ID2D1PathGeometry, ID2D1SolidColorBrush, ID2D1StrokeStyle,
};
use windows::Win32::Graphics::Direct3D::{D3D_DRIVER_TYPE_HARDWARE, D3D_DRIVER_TYPE_WARP};
use windows::Win32::Graphics::Direct3D11::{
    D3D11_CREATE_DEVICE_BGRA_SUPPORT, D3D11_SDK_VERSION, D3D11CreateDevice, ID3D11Device,
};
use windows::Win32::Graphics::DirectComposition::{
    DCompositionCreateDevice, IDCompositionDevice, IDCompositionTarget, IDCompositionVisual,
};
use windows::Win32::Graphics::DirectWrite::{
    DWRITE_FACTORY_TYPE_SHARED, DWRITE_FONT_STRETCH_NORMAL, DWRITE_FONT_STYLE_NORMAL, DWRITE_FONT_WEIGHT_BOLD,
    DWRITE_FONT_WEIGHT_REGULAR, DWRITE_FONT_WEIGHT_SEMI_BOLD, DWRITE_PARAGRAPH_ALIGNMENT_CENTER,
    DWRITE_TEXT_ALIGNMENT_CENTER, DWRITE_TEXT_ALIGNMENT_LEADING, DWRITE_WORD_WRAPPING_WRAP, DWriteCreateFactory,
    IDWriteFactory, IDWriteTextFormat,
};
use windows::Win32::Graphics::Dxgi::Common::{
    DXGI_ALPHA_MODE_PREMULTIPLIED, DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_SAMPLE_DESC,
};
use windows::Win32::Graphics::Dxgi::{
    CreateDXGIFactory2, DXGI_CREATE_FACTORY_FLAGS, DXGI_ERROR_DEVICE_REMOVED, DXGI_ERROR_DEVICE_RESET,
    DXGI_SCALING_STRETCH, DXGI_SWAP_CHAIN_DESC1, DXGI_SWAP_EFFECT_FLIP_SEQUENTIAL, DXGI_USAGE_RENDER_TARGET_OUTPUT,
    IDXGIDevice, IDXGIFactory2, IDXGISurface, IDXGISwapChain1,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::UI::HiDpi::{DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2, SetProcessDpiAwarenessContext};
use windows::Win32::UI::WindowsAndMessaging::{
    CreateWindowExW, DefWindowProcW, DestroyWindow, DispatchMessageW, GWL_EXSTYLE, GWLP_USERDATA, GetCursorPos,
    GetForegroundWindow, GetWindowDisplayAffinity, GetWindowLongPtrW, HTTRANSPARENT, HWND_TOPMOST, IsWindowVisible,
    MA_NOACTIVATE, MSG, PM_REMOVE, PeekMessageW, RegisterClassW, SW_HIDE, SWP_NOACTIVATE, SWP_SHOWWINDOW,
    SetWindowDisplayAffinity, SetWindowLongPtrW, SetWindowPos, ShowWindow, TranslateMessage, WDA_EXCLUDEFROMCAPTURE,
    WDA_NONE, WINDOW_EX_STYLE, WM_MOUSEACTIVATE, WM_NCHITTEST, WNDCLASSW, WS_EX_LAYERED, WS_EX_NOACTIVATE,
    WS_EX_NOREDIRECTIONBITMAP, WS_EX_TOOLWINDOW, WS_EX_TOPMOST, WS_EX_TRANSPARENT, WS_POPUP,
};
use windows::core::{HSTRING, Interface, PCWSTR, w};

use crate::draw::{
    DrawBoard, DrawItem, PointerFrame, PointerSpec, PointerState, Pt, RectF, Rgba, arrow_control, catmull_rom_segments,
    edge_point, label_anchor_rect, place_card, sample_catmull_rom, sample_ellipse_clockwise, sample_rounded_rect,
    swallowtail_head, trim_polyline, trim_quad_bezier,
};

macro_rules! d2d_pt {
    ($x:expr, $y:expr $(,)?) => {{
        let mut p = D2D1_ELLIPSE::default().point;
        p.X = $x;
        p.Y = $y;
        p
    }};
}

pub use crate::draw::{
    OVERLAY_CLASS, OVERLAY_EX_STYLE_BITS, OverlayBackoff, active_overlay_indicator, allocate_overlay_indicator,
    overlay_ex_style_has_zero_focus, register_active_overlay_indicator, resolve_overlay_indicator,
};

const _: () = assert!(
    OVERLAY_EX_STYLE_BITS
        == (WS_EX_NOREDIRECTIONBITMAP.0
            | WS_EX_LAYERED.0
            | WS_EX_TRANSPARENT.0
            | WS_EX_NOACTIVATE.0
            | WS_EX_TOPMOST.0
            | WS_EX_TOOLWINDOW.0)
);

unsafe extern "system" fn overlay_wnd_proc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    match msg {
        WM_NCHITTEST => LRESULT(HTTRANSPARENT as isize),
        WM_MOUSEACTIVATE => LRESULT(MA_NOACTIVATE as isize),
        _ => unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) },
    }
}

// Own the HWND from creation, including failures during GPU initialization.
struct OverlayWindow(HWND);

pub struct NativeOverlay {
    origin_x: i32,
    origin_y: i32,
    width: u32,
    height: u32,
    label_fmt: IDWriteTextFormat,
    card_header_fmt: IDWriteTextFormat,
    card_body_fmt: IDWriteTextFormat,
    step_fmt: IDWriteTextFormat,
    dwrite: IDWriteFactory,
    round_stroke: ID2D1StrokeStyle,
    d2d_ctx: ID2D1DeviceContext,
    _d2d_device: ID2D1Device,
    d2d_factory: ID2D1Factory1,
    dcomp_visual: IDCompositionVisual,
    dcomp_target: IDCompositionTarget,
    dcomp_device: IDCompositionDevice,
    swap_chain: IDXGISwapChain1,
    _d3d_device: ID3D11Device,
    capture_excluded: bool,
    // Keep `window` LAST so all D2D/DComp/DXGI/D3D11 resources drop before DestroyWindow.
    window: OverlayWindow,
}

impl Drop for NativeOverlay {
    fn drop(&mut self) {
        unsafe {
            self.d2d_ctx.SetTarget(None);
            let _ = self.dcomp_visual.SetContent(None);
            let _ = self.dcomp_target.SetRoot(None);
            let _ = self.dcomp_device.Commit();
        }
    }
}

#[derive(Debug)]
enum RenderError {
    DeviceLost(String),
    Other(String),
}

impl RenderError {
    fn into_message(self) -> String {
        match self {
            Self::DeviceLost(m) | Self::Other(m) => m,
        }
    }
}

fn is_device_lost_hr(hr: windows::core::HRESULT) -> bool {
    hr == DXGI_ERROR_DEVICE_REMOVED || hr == DXGI_ERROR_DEVICE_RESET || hr == D2DERR_RECREATE_TARGET
}

impl NativeOverlay {
    pub fn create(x: i32, y: i32, width: u32, height: u32, exclude_capture: bool) -> Result<Self, String> {
        Self::create_for_indicator((x, y, width, height), exclude_capture, None)
    }

    fn create_for_indicator(
        (x, y, width, height): (i32, i32, u32, u32),
        exclude_capture: bool,
        indicator: Option<NonZeroIsize>,
    ) -> Result<Self, String> {
        unsafe {
            let _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);

            let hinstance = GetModuleHandleW(None).map_err(|e| format!("GetModuleHandleW: {e}"))?;
            let name = HSTRING::from(OVERLAY_CLASS);
            let class_name = PCWSTR(name.as_ptr());
            let wc = WNDCLASSW {
                lpfnWndProc: Some(overlay_wnd_proc),
                hInstance: hinstance.into(),
                lpszClassName: class_name,
                ..Default::default()
            };
            let _ = RegisterClassW(&wc);

            let hwnd = CreateWindowExW(
                // Windows 10 rejects capture exclusion on an already layered window.
                // Set affinity while hidden, then restore and verify the full click-through style.
                WINDOW_EX_STYLE(OVERLAY_EX_STYLE_BITS & !WS_EX_LAYERED.0),
                class_name,
                w!("StarDive Native Overlay"),
                WS_POPUP,
                x,
                y,
                width as i32,
                height as i32,
                None,
                None,
                Some(hinstance.into()),
                None,
            )
            .map_err(|e| format!("CreateWindowExW: {e}"))?;
            let window = OverlayWindow(hwnd);
            // Keep the renderer's message queue independent of the WebView UI
            // thread. Only our dedicated popup class uses this private slot.
            if let Some(tag) = indicator {
                let raw = tag.get();
                SetWindowLongPtrW(hwnd, GWLP_USERDATA, raw);
                if GetWindowLongPtrW(hwnd, GWLP_USERDATA) != raw {
                    return Err("overlay identity unavailable".into());
                }
            }

            let affinity = if exclude_capture {
                WDA_EXCLUDEFROMCAPTURE
            } else {
                WDA_NONE
            };
            let capture_excluded = SetWindowDisplayAffinity(hwnd, affinity).is_ok() && exclude_capture;
            let style = GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
            SetWindowLongPtrW(hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED.0 as isize);
            if !overlay_ex_style_has_zero_focus(GetWindowLongPtrW(hwnd, GWL_EXSTYLE)) {
                return Err("overlay click-through unavailable".into());
            }
            let mut actual = 0;
            if exclude_capture
                && (!capture_excluded || GetWindowDisplayAffinity(hwnd, &mut actual).is_err() || actual != affinity.0)
            {
                return Err("overlay capture exclusion unavailable".into());
            }

            let mut d3d_opt: Option<ID3D11Device> = None;
            let hw = D3D11CreateDevice(
                None,
                D3D_DRIVER_TYPE_HARDWARE,
                windows::Win32::Foundation::HMODULE::default(),
                D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                None,
                D3D11_SDK_VERSION,
                Some(&mut d3d_opt),
                None,
                None,
            );
            if hw.is_err() {
                D3D11CreateDevice(
                    None,
                    D3D_DRIVER_TYPE_WARP,
                    windows::Win32::Foundation::HMODULE::default(),
                    D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                    None,
                    D3D11_SDK_VERSION,
                    Some(&mut d3d_opt),
                    None,
                    None,
                )
                .map_err(|e| format!("D3D11CreateDevice: {e}"))?;
            }
            let d3d_device = d3d_opt.ok_or_else(|| "D3D11 device missing".to_string())?;
            let dxgi_device: IDXGIDevice = d3d_device.cast().map_err(|e| format!("cast IDXGIDevice: {e}"))?;

            let dxgi_factory: IDXGIFactory2 =
                CreateDXGIFactory2(DXGI_CREATE_FACTORY_FLAGS(0)).map_err(|e| format!("CreateDXGIFactory2: {e}"))?;

            let swap_desc = DXGI_SWAP_CHAIN_DESC1 {
                Width: width,
                Height: height,
                Format: DXGI_FORMAT_B8G8R8A8_UNORM,
                Stereo: false.into(),
                SampleDesc: DXGI_SAMPLE_DESC { Count: 1, Quality: 0 },
                BufferUsage: DXGI_USAGE_RENDER_TARGET_OUTPUT,
                BufferCount: 2,
                Scaling: DXGI_SCALING_STRETCH,
                SwapEffect: DXGI_SWAP_EFFECT_FLIP_SEQUENTIAL,
                AlphaMode: DXGI_ALPHA_MODE_PREMULTIPLIED,
                Flags: 0,
            };
            let swap_chain = dxgi_factory
                .CreateSwapChainForComposition(&dxgi_device, &swap_desc, None)
                .map_err(|e| format!("CreateSwapChainForComposition: {e}"))?;

            let dcomp_device: IDCompositionDevice =
                DCompositionCreateDevice(&dxgi_device).map_err(|e| format!("DCompositionCreateDevice: {e}"))?;
            let dcomp_target = dcomp_device
                .CreateTargetForHwnd(hwnd, true)
                .map_err(|e| format!("CreateTargetForHwnd: {e}"))?;
            let dcomp_visual = dcomp_device.CreateVisual().map_err(|e| format!("CreateVisual: {e}"))?;
            dcomp_visual
                .SetContent(&swap_chain)
                .map_err(|e| format!("Visual::SetContent: {e}"))?;
            dcomp_target
                .SetRoot(&dcomp_visual)
                .map_err(|e| format!("Target::SetRoot: {e}"))?;

            let d2d_factory: ID2D1Factory1 = D2D1CreateFactory(D2D1_FACTORY_TYPE_SINGLE_THREADED, None)
                .map_err(|e| format!("D2D1CreateFactory: {e}"))?;
            let d2d_device = d2d_factory
                .CreateDevice(&dxgi_device)
                .map_err(|e| format!("D2D1::CreateDevice: {e}"))?;
            let d2d_ctx = d2d_device
                .CreateDeviceContext(D2D1_DEVICE_CONTEXT_OPTIONS_NONE)
                .map_err(|e| format!("D2D1::CreateDeviceContext: {e}"))?;
            d2d_ctx.SetAntialiasMode(D2D1_ANTIALIAS_MODE_PER_PRIMITIVE);
            d2d_ctx.SetTextAntialiasMode(D2D1_TEXT_ANTIALIAS_MODE_GRAYSCALE);

            let stroke_props = D2D1_STROKE_STYLE_PROPERTIES1 {
                startCap: D2D1_CAP_STYLE_ROUND,
                endCap: D2D1_CAP_STYLE_ROUND,
                dashCap: D2D1_CAP_STYLE_ROUND,
                lineJoin: D2D1_LINE_JOIN_ROUND,
                miterLimit: 10.0,
                ..Default::default()
            };
            let round_stroke: ID2D1StrokeStyle = d2d_factory
                .CreateStrokeStyle(&stroke_props, None)
                .map_err(|e| format!("CreateStrokeStyle: {e}"))?
                .into();

            let dwrite: IDWriteFactory =
                DWriteCreateFactory(DWRITE_FACTORY_TYPE_SHARED).map_err(|e| format!("DWriteCreateFactory: {e}"))?;

            let font_name = w!("Microsoft YaHei UI");
            let locale = w!("zh-CN");

            let label_fmt = dwrite
                .CreateTextFormat(
                    font_name,
                    None,
                    DWRITE_FONT_WEIGHT_SEMI_BOLD,
                    DWRITE_FONT_STYLE_NORMAL,
                    DWRITE_FONT_STRETCH_NORMAL,
                    13.5,
                    locale,
                )
                .map_err(|e| format!("CreateTextFormat(label): {e}"))?;
            let _ = label_fmt.SetWordWrapping(DWRITE_WORD_WRAPPING_WRAP);

            let card_header_fmt = dwrite
                .CreateTextFormat(
                    font_name,
                    None,
                    DWRITE_FONT_WEIGHT_SEMI_BOLD,
                    DWRITE_FONT_STYLE_NORMAL,
                    DWRITE_FONT_STRETCH_NORMAL,
                    12.5,
                    locale,
                )
                .map_err(|e| format!("CreateTextFormat(header): {e}"))?;

            let card_body_fmt = dwrite
                .CreateTextFormat(
                    font_name,
                    None,
                    DWRITE_FONT_WEIGHT_REGULAR,
                    DWRITE_FONT_STYLE_NORMAL,
                    DWRITE_FONT_STRETCH_NORMAL,
                    14.0,
                    locale,
                )
                .map_err(|e| format!("CreateTextFormat(body): {e}"))?;
            let _ = card_body_fmt.SetWordWrapping(DWRITE_WORD_WRAPPING_WRAP);

            let step_fmt = dwrite
                .CreateTextFormat(
                    font_name,
                    None,
                    DWRITE_FONT_WEIGHT_BOLD,
                    DWRITE_FONT_STYLE_NORMAL,
                    DWRITE_FONT_STRETCH_NORMAL,
                    15.0,
                    locale,
                )
                .map_err(|e| format!("CreateTextFormat(step): {e}"))?;
            let _ = step_fmt.SetTextAlignment(DWRITE_TEXT_ALIGNMENT_CENTER);
            let _ = step_fmt.SetParagraphAlignment(DWRITE_PARAGRAPH_ALIGNMENT_CENTER);

            let overlay = Self {
                origin_x: x,
                origin_y: y,
                width,
                height,
                label_fmt,
                card_header_fmt,
                card_body_fmt,
                step_fmt,
                dwrite,
                round_stroke,
                d2d_ctx,
                _d2d_device: d2d_device,
                d2d_factory,
                dcomp_visual,
                dcomp_target,
                dcomp_device,
                swap_chain,
                _d3d_device: d3d_device,
                capture_excluded,
                window,
            };
            overlay.show_no_activate()?;
            Ok(overlay)
        }
    }

    pub fn hwnd(&self) -> HWND {
        self.window.0
    }

    pub fn region(&self) -> (i32, i32, u32, u32) {
        (self.origin_x, self.origin_y, self.width, self.height)
    }

    pub fn hide(&self) {
        unsafe {
            let _ = ShowWindow(self.hwnd(), SW_HIDE);
        }
    }

    fn is_visible(&self) -> bool {
        unsafe { IsWindowVisible(self.hwnd()).as_bool() }
    }

    fn show_no_activate(&self) -> Result<(), String> {
        unsafe {
            SetWindowPos(
                self.hwnd(),
                Some(HWND_TOPMOST),
                self.origin_x,
                self.origin_y,
                self.width as i32,
                self.height as i32,
                SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )
            .map_err(|e| format!("SetWindowPos: {e}"))?;
        }
        self.is_visible()
            .then_some(())
            .ok_or_else(|| "overlay is hidden".to_string())
    }

    pub fn ex_style(&self) -> isize {
        unsafe { GetWindowLongPtrW(self.hwnd(), GWL_EXSTYLE) }
    }

    pub fn capture_excluded(&self) -> bool {
        self.capture_excluded
    }

    pub fn set_capture_excluded(&mut self, exclude: bool) -> bool {
        unsafe {
            let aff = if exclude { WDA_EXCLUDEFROMCAPTURE } else { WDA_NONE };
            if SetWindowDisplayAffinity(self.hwnd(), aff).is_ok() {
                self.capture_excluded = exclude;
                true
            } else {
                if exclude {
                    // Fail closed: hide the surface immediately if capture exclusion cannot be enforced.
                    self.capture_excluded = false;
                    let _ = ShowWindow(self.hwnd(), SW_HIDE);
                }
                false
            }
        }
    }

    pub fn pump_messages(&self) {
        unsafe {
            let mut msg = MSG::default();
            while PeekMessageW(&mut msg, None, 0, 0, PM_REMOVE).as_bool() {
                let _ = TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
        }
    }

    /// Render the board at its settled state (all items fully drawn, `opacity = 1`).
    pub fn render(&self, board: &DrawBoard) -> Result<f64, String> {
        self.render_at(board, f64::INFINITY, true)
    }

    /// Render the board at animation timestamp `now_s` (Mac `DrawLayerContent`
    /// parity: progressive stroke-in, fade-in, fade-out, connector lines).
    pub fn render_at(&self, board: &DrawBoard, now_s: f64, reduce_motion: bool) -> Result<f64, String> {
        self.render_at_with_pointer(board, None, now_s, reduce_motion)
    }

    /// Render annotations together with an optional native glass-cursor / wake /
    /// click-ripple pointer overlay in the same DirectComposition GPU frame.
    pub fn render_at_with_pointer(
        &self,
        board: &DrawBoard,
        pointer: Option<&PointerFrame>,
        now_s: f64,
        reduce_motion: bool,
    ) -> Result<f64, String> {
        self.render_at_with_pointer_checked(board, pointer, now_s, reduce_motion)
            .map_err(RenderError::into_message)
    }

    fn render_at_with_pointer_checked(
        &self,
        board: &DrawBoard,
        pointer: Option<&PointerFrame>,
        now_s: f64,
        reduce_motion: bool,
    ) -> Result<f64, RenderError> {
        let t0 = Instant::now();
        let bounds = RectF::new(0.0, 0.0, self.width as f32, self.height as f32);
        let classify = |ctx: &str, e: windows::core::Error| -> RenderError {
            let msg = format!("{ctx}: {e}");
            if is_device_lost_hr(e.code()) {
                RenderError::DeviceLost(msg)
            } else {
                RenderError::Other(msg)
            }
        };
        unsafe {
            let surface: IDXGISurface = self.swap_chain.GetBuffer(0).map_err(|e| classify("GetBuffer(0)", e))?;

            let bmp_props = D2D1_BITMAP_PROPERTIES1 {
                pixelFormat: D2D1_PIXEL_FORMAT {
                    format: DXGI_FORMAT_B8G8R8A8_UNORM,
                    alphaMode: D2D1_ALPHA_MODE_PREMULTIPLIED,
                },
                dpiX: 96.0,
                dpiY: 96.0,
                bitmapOptions: D2D1_BITMAP_OPTIONS_TARGET | D2D1_BITMAP_OPTIONS_CANNOT_DRAW,
                colorContext: std::mem::ManuallyDrop::new(None),
            };
            let target_bmp = self
                .d2d_ctx
                .CreateBitmapFromDxgiSurface(&surface, Some(&bmp_props))
                .map_err(|e| classify("CreateBitmapFromDxgiSurface", e))?;

            self.d2d_ctx.SetTarget(&target_bmp);
            self.d2d_ctx.BeginDraw();
            let draw_res: Result<(), String> = (|| {
                self.d2d_ctx.Clear(Some(&D2D1_COLOR_F {
                    r: 0.0,
                    g: 0.0,
                    b: 0.0,
                    a: 0.0,
                }));

                // Pass 1: non-card vector shapes and badges.
                for item in &board.items {
                    if !matches!(item.shape.as_str(), "card" | "answer") {
                        self.draw_item(item, now_s, reduce_motion, bounds)?;
                    }
                }
                // Pass 2: cards & answer cards (with Mac connector lines to their target).
                for item in &board.items {
                    if matches!(item.shape.as_str(), "card" | "answer") {
                        self.draw_card_item(item, now_s, reduce_motion, bounds)?;
                    }
                }
                // Pass 3: native glass cursor, icy wake ribbon & click arrival ripple.
                if let Some(pf) = pointer {
                    self.draw_pointer_overlay(pf)?;
                }
                Ok(())
            })();

            // Always balance BeginDraw/SetTarget even when an intermediate draw call failed.
            let end_res = self.d2d_ctx.EndDraw(None, None);
            self.d2d_ctx.SetTarget(None);

            if let Err(err) = draw_res {
                if let Err(end_err) = end_res
                    && is_device_lost_hr(end_err.code())
                {
                    return Err(RenderError::DeviceLost(format!("D2D1::EndDraw: {end_err}")));
                }
                return Err(RenderError::Other(err));
            }
            end_res.map_err(|e| classify("D2D1::EndDraw", e))?;

            let present_hr = self
                .swap_chain
                .Present(1, windows::Win32::Graphics::Dxgi::DXGI_PRESENT(0));
            if is_device_lost_hr(present_hr) {
                return Err(RenderError::DeviceLost(format!("SwapChain::Present: {present_hr:?}")));
            }
            present_hr.ok().map_err(|e| classify("SwapChain::Present", e))?;
            self.dcomp_device
                .Commit()
                .map_err(|e| classify("DComposition::Commit", e))?;
        }
        Ok(t0.elapsed().as_secs_f64() * 1000.0)
    }

    unsafe fn draw_pointer_overlay(&self, pf: &PointerFrame) -> Result<(), String> {
        unsafe {
            // 1. Tapered icy wake trail.
            if pf.wake.len() >= 2 {
                for seg in pf.wake.windows(2) {
                    let (a, _) = seg[0];
                    let (b, alpha) = seg[1];
                    if alpha <= MIN_FRAME_ALPHA {
                        continue;
                    }
                    let outer = self.brush(Rgba::new(0.28, 0.35, 0.85, 0.34 * alpha))?;
                    let mid = self.brush(Rgba::new(0.19, 0.85, 1.0, 0.78 * alpha))?;
                    let core = self.brush(Rgba::new(0.95, 0.99, 1.0, 0.85 * alpha))?;
                    let w_base = (1.5 + 4.5 * alpha).clamp(1.2, 6.0);
                    self.d2d_ctx.DrawLine(
                        d2d_pt!(a.x, a.y),
                        d2d_pt!(b.x, b.y),
                        &outer,
                        w_base * 1.9,
                        Some(&self.round_stroke),
                    );
                    self.d2d_ctx.DrawLine(
                        d2d_pt!(a.x, a.y),
                        d2d_pt!(b.x, b.y),
                        &mid,
                        w_base,
                        Some(&self.round_stroke),
                    );
                    self.d2d_ctx.DrawLine(
                        d2d_pt!(a.x, a.y),
                        d2d_pt!(b.x, b.y),
                        &core,
                        (w_base * 0.42).max(1.0),
                        Some(&self.round_stroke),
                    );
                }
            }

            // 2. Click arrival ripple (only emitted after verified click ack).
            if let Some((center, progress)) = pf.ripple {
                let ease = 1.0 - (1.0 - progress).powi(3);
                let fade = (1.0 - progress).clamp(0.0, 1.0) * pf.alpha;
                let radius = 10.0 + 34.0 * ease;
                let glow = self.brush(Rgba::new(0.18, 0.78, 1.0, 0.22 * fade))?;
                let ring = self.brush(Rgba::new(0.45, 0.94, 1.0, 0.92 * fade))?;
                let halo = self.brush(Rgba::new(1.0, 1.0, 1.0, 0.88 * fade))?;
                let ell = D2D1_ELLIPSE {
                    point: d2d_pt!(center.x, center.y),
                    radiusX: radius,
                    radiusY: radius,
                };
                self.d2d_ctx.FillEllipse(&ell, &glow);
                self.d2d_ctx.DrawEllipse(&ell, &halo, 3.6, None);
                self.d2d_ctx.DrawEllipse(&ell, &ring, 2.0, None);
            }

            // 3. Faceted glass cursor arrow anchored strictly at the click hotspot.
            let scale = 1.0 - 0.1 * pf.press;
            let sx = if pf.flip_x { -scale } else { scale };
            let sy = if pf.flip_y { -scale } else { scale };
            let map = |dx: f32, dy: f32| d2d_pt!(pf.pos.x + dx * sx, pf.pos.y + dy * sy);

            let arrow_pts = [
                map(0.0, 0.0),
                map(29.0, 18.5),
                map(18.5, 21.5),
                map(24.5, 34.5),
                map(18.5, 38.0),
                map(10.5, 25.5),
                map(2.0, 33.5),
            ];
            let geo: ID2D1PathGeometry = self
                .d2d_factory
                .CreatePathGeometry()
                .map_err(|e| format!("CreatePathGeometry(pointer): {e}"))?
                .into();
            let sink = geo.Open().map_err(|e| format!("PathGeometry::Open(pointer): {e}"))?;
            sink.BeginFigure(arrow_pts[0], D2D1_FIGURE_BEGIN_FILLED);
            for pt in &arrow_pts[1..] {
                sink.AddLine(*pt);
            }
            sink.EndFigure(D2D1_FIGURE_END_CLOSED);
            sink.Close().map_err(|e| format!("PathGeometry::Close(pointer): {e}"))?;

            let body = self.brush(Rgba::new(0.24, 0.62, 0.95, 0.90 * pf.alpha))?;
            let dark_rim = self.brush(Rgba::new(0.03, 0.14, 0.32, 0.85 * pf.alpha))?;
            let bright_rim = self.brush(Rgba::new(0.95, 1.0, 1.0, 0.96 * pf.alpha))?;
            let dot = self.brush(Rgba::new(0.72, 0.97, 1.0, 0.95 * pf.alpha))?;

            self.d2d_ctx
                .DrawGeometry(&geo, &dark_rim, 3.8, Some(&self.round_stroke));
            self.d2d_ctx.FillGeometry(&geo, &body, None);
            self.d2d_ctx
                .DrawGeometry(&geo, &bright_rim, 1.6, Some(&self.round_stroke));

            // Crisp hotspot beacon at tip.
            let tip = D2D1_ELLIPSE {
                point: d2d_pt!(pf.pos.x, pf.pos.y),
                radiusX: 2.5,
                radiusY: 2.5,
            };
            self.d2d_ctx.FillEllipse(&tip, &dot);
            Ok(())
        }
    }

    unsafe fn brush(&self, c: Rgba) -> Result<ID2D1SolidColorBrush, String> {
        unsafe {
            self.d2d_ctx
                .CreateSolidColorBrush(
                    &D2D1_COLOR_F {
                        r: c.r,
                        g: c.g,
                        b: c.b,
                        a: c.a,
                    },
                    None,
                )
                .map_err(|e| format!("CreateSolidColorBrush: {e}"))
        }
    }

    /// Mac `DrawRenderer` two-tone silhouette stroke: midnight shadow (`w+3.3`)
    /// -> bright white outline (`w+1.9`) -> vibrant color (`w`), legible above
    /// both bright white and pitch-black windows.
    unsafe fn stroke_two_tone(
        &self,
        geo: &ID2D1PathGeometry,
        color: Rgba,
        width: f32,
        alpha: f32,
    ) -> Result<(), String> {
        unsafe {
            let shadow = self.brush(Rgba::from_rgb24(0x0F172A, 0.29 * alpha))?;
            let white = self.brush(Rgba::new(1.0, 1.0, 1.0, 0.91 * alpha))?;
            let main = self.brush(color.with_alpha(color.a * alpha))?;
            self.d2d_ctx
                .DrawGeometry(geo, &shadow, width + 3.3, Some(&self.round_stroke));
            self.d2d_ctx
                .DrawGeometry(geo, &white, width + 1.9, Some(&self.round_stroke));
            self.d2d_ctx.DrawGeometry(geo, &main, width, Some(&self.round_stroke));
            Ok(())
        }
    }

    unsafe fn build_polyline_geo(&self, pts: &[Pt], closed: bool) -> Result<ID2D1PathGeometry, String> {
        unsafe {
            let geo: ID2D1PathGeometry = self
                .d2d_factory
                .CreatePathGeometry()
                .map_err(|e| format!("CreatePathGeometry(poly): {e}"))?
                .into();
            let sink = geo.Open().map_err(|e| format!("sink.Open(poly): {e}"))?;
            sink.BeginFigure(d2d_pt!(pts[0].x, pts[0].y), D2D1_FIGURE_BEGIN_HOLLOW);
            for p in &pts[1..] {
                sink.AddLine(d2d_pt!(p.x, p.y));
            }
            sink.EndFigure(if closed {
                D2D1_FIGURE_END_CLOSED
            } else {
                D2D1_FIGURE_END_OPEN
            });
            sink.Close().map_err(|e| format!("sink.Close(poly): {e}"))?;
            Ok(geo)
        }
    }

    unsafe fn draw_item(&self, item: &DrawItem, now_s: f64, reduce_motion: bool, bounds: RectF) -> Result<(), String> {
        let (alpha, k) = if now_s.is_infinite() {
            (1.0f32, 1.0f32)
        } else {
            (item.opacity(now_s), item.progress(now_s, reduce_motion))
        };
        if alpha <= MIN_FRAME_ALPHA {
            return Ok(());
        }
        let w = item.stroke_width;

        match item.shape.as_str() {
            "box" | "highlight" => {
                let rad = 11.0f32.min(item.rect.w.min(item.rect.h) / 3.0).max(2.0);
                let rect = D2D_RECT_F {
                    left: item.rect.min_x(),
                    top: item.rect.min_y(),
                    right: item.rect.max_x(),
                    bottom: item.rect.max_y(),
                };
                let rr = D2D1_ROUNDED_RECT {
                    rect,
                    radiusX: rad,
                    radiusY: rad,
                };
                if k >= 0.999 {
                    let fill_alpha = if item.shape == "highlight" { 0.22 } else { 0.08 };
                    let fill = unsafe { self.brush(item.color.with_alpha(fill_alpha * alpha))? };
                    let shadow = unsafe { self.brush(Rgba::from_rgb24(0x0F172A, 0.29 * alpha))? };
                    let white = unsafe { self.brush(Rgba::new(1.0, 1.0, 1.0, 0.91 * alpha))? };
                    let main = unsafe { self.brush(item.color.with_alpha(item.color.a * alpha))? };
                    unsafe {
                        self.d2d_ctx.FillRoundedRectangle(&rr, &fill);
                        self.d2d_ctx
                            .DrawRoundedRectangle(&rr, &shadow, w + 3.3, Some(&self.round_stroke));
                        self.d2d_ctx
                            .DrawRoundedRectangle(&rr, &white, w + 1.9, Some(&self.round_stroke));
                        self.d2d_ctx
                            .DrawRoundedRectangle(&rr, &main, w, Some(&self.round_stroke));
                    }
                } else {
                    let pts = trim_polyline(&sample_rounded_rect(item.rect, rad), k);
                    if pts.len() >= 2 {
                        unsafe {
                            let geo = self.build_polyline_geo(&pts, false)?;
                            self.stroke_two_tone(&geo, item.color, w, alpha)?;
                        }
                    }
                }
                if let Some(ref lbl) = item.label {
                    if k > 0.6 {
                        let la = alpha * ((k - 0.6) / 0.4).min(1.0);
                        unsafe {
                            self.draw_pill_for_item(item, lbl, bounds, la)?;
                        }
                    }
                }
            }
            "circle" | "ring" | "point" | "ellipse" => {
                if k >= 0.999 {
                    let el = D2D1_ELLIPSE {
                        point: d2d_pt!(item.rect.mid_x(), item.rect.mid_y()),
                        radiusX: (item.rect.w * 0.5).max(4.0),
                        radiusY: (item.rect.h * 0.5).max(4.0),
                    };
                    let shadow = unsafe { self.brush(Rgba::from_rgb24(0x0F172A, 0.29 * alpha))? };
                    let white = unsafe { self.brush(Rgba::new(1.0, 1.0, 1.0, 0.91 * alpha))? };
                    let main = unsafe { self.brush(item.color.with_alpha(item.color.a * alpha))? };
                    unsafe {
                        self.d2d_ctx
                            .DrawEllipse(&el, &shadow, w + 3.3, Some(&self.round_stroke));
                        self.d2d_ctx.DrawEllipse(&el, &white, w + 1.9, Some(&self.round_stroke));
                        self.d2d_ctx.DrawEllipse(&el, &main, w, Some(&self.round_stroke));
                        if item.shape == "point" {
                            let dot = D2D1_ELLIPSE {
                                point: d2d_pt!(item.rect.mid_x(), item.rect.mid_y()),
                                radiusX: 5.5,
                                radiusY: 5.5,
                            };
                            self.d2d_ctx.FillEllipse(&dot, &main);
                        }
                    }
                } else {
                    let pts = trim_polyline(&sample_ellipse_clockwise(item.rect, 72), k);
                    if pts.len() >= 2 {
                        unsafe {
                            let geo = self.build_polyline_geo(&pts, false)?;
                            self.stroke_two_tone(&geo, item.color, w, alpha)?;
                        }
                    }
                }
                if let Some(ref lbl) = item.label {
                    if k > 0.6 {
                        let la = alpha * ((k - 0.6) / 0.4).min(1.0);
                        unsafe {
                            self.draw_pill_for_item(item, lbl, bounds, la)?;
                        }
                    }
                }
            }
            "line" | "arrow" => {
                if item.points.len() >= 2 {
                    let a = item.points[0];
                    let b = *item.points.last().unwrap();
                    let ctrl = if item.shape == "arrow" {
                        arrow_control(a, b, item.straight)
                    } else {
                        None
                    };
                    unsafe {
                        let geo: ID2D1PathGeometry = self
                            .d2d_factory
                            .CreatePathGeometry()
                            .map_err(|e| format!("CreatePathGeometry(arrow): {e}"))?
                            .into();
                        let sink = geo.Open().map_err(|e| format!("sink.Open(arrow): {e}"))?;
                        if let Some(c) = ctrl {
                            let (s, q, e) = trim_quad_bezier(a, c, b, k);
                            sink.BeginFigure(d2d_pt!(s.x, s.y), D2D1_FIGURE_BEGIN_HOLLOW);
                            sink.AddQuadraticBezier(&D2D1_QUADRATIC_BEZIER_SEGMENT {
                                point1: d2d_pt!(q.x, q.y),
                                point2: d2d_pt!(e.x, e.y),
                            });
                        } else {
                            let end = Pt::new(a.x + (b.x - a.x) * k, a.y + (b.y - a.y) * k);
                            sink.BeginFigure(d2d_pt!(a.x, a.y), D2D1_FIGURE_BEGIN_HOLLOW);
                            sink.AddLine(d2d_pt!(end.x, end.y));
                        }
                        sink.EndFigure(D2D1_FIGURE_END_OPEN);
                        sink.Close().map_err(|e| format!("sink.Close(arrow): {e}"))?;
                        self.stroke_two_tone(&geo, item.color, w, alpha)?;

                        // Mac swallowtail arrowhead fading in at k > 0.8.
                        if item.shape == "arrow" && k > 0.8 {
                            let ha = alpha * ((k - 0.8) / 0.2).min(1.0);
                            let poly = swallowtail_head(a, b, item.straight, w);
                            let head_geo: ID2D1PathGeometry = self
                                .d2d_factory
                                .CreatePathGeometry()
                                .map_err(|e| format!("CreatePathGeometry(head): {e}"))?
                                .into();
                            let hsink = head_geo.Open().map_err(|e| format!("hsink.Open: {e}"))?;
                            hsink.BeginFigure(d2d_pt!(poly[0].x, poly[0].y), D2D1_FIGURE_BEGIN_FILLED);
                            hsink.AddLine(d2d_pt!(poly[1].x, poly[1].y));
                            hsink.AddLine(d2d_pt!(poly[2].x, poly[2].y));
                            hsink.AddLine(d2d_pt!(poly[3].x, poly[3].y));
                            hsink.EndFigure(D2D1_FIGURE_END_CLOSED);
                            hsink.Close().map_err(|e| format!("hsink.Close: {e}"))?;
                            let outline = self.brush(Rgba::new(0.0, 0.0, 0.0, 0.28 * ha))?;
                            let fill = self.brush(item.color.with_alpha(item.color.a * ha))?;
                            self.d2d_ctx
                                .DrawGeometry(&head_geo, &outline, 2.5, Some(&self.round_stroke));
                            self.d2d_ctx.FillGeometry(&head_geo, &fill, None);
                        }
                    }
                    if let Some(ref lbl) = item.label {
                        if k > 0.6 {
                            let la = alpha * ((k - 0.6) / 0.4).min(1.0);
                            unsafe {
                                self.draw_pill_for_item(item, lbl, bounds, la)?;
                            }
                        }
                    }
                }
            }
            "pen" | "stroke" | "marker" => {
                if item.points.len() >= 2 {
                    unsafe {
                        let geo = if k >= 0.999 {
                            let segs = catmull_rom_segments(&item.points);
                            let g: ID2D1PathGeometry = self
                                .d2d_factory
                                .CreatePathGeometry()
                                .map_err(|e| format!("CreatePathGeometry(cr): {e}"))?
                                .into();
                            let sink = g.Open().map_err(|e| format!("sink.Open(cr): {e}"))?;
                            sink.BeginFigure(d2d_pt!(item.points[0].x, item.points[0].y), D2D1_FIGURE_BEGIN_HOLLOW);
                            for s in segs {
                                sink.AddBezier(&D2D1_BEZIER_SEGMENT {
                                    point1: d2d_pt!(s.c1.x, s.c1.y),
                                    point2: d2d_pt!(s.c2.x, s.c2.y),
                                    point3: d2d_pt!(s.end.x, s.end.y),
                                });
                            }
                            sink.EndFigure(D2D1_FIGURE_END_OPEN);
                            sink.Close().map_err(|e| format!("sink.Close(cr): {e}"))?;
                            g
                        } else {
                            let dense = sample_catmull_rom(&item.points, 8);
                            let trimmed = trim_polyline(&dense, k);
                            if trimmed.len() < 2 {
                                return Ok(());
                            }
                            self.build_polyline_geo(&trimmed, false)?
                        };

                        if item.shape == "marker" {
                            let mark = self.brush(item.color.with_alpha(0.38 * alpha))?;
                            self.d2d_ctx.DrawGeometry(&geo, &mark, w, Some(&self.round_stroke));
                        } else {
                            self.stroke_two_tone(&geo, item.color, w, alpha)?;
                        }
                    }
                    if let Some(ref lbl) = item.label {
                        if k > 0.6 {
                            let la = alpha * ((k - 0.6) / 0.4).min(1.0);
                            unsafe {
                                self.draw_pill_for_item(item, lbl, bounds, la)?;
                            }
                        }
                    }
                }
            }
            "step" => {
                let rad = 14.0 * (0.85 + 0.15 * k);
                let shadow = unsafe { self.brush(Rgba::new(0.0, 0.0, 0.0, 0.38 * alpha))? };
                let white = unsafe { self.brush(Rgba::new(1.0, 1.0, 1.0, 0.96 * alpha))? };
                let fill = unsafe { self.brush(item.color.with_alpha(alpha))? };
                let sh_el = D2D1_ELLIPSE {
                    point: d2d_pt!(item.anchor.x + 1.0, item.anchor.y + 2.5),
                    radiusX: rad + 2.0,
                    radiusY: rad + 2.0,
                };
                let badge = D2D1_ELLIPSE {
                    point: d2d_pt!(item.anchor.x, item.anchor.y),
                    radiusX: rad,
                    radiusY: rad,
                };
                unsafe {
                    self.d2d_ctx.FillEllipse(&sh_el, &shadow);
                    self.d2d_ctx.FillEllipse(&badge, &fill);
                    self.d2d_ctx.DrawEllipse(&badge, &white, 2.2, None);

                    let num_str = item.step_n.unwrap_or(1).to_string();
                    let wide: Vec<u16> = num_str.encode_utf16().collect();
                    let layout = self
                        .dwrite
                        .CreateTextLayout(&wide, &self.step_fmt, rad * 2.0, rad * 2.0)
                        .map_err(|e| format!("CreateTextLayout(step): {e}"))?;
                    self.d2d_ctx.DrawTextLayout(
                        d2d_pt!(item.anchor.x - rad, item.anchor.y - rad),
                        &layout,
                        &white,
                        D2D1_DRAW_TEXT_OPTIONS_ENABLE_COLOR_FONT,
                    );
                }
                if let Some(ref lbl) = item.label {
                    unsafe {
                        self.draw_pill_for_item(item, lbl, bounds, alpha)?;
                    }
                }
            }
            "label" => {
                if let Some(lbl) = item.text.as_deref().or(item.label.as_deref()) {
                    unsafe {
                        self.draw_pill_for_item(item, lbl, bounds, alpha)?;
                    }
                }
            }
            "text" => {
                if let Some(lbl) = item.text.as_deref().or(item.label.as_deref()) {
                    unsafe {
                        self.draw_pill_for_item(item, lbl, bounds, alpha)?;
                    }
                }
            }
            _ => {}
        }
        Ok(())
    }

    unsafe fn draw_stardive_disc(&self, cx: f32, cy: f32, accent: Rgba, alpha: f32) -> Result<(), String> {
        unsafe {
            let disc_brush = self.brush(accent.with_alpha(alpha))?;
            let ink = self.brush(Rgba::new(1.0, 1.0, 1.0, 0.96 * alpha))?;
            let disc = D2D1_ELLIPSE {
                point: d2d_pt!(cx, cy),
                radiusX: 8.0,
                radiusY: 8.0,
            };
            self.d2d_ctx.FillEllipse(&disc, &disc_brush);

            let geo: ID2D1PathGeometry = self
                .d2d_factory
                .CreatePathGeometry()
                .map_err(|e| format!("CreatePathGeometry(mark): {e}"))?
                .into();
            let sink = geo.Open().map_err(|e| format!("sink.Open(mark): {e}"))?;
            sink.BeginFigure(d2d_pt!(cx - 4.5, cy + 1.5), D2D1_FIGURE_BEGIN_HOLLOW);
            sink.AddArc(&D2D1_ARC_SEGMENT {
                point: d2d_pt!(cx + 4.5, cy - 1.5),
                size: D2D_SIZE_F {
                    width: 5.0,
                    height: 5.0,
                },
                rotationAngle: 0.0,
                sweepDirection: D2D1_SWEEP_DIRECTION_CLOCKWISE,
                arcSize: D2D1_ARC_SIZE_SMALL,
            });
            sink.EndFigure(D2D1_FIGURE_END_OPEN);

            sink.BeginFigure(d2d_pt!(cx - 3.0, cy + 3.8), D2D1_FIGURE_BEGIN_HOLLOW);
            sink.AddArc(&D2D1_ARC_SEGMENT {
                point: d2d_pt!(cx + 3.2, cy + 1.6),
                size: D2D_SIZE_F {
                    width: 3.5,
                    height: 3.5,
                },
                rotationAngle: 0.0,
                sweepDirection: D2D1_SWEEP_DIRECTION_CLOCKWISE,
                arcSize: D2D1_ARC_SIZE_SMALL,
            });
            sink.EndFigure(D2D1_FIGURE_END_OPEN);
            sink.Close().map_err(|e| format!("sink.Close(mark): {e}"))?;
            self.d2d_ctx.DrawGeometry(&geo, &ink, 1.6, Some(&self.round_stroke));
            Ok(())
        }
    }

    unsafe fn draw_pill_for_item(&self, item: &DrawItem, text: &str, bounds: RectF, alpha: f32) -> Result<(), String> {
        unsafe {
            let wide: Vec<u16> = text.encode_utf16().collect();
            let layout = self
                .dwrite
                .CreateTextLayout(&wide, &self.label_fmt, 300.0, 120.0)
                .map_err(|e| format!("CreateTextLayout(pill): {e}"))?;
            let _ = layout.SetTextAlignment(DWRITE_TEXT_ALIGNMENT_LEADING);
            let mut metrics = Default::default();
            layout
                .GetMetrics(&mut metrics)
                .map_err(|e| format!("GetMetrics(pill): {e}"))?;

            let pad_x = 10.0;
            let mark_span = 22.0;
            let w = metrics.width + pad_x * 2.0 + mark_span;
            let h = (metrics.height + 10.0).max(28.0);
            let r = label_anchor_rect(item, w, h, bounds);

            let shadow = self.brush(Rgba::new(0.0, 0.0, 0.0, 0.36 * alpha))?;
            let bg = self.brush(Rgba::new(0.07, 0.10, 0.15, 0.92 * alpha))?;
            let border = self.brush(item.color.with_alpha(0.88 * alpha))?;
            let fg = self.brush(Rgba::new(0.96, 0.98, 1.0, alpha))?;

            let sh_rr = D2D1_ROUNDED_RECT {
                rect: D2D_RECT_F {
                    left: r.min_x() + 1.0,
                    top: r.min_y() + 2.5,
                    right: r.max_x() + 1.0,
                    bottom: r.max_y() + 2.5,
                },
                radiusX: 8.0,
                radiusY: 8.0,
            };
            let rr = D2D1_ROUNDED_RECT {
                rect: D2D_RECT_F {
                    left: r.min_x(),
                    top: r.min_y(),
                    right: r.max_x(),
                    bottom: r.max_y(),
                },
                radiusX: 8.0,
                radiusY: 8.0,
            };

            self.d2d_ctx.FillRoundedRectangle(&sh_rr, &shadow);
            self.d2d_ctx.FillRoundedRectangle(&rr, &bg);
            self.d2d_ctx.DrawRoundedRectangle(&rr, &border, 1.4, None);
            self.draw_stardive_disc(r.min_x() + pad_x + 7.5, r.mid_y(), item.color, alpha)?;
            self.d2d_ctx.DrawTextLayout(
                d2d_pt!(r.min_x() + pad_x + mark_span, r.min_y() + (r.h - metrics.height) * 0.5),
                &layout,
                &fg,
                D2D1_DRAW_TEXT_OPTIONS_ENABLE_COLOR_FONT,
            );
            Ok(())
        }
    }

    unsafe fn draw_card_item(
        &self,
        item: &DrawItem,
        now_s: f64,
        reduce_motion: bool,
        bounds: RectF,
    ) -> Result<(), String> {
        let Some(body) = item.text.as_deref().or(item.label.as_deref()) else {
            return Ok(());
        };
        let alpha = if now_s.is_infinite() { 1.0 } else { item.opacity(now_s) };
        if alpha <= MIN_FRAME_ALPHA {
            return Ok(());
        }
        let _k = if now_s.is_infinite() {
            1.0
        } else {
            item.progress(now_s, reduce_motion)
        };

        unsafe {
            let max_text_w = if item.shape == "answer" { 350.0 } else { 270.0 };
            let wide: Vec<u16> = body.encode_utf16().collect();
            let layout = self
                .dwrite
                .CreateTextLayout(&wide, &self.card_body_fmt, max_text_w, 420.0)
                .map_err(|e| format!("CreateTextLayout(card): {e}"))?;
            let mut metrics = Default::default();
            layout
                .GetMetrics(&mut metrics)
                .map_err(|e| format!("GetMetrics(card): {e}"))?;

            let pad_x = 14.0;
            let header_h = 26.0;
            let w = (metrics.width + pad_x * 2.0).clamp(180.0, max_text_w + pad_x * 2.0);
            let h = header_h + metrics.height + 24.0;

            let target_rect = if !item.has_anchor {
                None
            } else if item.on_element {
                Some(item.rect)
            } else {
                Some(RectF::new(item.anchor.x - 1.0, item.anchor.y - 1.0, 2.0, 2.0))
            };

            let r = place_card(
                w,
                h,
                target_rect,
                bounds,
                if item.shape == "answer" { 16.0 } else { 8.0 },
                if item.shape == "answer" { 40.0 } else { 8.0 },
            );

            // Mac DrawRenderer.connector: thin connecting line from card to target.
            if let Some(tr) = target_rect {
                let target_center = Pt::new(tr.mid_x(), tr.mid_y());
                let card_center = Pt::new(r.mid_x(), r.mid_y());
                let from = edge_point(r, target_center, card_center);
                let to = if item.on_element {
                    edge_point(tr.inset_by(-4.0, -4.0), from, target_center)
                } else {
                    target_center
                };
                if (to.x - from.x).hypot(to.y - from.y) > 8.0 {
                    let conn_bg = self.brush(Rgba::new(1.0, 1.0, 1.0, 0.72 * alpha))?;
                    let conn_fg = self.brush(item.color.with_alpha(0.85 * alpha))?;
                    self.d2d_ctx.DrawLine(
                        d2d_pt!(from.x, from.y),
                        d2d_pt!(to.x, to.y),
                        &conn_bg,
                        3.0,
                        Some(&self.round_stroke),
                    );
                    self.d2d_ctx.DrawLine(
                        d2d_pt!(from.x, from.y),
                        d2d_pt!(to.x, to.y),
                        &conn_fg,
                        1.6,
                        Some(&self.round_stroke),
                    );
                    let dot = D2D1_ELLIPSE {
                        point: d2d_pt!(to.x, to.y),
                        radiusX: 3.5,
                        radiusY: 3.5,
                    };
                    self.d2d_ctx.FillEllipse(&dot, &conn_fg);
                }
            }

            let shadow = self.brush(Rgba::new(0.0, 0.0, 0.0, 0.44 * alpha))?;
            let bg = self.brush(Rgba::new(0.07, 0.10, 0.15, 0.93 * alpha))?;
            let border = self.brush(item.color.with_alpha(0.85 * alpha))?;
            let header_fg = self.brush(item.color.with_alpha(alpha))?;
            let body_fg = self.brush(Rgba::new(0.95, 0.97, 1.0, alpha))?;

            let sh_rr = D2D1_ROUNDED_RECT {
                rect: D2D_RECT_F {
                    left: r.min_x() + 2.0,
                    top: r.min_y() + 5.0,
                    right: r.max_x() + 2.0,
                    bottom: r.max_y() + 5.0,
                },
                radiusX: 12.0,
                radiusY: 12.0,
            };
            let rr = D2D1_ROUNDED_RECT {
                rect: D2D_RECT_F {
                    left: r.min_x(),
                    top: r.min_y(),
                    right: r.max_x(),
                    bottom: r.max_y(),
                },
                radiusX: 12.0,
                radiusY: 12.0,
            };

            self.d2d_ctx.FillRoundedRectangle(&sh_rr, &shadow);
            self.d2d_ctx.FillRoundedRectangle(&rr, &bg);
            self.d2d_ctx.DrawRoundedRectangle(&rr, &border, 1.5, None);

            self.draw_stardive_disc(r.min_x() + pad_x + 7.5, r.min_y() + 19.0, item.color, alpha)?;
            let header_wide: Vec<u16> = "StarDive".encode_utf16().collect();
            let header_layout = self
                .dwrite
                .CreateTextLayout(&header_wide, &self.card_header_fmt, w - pad_x * 2.0 - 20.0, 22.0)
                .map_err(|e| format!("CreateTextLayout(header): {e}"))?;
            self.d2d_ctx.DrawTextLayout(
                d2d_pt!(r.min_x() + pad_x + 21.0, r.min_y() + 11.0),
                &header_layout,
                &header_fg,
                D2D1_DRAW_TEXT_OPTIONS_ENABLE_COLOR_FONT,
            );
            self.d2d_ctx.DrawTextLayout(
                d2d_pt!(r.min_x() + pad_x, r.min_y() + header_h + 10.0),
                &layout,
                &body_fg,
                D2D1_DRAW_TEXT_OPTIONS_ENABLE_COLOR_FONT,
            );
            Ok(())
        }
    }
}

impl Drop for OverlayWindow {
    fn drop(&mut self) {
        unsafe {
            let _ = DestroyWindow(self.0);
        }
    }
}

pub fn foreground_hwnd_raw() -> isize {
    unsafe { GetForegroundWindow().0 as isize }
}

/// Command sent to the persistent background DirectComposition overlay thread.
enum OverlayMsg {
    Draw(crate::draw::RawDrawEvent, mpsc::SyncSender<bool>),
    DismissLatest(mpsc::SyncSender<Option<Vec<String>>>),
    PointerStart(PointerSpec),
    PointerFinish {
        serial: u64,
        ok: bool,
        verb: String,
    },
    PointerClear,
    SetExcludeCapture(bool),
    Clear,
    #[allow(dead_code)]
    Shutdown,
}

/// Thread-safe, cheaply cloneable handle to a single persistent, zero-focus
/// DirectComposition overlay running on a dedicated Win32 + GPU thread
/// (0% CPU while empty, 60Hz while animating annotations or pointer feedback).
#[derive(Clone)]
pub struct NativeOverlayService {
    tx: mpsc::Sender<OverlayMsg>,
    indicator: NonZeroIsize,
}

impl NativeOverlayService {
    /// Spawn the dedicated DirectComposition overlay thread with a guaranteed
    /// non-zero process indicator (automatically allocated when `indicator` is
    /// `None`) and register it globally so Private-mode occlusion checks exclude
    /// our own zero-focus overlay surface.
    pub fn spawn(exclude_capture: bool, indicator: Option<NonZeroIsize>) -> Self {
        let resolved = indicator.unwrap_or_else(allocate_overlay_indicator);
        register_active_overlay_indicator(resolved);
        let (tx, rx) = mpsc::channel::<OverlayMsg>();
        thread::Builder::new()
            .name("stardive-dcomp-overlay".into())
            .spawn(move || run_overlay_service(rx, exclude_capture, resolved))
            .expect("spawn stardive-dcomp-overlay thread");
        Self {
            tx,
            indicator: resolved,
        }
    }

    pub fn indicator(&self) -> NonZeroIsize {
        self.indicator
    }

    /// Submit a StarDive `draw` event and wait for the first GPU commit ACK.
    pub fn draw(&self, ev: crate::draw::RawDrawEvent) -> bool {
        // Rendezvous: sending an ACK only succeeds if the caller receives it.
        let (ack_tx, ack_rx) = mpsc::sync_channel(0);
        if self.tx.send(OverlayMsg::Draw(ev, ack_tx)).is_err() {
            return false;
        }
        ack_rx.recv_timeout(Duration::from_millis(2500)).unwrap_or(false)
    }

    /// Start a native DirectComposition glass-cursor / click-dot / wake flight.
    pub fn begin_pointer(&self, spec: PointerSpec) {
        let _ = self.tx.send(OverlayMsg::PointerStart(spec));
    }

    /// Finalize an active pointer flight and show a click arrival ripple on `ok`.
    pub fn finish_pointer(&self, serial: u64, ok: bool, verb: impl Into<String>) {
        let _ = self.tx.send(OverlayMsg::PointerFinish {
            serial,
            ok,
            verb: verb.into(),
        });
    }

    /// Clear any active pointer animation without waiting for fade-out.
    pub fn clear_pointer(&self) {
        let _ = self.tx.send(OverlayMsg::PointerClear);
    }

    /// Clear all drawings and pointer indicators and hide the overlay window.
    pub fn clear(&self) {
        let _ = self.tx.send(OverlayMsg::Clear);
    }

    /// Update `WDA_EXCLUDEFROMCAPTURE` dynamically for active and future overlays.
    pub fn set_exclude_capture(&self, exclude: bool) {
        let _ = self.tx.send(OverlayMsg::SetExcludeCapture(exclude));
    }
}

/// [`freefall_client_core::backend::Overlay`] backed by Windows DirectComposition,
/// advertising `ink.norm1000` and double-checking annotation staleness via [`FinalReviewGate`].
#[cfg(feature = "client-core")]
pub struct WinOverlay {
    service: NativeOverlayService,
    gate: Option<std::sync::Arc<freefall_client_core::final_gate::FinalReviewGate>>,
}

#[cfg(feature = "client-core")]
impl WinOverlay {
    pub fn new(exclude_capture: bool) -> Self {
        Self {
            service: NativeOverlayService::spawn(exclude_capture, None),
            gate: None,
        }
    }

    /// Share an already-spawned [`NativeOverlayService`] (e.g. Tauri's single
    /// process-wide overlay) so Stop, capture-stealth toggles, `ink.draw`, and
    /// pointer ripples all render onto one DirectComposition surface.
    pub fn from_service(service: NativeOverlayService) -> Self {
        Self { service, gate: None }
    }

    pub fn with_gate(
        exclude_capture: bool,
        gate: std::sync::Arc<freefall_client_core::final_gate::FinalReviewGate>,
    ) -> Self {
        Self {
            service: NativeOverlayService::spawn(exclude_capture, None),
            gate: Some(gate),
        }
    }
}

#[cfg(feature = "client-core")]
fn command_event(
    shape: &str,
    args: &serde_json::Value,
    m: freefall_client_core::plan::Mapping,
) -> Result<crate::draw::RawDrawEvent, String> {
    crate::draw::RawDrawEvent::from_desktop(&serde_json::json!({
        "shape":shape,"args":args,"region":m.region,"width":m.frame[0],"height":m.frame[1]
    }))
}

#[cfg(feature = "client-core")]
fn protect(ev: &crate::draw::RawDrawEvent) -> Result<(), String> {
    if matches!(ev.shape.as_str(), "clear" | "erase") {
        return Ok(());
    }
    let area = ev.protected_bounds().ok_or("drawing_unavailable")?;
    if super::review::safe_area(area) {
        Ok(())
    } else {
        Err("draw_secure_field".into())
    }
}

#[cfg(feature = "client-core")]
impl freefall_client_core::backend::Overlay for WinOverlay {
    fn dismiss_latest(&mut self) -> Option<Vec<String>> {
        let (tx, rx) = mpsc::sync_channel(1);
        self.service.tx.send(OverlayMsg::DismissLatest(tx)).ok()?;
        rx.recv_timeout(Duration::from_millis(500)).ok()?
    }

    fn check_area(
        &mut self,
        shape: &str,
        args: &serde_json::Value,
        m: freefall_client_core::plan::Mapping,
    ) -> Result<(), String> {
        protect(&command_event(shape, args, m)?)
    }

    fn annotate(
        &mut self,
        shape: &str,
        args: serde_json::Value,
        m: freefall_client_core::plan::Mapping,
    ) -> Result<(), String> {
        let ev = command_event(shape, &args, m)?;
        protect(&ev)?;
        self.service
            .draw(ev)
            .then_some(())
            .ok_or_else(|| "drawing_unavailable".into())
    }

    fn supports_draw(&self) -> bool {
        true
    }

    fn supports_norm1000(&self) -> bool {
        true
    }

    fn attach_final_gate(
        &mut self,
        gate: std::sync::Arc<freefall_client_core::final_gate::FinalReviewGate>,
        started: Instant,
    ) {
        self.gate = Some(std::sync::Arc::clone(&gate));
        super::monitor::attach_final_gate(gate, started);
    }

    fn draw(&mut self, ink: &freefall_client_core::protocol::InkDraw, region: [f64; 4], frame: Option<[u32; 2]>) {
        if let Some(gate) = &self.gate
            && !gate.evaluate_annotation(ink.frame_ts, None, ink.epoch).is_allowed()
        {
            return;
        }
        if let Ok(ev) = crate::draw::RawDrawEvent::from_ink_draw(ink, region, frame)
            && protect(&ev).is_ok()
        {
            let _ = self.service.draw(ev);
        }
    }

    fn begin_pointer(
        &mut self,
        serial: u64,
        region: [f64; 4],
        frame: [u32; 2],
        x: f64,
        y: f64,
        verb: &str,
        live: bool,
    ) {
        self.service.begin_pointer(PointerSpec {
            serial,
            region: region.map(|v| v as f32),
            frame: [frame[0].max(1) as f32, frame[1].max(1) as f32],
            target_x: x as f32,
            target_y: y as f32,
            verb: verb.to_string(),
            live,
        });
    }

    fn finish_pointer(&mut self, serial: u64, ok: bool, verb: &str) {
        self.service.finish_pointer(serial, ok, verb);
    }

    fn clear_pointer(&mut self) {
        self.service.clear_pointer();
    }

    fn clear(&mut self) {
        self.service.clear();
    }
}

const MIN_FRAME_ALPHA: f32 = 0.001;
const FRAME_INTERVAL: Duration = Duration::from_millis(16);

#[derive(Default)]
struct PendingFrame {
    acks: Vec<(Option<u64>, mpsc::SyncSender<bool>)>,
}

impl PendingFrame {
    fn draw(
        &mut self,
        board: &mut DrawBoard,
        ev: crate::draw::RawDrawEvent,
        ack: mpsc::SyncSender<bool>,
        elapsed: Duration,
    ) {
        // Sample the first animation tick immediately instead of committing transparent ink.
        let start_s = elapsed.as_secs_f64() - FRAME_INTERVAL.as_secs_f64();
        self.acks.push((board.apply_at(&ev, start_s), ack));
    }

    /// True if an abandoned drawing must be taken off the visible surface.
    fn finish(&mut self, board: &mut DrawBoard, now_s: f64, committed: bool) -> bool {
        let mut repaint = false;
        for (seq, ack) in self.acks.drain(..) {
            let Some(seq) = seq else {
                let _ = ack.send(committed);
                continue;
            };
            let Some(i) = board.items.iter().position(|item| item.seq == seq) else {
                let _ = ack.send(false);
                continue;
            };
            let visible = committed && board.items[i].opacity(now_s) > MIN_FRAME_ALPHA;
            if ack.send(visible).is_err() || !visible {
                board.items.remove(i);
                repaint |= visible;
            }
        }
        repaint
    }
}

fn sample_os_cursor_global() -> Option<(f32, f32)> {
    let mut pt = POINT::default();
    // SAFETY: valid out-pointer to Win32 `GetCursorPos`.
    unsafe { GetCursorPos(&mut pt).ok()? };
    Some((pt.x as f32, pt.y as f32))
}

fn run_overlay_service(rx: mpsc::Receiver<OverlayMsg>, mut exclude_capture: bool, indicator: NonZeroIsize) {
    let t0 = Instant::now();
    let mut board = DrawBoard::new([0.0, 0.0, 1920.0, 1080.0]);
    let mut pointer = PointerState::default();
    let mut overlay: Option<NativeOverlay> = None;
    let mut pending = PendingFrame::default();
    let mut backoff = OverlayBackoff::default();
    let mut secure_watch = super::review::SecureWatch::default();

    loop {
        let now_inst = Instant::now();
        let now_s = t0.elapsed().as_secs_f64();
        let cooling_down = overlay.is_none() && !backoff.can_attempt(now_inst);
        let active = !cooling_down && (board.any_animating(now_s, false) || pointer.is_active());
        let timeout = if cooling_down {
            backoff
                .next_retry_wait(now_inst)
                .unwrap_or(Duration::from_millis(500))
                .clamp(Duration::from_millis(50), Duration::from_millis(500))
        } else if active {
            FRAME_INTERVAL
        } else if board.has_expiring() {
            Duration::from_millis(100)
        } else {
            Duration::from_millis(500)
        };

        let first = match rx.recv_timeout(timeout) {
            Ok(msg) => Some(msg),
            Err(mpsc::RecvTimeoutError::Timeout) => None,
            Err(mpsc::RecvTimeoutError::Disconnected) => break,
        };

        let mut dirty = false;
        let mut msgs = Vec::new();
        if let Some(m) = first {
            msgs.push(m);
        }
        while let Ok(m) = rx.try_recv() {
            msgs.push(m);
        }

        let mut quit = false;
        for msg in msgs {
            let msg_now = t0.elapsed().as_secs_f64();
            match msg {
                OverlayMsg::DismissLatest(reply) => {
                    let result = board.items.pop().map(|item| item.name.into_iter().collect());
                    dirty |= result.is_some();
                    let _ = reply.send(result);
                }
                OverlayMsg::Draw(ev, ack) => {
                    pending.draw(&mut board, ev, ack, t0.elapsed());
                    dirty = true;
                }
                OverlayMsg::PointerStart(spec) => {
                    let live_cur = if spec.live { sample_os_cursor_global() } else { None };
                    if pointer.begin(spec, msg_now, live_cur) {
                        dirty = true;
                    }
                }
                OverlayMsg::PointerFinish { serial, ok, verb } => {
                    let live_cur = if pointer.needs_live_cursor() {
                        sample_os_cursor_global()
                    } else {
                        None
                    };
                    pointer.finish(serial, ok, &verb, msg_now, live_cur);
                    dirty = true;
                }
                OverlayMsg::PointerClear => {
                    if pointer.is_active() {
                        pointer.clear();
                        dirty = true;
                    }
                }
                OverlayMsg::SetExcludeCapture(exclude) => {
                    exclude_capture = exclude;
                    if let Some(ref mut ov) = overlay
                        && ov.capture_excluded() != exclude
                        && !ov.set_capture_excluded(exclude)
                    {
                        if exclude {
                            // Fail closed: hide immediately before recreating with capture exclusion.
                            ov.hide();
                        }
                        // Recreate with the new affinity before drawing another frame.
                        overlay = None;
                        dirty = true;
                    }
                }
                OverlayMsg::Clear => {
                    board.items.clear();
                    pointer.clear();
                    backoff.reset();
                    dirty = true;
                }
                OverlayMsg::Shutdown => {
                    quit = true;
                }
            }
        }
        if quit {
            break;
        }

        let t_now = t0.elapsed().as_secs_f64();
        if pointer.needs_live_cursor() {
            pointer.update_live_cursor(sample_os_cursor_global(), t_now);
            dirty = true;
        }
        let pointer_frame = pointer.sample_at(t_now, 1.0);
        if pointer_frame.is_some() {
            dirty = true;
        }
        dirty |= secure_watch.refresh(&mut board);
        if board.expire(t_now) {
            dirty = true;
        }

        let has_content = !board.items.is_empty() || pointer_frame.is_some();
        if !has_content {
            if let Some(ref ov) = overlay {
                if ov.is_visible() {
                    let _ = ov.render_at_with_pointer(&board, None, t_now, false);
                    ov.hide();
                }
                ov.pump_messages();
                if ov.is_visible() {
                    overlay = None;
                }
            }
            pending.finish(&mut board, t_now, true);
            continue;
        }

        let active_region = if !board.items.is_empty() {
            board.region
        } else {
            pointer.region().unwrap_or(board.region)
        };
        let desired = (
            active_region[0].round() as i32,
            active_region[1].round() as i32,
            (active_region[2].round() as u32).max(1),
            (active_region[3].round() as u32).max(1),
        );
        let recreate = overlay.as_ref().is_none_or(|ov| ov.region() != desired);
        if recreate {
            let attempt_now = Instant::now();
            if !backoff.can_attempt(attempt_now) {
                pointer.clear();
                pending.finish(&mut board, t_now, false);
                continue;
            }
            overlay = None;
            match NativeOverlay::create_for_indicator(desired, exclude_capture, Some(indicator)) {
                Ok(ov) => {
                    backoff.reset();
                    overlay = Some(ov);
                    dirty = true;
                }
                Err(_) => {
                    backoff.record_failure(attempt_now);
                    pointer.clear();
                    pending.finish(&mut board, t_now, false);
                    continue;
                }
            }
        }

        let mut render_failed = false;
        let mut ok = if let Some(ref ov) = overlay {
            if !ov.is_visible() {
                if ov.show_no_activate().is_err() {
                    backoff.record_failure(Instant::now());
                    pointer.clear();
                    pending.finish(&mut board, t_now, false);
                    overlay = None;
                    continue;
                }
                dirty = true;
            }
            ov.pump_messages();
            if dirty || board.any_animating(t_now, false) || pointer_frame.is_some() {
                let matching_pointer = pointer_frame
                    .as_ref()
                    .filter(|_| pointer.region().is_none_or(|r| r == active_region));
                match ov.render_at_with_pointer_checked(&board, matching_pointer, t_now, false) {
                    Ok(_) => {
                        backoff.reset();
                        true
                    }
                    Err(_) => {
                        render_failed = true;
                        false
                    }
                }
            } else {
                true
            }
        } else {
            false
        };

        // Restore any other ink that shared a frame with a timed-out drawing.
        if pending.finish(&mut board, t_now, ok)
            && let Some(ov) = &overlay
        {
            match ov.render_at_with_pointer_checked(&board, pointer_frame.as_ref(), t_now, false) {
                Ok(_) => {
                    ok = !board.items.is_empty() || pointer_frame.is_some();
                }
                Err(_) => {
                    ok = false;
                    render_failed = true;
                }
            }
        }
        if !ok {
            if render_failed {
                // A failed draw or DXGI_ERROR_DEVICE_REMOVED requires tearing down the GPU
                // objects and backing off instead of hot-recreating at 60 Hz.
                overlay = None;
                backoff.record_failure(Instant::now());
                pointer.clear();
            } else if let Some(ref ov) = overlay {
                // The frame became empty after expiring timed-out ink without any render
                // error: hide and keep the DComp/D3D11 resources ready for reuse.
                ov.hide();
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(feature = "client-core")]
    #[test]
    #[ignore = "requires an interactive Windows desktop with DirectComposition and UIA"]
    fn command_overlay_commits_all_shapes_without_activating() {
        use freefall_client_core::{backend::Overlay, plan::Mapping};
        let front = foreground_hwnd_raw();
        let mut overlay = WinOverlay::new(true);
        let m = Mapping {
            region: [40., 40., 480., 320.],
            frame: [480, 320],
        };
        for shape in [
            "box",
            "circle",
            "ellipse",
            "line",
            "arrow",
            "stroke",
            "pen",
            "step",
            "label",
            "card",
            "text",
            "marker",
            "highlight",
            "answer",
            "erase",
            "clear",
        ] {
            let args = serde_json::json!({"id":"demo","x":50,"y":50,"r":20,"w":80,"h":35,
                "x1":10,"y1":10,"x2":65,"y2":60,"pts":[[10,20],[40,50],[80,45]],"n":1,"text":"StarDive"});
            overlay
                .annotate(shape, args, m)
                .unwrap_or_else(|e| panic!("{shape}: {e}"));
        }
        overlay.clear();
        assert_eq!(foreground_hwnd_raw(), front);
    }
    fn submit(frame: &mut PendingFrame, board: &mut DrawBoard, shape: &str) -> mpsc::Receiver<bool> {
        let (tx, rx) = mpsc::sync_channel(1);
        let ev = crate::draw::RawDrawEvent::from_value(&serde_json::json!({
            "shape": shape, "id": "same", "args": {"x": 20, "y": 20, "w": 40, "h": 40}
        }))
        .unwrap();
        frame.draw(board, ev, tx, Duration::from_secs(1));
        rx
    }

    #[test]
    #[ignore = "requires an interactive Windows desktop with DirectComposition"]
    fn embedded_overlay_commits_ink_without_an_external_indicator() {
        let service = NativeOverlayService::spawn(true, None);
        let ev = crate::draw::RawDrawEvent::from_value(&serde_json::json!({
            "shape":"box", "id":"check", "args":{"x":20,"y":20,"w":40,"h":40}
        }))
        .unwrap();
        let committed = service.draw(ev);
        service.clear();
        assert!(committed);
    }

    #[test]
    fn only_surviving_ink_gets_a_visible_commit_ack() {
        let mut frame = PendingFrame::default();
        let mut board = DrawBoard::default();
        for control in ["clear", "erase", "eraser"] {
            let before = submit(&mut frame, &mut board, "box");
            let clear = submit(&mut frame, &mut board, control);
            let after = submit(&mut frame, &mut board, "box");
            assert!(board.items[0].opacity(1.0) > MIN_FRAME_ALPHA);
            assert!(board.items[0].progress(1.0, false) > 0.001);
            assert!(board.items[0].opacity(1.14) > 0.99);
            frame.finish(&mut board, 1.0, true);
            assert!(!before.try_recv().unwrap());
            assert!(clear.try_recv().unwrap());
            assert!(after.try_recv().unwrap());
        }
    }

    #[test]
    fn an_abandoned_draw_is_removed_without_erasing_an_acknowledged_item() {
        let mut frame = PendingFrame::default();
        let mut board = DrawBoard::default();
        let kept = submit(&mut frame, &mut board, "box");
        frame.finish(&mut board, 1.0, true);
        assert!(kept.try_recv().unwrap());
        let id = board.items[0].seq;
        drop(submit(&mut frame, &mut board, "box"));
        assert!(frame.finish(&mut board, 1.0, true));
        assert_eq!(board.items.len(), 1);
        assert_eq!(board.items[0].seq, id);
    }

    #[test]
    fn cancelled_transparent_and_failed_draws_do_not_reappear() {
        let mut frame = PendingFrame::default();
        let mut board = DrawBoard::default();
        let cancelled = submit(&mut frame, &mut board, "box");
        board.items.clear();
        frame.finish(&mut board, 1.0, true);
        assert!(!cancelled.try_recv().unwrap());

        for committed in [true, false] {
            let ack = submit(&mut frame, &mut board, "box");
            let now = if committed { board.items[0].start_s } else { 1.0 };
            frame.finish(&mut board, now, committed);
            assert!(!ack.try_recv().unwrap());
            assert!(board.items.is_empty());
        }
    }

    #[test]
    fn overlay_ex_style_enforces_zero_focus_dcomp_bits() {
        assert!(overlay_ex_style_has_zero_focus(OVERLAY_EX_STYLE_BITS as isize));
        assert!(!overlay_ex_style_has_zero_focus(
            (OVERLAY_EX_STYLE_BITS & !WS_EX_LAYERED.0) as isize
        ));
        assert!(!overlay_ex_style_has_zero_focus(
            (OVERLAY_EX_STYLE_BITS & !WS_EX_NOACTIVATE.0) as isize
        ));
        assert!(!overlay_ex_style_has_zero_focus(
            (OVERLAY_EX_STYLE_BITS & !WS_EX_NOREDIRECTIONBITMAP.0) as isize
        ));
    }
}
