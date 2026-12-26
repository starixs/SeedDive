//! Windows.Graphics.Capture. Full screen (the default): one capture item for
//! the chosen monitor. Private mode (opt-in): one item per top-level window of
//! the bound app instance, composited on black; no window means no frame,
//! and a failed window capture means no frame (never a fallback to the
//! monitor). D3D11 staging readback, then JPEG through WIC.
//!
//! Capture sessions stay open between frames, so Windows keeps its yellow
//! capture border around what is being shared for the whole run: the
//! system's own live indicator, next to the client's disclosure line.

use std::collections::{HashMap, VecDeque};
use std::sync::Arc;
use std::time::{Duration, Instant};

use freefall_client_core::backend::{Capture, Frame, FrameCaptureTime, SampleResult};
use freefall_client_core::pacing::FrameGate;
use freefall_client_core::privacy::{CapturePlan, TargetBinding, WindowInfo};
use freefall_client_core::protocol::DisplayInfo;
use freefall_client_core::tile_diff::{CpuTileDiffer, TileDiffSummary, roi_patch_mutated};
use windows::Graphics::Capture::{
    Direct3D11CaptureFrame, Direct3D11CaptureFramePool, GraphicsCaptureItem, GraphicsCaptureSession,
    IDirect3D11CaptureFramePoolStatics2, IGraphicsCaptureSessionStatics,
};
use windows::Graphics::DirectX::Direct3D11::IDirect3DDevice;
use windows::Graphics::DirectX::DirectXPixelFormat;
use windows::Graphics::SizeInt32;
use windows::Win32::Foundation::{HMODULE, LPARAM, RECT, S_OK};
use windows::Win32::Graphics::Direct3D::D3D_DRIVER_TYPE_HARDWARE;
use windows::Win32::Graphics::Direct3D11::{
    D3D11_CPU_ACCESS_READ, D3D11_CREATE_DEVICE_BGRA_SUPPORT, D3D11_MAP_READ, D3D11_MAPPED_SUBRESOURCE,
    D3D11_SDK_VERSION, D3D11_TEXTURE2D_DESC, D3D11_USAGE_STAGING, D3D11CreateDevice, ID3D11Device, ID3D11DeviceContext,
    ID3D11Multithread, ID3D11Texture2D,
};
use windows::Win32::Graphics::Dxgi::IDXGIDevice;
use windows::Win32::Graphics::Gdi::{EnumDisplayMonitors, GetMonitorInfoW, HDC, HMONITOR, MONITORINFO};
use windows::Win32::System::Performance::{QueryPerformanceCounter, QueryPerformanceFrequency};
use windows::Win32::System::RemoteDesktop::ProcessIdToSessionId;
use windows::Win32::System::Threading::GetCurrentProcessId;
use windows::Win32::System::WinRT::Direct3D11::{CreateDirect3D11DeviceFromDXGIDevice, IDirect3DDxgiInterfaceAccess};
use windows::Win32::System::WinRT::Graphics::Capture::IGraphicsCaptureItemInterop;
use windows::Win32::UI::HiDpi::{GetDpiForMonitor, MDT_EFFECTIVE_DPI};
use windows::Win32::UI::WindowsAndMessaging::MONITORINFOF_PRIMARY;
use windows::core::{BOOL, Interface};

use super::d3d_tile_diff::{BackendMode, D3dTileDiffer};
use super::jpeg::Jpeg;
use super::probe;
use crate::capture_tiles::{CachedFrame, SentTiles};
use crate::frame::{self, Bgra, Layer};
use crate::winlist;

const FORMAT: DirectXPixelFormat = DirectXPixelFormat::B8G8R8A8UIntNormalized;
const FIRST_FRAME_WAIT: Duration = Duration::from_secs(2);

fn err(what: &'static str) -> impl Fn(windows::core::Error) -> String {
    move |e| format!("capture: {what}: {e}")
}

// The WinRT statics below are fetched with `windows::core::factory`, a fresh
// activation on every call, and never with the class's own static methods
// (`GraphicsCaptureSession::IsSupported()`,
// `Direct3D11CaptureFramePool::CreateFreeThreaded(...)`). Those go through
// windows-rs's process-wide `FactoryCache`: under the MTA apartment that
// `win::init` joins, the free-threaded marshaler makes the agility check pass
// for a factory that is not agile, so the raw pointer is cached and leaked,
// and the next thread that uses it reads freed memory (access violation
// c0000005 seen on Windows 11 26200 when a second thread opened capture).
//
// Windows unloads GraphicsCapture.dll when the last reference goes, but the
// worker thread the DLL starts for capture sessions outlives the frame pools
// that started it: the thread's start address is in the DLL, and the next
// dispatch executes it after the unload (c0000005 at
// "<Unloaded_GraphicsCapture.dll>", seen on Windows 11 26200 when a second
// session opened after the first closed). Holding a statics reference does
// not stop it (checked with the debugger: the DLL was unloaded anyway), so
// the DLL is pinned once with LoadLibraryExW and never freed.

static PINNED: std::sync::atomic::AtomicPtr<core::ffi::c_void> =
    std::sync::atomic::AtomicPtr::new(std::ptr::null_mut());

fn pin_capture_dll() -> Result<(), String> {
    use std::sync::atomic::Ordering;
    use windows::Win32::System::LibraryLoader::{LOAD_LIBRARY_SEARCH_SYSTEM32, LoadLibraryExW};
    use windows::core::PCWSTR;
    if !PINNED.load(Ordering::Acquire).is_null() {
        return Ok(());
    }
    // SystemRoot is always set on Windows; System32 is the folder the DLL
    // lives in for both 64-bit and WOW64 processes (SysWOW64 is a redirection).
    let root = std::env::var_os("SystemRoot").unwrap_or_else(|| "C:\\Windows".into());
    let mut path: Vec<u16> = root
        .to_string_lossy()
        .trim_end_matches(['\\', '/'])
        .encode_utf16()
        .collect();
    for c in "\\System32\\GraphicsCapture.dll".encode_utf16() {
        path.push(c);
    }
    path.push(0);
    // SAFETY: a NUL-terminated path in a live buffer, and a null file handle.
    let module = unsafe { LoadLibraryExW(PCWSTR(path.as_ptr()), None, LOAD_LIBRARY_SEARCH_SYSTEM32) }
        .map_err(err("GraphicsCapture.dll"))?;
    // Never freed: the handle is the pin (HMODULE has no Drop, so letting it go releases nothing).
    if PINNED
        .compare_exchange(std::ptr::null_mut(), module.0, Ordering::AcqRel, Ordering::Acquire)
        .is_err()
    {
        return Ok(());
    }
    // Never freed: the handle is the pin. HMODULE has no Drop, so letting it
    // go here releases nothing.
    let _ = module;
    Ok(())
}

fn is_supported() -> Result<bool, String> {
    let statics: IGraphicsCaptureSessionStatics =
        windows::core::factory::<GraphicsCaptureSession, IGraphicsCaptureSessionStatics>()
            .map_err(err("session statics"))?;
    let mut supported = false;
    // SAFETY: a valid statics interface and an out pointer to a local bool.
    unsafe { (Interface::vtable(&statics).IsSupported)(Interface::as_raw(&statics), &mut supported) }
        .ok()
        .map_err(err("IsSupported"))?;
    Ok(supported)
}

fn create_free_threaded(
    device: &IDirect3DDevice,
    format: DirectXPixelFormat,
    buffers: i32,
    size: SizeInt32,
) -> Result<Direct3D11CaptureFramePool, String> {
    let statics: IDirect3D11CaptureFramePoolStatics2 =
        windows::core::factory::<Direct3D11CaptureFramePool, IDirect3D11CaptureFramePoolStatics2>()
            .map_err(err("frame pool statics"))?;
    let mut pool: Option<Direct3D11CaptureFramePool> = None;
    // SAFETY: a valid statics interface and device, and an out pointer to a
    // local Option the callee fills with one reference.
    unsafe {
        (Interface::vtable(&statics).CreateFreeThreaded)(
            Interface::as_raw(&statics),
            Interface::as_raw(device),
            format,
            buffers,
            size,
            &mut pool as *mut _ as *mut _,
        )
    }
    .ok()
    .map_err(err("frame pool"))?;
    pool.ok_or_else(|| "capture: no frame pool".into())
}

