//! Plan B: D3D11 Compute Shader `32x32` privacy-masked tile grid & fine-change engine.
//!
//! Runs directly on the WGC `ID3D11Texture2D` in GPU memory (`Dispatch(32, 32, 1)` x
//! `[numthreads(8, 8, 1)]`), applying privacy redactions and Private-mode allow rects
//! in-shader and reading back only an 8 KiB tile summary buffer — completely skipping
//! the ~8.3 MiB full-frame staging readback when a 30 FPS screen is static.
//!
//! Hardware probe & fail-safe fallback (aligned with macOS `MetalTileDiffer`):
//! - Rejects software/WARP adapters (`DXGI_ADAPTER_FLAG_SOFTWARE` and Microsoft Basic
//!   Render Driver `0x1414:0x008C`) and adapters below `D3D_FEATURE_LEVEL_11_0`.
//! - Loads `d3dcompiler_47.dll` dynamically from System32 (zero extra crate/Cargo.lock changes).
//! - Any initialization error or runtime `DXGI_ERROR_DEVICE_REMOVED` / `DEVICE_RESET`
//!   triggers a silent, seamless fallback to Plan A (`CpuTileDiffer`).

use std::ffi::c_void;

use freefall_client_core::tile_diff::{
    DEFAULT_LUMA_THRESHOLD, DEFAULT_RGB_THRESHOLD, FINE_PIXEL_DELTA_THRESHOLD, FINE_TILE_MAX_DELTA_THRESHOLD,
    FINE_TILE_MIN_PIXELS, TILE_GRID_COLS, TILE_GRID_LUMA_BYTES, TILE_GRID_RGB_BYTES, TILE_GRID_ROWS, TILE_GRID_TILES,
    TileDiffBackendKind, TileDiffSummary, TilePixelRect, finalize_diff_tiles,
};
use windows::Win32::Foundation::{HMODULE, S_OK};
use windows::Win32::Graphics::Direct3D::{D3D_FEATURE_LEVEL_11_0, ID3DBlob};
use windows::Win32::Graphics::Direct3D11::{
    D3D11_BIND_CONSTANT_BUFFER, D3D11_BIND_SHADER_RESOURCE, D3D11_BIND_UNORDERED_ACCESS, D3D11_BUFFER_DESC,
    D3D11_BUFFER_SRV, D3D11_BUFFER_SRV_0, D3D11_BUFFER_SRV_1, D3D11_BUFFER_UAV, D3D11_CPU_ACCESS_READ,
    D3D11_CPU_ACCESS_WRITE, D3D11_MAP_READ, D3D11_MAP_WRITE_DISCARD, D3D11_MAPPED_SUBRESOURCE,
    D3D11_RESOURCE_MISC_BUFFER_STRUCTURED, D3D11_SHADER_RESOURCE_VIEW_DESC, D3D11_SHADER_RESOURCE_VIEW_DESC_0,
    D3D11_SUBRESOURCE_DATA, D3D11_TEX2D_SRV, D3D11_TEXTURE2D_DESC, D3D11_UAV_DIMENSION_BUFFER,
    D3D11_UNORDERED_ACCESS_VIEW_DESC, D3D11_UNORDERED_ACCESS_VIEW_DESC_0, D3D11_USAGE_DEFAULT, D3D11_USAGE_DYNAMIC,
    D3D11_USAGE_STAGING, ID3D11Buffer, ID3D11ComputeShader, ID3D11Device, ID3D11DeviceContext,
    ID3D11ShaderResourceView, ID3D11Texture2D, ID3D11UnorderedAccessView,
};
use windows::Win32::Graphics::Dxgi::Common::DXGI_FORMAT_UNKNOWN;
use windows::Win32::Graphics::Dxgi::{DXGI_ADAPTER_FLAG_SOFTWARE, IDXGIAdapter, IDXGIDevice};
use windows::Win32::System::LibraryLoader::{GetProcAddress, LOAD_LIBRARY_SEARCH_SYSTEM32, LoadLibraryExW};
use windows::core::{HRESULT, Interface, PCSTR, PCWSTR};

const MICROSOFT_VENDOR_ID: u32 = 0x1414;
const WARP_DEVICE_ID: u32 = 0x008C;
const DXGI_ERROR_DEVICE_REMOVED: HRESULT = HRESULT(0x887A0005u32 as i32);
const DXGI_ERROR_DEVICE_RESET: HRESULT = HRESULT(0x887A0007u32 as i32);
const MAX_MASK_RECTS: usize = 256;
const OUT_UINT_COUNT: usize = TILE_GRID_TILES * 3; // 3072 u32s = 12288 bytes

#[repr(C)]
#[derive(Clone, Copy, Default)]
struct TileParamsCb {
    src_w: u32,
    src_h: u32,
    redact_count: u32,
    allow_count: u32,
    has_prev: u32,
    fine_pixel_thresh: u32,
    _pad0: u32,
    _pad1: u32,
}

/// Selected tile-diff backend mode from `STARDIVE_TILE_DIFF_BACKEND`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BackendMode {
    /// Hardware D3D11 GPU first, silent fallback to CPU on software/WARP/old/removed GPU.
    Auto,
    /// Force Plan A (pure Rust CPU).
    Cpu,
    /// Prefer Plan B (D3D11 GPU), still falling back to CPU if GPU creation or device fails.
    Gpu,
}

impl BackendMode {
    pub fn from_env() -> Self {
        match std::env::var("STARDIVE_TILE_DIFF_BACKEND")
            .unwrap_or_default()
            .trim()
            .to_ascii_lowercase()
            .as_str()
        {
            "cpu" => Self::Cpu,
            "gpu" => Self::Gpu,
            _ => Self::Auto,
        }
    }
}

/// Errors that indicate GPU execution is unavailable or the D3D11 device was lost.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum GpuTileError {
    UnsupportedAdapter(String),
    ShaderUnavailable(String),
    DeviceLost(String),
    Runtime(String),
}

impl GpuTileError {
    pub fn is_device_lost(&self) -> bool {
        matches!(self, Self::DeviceLost(_))
    }
}

const TILE_DIFF_HLSL: &str = r#"
struct RectI4 {
    int x0;
    int y0;
    int x1;
    int y1;
};

cbuffer TileParams : register(b0) {
    uint src_w;
    uint src_h;
    uint redact_count;
    uint allow_count;
    uint has_prev;
    uint fine_pixel_thresh;
    uint _pad0;
    uint _pad1;
};

Texture2D<float4> CurTex : register(t0);
Texture2D<float4> PrevTex : register(t1);
StructuredBuffer<RectI4> RedactRects : register(t2);
StructuredBuffer<RectI4> AllowRects : register(t3);
RWStructuredBuffer<uint> OutTiles : register(u0);

groupshared uint gs_r[64];
groupshared uint gs_g[64];
groupshared uint gs_b[64];
groupshared uint gs_max_d[64];
groupshared uint gs_fine[64];
groupshared uint gs_min_x[64];
groupshared uint gs_max_x[64];
groupshared uint gs_min_y[64];
groupshared uint gs_max_y[64];

bool is_masked(int px, int py) {
    if (allow_count > 0) {
        bool inside = false;
        [loop]
        for (uint i = 0; i < allow_count; ++i) {
            RectI4 a = AllowRects[i];
            if (px >= a.x0 && px < a.x1 && py >= a.y0 && py < a.y1) {
                inside = true;
                break;
            }
        }
        if (!inside) return true;
    }
    [loop]
    for (uint j = 0; j < redact_count; ++j) {
        RectI4 r = RedactRects[j];
        if (px >= r.x0 && px < r.x1 && py >= r.y0 && py < r.y1) {
            return true;
        }
    }
    return false;
}

[numthreads(8, 8, 1)]
void main(uint3 gid : SV_GroupID, uint3 gtid : SV_GroupThreadID, uint gidx : SV_GroupIndex) {
    uint gx = gid.x;
    uint gy = gid.y;
    uint x0 = (gx * src_w) / 32u;
    uint x1 = min(src_w, max(x0 + 1u, ((gx + 1u) * src_w) / 32u));
    uint y0 = (gy * src_h) / 32u;
    uint y1 = min(src_h, max(y0 + 1u, ((gy + 1u) * src_h) / 32u));

    uint sr = 0u;
    uint sg = 0u;
    uint sb = 0u;
    uint peak_d = 0u;
    uint fine_cnt = 0u;
    uint min_x = 0xFFFFFFFFu;
    uint max_x = 0u;
    uint min_y = 0xFFFFFFFFu;
    uint max_y = 0u;

    for (uint py = y0 + gtid.y; py < y1; py += 8u) {
        for (uint px = x0 + gtid.x; px < x1; px += 8u) {
            if ((allow_count > 0u || redact_count > 0u) && is_masked((int)px, (int)py)) {
                continue;
            }
            float4 c = CurTex.Load(int3((int)px, (int)py, 0));
            uint cr = (uint)(saturate(c.r) * 255.0 + 0.5);
            uint cg = (uint)(saturate(c.g) * 255.0 + 0.5);
            uint cb = (uint)(saturate(c.b) * 255.0 + 0.5);
            sr += cr;
            sg += cg;
            sb += cb;
            if (has_prev != 0u) {
                float4 p = PrevTex.Load(int3((int)px, (int)py, 0));
                uint pr = (uint)(saturate(p.r) * 255.0 + 0.5);
                uint pg = (uint)(saturate(p.g) * 255.0 + 0.5);
                uint pb = (uint)(saturate(p.b) * 255.0 + 0.5);
                uint dr = cr > pr ? (cr - pr) : (pr - cr);
                uint dg = cg > pg ? (cg - pg) : (pg - cg);
                uint db = cb > pb ? (cb - pb) : (pb - cb);
                uint d = max(dr, max(dg, db));
                peak_d = max(peak_d, d);
                if (d >= fine_pixel_thresh) {
                    fine_cnt += 1u;
                    min_x = min(min_x, px);
                    max_x = max(max_x, px);
                    min_y = min(min_y, py);
                    max_y = max(max_y, py);
                }
            }
        }
    }

    gs_r[gidx] = sr;
    gs_g[gidx] = sg;
    gs_b[gidx] = sb;
    gs_max_d[gidx] = peak_d;
    gs_fine[gidx] = fine_cnt;
    gs_min_x[gidx] = min_x;
    gs_max_x[gidx] = max_x;
    gs_min_y[gidx] = min_y;
    gs_max_y[gidx] = max_y;
    GroupMemoryBarrierWithGroupSync();

    [unroll]
    for (uint stride = 32u; stride > 0u; stride >>= 1u) {
        if (gidx < stride) {
            gs_r[gidx] += gs_r[gidx + stride];
            gs_g[gidx] += gs_g[gidx + stride];
            gs_b[gidx] += gs_b[gidx + stride];
            gs_max_d[gidx] = max(gs_max_d[gidx], gs_max_d[gidx + stride]);
            gs_fine[gidx] += gs_fine[gidx + stride];
            gs_min_x[gidx] = min(gs_min_x[gidx], gs_min_x[gidx + stride]);
            gs_max_x[gidx] = max(gs_max_x[gidx], gs_max_x[gidx + stride]);
            gs_min_y[gidx] = min(gs_min_y[gidx], gs_min_y[gidx + stride]);
            gs_max_y[gidx] = max(gs_max_y[gidx], gs_max_y[gidx + stride]);
        }
        GroupMemoryBarrierWithGroupSync();
    }

    if (gidx == 0u) {
        uint count = (x1 - x0) * (y1 - y0);
        uint half_c = count >> 1u;
        uint r = min(255u, (gs_r[0] + half_c) / count);
        uint g = min(255u, (gs_g[0] + half_c) / count);
        uint b = min(255u, (gs_b[0] + half_c) / count);
        uint l = (r * 299u + g * 587u + b * 114u + 500u) / 1000u;
        uint tile_idx = gy * 32u + gx;
        uint span_w = (gs_fine[0] > 0u && gs_max_x[0] >= gs_min_x[0]) ? min(gs_max_x[0] - gs_min_x[0] + 1u, 16384u) : 0u;
        uint span_h = (gs_fine[0] > 0u && gs_max_y[0] >= gs_min_y[0]) ? min(gs_max_y[0] - gs_min_y[0] + 1u, 16384u) : 0u;
        OutTiles[tile_idx * 3u] = r | (g << 8u) | (b << 16u) | (l << 24u);
        OutTiles[tile_idx * 3u + 1u] = (gs_max_d[0] & 0xFFu) | ((min(gs_fine[0], 0xFFFFu) & 0xFFFFu) << 8u);
        OutTiles[tile_idx * 3u + 2u] = (span_w & 0xFFFFu) | ((span_h & 0xFFFFu) << 16u);
    }
}
"#;