struct D3d {
    device: ID3D11Device,
    context: ID3D11DeviceContext,
    winrt: IDirect3DDevice,
}

impl D3d {
    fn new() -> Result<D3d, String> {
        let mut device: Option<ID3D11Device> = None;
        let mut context: Option<ID3D11DeviceContext> = None;
        // SAFETY: out pointers are valid for the call.
        unsafe {
            D3D11CreateDevice(
                None,
                D3D_DRIVER_TYPE_HARDWARE,
                HMODULE::default(),
                D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                None,
                D3D11_SDK_VERSION,
                Some(&mut device),
                None,
                Some(&mut context),
            )
        }
        .map_err(err("D3D11 device"))?;
        let device = device.ok_or("capture: no D3D11 device")?;
        let context = context.ok_or("capture: no D3D11 context")?;
        // The frame pools are free-threaded: Windows uses this device from its
        // capture thread while ours copies and maps on the immediate context.
        // The immediate context is not thread-safe on its own.
        let guard: ID3D11Multithread = context.cast().map_err(err("D3D11 multithread"))?;
        // SAFETY: a valid context; the call only sets a flag.
        let _ = unsafe { guard.SetMultithreadProtected(true) };
        let dxgi: IDXGIDevice = device.cast().map_err(err("DXGI device"))?;
        // SAFETY: a valid DXGI device.
        let winrt: IDirect3DDevice = unsafe { CreateDirect3D11DeviceFromDXGIDevice(&dxgi) }
            .and_then(|i| i.cast())
            .map_err(err("WinRT device"))?;
        Ok(D3d { device, context, winrt })
    }

    fn read(&self, texture: &ID3D11Texture2D, size: SizeInt32) -> Result<Bgra, String> {
        let mut desc = D3D11_TEXTURE2D_DESC::default();
        // SAFETY: valid out pointer; the staging texture is created, copied,
        // mapped and unmapped on this thread, and read only while mapped.
        unsafe {
            texture.GetDesc(&mut desc);
            desc.Usage = D3D11_USAGE_STAGING;
            desc.BindFlags = 0;
            desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ.0 as u32;
            desc.MiscFlags = 0;
            let mut staging: Option<ID3D11Texture2D> = None;
            self.device
                .CreateTexture2D(&desc, None, Some(&mut staging))
                .map_err(err("staging texture"))?;
            let staging = staging.ok_or("capture: no staging texture")?;
            self.context.CopyResource(&staging, texture);
            let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
            self.context
                .Map(&staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped))
                .map_err(err("map"))?;
            let w = (size.Width.max(1) as u32).min(desc.Width);
            let h = (size.Height.max(1) as u32).min(desc.Height);
            let pitch = mapped.RowPitch as usize;
            let row = w as usize * 4;
            // D3D11 guarantees `pitch` bytes per row except the last, which
            // may end right after its pixels: never claim more than that.
            let img = if mapped.pData.is_null() || h == 0 || row == 0 || pitch < row {
                Err("capture: short texture readback".into())
            } else {
                let len = pitch * (h as usize - 1) + row;
                let bytes = std::slice::from_raw_parts(mapped.pData as *const u8, len);
                Bgra::from_rows(w, h, pitch, bytes)
            };
            self.context.Unmap(&staging, 0);
            img
        }
    }
}

fn drain_frames<T>(
    mut next: impl FnMut() -> windows::core::Result<T>,
    mut close: impl FnMut(T),
) -> windows::core::Result<Option<T>> {
    let mut newest = None;
    loop {
        match next() {
            Ok(frame) => {
                if let Some(old) = newest.replace(frame) {
                    close(old);
                }
            }
            // A successful TryGetNextFrame with a null interface means the pool
            // is empty. windows-rs represents that as Error::empty() (S_OK).
            Err(e) if e.code() == S_OK => return Ok(newest),
            Err(e) => {
                if let Some(frame) = newest {
                    close(frame);
                }
                return Err(e);
            }
        }
    }
}

fn query_qpc() -> Option<(i64, i64)> {
    let mut counter = 0i64;
    let mut frequency = 0i64;
    // SAFETY: valid writable pointers to stack-allocated i64 values.
    unsafe {
        QueryPerformanceCounter(&mut counter).ok()?;
        QueryPerformanceFrequency(&mut frequency).ok()?;
    }
    Some((counter, frequency))
}

struct PendingRecheck {
    hwnd: isize,
    rel_100ns: i64,
    fetch: (Instant, i64, i64),
    upper_bound: Instant,
}

fn frame_captured_at(
    frame: &Direct3D11CaptureFrame,
    upper_bound: Instant,
) -> (Option<Instant>, Option<PendingRecheck>) {
    let Some(rel_100ns) = frame.SystemRelativeTime().ok().map(|t| t.Duration) else {
        return (None, None);
    };
    let now = Instant::now();
    let Some((qpc_now, qpc_freq)) = query_qpc() else {
        return (None, None);
    };
    if let Some(at) = frame::wgc_capture_instant(now, qpc_now, qpc_freq, rel_100ns) {
        (Some(at), None)
    } else if now >= upper_bound && frame::wgc_is_leading(qpc_now, qpc_freq, rel_100ns) {
        (
            None,
            Some(PendingRecheck {
                hwnd: 0,
                fetch: (now, qpc_now, qpc_freq),
                rel_100ns,
                upper_bound,
            }),
        )
    } else {
        (None, None)
    }
}

fn commit_rechecked_capture(
    last: Option<&mut CachedFrame>,
    pending: PendingRecheck,
    now: Instant,
    qpc: Option<(i64, i64)>,
    wait: impl FnOnce(Duration) -> Option<(Instant, i64, i64)>,
) -> FrameCaptureTime {
    let Some(last) = last else {
        return FrameCaptureTime::Unavailable;
    };
    if last.captured_at.is_some() {
        return FrameCaptureTime::Unavailable;
    }
    let Some(qpc) = qpc else {
        return FrameCaptureTime::Unavailable;
    };
    let Some(at) = frame::wgc_resolve_lead(pending.upper_bound, pending.rel_100ns, pending.fetch, now, qpc, wait)
    else {
        return FrameCaptureTime::Unavailable;
    };
    last.captured_at = Some(at);
    FrameCaptureTime::Known(at)
}

/// One open capture: an item (monitor or window), its frame pool and session,
/// and the last frame (Windows only sends a frame when something changed).
struct Stream {
    pool: Direct3D11CaptureFramePool,
    session: GraphicsCaptureSession,
    size: SizeInt32,
    last: Option<CachedFrame>,
    /// True when WGC delivered a newer frame since the last `latest()` read.
    dirty: bool,
    /// Last validated window origin `[left, top]` from `grab_planned`, so
    /// single-window `sample_change` samples the exact same region as `composite`.
    last_origin: Option<[f64; 2]>,
}

impl Stream {
    fn open(d3d: &D3d, item: GraphicsCaptureItem) -> Result<Stream, String> {
        let size = item.Size().map_err(err("item size"))?;
        let pool = create_free_threaded(&d3d.winrt, FORMAT, 2, size)?;
        let session = pool.CreateCaptureSession(&item).map_err(err("session"))?;
        session.StartCapture().map_err(err("start"))?;
        Ok(Stream {
            pool,
            session,
            size,
            last: None,
            dirty: false,
            last_origin: None,
        })
    }

    /// Non-blocking check for whether WGC queued a newer frame since the last
    /// `latest()` call. If so, reads it into `self.last` and marks `dirty`.
    fn poll_pending(&mut self, d3d: &D3d) -> bool {
        if self.dirty {
            return true;
        }
        let Ok(Some(f)) = drain_frames(
            || self.pool.TryGetNextFrame(),
            |frame| {
                let _ = frame.Close();
            },
        ) else {
            return false;
        };
        let Ok(content) = f.ContentSize() else {
            let _ = f.Close();
            return false;
        };
        if !frame::has_pixels(content.Width, content.Height) {
            let _ = f.Close();
            self.last = None;
            return false;
        }
        let (captured_at, _) = frame_captured_at(&f, Instant::now());
        let read = (|| -> Result<Bgra, String> {
            let surface = f.Surface().map_err(err("surface"))?;
            let access: IDirect3DDxgiInterfaceAccess = surface.cast().map_err(err("surface access"))?;
            // SAFETY: the surface wraps a D3D11 texture on our device.
            let texture: ID3D11Texture2D = unsafe { access.GetInterface() }.map_err(err("texture"))?;
            d3d.read(&texture, content)
        })();
        let _ = f.Close();
        if (content.Width != self.size.Width || content.Height != self.size.Height)
            && self.pool.Recreate(&d3d.winrt, FORMAT, 2, content).is_ok()
        {
            self.size = content;
        }
        if let Ok(img) = read {
            let changed = self.last.as_ref().map(|c| &c.image) != Some(&img);
            self.last = Some(CachedFrame::new(img, captured_at, None));
            if changed {
                self.dirty = true;
            }
            return self.dirty;
        }
        self.last = None;
        false
    }

    /// Non-blocking drain of any newer WGC frame queued since the last read.
    /// Returns `Ok(true)` when a new frame was read into `self.last`, or
    /// `Ok(false)` when the OS delivered no new pixels (0 GPU readback).
    fn try_poll_fresh(&mut self, d3d: &D3d, upper_bound: Instant) -> Result<bool, String> {
        let newest = drain_frames(
            || self.pool.TryGetNextFrame(),
            |frame| {
                let _ = frame.Close();
            },
        )
        .inspect_err(|_| {
            self.last = None;
            self.dirty = false;
        })
        .map_err(err("next frame"))?;
        let Some(f) = newest else {
            return Ok(false);
        };
        self.last = None;
        self.dirty = false;
        let content = f.ContentSize().map_err(err("content size"))?;
        if !frame::has_pixels(content.Width, content.Height) {
            let _ = f.Close();
            return Err("capture: target minimized or resizing".into());
        }
        let (captured_at, _) = frame_captured_at(&f, upper_bound);
        let surface = f.Surface().map_err(err("surface"))?;
        let access: IDirect3DDxgiInterfaceAccess = surface.cast().map_err(err("surface access"))?;
        // SAFETY: the surface wraps a D3D11 texture on our device.
        let texture: ID3D11Texture2D = unsafe { access.GetInterface() }.map_err(err("texture"))?;
        let img = d3d.read(&texture, content);
        let _ = f.Close();
        if content.Width != self.size.Width || content.Height != self.size.Height {
            self.pool
                .Recreate(&d3d.winrt, FORMAT, 2, content)
                .map_err(err("recreate"))?;
            self.size = content;
        }
        self.last = Some(CachedFrame::new(img?, captured_at, None));
        Ok(true)
    }

    /// Zero-full-readback GPU sampling path for full-screen monitor streams:
    /// runs the D3D11 Compute Shader directly on the WGC `ID3D11Texture2D`
    /// (reading back only 8 KiB). Skips the ~8.3 MiB `d3d.read()` staging copy
    /// completely when `!summary.changed`, and only reads back the full frame
    /// when pixels actually changed or if GPU fails and falls back to CPU.
    fn try_poll_fresh_gpu(
        &mut self,
        d3d: &D3d,
        gpu: &mut D3dTileDiffer,
        upper_bound: Instant,
    ) -> Result<Option<(TileDiffSummary, Option<Instant>)>, String> {
        let newest = drain_frames(
            || self.pool.TryGetNextFrame(),
            |frame| {
                let _ = frame.Close();
            },
        )
        .inspect_err(|_| {
            self.last = None;
            self.dirty = false;
        })
        .map_err(err("next frame"))?;
        let Some(f) = newest else {
            return Ok(None);
        };
        let content = f.ContentSize().map_err(err("content size"))?;
        if !frame::has_pixels(content.Width, content.Height) {
            let _ = f.Close();
            self.last = None;
            self.dirty = false;
            return Err("capture: target minimized or resizing".into());
        }
        let (captured_at, _) = frame_captured_at(&f, upper_bound);
        let surface = f.Surface().map_err(err("surface"))?;
        let access: IDirect3DDxgiInterfaceAccess = surface.cast().map_err(err("surface access"))?;
        // SAFETY: the surface wraps a D3D11 texture on our device.
        let texture: ID3D11Texture2D = unsafe { access.GetInterface() }.map_err(err("texture"))?;

        let eval = gpu.evaluate_texture(&texture, content.Width as u32, content.Height as u32, &[], None);
        let needs_recreate = content.Width != self.size.Width || content.Height != self.size.Height;
        match eval {
            Ok(summary) => {
                if summary.changed || self.last.is_none() {
                    let img = d3d.read(&texture, content);
                    let _ = f.Close();
                    if needs_recreate {
                        self.pool
                            .Recreate(&d3d.winrt, FORMAT, 2, content)
                            .map_err(err("recreate"))?;
                        self.size = content;
                    }
                    self.last = Some(CachedFrame::new(img?, captured_at, Some(summary.clone())));
                    self.dirty = true;
                } else {
                    // Static frame: 0 bytes of 8.3 MiB full-frame readback!
                    let _ = f.Close();
                    if needs_recreate {
                        self.pool
                            .Recreate(&d3d.winrt, FORMAT, 2, content)
                            .map_err(err("recreate"))?;
                        self.size = content;
                    }
                    self.dirty = false;
                }
                Ok(Some((summary, captured_at)))
            }
            Err(gpu_err) => {
                // Read back CPU BGRA before releasing the WGC frame so caller can
                // silently fall back to Plan A (CPU) without dropping this frame.
                let img = d3d.read(&texture, content);
                let _ = f.Close();
                if needs_recreate {
                    self.pool
                        .Recreate(&d3d.winrt, FORMAT, 2, content)
                        .map_err(err("recreate"))?;
                    self.size = content;
                }
                self.last = Some(CachedFrame::new(img?, captured_at, None));
                self.dirty = true;
                Err(format!("gpu_tile_fallback: {gpu_err:?}"))
            }
        }
    }

    /// Full-monitor variant of [`Self::latest`] that evaluates the D3D11 GPU
    /// `32x32` tile grid directly on any newly received WGC `ID3D11Texture2D`
    /// before closing the frame, and reports whether a fresh WGC frame arrived
    /// (`false` means the identical cached frame was reused on a static heartbeat).
    fn latest_monitor(
        &mut self,
        d3d: &D3d,
        gpu: &mut Option<D3dTileDiffer>,
        full_monitor: bool,
        upper_bound: Instant,
    ) -> Result<(&mut CachedFrame, Option<TileDiffSummary>, bool), String> {
        let deadline = Instant::now()
            + if self.last.is_none() {
                FIRST_FRAME_WAIT
            } else {
                Duration::ZERO
            };
        let mut gpu_summary = None;
        let mut received_fresh = false;
        loop {
            let newest = drain_frames(
                || self.pool.TryGetNextFrame(),
                |frame| {
                    let _ = frame.Close();
                },
            )
            .inspect_err(|_| {
                self.last = None;
                self.dirty = false;
            })
            .map_err(err("next frame"))?;
            if let Some(f) = newest {
                self.last = None;
                self.dirty = false;
                let content = f.ContentSize().map_err(err("content size"))?;
                if !frame::has_pixels(content.Width, content.Height) {
                    let _ = f.Close();
                    return Err("capture: target minimized or resizing".into());
                }
                let (captured_at, _) = frame_captured_at(&f, upper_bound);
                let surface = f.Surface().map_err(err("surface"))?;
                let access: IDirect3DDxgiInterfaceAccess = surface.cast().map_err(err("surface access"))?;
                // SAFETY: the surface wraps a D3D11 texture on our device.
                let texture: ID3D11Texture2D = unsafe { access.GetInterface() }.map_err(err("texture"))?;
                if full_monitor && let Some(differ) = gpu.as_mut() {
                    match differ.evaluate_texture(&texture, content.Width as u32, content.Height as u32, &[], None) {
                        Ok(summary) => gpu_summary = Some(summary),
                        Err(_) => *gpu = None,
                    }
                }
                let img = d3d.read(&texture, content);
                let _ = f.Close();
                if content.Width != self.size.Width || content.Height != self.size.Height {
                    self.pool
                        .Recreate(&d3d.winrt, FORMAT, 2, content)
                        .map_err(err("recreate"))?;
                    self.size = content;
                }
                self.last = Some(CachedFrame::new(img?, captured_at, gpu_summary.clone()));
                received_fresh = true;
            }
            if self.last.is_some() || Instant::now() >= deadline {
                break;
            }
            std::thread::sleep(frame::FIRST_FRAME_POLL);
        }
        self.dirty = false;
        self.last
            .as_mut()
            .map(|frame| (frame, gpu_summary, received_fresh))
            .ok_or_else(|| "capture: Windows.Graphics.Capture sent no frame".into())
    }