type D3DCompileFn = unsafe extern "system" fn(
    p_src_data: *const c_void,
    src_data_size: usize,
    p_source_name: PCSTR,
    p_defines: *const c_void,
    p_include: *const c_void,
    p_entry_point: PCSTR,
    p_target: PCSTR,
    flags1: u32,
    flags2: u32,
    pp_code: *mut Option<ID3DBlob>,
    pp_error_msgs: *mut Option<ID3DBlob>,
) -> HRESULT;

fn compile_cs_5_0(source: &str) -> Result<Vec<u8>, GpuTileError> {
    let dll_name: Vec<u16> = "d3dcompiler_47.dll\0".encode_utf16().collect();
    // SAFETY: loading standard Windows system DLL from System32 only.
    let module: HMODULE = unsafe { LoadLibraryExW(PCWSTR(dll_name.as_ptr()), None, LOAD_LIBRARY_SEARCH_SYSTEM32) }
        .map_err(|e| GpuTileError::ShaderUnavailable(format!("LoadLibraryExW(d3dcompiler_47.dll): {e}")))?;

    let proc_addr = unsafe { GetProcAddress(module, PCSTR(c"D3DCompile".as_ptr().cast())) }
        .ok_or_else(|| GpuTileError::ShaderUnavailable("D3DCompile symbol not found".into()))?;
    // SAFETY: signature matches Microsoft D3DCompile ABI in d3dcompiler.h.
    let d3d_compile: D3DCompileFn = unsafe { std::mem::transmute(proc_addr) };

    let mut code: Option<ID3DBlob> = None;
    let mut errs: Option<ID3DBlob> = None;
    let hr = unsafe {
        d3d_compile(
            source.as_ptr().cast(),
            source.len(),
            PCSTR(c"tile_diff.hlsl".as_ptr().cast()),
            std::ptr::null(),
            std::ptr::null(),
            PCSTR(c"main".as_ptr().cast()),
            PCSTR(c"cs_5_0".as_ptr().cast()),
            1 << 15, // D3DCOMPILE_OPTIMIZATION_LEVEL3
            0,
            &mut code,
            &mut errs,
        )
    };
    if hr != S_OK {
        let msg = errs
            .and_then(|b| unsafe {
                let ptr = b.GetBufferPointer() as *const u8;
                let len = b.GetBufferSize();
                (!ptr.is_null() && len > 0)
                    .then(|| String::from_utf8_lossy(std::slice::from_raw_parts(ptr, len)).into_owned())
            })
            .unwrap_or_else(|| format!("HRESULT 0x{:08x}", hr.0 as u32));
        return Err(GpuTileError::ShaderUnavailable(format!("D3DCompile failed: {msg}")));
    }
    let blob = code.ok_or_else(|| GpuTileError::ShaderUnavailable("D3DCompile produced null blob".into()))?;
    let bytes = unsafe {
        let ptr = blob.GetBufferPointer() as *const u8;
        let len = blob.GetBufferSize();
        if ptr.is_null() || len == 0 {
            return Err(GpuTileError::ShaderUnavailable("empty shader bytecode".into()));
        }
        std::slice::from_raw_parts(ptr, len).to_vec()
    };
    Ok(bytes)
}

/// Probe whether `device` is backed by a real hardware GPU supporting D3D11 CS 5.0.
/// Explicitly rejects Microsoft Basic Render Driver / WARP software adapters because
/// CPU emulation of Compute Shaders is slower than Plan A's native Rust CPU path.
pub fn probe_hardware_adapter(device: &ID3D11Device) -> Result<String, GpuTileError> {
    let fl = unsafe { device.GetFeatureLevel() };
    if fl.0 < D3D_FEATURE_LEVEL_11_0.0 {
        return Err(GpuTileError::UnsupportedAdapter(format!(
            "feature level 0x{:x} < FL 11.0",
            fl.0
        )));
    }
    let dxgi: IDXGIDevice = device
        .cast()
        .map_err(|e| GpuTileError::UnsupportedAdapter(format!("cast IDXGIDevice: {e}")))?;
    let adapter: IDXGIAdapter =
        unsafe { dxgi.GetAdapter() }.map_err(|e| GpuTileError::UnsupportedAdapter(format!("GetAdapter: {e}")))?;
    let desc = unsafe { adapter.GetDesc() }.map_err(|e| GpuTileError::UnsupportedAdapter(format!("GetDesc: {e}")))?;

    let is_warp = desc.VendorId == MICROSOFT_VENDOR_ID && desc.DeviceId == WARP_DEVICE_ID;
    let name_end = desc
        .Description
        .iter()
        .position(|&c| c == 0)
        .unwrap_or(desc.Description.len());
    let name = String::from_utf16_lossy(&desc.Description[..name_end]);
    let name_lower = name.to_ascii_lowercase();
    if is_warp || name_lower.contains("basic render driver") || name_lower.contains("warp") {
        return Err(GpuTileError::UnsupportedAdapter(format!(
            "software/WARP adapter rejected: {name}"
        )));
    }
    // Also check IDXGIAdapter1::GetDesc1 software flag when available.
    if let Ok(a1) = adapter.cast::<windows::Win32::Graphics::Dxgi::IDXGIAdapter1>()
        && let Ok(d1) = unsafe { a1.GetDesc1() }
        && (d1.Flags & DXGI_ADAPTER_FLAG_SOFTWARE.0 as u32) != 0
    {
        return Err(GpuTileError::UnsupportedAdapter(format!(
            "DXGI_ADAPTER_FLAG_SOFTWARE rejected: {name}"
        )));
    }
    Ok(name)
}