    /// The newest frame: drain what Windows queued, keep the last, read it
    /// back. Waits for the first frame; later, an unchanged screen reuses the
    /// previous one along with its original capture instant.
    fn latest(&mut self, d3d: &D3d, upper_bound: Instant) -> Result<(&CachedFrame, Option<PendingRecheck>), String> {
        let deadline = Instant::now()
            + if self.last.is_none() {
                FIRST_FRAME_WAIT
            } else {
                Duration::ZERO
            };
        let mut pending = None;
        loop {
            let newest = drain_frames(
                || self.pool.TryGetNextFrame(),
                |frame| {
                    let _ = frame.Close();
                },
            )
            .inspect_err(|_| {
                self.last = None;
                self.dirty = false;
            })
            .map_err(err("next frame"))?;
            if let Some(f) = newest {
                // A failed read consumes the update. An empty poll afterwards
                // must not present the previous pixels as current.
                self.last = None;
                self.dirty = false;
                let content = f.ContentSize().map_err(err("content size"))?;
                if !frame::has_pixels(content.Width, content.Height) {
                    // An explicit empty frame is different from an empty pool:
                    // never pass pre-minimize pixels off as a new observation.
                    let _ = f.Close();
                    return Err("capture: target minimized or resizing".into());
                } else {
                    let (captured_at, frame_pending) = frame_captured_at(&f, upper_bound);
                    let surface = f.Surface().map_err(err("surface"))?;
                    let access: IDirect3DDxgiInterfaceAccess = surface.cast().map_err(err("surface access"))?;
                    // SAFETY: the surface wraps a D3D11 texture on our device.
                    let texture: ID3D11Texture2D = unsafe { access.GetInterface() }.map_err(err("texture"))?;
                    let img = d3d.read(&texture, content);
                    let _ = f.Close();
                    if content.Width != self.size.Width || content.Height != self.size.Height {
                        // The window or monitor changed size: new buffers for the next frames.
                        self.pool
                            .Recreate(&d3d.winrt, FORMAT, 2, content)
                            .map_err(err("recreate"))?;
                        self.size = content;
                    }
                    self.last = Some(CachedFrame::new(img?, captured_at, None));
                    pending = frame_pending;
                }
            }
            if self.last.is_some() || Instant::now() >= deadline {
                break;
            }
            std::thread::sleep(frame::FIRST_FRAME_POLL);
        }
        self.dirty = false;
        self.last
            .as_ref()
            .map(|frame| (frame, pending))
            .ok_or_else(|| "capture: Windows.Graphics.Capture sent no frame".into())
    }
}