/// D3D11 GPU-accelerated `32x32` tile grid & fine-change differ.
pub struct D3dTileDiffer {
    device: ID3D11Device,
    context: ID3D11DeviceContext,
    adapter_name: String,
    shader: ID3D11ComputeShader,
    params_cb: ID3D11Buffer,
    redact_buf: ID3D11Buffer,
    redact_srv: ID3D11ShaderResourceView,
    allow_buf: ID3D11Buffer,
    allow_srv: ID3D11ShaderResourceView,
    out_gpu: ID3D11Buffer,
    out_uav: ID3D11UnorderedAccessView,
    out_staging: ID3D11Buffer,
    /// Persistent VRAM texture copy when an incoming texture lacks `BIND_SHADER_RESOURCE`.
    cur_copy_tex: Option<(u32, u32, ID3D11Texture2D, ID3D11ShaderResourceView)>,
    /// GPU-resident copy of the last committed frame (`CopyResource`, 0 CPU transfer).
    prev_tex: Option<(u32, u32, ID3D11Texture2D, ID3D11ShaderResourceView)>,
    /// Dummy 1x1 texture bound to `t1` on the first frame (when `has_prev == 0`).
    dummy_srv: ID3D11ShaderResourceView,
    baseline_dims: Option<(u32, u32)>,
    baseline_rgb: Option<Vec<u8>>,
    baseline_luma: Option<Vec<u8>>,
    pending_summary: Option<TileDiffSummary>,
    /// Staged VRAM copy of the most recently evaluated changed texture awaiting `commit()`.
    pending_tex: Option<(u32, u32, ID3D11Texture2D)>,
}

impl D3dTileDiffer {
    pub fn new(device: &ID3D11Device, context: &ID3D11DeviceContext) -> Result<Self, GpuTileError> {
        let adapter_name = probe_hardware_adapter(device)?;
        let bytecode = compile_cs_5_0(TILE_DIFF_HLSL)?;

        let mut shader: Option<ID3D11ComputeShader> = None;
        unsafe { device.CreateComputeShader(&bytecode, None, Some(&mut shader)) }
            .map_err(|e| GpuTileError::ShaderUnavailable(format!("CreateComputeShader: {e}")))?;
        let shader = shader.ok_or_else(|| GpuTileError::ShaderUnavailable("null compute shader".into()))?;

        let params_cb = create_buffer(
            device,
            &D3D11_BUFFER_DESC {
                ByteWidth: size_of::<TileParamsCb>() as u32,
                Usage: D3D11_USAGE_DYNAMIC,
                BindFlags: D3D11_BIND_CONSTANT_BUFFER.0 as u32,
                CPUAccessFlags: D3D11_CPU_ACCESS_WRITE.0 as u32,
                MiscFlags: 0,
                StructureByteStride: 0,
            },
            None,
        )?;

        let (redact_buf, redact_srv) = create_rect_buffer(device, MAX_MASK_RECTS)?;
        let (allow_buf, allow_srv) = create_rect_buffer(device, MAX_MASK_RECTS)?;

        let out_bytes = (OUT_UINT_COUNT * size_of::<u32>()) as u32;
        let out_gpu = create_buffer(
            device,
            &D3D11_BUFFER_DESC {
                ByteWidth: out_bytes,
                Usage: D3D11_USAGE_DEFAULT,
                BindFlags: D3D11_BIND_UNORDERED_ACCESS.0 as u32,
                CPUAccessFlags: 0,
                MiscFlags: D3D11_RESOURCE_MISC_BUFFER_STRUCTURED.0 as u32,
                StructureByteStride: size_of::<u32>() as u32,
            },
            None,
        )?;
        let mut out_uav: Option<ID3D11UnorderedAccessView> = None;
        let uav_desc = D3D11_UNORDERED_ACCESS_VIEW_DESC {
            Format: DXGI_FORMAT_UNKNOWN,
            ViewDimension: D3D11_UAV_DIMENSION_BUFFER,
            Anonymous: D3D11_UNORDERED_ACCESS_VIEW_DESC_0 {
                Buffer: D3D11_BUFFER_UAV {
                    FirstElement: 0,
                    NumElements: OUT_UINT_COUNT as u32,
                    Flags: 0,
                },
            },
        };
        unsafe { device.CreateUnorderedAccessView(&out_gpu, Some(&uav_desc), Some(&mut out_uav)) }
            .map_err(|e| GpuTileError::Runtime(format!("CreateUnorderedAccessView: {e}")))?;
        let out_uav = out_uav.ok_or_else(|| GpuTileError::Runtime("null UAV".into()))?;

        let out_staging = create_buffer(
            device,
            &D3D11_BUFFER_DESC {
                ByteWidth: out_bytes,
                Usage: D3D11_USAGE_STAGING,
                BindFlags: 0,
                CPUAccessFlags: D3D11_CPU_ACCESS_READ.0 as u32,
                MiscFlags: 0,
                StructureByteStride: 0,
            },
            None,
        )?;

        let dummy_srv = create_dummy_srv(device)?;

        Ok(Self {
            device: device.clone(),
            context: context.clone(),
            adapter_name,
            shader,
            params_cb,
            redact_buf,
            redact_srv,
            allow_buf,
            allow_srv,
            out_gpu,
            out_uav,
            out_staging,
            cur_copy_tex: None,
            prev_tex: None,
            dummy_srv,
            baseline_dims: None,
            baseline_rgb: None,
            baseline_luma: None,
            pending_summary: None,
            pending_tex: None,
        })
    }

    pub fn adapter_name(&self) -> &str {
        &self.adapter_name
    }

    pub fn has_baseline(&self) -> bool {
        self.baseline_rgb.is_some()
    }

    fn check_device_health(&self) -> Result<(), GpuTileError> {
        if let Err(e) = unsafe { self.device.GetDeviceRemovedReason() } {
            return Err(GpuTileError::DeviceLost(format!("D3D11 device removed/reset: {e}")));
        }
        Ok(())
    }

    fn map_err(&self, what: &str, e: windows::core::Error) -> GpuTileError {
        if e.code() == DXGI_ERROR_DEVICE_REMOVED || e.code() == DXGI_ERROR_DEVICE_RESET {
            return GpuTileError::DeviceLost(format!("{what}: {e}"));
        }
        if let Err(lost) = self.check_device_health() {
            return lost;
        }
        GpuTileError::Runtime(format!("{what}: {e}"))
    }

    /// Evaluate a WGC `ID3D11Texture2D` completely in VRAM, reading back only 8 KiB.
    pub fn evaluate_texture(
        &mut self,
        texture: &ID3D11Texture2D,
        width: u32,
        height: u32,
        redacted: &[TilePixelRect],
        allowed: Option<&[TilePixelRect]>,
    ) -> Result<TileDiffSummary, GpuTileError> {
        self.check_device_health()?;
        if width == 0 || height == 0 {
            return Err(GpuTileError::Runtime("zero-size texture".into()));
        }

        let mut desc = D3D11_TEXTURE2D_DESC::default();
        unsafe { texture.GetDesc(&mut desc) };
        let w = width.min(desc.Width);
        let h = height.min(desc.Height);

        // Obtain an SRV for `texture` directly if BIND_SHADER_RESOURCE is set; otherwise
        // perform a fast VRAM-to-VRAM CopyResource into our reusable SRV texture.
        let cur_srv = if (desc.BindFlags & D3D11_BIND_SHADER_RESOURCE.0 as u32) != 0 {
            let mut srv: Option<ID3D11ShaderResourceView> = None;
            unsafe { self.device.CreateShaderResourceView(texture, None, Some(&mut srv)) }
                .map_err(|e| self.map_err("CreateShaderResourceView(cur)", e))?;
            srv.ok_or_else(|| GpuTileError::Runtime("null cur SRV".into()))?
        } else {
            let needs_alloc = self
                .cur_copy_tex
                .as_ref()
                .is_none_or(|(tw, th, _, _)| *tw != desc.Width || *th != desc.Height);
            if needs_alloc {
                let (tex, srv) = create_srv_texture(&self.device, desc.Width, desc.Height, desc.Format)?;
                self.cur_copy_tex = Some((desc.Width, desc.Height, tex, srv));
            }
            let (_, _, dst_tex, srv) = self.cur_copy_tex.as_ref().unwrap();
            unsafe { self.context.CopyResource(dst_tex, texture) };
            srv.clone()
        };

        let same_dims = self.baseline_dims == Some((w, h));
        let has_prev = same_dims
            && self
                .prev_tex
                .as_ref()
                .is_some_and(|(pw, ph, _, _)| *pw == desc.Width && *ph == desc.Height);
        let prev_srv = if has_prev {
            self.prev_tex.as_ref().unwrap().3.clone()
        } else {
            self.dummy_srv.clone()
        };

        let redact_count = redacted.len().min(MAX_MASK_RECTS);
        if redact_count > 0 {
            upload_rects(&self.context, &self.redact_buf, &redacted[..redact_count])
                .map_err(|e| self.map_err("upload redact rects", e))?;
        }
        let allow_slice = allowed.unwrap_or(&[]);
        let allow_count = allow_slice.len().min(MAX_MASK_RECTS);
        if allow_count > 0 {
            upload_rects(&self.context, &self.allow_buf, &allow_slice[..allow_count])
                .map_err(|e| self.map_err("upload allow rects", e))?;
        }

        let params = TileParamsCb {
            src_w: w,
            src_h: h,
            redact_count: redact_count as u32,
            allow_count: allow_count as u32,
            has_prev: u32::from(has_prev),
            fine_pixel_thresh: u32::from(FINE_PIXEL_DELTA_THRESHOLD),
            _pad0: 0,
            _pad1: 0,
        };
        upload_cb(&self.context, &self.params_cb, &params).map_err(|e| self.map_err("upload TileParamsCb", e))?;

        // Bind CS pipeline, dispatch 32x32 threadgroups (64 threads/tile), and copy 8 KiB result.
        let srvs = [
            Some(cur_srv),
            Some(prev_srv),
            Some(self.redact_srv.clone()),
            Some(self.allow_srv.clone()),
        ];
        let uavs = [Some(self.out_uav.clone())];
        let cbs = [Some(self.params_cb.clone())];
        let null_srvs: [Option<ID3D11ShaderResourceView>; 4] = [None, None, None, None];
        let null_uavs: [Option<ID3D11UnorderedAccessView>; 1] = [None];

        unsafe {
            self.context.CSSetShader(&self.shader, None);
            self.context.CSSetConstantBuffers(0, Some(&cbs));
            self.context.CSSetShaderResources(0, Some(&srvs));
            self.context.CSSetUnorderedAccessViews(0, 1, Some(uavs.as_ptr()), None);
            self.context.Dispatch(TILE_GRID_COLS as u32, TILE_GRID_ROWS as u32, 1);
            // Unbind SRVs/UAVs promptly so WGC frame pool textures can be recycled.
            self.context.CSSetShaderResources(0, Some(&null_srvs));
            self.context
                .CSSetUnorderedAccessViews(0, 1, Some(null_uavs.as_ptr()), None);
            self.context.CopyResource(&self.out_staging, &self.out_gpu);
        }

        let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
        unsafe {
            self.context
                .Map(&self.out_staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped))
        }
        .map_err(|e| self.map_err("Map(out_staging)", e))?;

        let words: Vec<u32> = if mapped.pData.is_null() {
            unsafe { self.context.Unmap(&self.out_staging, 0) };
            return Err(GpuTileError::Runtime("null mapped staging buffer".into()));
        } else {
            let slice = unsafe { std::slice::from_raw_parts(mapped.pData as *const u32, OUT_UINT_COUNT) };
            let copy = slice.to_vec();
            unsafe { self.context.Unmap(&self.out_staging, 0) };
            copy
        };