impl Drop for Stream {
    fn drop(&mut self) {
        let _ = self.session.Close();
        let _ = self.pool.Close();
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct Monitor {
    handle: HMONITOR,
    /// `[left, top, right, bottom]`, physical pixels.
    rect: [i32; 4],
}

unsafe extern "system" fn collect_monitor(m: HMONITOR, _: HDC, _: *mut RECT, lparam: LPARAM) -> BOOL {
    // SAFETY: lparam is the &mut Vec<(HMONITOR, bool, RECT)> passed below.
    let out = unsafe { &mut *(lparam.0 as *mut Vec<(HMONITOR, bool, RECT)>) };
    let mut info = MONITORINFO {
        cbSize: size_of::<MONITORINFO>() as u32,
        ..Default::default()
    };
    // SAFETY: valid monitor handle from the enumeration and a sized struct.
    if !unsafe { GetMonitorInfoW(m, &mut info) }.as_bool() {
        out.clear();
        return BOOL(0); // A partial list could assign this display id to another monitor.
    }
    out.push((m, info.dwFlags & MONITORINFOF_PRIMARY != 0, info.rcMonitor));
    BOOL(1)
}

/// Monitors, the primary first: display 1 is the primary monitor.
fn monitors() -> Vec<Monitor> {
    let mut found: Vec<(HMONITOR, bool, RECT)> = Vec::new();
    // SAFETY: the callback only pushes into `found`, which outlives the call.
    let complete =
        unsafe { EnumDisplayMonitors(None, None, Some(collect_monitor), LPARAM(&mut found as *mut _ as isize)) };
    if !complete.as_bool() {
        return Vec::new();
    }
    found.sort_by_key(|(_, primary, r)| (!primary, r.left, r.top));
    found
        .into_iter()
        .map(|(handle, _, r)| Monitor {
            handle,
            rect: [r.left, r.top, r.right, r.bottom],
        })
        .collect()
}

// The first WGC frame can take two seconds. Only send it with the coordinates
// used for planning if the same display still occupies that rectangle (#748).
fn check_display(display: u32, planned: &[Monitor], current: &[Monitor]) -> Result<(), String> {
    let index = display.wrapping_sub(1) as usize;
    match (planned.get(index), current.get(index)) {
        (Some(before), Some(after)) if before == after => Ok(()),
        _ => Err("capture: display layout changed or could not be read. Check the displays and retry".into()),
    }
}

fn same_extent([x, y, r, b]: [i32; 4], width: u32, height: u32) -> bool {
    r > x && b > y && r.abs_diff(x) == width && b.abs_diff(y) == height
}

fn pin_display(monitors: &[Monitor], spec: &str) -> Result<(u32, Monitor), String> {
    monitors
        .iter()
        .enumerate()
        .find_map(|(i, m)| {
            let [l, t, r, b] = m.rect;
            (format!("{},{l},{t},{r},{b}", m.handle.0 as isize) == spec).then_some((i as u32 + 1, *m))
        })
        .ok_or_else(|| "capture: selected display disconnected or changed".to_owned())
}

pub struct WinCapture {
    pinned: Option<(u32, Monitor)>,
    d3d: D3d,
    jpeg: Jpeg,
    monitors: Vec<Monitor>,
    /// Open streams: monitors keyed by -(display id), windows by HWND.
    streams: HashMap<isize, Stream>,
    /// Private mode: the bound app instance. None: full screen only.
    target: Option<TargetBinding>,
    /// Dense 256x160 3-plane color change gate for zero-encode 30 FPS local sampling.
    gate: FrameGate,
    /// Sample grid and change flag from the most recent `grab`, committed into
    /// `gate` by `commit_sent_frame` ONLY when the frame genuinely changed
    /// (heartbeats never reset the gradual-change baseline).
    pending_commit: Option<(Vec<u8>, bool)>,
    /// Plan A (pure Rust CPU) 32x32 tile grid differ (always present for fallback).
    cpu_tile: CpuTileDiffer,
    /// Plan B (D3D11 Compute Shader) 32x32 tile grid differ; None when `cpu` mode,
    /// unsupported/WARP adapter, or after runtime GPU device-removed auto-fallback.
    gpu_tile: Option<D3dTileDiffer>,
    /// Last local change summary. Only its damage hint is used on the wire.
    last_tile: Option<TileDiffSummary>,
    /// The local sample or heartbeat has already supplied the damage hint.
    gpu_tile_fresh: bool,
    /// The metadata baseline advances only on successful frame delivery.
    sent_tiles: SentTiles,
    /// Uncompressed post-fit BGRA of the last encoded frame, recorded into `roi_frames` on send.
    last_encoded_bgra: Option<Arc<Bgra>>,
    /// 16-frame ring of uncompressed BGRA frames for `<0.5 ms` Gate 3 `64x64` ROI checks.
    roi_frames: VecDeque<(u32, Arc<Bgra>)>,
}

impl WinCapture {
    pub fn new(target: Option<TargetBinding>) -> Result<WinCapture, String> {
        pin_capture_dll()?;
        let mut session = 0u32;
        // SAFETY: a plain out-parameter call on this process's own id.
        let session = unsafe { ProcessIdToSessionId(GetCurrentProcessId(), &mut session) }
            .ok()
            .map(|_| session);
        // is_supported() gets the statics through windows::core::factory (see
        // pin_capture_dll above): the class's own static method would use the
        // process-wide FactoryCache, which is not agile under the MTA apartment.
        let supported = is_supported();
        if let Some(why) = frame::capture_unavailable(session, supported) {
            return Err(why);
        }
        let monitors = monitors();
        if monitors.is_empty() {
            return Err("capture: no monitor".into());
        }
        let pinned = if target.is_none() && std::env::var("STARDIVE_DESKTOP_UI").as_deref() == Ok("1") {
            std::env::var("STARDIVE_DISPLAY")
                .ok()
                .map(|s| pin_display(&monitors, &s))
                .transpose()?
        } else {
            None
        };
        let d3d = D3d::new()?;
        let backend_mode = BackendMode::from_env();
        let gpu_tile = match backend_mode {
            BackendMode::Cpu => None,
            BackendMode::Auto | BackendMode::Gpu => D3dTileDiffer::new(&d3d.device, &d3d.context).ok(),
        };
        Ok(WinCapture {
            pinned,
            d3d,
            jpeg: Jpeg::new()?,
            monitors,
            streams: HashMap::new(),
            target,
            gate: FrameGate::default(),
            pending_commit: None,
            cpu_tile: CpuTileDiffer::new(),
            gpu_tile,
            last_tile: None,
            gpu_tile_fresh: false,
            sent_tiles: SentTiles::default(),
            last_encoded_bgra: None,
            roi_frames: VecDeque::with_capacity(16),
        })
    }

    /// Bind an embedded desktop session to the monitor selected by the user.
    pub(super) fn bind_display(&mut self, spec: &str) -> Result<(), String> {
        self.pinned = Some(pin_display(&self.monitors, spec)?);
        Ok(())
    }

    fn interop() -> Result<IGraphicsCaptureItemInterop, String> {
        windows::core::factory::<GraphicsCaptureItem, IGraphicsCaptureItemInterop>().map_err(err("interop"))
    }

    /// Re-enumerate monitors and drop streams whose layout moved (#748).
    /// The session calls this at the top of every capture cycle, so
    /// a failed enumeration must invalidate the previous bounds too.
    fn refresh_layout(&mut self) {
        let fresh = monitors();
        if fresh == self.monitors {
            return;
        }
        let old_pairs: Vec<(isize, [i32; 4])> = self.monitors.iter().map(|m| (m.handle.0 as isize, m.rect)).collect();
        let new_pairs: Vec<(isize, [i32; 4])> = fresh.iter().map(|m| (m.handle.0 as isize, m.rect)).collect();
        for key in winlist::stale_monitor_keys(&old_pairs, &new_pairs) {
            self.streams.remove(&key);
        }
        self.monitors = fresh;
        self.gate.reset();
        self.pending_commit = None;
        self.cpu_tile.reset();
        if let Some(gpu) = self.gpu_tile.as_mut() {
            gpu.reset();
        }
        self.last_tile = None;
        self.gpu_tile_fresh = false;
        self.sent_tiles = SentTiles::default();
        self.roi_frames.clear();
    }

    fn monitor_stream(
        &mut self,
        display: u32,
        plan_region: [f64; 4],
        upper_bound: Instant,
    ) -> Result<(Bgra, Arc<TileDiffSummary>), String> {
        let m = *self
            .monitors
            .get(display.wrapping_sub(1) as usize)
            .ok_or("capture: unknown display")?;
        let key = -(display as isize);
        if !self.streams.contains_key(&key) {
            // SAFETY: a monitor handle from EnumDisplayMonitors.
            let item: GraphicsCaptureItem =
                unsafe { Self::interop()?.CreateForMonitor(m.handle) }.map_err(err("monitor item"))?;
            self.streams.insert(key, Stream::open(&self.d3d, item)?);
        }
        let full_monitor = plan_region[0] <= m.rect[0] as f64 + 1.0
            && plan_region[1] <= m.rect[1] as f64 + 1.0
            && plan_region[2] >= (m.rect[2] - m.rect[0]) as f64 - 1.0
            && plan_region[3] >= (m.rect[3] - m.rect[1]) as f64 - 1.0;
        let d3d = &self.d3d;
        let gpu_slot = &mut self.gpu_tile;
        let (cached, gpu_summary, received_fresh) =
            self.streams
                .get_mut(&key)
                .unwrap()
                .latest_monitor(d3d, gpu_slot, full_monitor, upper_bound)?;
        let img_w = cached.image.width;
        let img_h = cached.image.height;
        if !same_extent(m.rect, img_w, img_h) {
            return Err("capture: monitor frame and desktop bounds disagree".into());
        }
        if let Some(summary) = gpu_summary {
            self.last_tile = Some(summary);
            self.gpu_tile_fresh = true;
        } else if !received_fresh
            && full_monitor
            && !self.gpu_tile_fresh
            && self.gate.has_baseline()
            && let Some(prev) = self.last_tile.as_ref()
        {
            // Preserve the local heartbeat hint. The poll may already have
            // consumed a newer image, so this is not the grid for the JPEG.
            self.last_tile = Some(prev.as_unchanged());
            self.gpu_tile_fresh = true;
        }
        cached.monitor_view(
            [m.rect[0] as f64, m.rect[1] as f64],
            plan_region,
            (!self.gpu_tile_fresh).then_some(&mut self.cpu_tile),
        )
    }

    fn window_frame(
        &mut self,
        hwnd: isize,
        live: &[isize],
        upper_bound: Instant,
    ) -> Result<(&CachedFrame, Option<PendingRecheck>), String> {
        use windows::Win32::UI::WindowsAndMessaging::GetForegroundWindow;

        if !self.streams.contains_key(&hwnd) {
            // SAFETY: a top-level window handle of the bound target, checked by the caller.
            let item: GraphicsCaptureItem =
                unsafe { Self::interop()?.CreateForWindow(probe::hwnd(hwnd)) }.map_err(|e| {
                    // SAFETY: read-only snapshot after the failure. The foreground can change or be null.
                    let foreground = unsafe { GetForegroundWindow() }.0 as isize;
                    winlist::window_item_error(live, hwnd, foreground, e)
                })?;
            self.streams.insert(hwnd, Stream::open(&self.d3d, item)?);
        }
        let d3d = &self.d3d;
        self.streams.get_mut(&hwnd).unwrap().latest(d3d, upper_bound)
    }

    fn display_dpi(&self, display: u32) -> u32 {
        let Some(m) = self.monitors.get(display.wrapping_sub(1) as usize) else {
            return 96;
        };
        let mut dpi_x = 0u32;
        let mut dpi_y = 0u32;
        // SAFETY: plain out-parameter query on a monitor handle from EnumDisplayMonitors.
        if unsafe { GetDpiForMonitor(m.handle, MDT_EFFECTIVE_DPI, &mut dpi_x, &mut dpi_y) }.is_ok() && dpi_x >= 96 {
            dpi_x
        } else {
            96
        }
    }

    fn encode(
        &mut self,
        img: Bgra,
        dpi: u32,
        owner: Option<TargetBinding>,
        tiles: Option<Arc<TileDiffSummary>>,
    ) -> Result<Frame, String> {
        let grid = FrameGate::sample_bgra(&img.data, img.width, img.height);
        let changed = self.gate.diff(&grid, img.width, img.height).is_some();
        self.pending_commit = Some((grid, changed));
        // Private captures reduce only the final black-composited view.
        let tiles =
            tiles.unwrap_or_else(|| Arc::new(self.cpu_tile.evaluate(&img.data, img.width, img.height, &[], None)));
        if !self.gpu_tile_fresh {
            self.last_tile = Some((*tiles).clone());
        }
        self.gpu_tile_fresh = false;
        let env_edge = std::env::var("STARDIVE_MAX_EDGE").ok();
        let max_edge = frame::resolve_max_edge(img.width, img.height, dpi, env_edge.as_deref());
        let img = frame::fit(img, max_edge);
        let jpeg = self.jpeg.encode(&img)?;
        let (width, height) = (img.width, img.height);
        self.sent_tiles.stage(tiles);
        self.last_encoded_bgra = Some(Arc::new(img));
        Ok(Frame {
            jpeg,
            width,
            height,
            owner,
        })
    }
}

fn intersect(a: [f64; 4], b: [f64; 4]) -> Option<[f64; 4]> {
    let x1 = a[0].max(b[0]);
    let y1 = a[1].max(b[1]);
    let x2 = (a[0] + a[2]).min(b[0] + b[2]);
    let y2 = (a[1] + a[3]).min(b[1] + b[3]);
    (x2 > x1 && y2 > y1).then_some([x1, y1, x2 - x1, y2 - y1])
}

fn owned_by(hwnd: isize, target: TargetBinding) -> bool {
    let (pid, _) = probe::owner_of(probe::hwnd(hwnd));
    pid == target.pid && probe::start_time(pid) == Some(target.start_time)
}

impl Capture for WinCapture {
    fn refresh(&mut self) {
        self.refresh_layout();
    }

    fn selected_display(&self) -> Option<u32> {
        self.pinned.map(|(id, _)| id)
    }
    fn verify_display(&self) -> Result<(), String> {
        if let Some((id, monitor)) = self.pinned {
            if self.monitors.get(id as usize - 1) != Some(&monitor) {
                return Err("capture: selected display changed".into());
            }
            check_display(id, &self.monitors, &monitors())?;
        }
        Ok(())
    }
    fn displays(&self) -> Vec<DisplayInfo> {
        // Per-monitor DPI aware: points are physical pixels on Windows.
        self.monitors
            .iter()
            .enumerate()
            .map(|(i, m)| DisplayInfo {
                id: i as u32 + 1,
                width_pt: (m.rect[2] - m.rect[0]) as f64,
                height_pt: (m.rect[3] - m.rect[1]) as f64,
                scale: 1.0,
                origin: [m.rect[0] as f64, m.rect[1] as f64],
            })
            .collect()
    }

    fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
        // Layout is refreshed by the session (refresh()) before this read
        // each capture cycle; never the startup layout (#748).
        let m = self.monitors.get(display.checked_sub(1)? as usize)?;
        Some([
            m.rect[0] as f64,
            m.rect[1] as f64,
            (m.rect[2] - m.rect[0]) as f64,
            (m.rect[3] - m.rect[1]) as f64,
        ])
    }

    fn windows(&self) -> Vec<WindowInfo> {
        probe::windows().into_iter().map(|(_, w)| w).collect()
    }

    fn bound_capture_windows(&self) -> Vec<WindowInfo> {
        let Some(target) = self.target else {
            return self.windows();
        };
        winlist::bound_capture_windows(probe::raw_windows(), target, &probe::memo_start_time())
    }

    fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String> {
        self.grab_checked(display, plan, false).map(|(frame, _)| frame)
    }

    fn grab_with_time(&mut self, display: u32, plan: &CapturePlan) -> Result<(Frame, FrameCaptureTime), String> {
        self.grab_checked(display, plan, true)
    }

    fn has_pending_frame(&mut self) -> bool {
        let d3d = &self.d3d;
        let mut changed = false;
        for stream in self.streams.values_mut() {
            if stream.poll_pending(d3d) {
                changed = true;
            }
        }
        changed
    }

    fn supports_local_sampling(&self) -> bool {
        true
    }

    fn sample_change(&mut self, display: u32, plan: &CapturePlan) -> Result<SampleResult, String> {
        let now = Instant::now();
        let Some(keep) = &plan.keep else {
            let Some(m) = self.monitors.get(display.wrapping_sub(1) as usize).copied() else {
                return Err("capture: unknown display".into());
            };
            let key = -(display as isize);
            let Some(stream) = self.streams.get_mut(&key) else {
                return Ok(SampleResult::Sampled {
                    changed: true,
                    changed_rect: None,
                    captured_at: Some(now),
                });
            };
            // Plan B (D3D11 GPU): evaluate directly in VRAM when sampling full monitor,
            // skipping the 8.3 MiB full-frame readback whenever the screen is static!
            let full_monitor = plan.region[0] <= m.rect[0] as f64 + 1.0
                && plan.region[1] <= m.rect[1] as f64 + 1.0
                && plan.region[2] >= (m.rect[2] - m.rect[0]) as f64 - 1.0
                && plan.region[3] >= (m.rect[3] - m.rect[1]) as f64 - 1.0;
            if full_monitor && let Some(gpu) = self.gpu_tile.as_mut() {
                match stream.try_poll_fresh_gpu(&self.d3d, gpu, now) {
                    Ok(None) => {
                        let captured_at = stream.last.as_ref().and_then(|c| c.captured_at);
                        if gpu.has_baseline() {
                            return Ok(SampleResult::Idle { captured_at });
                        }
                    }
                    Ok(Some((summary, captured_at))) => {
                        let changed = summary.changed;
                        let rect = summary.changed_rect;
                        self.last_tile = Some(summary);
                        self.gpu_tile_fresh = true;
                        return Ok(SampleResult::Sampled {
                            changed,
                            changed_rect: rect,
                            captured_at,
                        });
                    }
                    Err(e) if e.starts_with("gpu_tile_fallback:") => {
                        // Silent auto-fallback to Plan A (CPU) on GPU device-removed / error.
                        self.gpu_tile = None;
                        self.gpu_tile_fresh = false;
                    }
                    Err(e) => return Err(e),
                }
            } else {
                let fresh = stream.try_poll_fresh(&self.d3d, now)?;
                let captured_at = stream.last.as_ref().and_then(|c| c.captured_at);
                if !fresh && self.gate.has_baseline() {
                    return Ok(SampleResult::Idle { captured_at });
                }
            }
            let Some(cached) = stream.last.as_ref() else {
                return Ok(SampleResult::Idle { captured_at: None });
            };
            if !same_extent(m.rect, cached.image.width, cached.image.height) {
                return Ok(SampleResult::Sampled {
                    changed: true,
                    changed_rect: None,
                    captured_at: cached.captured_at,
                });
            }
            let local_x0 = (plan.region[0] - m.rect[0] as f64).floor().max(0.0) as u32;
            let local_y0 = (plan.region[1] - m.rect[1] as f64).floor().max(0.0) as u32;
            let local_x1 =
                ((plan.region[0] - m.rect[0] as f64 + plan.region[2]).ceil().max(0.0) as u32).min(cached.image.width);
            let local_y1 =
                ((plan.region[1] - m.rect[1] as f64 + plan.region[3]).ceil().max(0.0) as u32).min(cached.image.height);
            let (rw, rh) = (local_x1.saturating_sub(local_x0), local_y1.saturating_sub(local_y0));
            if rw == 0 || rh == 0 {
                return Err("capture: region outside the display".into());
            }
            let grid = FrameGate::sample_bgra_region(
                &cached.image.data,
                cached.image.width,
                cached.image.height,
                [local_x0, local_y0, rw, rh],
            );
            let rect = self.gate.diff(&grid, rw, rh);
            return Ok(SampleResult::Sampled {
                changed: rect.is_some(),
                changed_rect: rect,
                captured_at: cached.captured_at,
            });
        };

        let target = self.target.ok_or("capture: Private mode without a bound target")?;
        if probe::start_time(target.pid) != Some(target.start_time) {
            return Ok(SampleResult::Sampled {
                changed: true,
                changed_rect: None,
                captured_at: Some(now),
            });
        }
        let stream_hwnds: Vec<isize> = self.streams.keys().copied().filter(|&k| k > 0).collect();
        if stream_hwnds.is_empty() || !self.gate.has_baseline() {
            return Ok(SampleResult::Sampled {
                changed: true,
                changed_rect: None,
                captured_at: Some(now),
            });
        }
        let mut any_fresh = false;
        let mut latest_cap: Option<Instant> = None;
        for &hwnd in &stream_hwnds {
            // Fast per-HWND ownership verification (< 0.05 ms, no EnumWindows).
            let (pid, _) = probe::owner_of(probe::hwnd(hwnd));
            if pid != target.pid {
                return Ok(SampleResult::Sampled {
                    changed: true,
                    changed_rect: None,
                    captured_at: Some(now),
                });
            }
            if let Some(stream) = self.streams.get_mut(&hwnd) {
                if stream.try_poll_fresh(&self.d3d, now)? {
                    any_fresh = true;
                }
                if let Some(c) = stream.last.as_ref().and_then(|f| f.captured_at) {
                    latest_cap = Some(latest_cap.map_or(c, |prev| prev.max(c)));
                }
            }
        }
        if !any_fresh {
            return Ok(SampleResult::Idle {
                captured_at: latest_cap,
            });
        }
        // Single-window fast path: when `plan.region` fits completely inside
        // the captured window surface (exact same pixel space as `composite`),
        // sample directly with zero compositing and zero full-frame cloning!
        if let [only_hwnd] = stream_hwnds.as_slice()
            && let Some(stream) = self.streams.get(only_hwnd)
            && let (Some(cached), Some([ox, oy])) = (stream.last.as_ref(), stream.last_origin)
        {
            let rx = plan.region[0] - ox;
            let ry = plan.region[1] - oy;
            let rw = plan.region[2].round().max(1.0) as u32;
            let rh = plan.region[3].round().max(1.0) as u32;
            if rx >= 0.0
                && ry >= 0.0
                && (rx as u32).saturating_add(rw) <= cached.image.width
                && (ry as u32).saturating_add(rh) <= cached.image.height
            {
                let grid = FrameGate::sample_bgra_region(
                    &cached.image.data,
                    cached.image.width,
                    cached.image.height,
                    [rx as u32, ry as u32, rw, rh],
                );
                let rect = self.gate.diff(&grid, rw, rh);
                return Ok(SampleResult::Sampled {
                    changed: rect.is_some(),
                    changed_rect: rect,
                    captured_at: latest_cap,
                });
            }
        }
        // Multi-window target fallback: composite using live rects.
        let windows = probe::windows();
        let order = winlist::paint_order(&windows, target);
        let mut images: Vec<(Bgra, [f64; 4], [f64; 4])> = Vec::new();
        for (hwnd, rect) in order {
            let (pid, _) = probe::owner_of(probe::hwnd(hwnd));
            if pid != target.pid || probe::start_time(pid) != Some(target.start_time) {
                self.streams.remove(&hwnd);
                continue;
            }
            for k in keep {
                if let Some(part) = intersect(rect, *k)
                    && let Some(cached) = self.streams.get(&hwnd).and_then(|s| s.last.as_ref())
                {
                    images.push((cached.image.clone(), rect, part));
                }
            }
        }
        if images.is_empty() {
            return Ok(SampleResult::Idle { captured_at: None });
        }
        let layers: Vec<Layer> = images
            .iter()
            .map(|(img, rect, part)| Layer {
                image: img,
                origin: [rect[0], rect[1]],
                keep: *part,
            })
            .collect();
        let comp = frame::composite(plan.region, &layers);
        let grid = FrameGate::sample_bgra(&comp.data, comp.width, comp.height);
        let rect = self.gate.diff(&grid, comp.width, comp.height);
        Ok(SampleResult::Sampled {
            changed: rect.is_some(),
            changed_rect: rect,
            captured_at: latest_cap,
        })
    }

    fn commit_sent_frame(&mut self) {
        if let Some((grid, changed)) = self.pending_commit.take()
            && (changed || !self.gate.has_baseline())
        {
            self.gate.commit(grid);
        }
        self.sent_tiles.commit();
        self.cpu_tile.commit();
        if let Some(gpu) = self.gpu_tile.as_mut()
            && gpu.commit().is_err()
        {
            // Runtime GPU device loss during commit -> seamlessly fall back to Plan A CPU.
            self.gpu_tile = None;
        }
    }

    fn reset_sampling(&mut self) {
        self.gate.reset();
        self.pending_commit = None;
        self.cpu_tile.reset();
        if let Some(gpu) = self.gpu_tile.as_mut() {
            gpu.reset();
        }
        self.last_tile = None;
        self.gpu_tile_fresh = false;
        self.sent_tiles = SentTiles::default();
    }

    fn stop_capture(&mut self) {
        self.streams.clear();
        self.reset_sampling();
        self.last_encoded_bgra = None;
        self.roi_frames.clear();
    }

    fn supports_tile_grid(&self) -> bool {
        true
    }

    fn last_tile_diff(&self) -> Option<TileDiffSummary> {
        let mut wire = self.sent_tiles.summary()?;
        // Keep the existing local damage hint used by the planner's replan watch.
        wire.changed_rect = self.last_tile.as_ref()?.changed_rect;
        Some(wire)
    }

    fn review_stamp(&mut self, display: u32, point: Option<(i32, i32)>) -> Option<Vec<u8>> {
        let (mut stamp, (x, y)) = super::review::focus(point)?;
        let monitor = self.monitors.get(display.checked_sub(1)? as usize)?;
        let stream = self.streams.get_mut(&-(display as isize))?;
        stream.try_poll_fresh(&self.d3d, Instant::now()).ok()?;
        let image = &stream.last.as_ref()?.image;
        if !same_extent(monitor.rect, image.width, image.height) {
            return None;
        }
        let [l, t, r, b] = monitor.rect;
        if !(l..r).contains(&x) || !(t..b).contains(&y) {
            return None;
        }
        let patch = frame::crop(image, [l as f64, t as f64], [x as f64 - 32., y as f64 - 32., 64., 64.]).ok()?;
        stamp.extend(patch.data);
        Some(stamp)
    }

    fn copy_region(&mut self, seq: u32, rect: [u32; 4]) -> Result<(), String> {
        let (_, image) = self
            .roi_frames
            .iter()
            .find(|(s, _)| *s == seq)
            .ok_or("no_frame_mapping")?;
        super::clipboard::copy(image, rect)
    }

    fn record_sent_frame(&mut self, seq: u32) {
        if let Some(bgra) = self.last_encoded_bgra.clone() {
            self.roi_frames.push_back((seq, bgra));
            while self.roi_frames.len() > 16 {
                self.roi_frames.pop_front();
            }
        }
    }

    fn check_roi_mutated(&mut self, source_seq: u32, x: i32, y: i32, radius: u32) -> bool {
        let Some(source) = self
            .roi_frames
            .iter()
            .rev()
            .find(|(s, _)| *s == source_seq)
            .map(|(_, b)| Arc::clone(b))
        else {
            return false;
        };
        // Compare against the latest live frame (if a newer monitor/window frame arrived
        // or the most recently sent frame differs from source_seq).
        let latest = self.roi_frames.back().map(|(_, b)| Arc::clone(b));
        let Some(latest) = latest else {
            return false;
        };
        if Arc::ptr_eq(&source, &latest) || source.width != latest.width || source.height != latest.height {
            return false;
        }
        roi_patch_mutated(&source.data, &latest.data, source.width, source.height, x, y, radius)
    }
}

impl WinCapture {
    fn grab_checked(
        &mut self,
        display: u32,
        plan: &CapturePlan,
        timed: bool,
    ) -> Result<(Frame, FrameCaptureTime), String> {
        let (frame, mut captured_at, pending) = self.grab_planned(display, plan, Instant::now())?;
        check_display(display, &self.monitors, &monitors())?;
        if let Some(pending) = pending {
            let hwnd = pending.hwnd;
            let last = self.streams.get_mut(&hwnd).and_then(|s| s.last.as_mut());
            let mut waited = false;
            captured_at = commit_rechecked_capture(last, pending, Instant::now(), query_qpc(), |delay| {
                if !timed {
                    return None;
                }
                waited = true;
                std::thread::sleep(delay);
                let now = Instant::now();
                let (counter, freq) = query_qpc()?;
                Some((now, counter, freq))
            });
            if waited {
                if !frame.owner.is_some_and(|target| owned_by(hwnd, target)) {
                    self.streams.remove(&hwnd);
                    return Err("capture: a window changed owner".into());
                }
                check_display(display, &self.monitors, &monitors())?;
            }
        }
        Ok((frame, captured_at))
    }

    fn grab_planned(
        &mut self,
        display: u32,
        plan: &CapturePlan,
        grab_started: Instant,
    ) -> Result<(Frame, FrameCaptureTime, Option<PendingRecheck>), String> {
        let dpi = self.display_dpi(display);
        let Some(keep) = &plan.keep else {
            // Full screen: the monitor, cropped to the plan's region.
            let (img, tiles) = self.monitor_stream(display, plan.region, grab_started)?;
            return Ok((
                self.encode(img, dpi, None, Some(tiles))?,
                FrameCaptureTime::Unsupported,
                None,
            ));
        };
        // Private mode: only the bound instance's own windows, each from its
        // own capture item. Anything missing fails closed.
        let target = self.target.ok_or("capture: Private mode without a bound target")?;
        let windows = probe::windows();
        let order = winlist::paint_order(&windows, target);
        let mut wanted: Vec<(isize, [f64; 4], [f64; 4])> = Vec::new();
        for (hwnd, rect) in order {
            // The app the window belongs to (a Store app frame: the app, not the frame host).
            if !owned_by(hwnd, target) {
                return Err("capture: a window changed owner".into());
            }
            for k in keep {
                if let Some(part) = intersect(rect, *k) {
                    wanted.push((hwnd, rect, part));
                }
            }
        }
        if wanted.is_empty() {
            return Err("capture: no window of the target app on screen".into());
        }
        // Close streams of windows that are gone; the monitor streams stay.
        let live: Vec<isize> = wanted.iter().map(|(h, _, _)| *h).collect();
        self.streams.retain(|k, _| *k < 0 || live.contains(k));
        let mut images: Vec<(CachedFrame, [f64; 4], [f64; 4])> = Vec::new();
        let mut pending = None;
        for (hwnd, rect, part) in wanted {
            let (cached, frame_pending) = self.window_frame(hwnd, &live, grab_started)?;
            let cached = cached.clone();
            if let Some(stream) = self.streams.get_mut(&hwnd) {
                stream.last_origin = Some([rect[0], rect[1]]);
            }
            // Checked again after the read: a Store frame can be handed to
            // another app between the check above and the capture. Its pixels
            // are dropped, never composited.
            if !owned_by(hwnd, target) {
                self.streams.remove(&hwnd);
                continue;
            }
            if let Some(frame_pending) = frame_pending {
                pending = Some(PendingRecheck { hwnd, ..frame_pending });
            }
            images.push((cached, rect, part));
        }
        if images.is_empty() {
            return Err("capture: no window of the target app on screen".into());
        }
        let single_window_time =
            frame::single_window_capture_time(plan.windows, images.iter().map(|(f, _, _)| f.captured_at));
        let pending = (single_window_time == FrameCaptureTime::Unavailable && images.len() == 1)
            .then_some(pending)
            .flatten();
        let layers: Vec<Layer> = images
            .iter()
            .map(|(cached, rect, part)| Layer {
                image: &cached.image,
                origin: [rect[0], rect[1]],
                keep: *part,
            })
            .collect();
        let img = frame::composite(plan.region, &layers);
        Ok((self.encode(img, dpi, Some(target), None)?, single_window_time, pending))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stale_or_scaled_monitor_buffers_are_rejected_before_cropping() {
        let bounds = [-1920, -80, 0, 1000];
        assert!(same_extent(bounds, 1920, 1080));
        assert!(!same_extent(bounds, 1536, 864));
        assert!(!same_extent([0, 0, -1920, 1080], 1920, 1080));
    }

    #[test]
    fn desktop_selection_uses_capture_index_and_requires_matching_handle_and_bounds() {
        let primary = Monitor {
            handle: HMONITOR(65537usize as *mut _),
            rect: [0, 0, 1920, 1080],
        };
        let secondary = Monitor {
            handle: HMONITOR(65539usize as *mut _),
            rect: [-1280, 0, 0, 720],
        };
        let monitors = [primary, secondary];
        let key = "65539,-1280,0,0,720";
        assert_eq!(pin_display(&monitors, key).unwrap().0, 2);
        assert!(pin_display(&monitors, "65537,-1280,0,0,720").is_err());
        assert!(pin_display(&monitors, "65539,-1280,0,0,800").is_err());
        assert!(pin_display(&[primary], key).is_err());
    }

    #[test]
    fn a_frame_needs_the_same_monitor_and_bounds_after_capture() {
        let monitor = Monitor {
            handle: HMONITOR::default(),
            rect: [0, 156, 1280, 876],
        };
        let moved = Monitor {
            rect: [0, 0, 1280, 720],
            ..monitor
        };
        let replacement = Monitor {
            handle: HMONITOR(std::ptr::dangling_mut()),
            ..monitor
        };
        assert!(check_display(1, &[monitor], &[monitor]).is_ok());
        assert!(check_display(1, &[monitor], &[moved]).is_err());
        assert!(check_display(1, &[monitor], &[replacement]).is_err());
        assert!(check_display(1, &[monitor], &[]).is_err());
        assert!(check_display(2, &[moved, monitor], &[moved]).is_err());
        assert!(check_display(1, &[monitor, moved], &[monitor]).is_ok());
    }

    #[test]
    fn recheck_commits_once_only_when_cache_is_unresolved_and_qpc_reached() {
        let freq = 10_000_000i64;
        let bound = Instant::now();
        let recheck_now = bound + Duration::from_millis(10);
        let rel = 500 * freq + 37_270;
        let pending = || PendingRecheck {
            hwnd: 1,
            rel_100ns: rel,
            fetch: (bound, rel - 37_270, freq),
            upper_bound: bound,
        };

        let mut cached = CachedFrame::new(Bgra::black(1, 1), None, None);
        for qpc in [Some((rel - 1, freq)), None] {
            assert_eq!(
                commit_rechecked_capture(Some(&mut cached), pending(), recheck_now, qpc, |_| None),
                FrameCaptureTime::Unavailable
            );
            assert_eq!(cached.captured_at, None);
        }
        assert_eq!(
            commit_rechecked_capture(None, pending(), recheck_now, Some((rel, freq)), |_| panic!()),
            FrameCaptureTime::Unavailable
        );

        let mut late = CachedFrame::new(Bgra::black(1, 1), None, None);
        assert_eq!(
            commit_rechecked_capture(
                Some(&mut late),
                pending(),
                recheck_now,
                Some((rel - 8_000, freq)),
                |wait| {
                    assert_eq!(wait, Duration::from_micros(800));
                    Some((recheck_now + wait, rel, freq))
                }
            ),
            FrameCaptureTime::Known(bound)
        );
        assert_eq!(late.captured_at, Some(bound));

        assert_eq!(
            commit_rechecked_capture(
                Some(&mut cached),
                pending(),
                recheck_now,
                Some((rel, freq)),
                |_| panic!()
            ),
            FrameCaptureTime::Known(bound)
        );
        assert_eq!(cached.captured_at, Some(bound));
        assert_eq!(
            commit_rechecked_capture(
                Some(&mut cached),
                PendingRecheck {
                    upper_bound: recheck_now,
                    ..pending()
                },
                recheck_now,
                Some((rel, freq)),
                |_| panic!(),
            ),
            FrameCaptureTime::Unavailable
        );
        assert_eq!(cached.captured_at, Some(bound));
    }
}

#[cfg(test)]
mod frame_pool_tests {
    use super::drain_frames;
    use windows::Win32::Foundation::RO_E_CLOSED;
    use windows::Win32::Graphics::Dxgi::DXGI_ERROR_DEVICE_REMOVED;
    use windows::core::Error;