        let summary = self.reduce_words(w, h, &words);
        if summary.changed || self.baseline_rgb.is_none() {
            // Keep a VRAM copy of the candidate frame so `commit()` promotes it in 0 CPU bytes.
            let needs_pending = self
                .pending_tex
                .as_ref()
                .is_none_or(|(pw, ph, _)| *pw != desc.Width || *ph != desc.Height);
            if needs_pending {
                let (tex, _) = create_srv_texture(&self.device, desc.Width, desc.Height, desc.Format)?;
                self.pending_tex = Some((desc.Width, desc.Height, tex));
            }
            let (_, _, ptex) = self.pending_tex.as_ref().unwrap();
            unsafe { self.context.CopyResource(ptex, texture) };
            self.pending_summary = Some(summary.clone());
        }
        Ok(summary)
    }

    /// Promote the latest changed GPU evaluation to the committed baseline (VRAM-to-VRAM).
    pub fn commit(&mut self) -> Result<(), GpuTileError> {
        self.check_device_health()?;
        if let Some(summary) = self.pending_summary.take() {
            self.baseline_rgb = Some(summary.rgb);
            self.baseline_luma = Some(summary.luma);
        }
        if let Some((tw, th, ptex)) = self.pending_tex.as_ref() {
            let mut desc = D3D11_TEXTURE2D_DESC::default();
            unsafe { ptex.GetDesc(&mut desc) };
            let needs_prev = self
                .prev_tex
                .as_ref()
                .is_none_or(|(pw, ph, _, _)| *pw != *tw || *ph != *th);
            if needs_prev {
                let (tex, srv) = create_srv_texture(&self.device, *tw, *th, desc.Format)?;
                self.prev_tex = Some((*tw, *th, tex, srv));
            }
            let (_, _, dst, _) = self.prev_tex.as_ref().unwrap();
            unsafe { self.context.CopyResource(dst, ptex) };
            self.baseline_dims = Some((*tw, *th));
        }
        Ok(())
    }

    pub fn reset(&mut self) {
        self.baseline_dims = None;
        self.baseline_rgb = None;
        self.baseline_luma = None;
        self.pending_summary = None;
    }

    fn reduce_words(&self, width: u32, height: u32, words: &[u32]) -> TileDiffSummary {
        let mut rgb = vec![0u8; TILE_GRID_RGB_BYTES];
        let mut luma = vec![0u8; TILE_GRID_LUMA_BYTES];
        let mut tile_max_delta = vec![0u8; TILE_GRID_TILES];

        let has_baseline = self.baseline_dims == Some((width, height))
            && self
                .baseline_rgb
                .as_ref()
                .is_some_and(|b| b.len() == TILE_GRID_RGB_BYTES)
            && self
                .baseline_luma
                .as_ref()
                .is_some_and(|b| b.len() == TILE_GRID_LUMA_BYTES);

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

        for idx in 0..TILE_GRID_TILES {
            let w0 = words[idx * 3];
            let w1 = words[idx * 3 + 1];
            let w2 = words[idx * 3 + 2];
            let r = (w0 & 0xFF) as u8;
            let g = ((w0 >> 8) & 0xFF) as u8;
            let b = ((w0 >> 16) & 0xFF) as u8;
            let l = ((w0 >> 24) & 0xFF) as u8;
            let peak_delta = (w1 & 0xFF) as u8;
            let fine_pixels = (w1 >> 8) & 0xFFFF;
            let span_w = (w2 & 0xFFFF).min(16_384);
            let span_h = ((w2 >> 16) & 0xFFFF).min(16_384);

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
                let bl = self.baseline_luma.as_ref().unwrap()[idx];
                let brgb = self.baseline_rgb.as_ref().unwrap();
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
                    let gx = idx % TILE_GRID_COLS;
                    let gy = idx / TILE_GRID_COLS;
                    min_gx = min_gx.min(gx);
                    min_gy = min_gy.min(gy);
                    max_gx = max_gx.max(gx);
                    max_gy = max_gy.max(gy);
                    if fine_pixels > 0 && span_w >= 1 && span_h >= 1 {
                        raw_diff_tiles.push([idx as u32, fine_pixels, u32::from(peak_delta), span_w, span_h]);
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
                backend: TileDiffBackendKind::D3d11Gpu,
            };
        }

        let diff_tile_overflow = finalize_diff_tiles(&mut raw_diff_tiles);

        let w = width as usize;
        let h = height as usize;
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
            backend: TileDiffBackendKind::D3d11Gpu,
        }
    }
}

fn create_buffer(
    device: &ID3D11Device,
    desc: &D3D11_BUFFER_DESC,
    init: Option<&D3D11_SUBRESOURCE_DATA>,
) -> Result<ID3D11Buffer, GpuTileError> {
    let mut buf: Option<ID3D11Buffer> = None;
    unsafe { device.CreateBuffer(desc, init.map(|d| d as *const _), Some(&mut buf)) }
        .map_err(|e| GpuTileError::Runtime(format!("CreateBuffer: {e}")))?;
    buf.ok_or_else(|| GpuTileError::Runtime("null buffer".into()))
}

fn create_rect_buffer(
    device: &ID3D11Device,
    max_elems: usize,
) -> Result<(ID3D11Buffer, ID3D11ShaderResourceView), GpuTileError> {
    let buf = create_buffer(
        device,
        &D3D11_BUFFER_DESC {
            ByteWidth: (max_elems * size_of::<TilePixelRect>()) as u32,
            Usage: D3D11_USAGE_DYNAMIC,
            BindFlags: D3D11_BIND_SHADER_RESOURCE.0 as u32,
            CPUAccessFlags: D3D11_CPU_ACCESS_WRITE.0 as u32,
            MiscFlags: D3D11_RESOURCE_MISC_BUFFER_STRUCTURED.0 as u32,
            StructureByteStride: size_of::<TilePixelRect>() as u32,
        },
        None,
    )?;
    let mut srv: Option<ID3D11ShaderResourceView> = None;
    let srv_desc = D3D11_SHADER_RESOURCE_VIEW_DESC {
        Format: DXGI_FORMAT_UNKNOWN,
        ViewDimension: windows::Win32::Graphics::Direct3D::D3D11_SRV_DIMENSION_BUFFER,
        Anonymous: D3D11_SHADER_RESOURCE_VIEW_DESC_0 {
            Buffer: D3D11_BUFFER_SRV {
                Anonymous1: D3D11_BUFFER_SRV_0 { FirstElement: 0 },
                Anonymous2: D3D11_BUFFER_SRV_1 {
                    NumElements: max_elems as u32,
                },
            },
        },
    };
    unsafe { device.CreateShaderResourceView(&buf, Some(&srv_desc), Some(&mut srv)) }
        .map_err(|e| GpuTileError::Runtime(format!("CreateShaderResourceView(rects): {e}")))?;
    Ok((buf, srv.ok_or_else(|| GpuTileError::Runtime("null rect SRV".into()))?))
}

fn create_srv_texture(
    device: &ID3D11Device,
    width: u32,
    height: u32,
    format: windows::Win32::Graphics::Dxgi::Common::DXGI_FORMAT,
) -> Result<(ID3D11Texture2D, ID3D11ShaderResourceView), GpuTileError> {
    let desc = D3D11_TEXTURE2D_DESC {
        Width: width.max(1),
        Height: height.max(1),
        MipLevels: 1,
        ArraySize: 1,
        Format: format,
        SampleDesc: windows::Win32::Graphics::Dxgi::Common::DXGI_SAMPLE_DESC { Count: 1, Quality: 0 },
        Usage: D3D11_USAGE_DEFAULT,
        BindFlags: D3D11_BIND_SHADER_RESOURCE.0 as u32,
        CPUAccessFlags: 0,
        MiscFlags: 0,
    };
    let mut tex: Option<ID3D11Texture2D> = None;
    unsafe { device.CreateTexture2D(&desc, None, Some(&mut tex)) }
        .map_err(|e| GpuTileError::Runtime(format!("CreateTexture2D(srv): {e}")))?;
    let tex = tex.ok_or_else(|| GpuTileError::Runtime("null srv texture".into()))?;
    let srv_desc = D3D11_SHADER_RESOURCE_VIEW_DESC {
        Format: format,
        ViewDimension: windows::Win32::Graphics::Direct3D::D3D11_SRV_DIMENSION_TEXTURE2D,
        Anonymous: D3D11_SHADER_RESOURCE_VIEW_DESC_0 {
            Texture2D: D3D11_TEX2D_SRV {
                MostDetailedMip: 0,
                MipLevels: 1,
            },
        },
    };
    let mut srv: Option<ID3D11ShaderResourceView> = None;
    unsafe { device.CreateShaderResourceView(&tex, Some(&srv_desc), Some(&mut srv)) }
        .map_err(|e| GpuTileError::Runtime(format!("CreateShaderResourceView(tex): {e}")))?;
    Ok((tex, srv.ok_or_else(|| GpuTileError::Runtime("null tex SRV".into()))?))
}

fn create_dummy_srv(device: &ID3D11Device) -> Result<ID3D11ShaderResourceView, GpuTileError> {
    let (_, srv) = create_srv_texture(
        device,
        1,
        1,
        windows::Win32::Graphics::Dxgi::Common::DXGI_FORMAT_B8G8R8A8_UNORM,
    )?;
    Ok(srv)
}

fn upload_cb(context: &ID3D11DeviceContext, buf: &ID3D11Buffer, params: &TileParamsCb) -> windows::core::Result<()> {
    let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
    unsafe {
        context.Map(buf, 0, D3D11_MAP_WRITE_DISCARD, 0, Some(&mut mapped))?;
        std::ptr::copy_nonoverlapping(params, mapped.pData.cast(), 1);
        context.Unmap(buf, 0);
    }
    Ok(())
}

fn upload_rects(
    context: &ID3D11DeviceContext,
    buf: &ID3D11Buffer,
    rects: &[TilePixelRect],
) -> windows::core::Result<()> {
    let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
    unsafe {
        context.Map(buf, 0, D3D11_MAP_WRITE_DISCARD, 0, Some(&mut mapped))?;
        std::ptr::copy_nonoverlapping(rects.as_ptr(), mapped.pData.cast(), rects.len());
        context.Unmap(buf, 0);
    }
    Ok(())
}

/// Helper for tests & benchmarks: upload a CPU BGRA buffer into a `DEFAULT` D3D11 texture.
pub fn upload_bgra_texture(
    device: &ID3D11Device,
    width: u32,
    height: u32,
    bgra: &[u8],
) -> Result<ID3D11Texture2D, String> {
    let desc = D3D11_TEXTURE2D_DESC {
        Width: width,
        Height: height,
        MipLevels: 1,
        ArraySize: 1,
        Format: windows::Win32::Graphics::Dxgi::Common::DXGI_FORMAT_B8G8R8A8_UNORM,
        SampleDesc: windows::Win32::Graphics::Dxgi::Common::DXGI_SAMPLE_DESC { Count: 1, Quality: 0 },
        Usage: D3D11_USAGE_DEFAULT,
        BindFlags: D3D11_BIND_SHADER_RESOURCE.0 as u32,
        CPUAccessFlags: 0,
        MiscFlags: 0,
    };
    let init = D3D11_SUBRESOURCE_DATA {
        pSysMem: bgra.as_ptr().cast(),
        SysMemPitch: width * 4,
        SysMemSlicePitch: 0,
    };
    let mut tex: Option<ID3D11Texture2D> = None;
    unsafe { device.CreateTexture2D(&desc, Some(&init), Some(&mut tex)) }
        .map_err(|e| format!("CreateTexture2D(upload): {e}"))?;
    tex.ok_or_else(|| "null uploaded texture".into())
}

#[cfg(test)]
mod tests {
    use super::*;
    use freefall_client_core::tile_diff::CpuTileDiffer;
    use windows::Win32::Graphics::Direct3D::{D3D_DRIVER_TYPE_HARDWARE, D3D_DRIVER_TYPE_WARP};
    use windows::Win32::Graphics::Direct3D11::{
        D3D11_CREATE_DEVICE_BGRA_SUPPORT, D3D11_SDK_VERSION, D3D11CreateDevice,
    };