    #[test]
    fn empty_pool_keeps_only_the_newest_queued_frame() {
        let mut frames = [1, 2].into_iter();
        let mut closed = Vec::new();
        let mut next = || frames.next().ok_or_else(Error::empty);
        assert_eq!(drain_frames(&mut next, |f| closed.push(f)).unwrap(), Some(2));
        assert_eq!(drain_frames(next, |f| closed.push(f)).unwrap(), None);
        assert_eq!(closed, [1]);
    }

    #[test]
    fn closed_pool_is_an_error_even_without_a_queued_frame() {
        let result = drain_frames::<u8>(|| Err(Error::from_hresult(RO_E_CLOSED)), |_| unreachable!());
        assert_eq!(result.unwrap_err().code(), RO_E_CLOSED);
    }

    #[test]
    fn device_loss_discards_queued_frames() {
        let mut frames = [Ok(1), Ok(2), Err(Error::from_hresult(DXGI_ERROR_DEVICE_REMOVED))].into_iter();
        let mut closed = Vec::new();
        let result = drain_frames(|| frames.next().unwrap(), |f| closed.push(f));
        assert_eq!(result.unwrap_err().code(), DXGI_ERROR_DEVICE_REMOVED);
        assert_eq!(closed, [1, 2]);
    }
}