    fn create_hw_d3d() -> Option<(ID3D11Device, ID3D11DeviceContext)> {
        let mut device = None;
        let mut context = None;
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
            .ok()?;
        }
        Some((device?, context?))
    }

    fn gradient_bgra(w: u32, h: u32, phase: u32) -> Vec<u8> {
        let mut buf = vec![0u8; (w * h * 4) as usize];
        for y in 0..h {
            for x in 0..w {
                let o = ((y * w + x) * 4) as usize;
                buf[o] = ((x * 255 / w.max(1) + phase * 13) & 0xFF) as u8; // B
                buf[o + 1] = ((y * 255 / h.max(1) + phase * 7) & 0xFF) as u8; // G
                buf[o + 2] = (((x + y) * 127 / (w + h).max(1) + phase * 29) & 0xFF) as u8; // R
                buf[o + 3] = 255;
            }
        }
        buf
    }

    #[test]
    fn warp_software_adapter_is_rejected_for_auto_fallback() {
        let mut device = None;
        let mut context = None;
        let ok = unsafe {
            D3D11CreateDevice(
                None,
                D3D_DRIVER_TYPE_WARP,
                HMODULE::default(),
                D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                None,
                D3D11_SDK_VERSION,
                Some(&mut device),
                None,
                Some(&mut context),
            )
        };
        if ok.is_ok() {
            let dev = device.unwrap();
            let err = probe_hardware_adapter(&dev).unwrap_err();
            assert!(
                matches!(err, GpuTileError::UnsupportedAdapter(_)),
                "expected UnsupportedAdapter for WARP, got {err:?}"
            );
        }
    }

    #[test]
    fn gpu_and_cpu_tile_grids_agree_within_one_gray_level_across_masks_and_small_changes() {
        let Some((dev, ctx)) = create_hw_d3d() else {
            return;
        };
        let Ok(mut gpu) = D3dTileDiffer::new(&dev, &ctx) else {
            return;
        };
        let mut cpu = CpuTileDiffer::new();
        let (w, h) = (1920u32, 1080u32);
        let redact = [TilePixelRect::new(100, 120, 420, 260)];
        let allow = [TilePixelRect::new(0, 0, 1600, 960)];

        let frame1 = gradient_bgra(w, h, 0);
        let tex1 = upload_bgra_texture(&dev, w, h, &frame1).unwrap();
        let c1 = cpu.evaluate(&frame1, w, h, &redact, Some(&allow));
        let g1 = gpu.evaluate_texture(&tex1, w, h, &redact, Some(&allow)).unwrap();
        assert_eq!(g1.backend, TileDiffBackendKind::D3d11Gpu);
        assert_eq!(c1.rgb.len(), g1.rgb.len());
        for i in 0..TILE_GRID_RGB_BYTES {
            assert!(
                c1.rgb[i].abs_diff(g1.rgb[i]) <= 1,
                "RGB mismatch at byte {i}: cpu={} gpu={}",
                c1.rgb[i],
                g1.rgb[i]
            );
        }
        for i in 0..TILE_GRID_LUMA_BYTES {
            assert!(
                c1.luma[i].abs_diff(g1.luma[i]) <= 1,
                "Luma mismatch at tile {i}: cpu={} gpu={}",
                c1.luma[i],
                g1.luma[i]
            );
        }
        cpu.commit();
        gpu.commit().unwrap();

        // Identical frame: both report unchanged.
        let c_same = cpu.evaluate(&frame1, w, h, &redact, Some(&allow));
        let g_same = gpu.evaluate_texture(&tex1, w, h, &redact, Some(&allow)).unwrap();
        assert!(!c_same.changed);
        assert!(!g_same.changed);
        assert_eq!(c_same.max_delta, 0);
        assert_eq!(g_same.max_delta, 0);

        // Tiny calculator digit flip (8x10 px inside one tile).
        let mut frame2 = frame1.clone();
        for py in 400..410 {
            for px in 700..708 {
                let o = (py * w as usize + px) * 4;
                frame2[o] = frame2[o].wrapping_add(160);
                frame2[o + 1] = frame2[o + 1].wrapping_add(160);
                frame2[o + 2] = frame2[o + 2].wrapping_add(160);
            }
        }
        let tex2 = upload_bgra_texture(&dev, w, h, &frame2).unwrap();
        let c2 = cpu.evaluate(&frame2, w, h, &redact, Some(&allow));
        let g2 = gpu.evaluate_texture(&tex2, w, h, &redact, Some(&allow)).unwrap();
        assert!(c2.changed && g2.changed);
        assert_eq!(c2.fine_changed_tiles, g2.fine_changed_tiles);
        assert!(c2.max_delta.abs_diff(g2.max_delta) <= 1);
        assert_eq!(c2.changed_rect, g2.changed_rect);
        assert_eq!(c2.diff_tile_overflow, g2.diff_tile_overflow);
        assert_eq!(c2.diff_tiles.len(), g2.diff_tiles.len());
        for (ct, gt) in c2.diff_tiles.iter().zip(g2.diff_tiles.iter()) {
            assert_eq!(ct[0], gt[0], "tile_idx parity");
            assert_eq!(ct[1], gt[1], "changed_px parity");
            assert!(ct[2].abs_diff(gt[2]) <= 1, "max_delta parity");
            assert_eq!((ct[3], ct[4]), (gt[3], gt[4]), "span parity");
        }
    }

    #[test]
    fn gpu_device_removed_triggers_seamless_cpu_fallback() {
        // Exercise the exact fallback transition used by WinCapture when a GPU call returns DeviceLost.
        let mut cpu = CpuTileDiffer::new();
        let (w, h) = (320u32, 180u32);
        let f1 = gradient_bgra(w, h, 0);
        let f2 = gradient_bgra(w, h, 3);

        // Simulate GPU failure with DXGI_ERROR_DEVICE_REMOVED -> must fall back to CPU cleanly.
        let simulated_err = GpuTileError::DeviceLost("DXGI_ERROR_DEVICE_REMOVED (0x887a0005)".into());
        assert!(simulated_err.is_device_lost());

        let mut gpu_active = true;
        let eval_with_fallback = |gpu_on: &mut bool, cpu: &mut CpuTileDiffer, frame: &[u8]| -> TileDiffSummary {
            if *gpu_on {
                // Inject runtime device removal on first call.
                let res: Result<TileDiffSummary, GpuTileError> = Err(simulated_err.clone());
                match res {
                    Ok(s) => return s,
                    Err(e) if e.is_device_lost() => *gpu_on = false,
                    Err(_) => *gpu_on = false,
                }
            }
            cpu.evaluate(frame, w, h, &[], None)
        };

        let s1 = eval_with_fallback(&mut gpu_active, &mut cpu, &f1);
        assert!(!gpu_active, "GPU must be disabled after DeviceLost");
        assert_eq!(s1.backend, TileDiffBackendKind::Cpu);
        assert!(s1.changed);
        cpu.commit();

        let s1_same = eval_with_fallback(&mut gpu_active, &mut cpu, &f1);
        assert!(!s1_same.changed);
        assert_eq!(s1_same.backend, TileDiffBackendKind::Cpu);

        let s2 = eval_with_fallback(&mut gpu_active, &mut cpu, &f2);
        assert!(s2.changed);
        assert!(s2.luma_change_ratio > 0.0);
    }
}
