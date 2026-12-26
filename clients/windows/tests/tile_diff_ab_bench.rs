//! Real-hardware A/B benchmark for `32x32 tile_grid` + fine-grained change detection:
//! Plan A (pure Rust CPU) vs Plan B (D3D11 Compute Shader GPU) across three 1920x1080
//! scenarios:
//!   1. Static desktop (30 FPS idle watch)
//!   2. Calculator small change (tiny 10x14 px digit flip inside a single 60x34 tile)
//!   3. 30 FPS animated/video full-screen motion (4 FPS commit pacing)
//!
//! Run with:
//!   cargo test --release --manifest-path clients/Cargo.toml -p freefall-windows \
//!     --test tile_diff_ab_bench -- --ignored --nocapture

#![cfg(windows)]

use std::time::{Duration, Instant};

use freefall_client_core::tile_diff::{CpuTileDiffer, TILE_GRID_LUMA_BYTES, TILE_GRID_RGB_BYTES};
use freefall_windows::win::d3d_tile_diff::{D3dTileDiffer, upload_bgra_texture};
use windows::Win32::Foundation::{FILETIME, HMODULE};
use windows::Win32::Graphics::Direct3D::{D3D_DRIVER_TYPE_HARDWARE, D3D_DRIVER_TYPE_UNKNOWN};
use windows::Win32::Graphics::Direct3D11::{
    D3D11_BIND_SHADER_RESOURCE, D3D11_CPU_ACCESS_READ, D3D11_CREATE_DEVICE_BGRA_SUPPORT, D3D11_MAP_READ,
    D3D11_MAPPED_SUBRESOURCE, D3D11_SDK_VERSION, D3D11_TEXTURE2D_DESC, D3D11_USAGE_DEFAULT, D3D11_USAGE_STAGING,
    D3D11CreateDevice, ID3D11Device, ID3D11DeviceContext, ID3D11Texture2D,
};
use windows::Win32::Graphics::Dxgi::Common::{DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_SAMPLE_DESC};
use windows::Win32::Graphics::Dxgi::{
    CreateDXGIFactory1, DXGI_ADAPTER_FLAG_SOFTWARE, IDXGIAdapter, IDXGIAdapter1, IDXGIFactory1,
};
use windows::Win32::System::Threading::{GetCurrentProcess, GetProcessTimes};
use windows::core::Interface;

const W: u32 = 1920;
const H: u32 = 1080;
const FRAMES: usize = 300;
const FULL_FRAME_BYTES: u64 = (W as u64) * (H as u64) * 4; // 8,294,400 B (~7.91 MiB)
const GPU_SUMMARY_BYTES: u64 = 1024 * 2 * 4; // 8,192 B (8 KiB)

fn filetime_to_100ns(ft: FILETIME) -> u64 {
    ((ft.dwHighDateTime as u64) << 32) | (ft.dwLowDateTime as u64)
}

fn process_cpu_time_secs() -> f64 {
    let mut create = FILETIME::default();
    let mut exit = FILETIME::default();
    let mut kernel = FILETIME::default();
    let mut user = FILETIME::default();
    unsafe {
        let _ = GetProcessTimes(GetCurrentProcess(), &mut create, &mut exit, &mut kernel, &mut user);
    }
    (filetime_to_100ns(kernel) + filetime_to_100ns(user)) as f64 / 10_000_000.0
}

fn percentile_ms(samples: &mut [f64], p: f64) -> f64 {
    samples.sort_by(|a, b| a.total_cmp(b));
    let idx = (((samples.len() - 1) as f64) * p).round() as usize;
    samples[idx.min(samples.len() - 1)]
}

fn make_desktop_bgra(seed: u32) -> Vec<u8> {
    let mut buf = vec![0u8; (W * H * 4) as usize];
    for y in 0..H {
        let row = (y * W * 4) as usize;
        for x in 0..W {
            let o = row + (x * 4) as usize;
            // Realistic desktop gradient + UI chrome bands
            let r = (((x + seed * 17) * 180 / W) + 30) as u8;
            let g = (((y + seed * 11) * 160 / H) + 40) as u8;
            let b = (((x / 2 + y / 2 + seed * 23) * 150 / W) + 45) as u8;
            buf[o] = b;
            buf[o + 1] = g;
            buf[o + 2] = r;
            buf[o + 3] = 255;
        }
    }
    buf
}

fn paint_calculator_digit(base: &[u8], digit_on: bool) -> Vec<u8> {
    let mut out = base.to_vec();
    // 10x14 px thin digit change inside tile (gx=12, gy=11)
    for py in 380..394 {
        for px in 730..740 {
            let o = ((py * W + px) * 4) as usize;
            let v = if digit_on { 245 } else { 20 };
            out[o] = v;
            out[o + 1] = v;
            out[o + 2] = v;
        }
    }
    out
}

fn create_staging(device: &ID3D11Device, src: &ID3D11Texture2D) -> ID3D11Texture2D {
    let mut desc = D3D11_TEXTURE2D_DESC::default();
    unsafe { src.GetDesc(&mut desc) };
    desc.Usage = D3D11_USAGE_STAGING;
    desc.BindFlags = 0;
    desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ.0 as u32;
    desc.MiscFlags = 0;
    let mut staging = None;
    unsafe { device.CreateTexture2D(&desc, None, Some(&mut staging)) }.unwrap();
    staging.unwrap()
}

fn readback_full_frame(
    context: &ID3D11DeviceContext,
    staging: &ID3D11Texture2D,
    src: &ID3D11Texture2D,
    dst: &mut [u8],
) {
    unsafe {
        context.CopyResource(staging, src);
        let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
        context.Map(staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped)).unwrap();
        let pitch = mapped.RowPitch as usize;
        let row_bytes = (W as usize) * 4;
        let ptr = mapped.pData as *const u8;
        if pitch == row_bytes {
            std::ptr::copy_nonoverlapping(ptr, dst.as_mut_ptr(), dst.len());
        } else {
            for y in 0..(H as usize) {
                std::ptr::copy_nonoverlapping(ptr.add(y * pitch), dst.as_mut_ptr().add(y * row_bytes), row_bytes);
            }
        }
        context.Unmap(staging, 0);
    }
}

#[test]
#[ignore = "real-hardware 1920x1080 CPU vs D3D11 GPU A/B benchmark"]
fn ab_benchmark_cpu_vs_d3d11_gpu() {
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
    }
    .expect("hardware D3D11 device");
    let dev = device.unwrap();
    let ctx = context.unwrap();

    let mut gpu = D3dTileDiffer::new(&dev, &ctx).expect("D3dTileDiffer on hardware GPU");
    let mut cpu = CpuTileDiffer::new();
    println!("ADAPTER={}", gpu.adapter_name());
    println!("RESOLUTION={}x{} FRAMES={}", W, H, FRAMES);

    // Pre-build test frames and VRAM textures (simulating WGC-owned VRAM textures).
    let base_bgra = make_desktop_bgra(0);
    let calc_a = paint_calculator_digit(&base_bgra, true);
    let calc_b = paint_calculator_digit(&base_bgra, false);
    let video_bgra: Vec<Vec<u8>> = (0..16).map(make_desktop_bgra).collect();

    let base_tex = upload_bgra_texture(&dev, W, H, &base_bgra).unwrap();
    let calc_tex_a = upload_bgra_texture(&dev, W, H, &calc_a).unwrap();
    let calc_tex_b = upload_bgra_texture(&dev, W, H, &calc_b).unwrap();
    let video_tex: Vec<ID3D11Texture2D> = video_bgra
        .iter()
        .map(|b| upload_bgra_texture(&dev, W, H, b).unwrap())
        .collect();
    let staging = create_staging(&dev, &base_tex);
    let mut read_buf = vec![0u8; (W * H * 4) as usize];

    // Verify exact parity (<= 1 gray level) on the 1080p benchmark textures first.
    let c0 = cpu.evaluate(&base_bgra, W, H, &[], None);
    let g0 = gpu.evaluate_texture(&base_tex, W, H, &[], None).unwrap();
    let max_rgb_err = (0..TILE_GRID_RGB_BYTES)
        .map(|i| c0.rgb[i].abs_diff(g0.rgb[i]))
        .max()
        .unwrap();
    let max_luma_err = (0..TILE_GRID_LUMA_BYTES)
        .map(|i| c0.luma[i].abs_diff(g0.luma[i]))
        .max()
        .unwrap();
    println!("PARITY max_rgb_err={} max_luma_err={}", max_rgb_err, max_luma_err);
    assert!(max_rgb_err <= 1 && max_luma_err <= 1);
    cpu.commit();
    gpu.commit().unwrap();

    // Helper to benchmark one scenario across 300 frames.
    let mut run_scenario = |name: &str, commit_every: usize, mode: &str| {
        cpu.reset();
        gpu.reset();
        let _ = cpu.evaluate(&base_bgra, W, H, &[], None);
        cpu.commit();
        let _ = gpu.evaluate_texture(&base_tex, W, H, &[], None).unwrap();
        gpu.commit().unwrap();

        // Warmup 10 frames.
        for _ in 0..10 {
            let _ = cpu.evaluate(&base_bgra, W, H, &[], None);
            let _ = gpu.evaluate_texture(&base_tex, W, H, &[], None).unwrap();
        }

        // --- Plan A (CPU): pure compute vs full WGC staging readback + CPU compute ---
        let mut cpu_compute_ms = Vec::with_capacity(FRAMES);
        let mut cpu_total_ms = Vec::with_capacity(FRAMES);
        let mut cpu_readback_bytes = 0u64;
        let cpu_t0_proc = process_cpu_time_secs();
        for i in 0..FRAMES {
            let tex = match mode {
                "static" => &base_tex,
                "calc" => {
                    if i % 2 == 0 {
                        &calc_tex_a
                    } else {
                        &calc_tex_b
                    }
                }
                _ => &video_tex[i % video_tex.len()],
            };
            let t_all = Instant::now();
            // In CPU plan, every sampled WGC frame requires full 8.3 MB staging readback.
            readback_full_frame(&ctx, &staging, tex, &mut read_buf);
            cpu_readback_bytes += FULL_FRAME_BYTES;
            let t_comp = Instant::now();
            let s = cpu.evaluate(&read_buf, W, H, &[], None);
            if commit_every > 0 && i % commit_every == 0 && s.changed {
                cpu.commit();
            }
            cpu_compute_ms.push(t_comp.elapsed().as_secs_f64() * 1000.0);
            cpu_total_ms.push(t_all.elapsed().as_secs_f64() * 1000.0);
        }
        let cpu_proc_secs = process_cpu_time_secs() - cpu_t0_proc;
        // Extrapolated single-core CPU% at 30 FPS (300 frames = 10.0s wall window).
        let cpu_pct_at_30fps = (cpu_proc_secs / (FRAMES as f64 / 30.0)) * 100.0;
        let cpu_mb_s_at_30fps = (cpu_readback_bytes as f64 / (1024.0 * 1024.0)) / (FRAMES as f64 / 30.0);

        // --- Plan B (D3D11 GPU): VRAM compute + 8 KiB readback; full readback ONLY when committing ---
        let mut gpu_compute_ms = Vec::with_capacity(FRAMES);
        let mut gpu_total_ms = Vec::with_capacity(FRAMES);
        let mut gpu_readback_bytes = 0u64;
        let mut gpu_changed_hits = 0usize;
        let gpu_t0_proc = process_cpu_time_secs();
        for i in 0..FRAMES {
            let tex = match mode {
                "static" => &base_tex,
                "calc" => {
                    if i % 2 == 0 {
                        &calc_tex_a
                    } else {
                        &calc_tex_b
                    }
                }
                _ => &video_tex[i % video_tex.len()],
            };
            let t_all = Instant::now();
            let s = gpu.evaluate_texture(tex, W, H, &[], None).unwrap();
            let comp_ms = t_all.elapsed().as_secs_f64() * 1000.0;
            gpu_readback_bytes += GPU_SUMMARY_BYTES;
            if s.changed {
                gpu_changed_hits += 1;
            }
            // In GPU plan, full-frame staging readback happens ONLY when a changed frame is
            // promoted/encoded at the 4 FPS upload cadence (never on static or throttled frames).
            if commit_every > 0 && i % commit_every == 0 && s.changed {
                readback_full_frame(&ctx, &staging, tex, &mut read_buf);
                gpu_readback_bytes += FULL_FRAME_BYTES;
                gpu.commit().unwrap();
            }
            gpu_compute_ms.push(comp_ms);
            gpu_total_ms.push(t_all.elapsed().as_secs_f64() * 1000.0);
        }
        let gpu_proc_secs = process_cpu_time_secs() - gpu_t0_proc;
        let gpu_pct_at_30fps = (gpu_proc_secs / (FRAMES as f64 / 30.0)) * 100.0;
        let gpu_mb_s_at_30fps = (gpu_readback_bytes as f64 / (1024.0 * 1024.0)) / (FRAMES as f64 / 30.0);

        println!(
            "SCENARIO={} | CPU_COMP_P50={:.3}ms P95={:.3}ms | CPU_FULL_P50={:.3}ms P95={:.3}ms | CPU_30FPS_CPU={:.2}% | CPU_30FPS_RB={:.1}MB/s",
            name,
            percentile_ms(&mut cpu_compute_ms, 0.50),
            percentile_ms(&mut cpu_compute_ms, 0.95),
            percentile_ms(&mut cpu_total_ms, 0.50),
            percentile_ms(&mut cpu_total_ms, 0.95),
            cpu_pct_at_30fps,
            cpu_mb_s_at_30fps,
        );
        println!(
            "SCENARIO={} | GPU_COMP_P50={:.3}ms P95={:.3}ms | GPU_FULL_P50={:.3}ms P95={:.3}ms | GPU_30FPS_CPU={:.2}% | GPU_30FPS_RB={:.1}MB/s | GPU_HITS={}",
            name,
            percentile_ms(&mut gpu_compute_ms, 0.50),
            percentile_ms(&mut gpu_compute_ms, 0.95),
            percentile_ms(&mut gpu_total_ms, 0.50),
            percentile_ms(&mut gpu_total_ms, 0.95),
            gpu_pct_at_30fps,
            gpu_mb_s_at_30fps,
            gpu_changed_hits,
        );
    };

    // Scenario 1: Static desktop (0 changes)
    run_scenario("static_1080p", 0, "static");
    // Scenario 2: Calculator small digit toggle (commit at 4 FPS = every 8 frames)
    run_scenario("calc_small_change_1080p", 8, "calc");
    // Scenario 3: 30 FPS continuous animation/video (commit at 4 FPS = every 8 frames)
    run_scenario("video_30fps_1080p", 8, "video");
    let _ = Duration::from_millis(1);
}

fn create_device_on_adapter(adapter: &IDXGIAdapter1) -> (ID3D11Device, ID3D11DeviceContext) {
    let base: IDXGIAdapter = adapter.cast().expect("cast IDXGIAdapter");
    let mut device = None;
    let mut context = None;
    unsafe {
        D3D11CreateDevice(
            &base,
            D3D_DRIVER_TYPE_UNKNOWN,
            HMODULE::default(),
            D3D11_CREATE_DEVICE_BGRA_SUPPORT,
            None,
            D3D11_SDK_VERSION,
            Some(&mut device),
            None,
            Some(&mut context),
        )
    }
    .expect("D3D11CreateDevice on specific adapter");
    (device.unwrap(), context.unwrap())
}

fn create_upload_target(device: &ID3D11Device, w: u32, h: u32) -> ID3D11Texture2D {
    let desc = D3D11_TEXTURE2D_DESC {
        Width: w,
        Height: h,
        MipLevels: 1,
        ArraySize: 1,
        Format: DXGI_FORMAT_B8G8R8A8_UNORM,
        SampleDesc: DXGI_SAMPLE_DESC { Count: 1, Quality: 0 },
        Usage: D3D11_USAGE_DEFAULT,
        BindFlags: D3D11_BIND_SHADER_RESOURCE.0 as u32,
        CPUAccessFlags: 0,
        MiscFlags: 0,
    };
    let mut tex = None;
    unsafe { device.CreateTexture2D(&desc, None, Some(&mut tex)) }.expect("upload target texture");
    tex.unwrap()
}

#[test]
#[ignore = "real-hardware 1920x1080 discrete GPU (native & cross-adapter) vs iGPU vs CPU A/B benchmark"]
fn ab_benchmark_discrete_gpu_cross_vs_native() {
    let factory: IDXGIFactory1 = unsafe { CreateDXGIFactory1() }.expect("CreateDXGIFactory1");
    let mut adapters: Vec<(u32, String, u32, usize, IDXGIAdapter1)> = Vec::new();
    let mut idx = 0u32;
    while let Ok(adapter) = unsafe { factory.EnumAdapters1(idx) } {
        if let Ok(desc) = unsafe { adapter.GetDesc1() } {
            let is_sw = (desc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE.0 as u32) != 0;
            let end = desc
                .Description
                .iter()
                .position(|&c| c == 0)
                .unwrap_or(desc.Description.len());
            let name = String::from_utf16_lossy(&desc.Description[..end]);
            let vram_mb = desc.DedicatedVideoMemory / (1024 * 1024);
            println!(
                "DXGI_ADAPTER[{}]={:?} vendor=0x{:04X} vram={}MB sw={}",
                idx, name, desc.VendorId, vram_mb, is_sw
            );
            if !is_sw {
                adapters.push((idx, name, desc.VendorId, vram_mb, adapter));
            }
        }
        idx += 1;
    }

    assert!(!adapters.is_empty(), "need at least one hardware adapter");
    // Adapter 0 is the default DWM/WGC display adapter (Intel UHD on Optimus laptops).
    let (igpu_dev, igpu_ctx) = create_device_on_adapter(&adapters[0].4);
    let mut igpu = D3dTileDiffer::new(&igpu_dev, &igpu_ctx).expect("iGPU D3dTileDiffer");

    // Pick discrete GPU: prefer NVIDIA/AMD or largest DedicatedVideoMemory different from adapter 0.
    let dgpu_entry = adapters
        .iter()
        .skip(1)
        .max_by_key(|a| a.3)
        .expect("need a second discrete hardware GPU on this machine");
    let (dgpu_dev, dgpu_ctx) = create_device_on_adapter(&dgpu_entry.4);
    let mut dgpu_native = D3dTileDiffer::new(&dgpu_dev, &dgpu_ctx).expect("dGPU native D3dTileDiffer");
    let mut dgpu_cross = D3dTileDiffer::new(&dgpu_dev, &dgpu_ctx).expect("dGPU cross D3dTileDiffer");
    let mut cpu = CpuTileDiffer::new();

    println!("IGPU_ADAPTER={}", igpu.adapter_name());
    println!("DGPU_ADAPTER={}", dgpu_native.adapter_name());

    let base_bgra = make_desktop_bgra(0);
    let calc_a = paint_calculator_digit(&base_bgra, true);
    let calc_b = paint_calculator_digit(&base_bgra, false);
    let video_bgra: Vec<Vec<u8>> = (0..16).map(make_desktop_bgra).collect();

    // iGPU textures (simulating WGC frames living on DWM's iGPU adapter)
    let igpu_base = upload_bgra_texture(&igpu_dev, W, H, &base_bgra).unwrap();
    let igpu_calc_a = upload_bgra_texture(&igpu_dev, W, H, &calc_a).unwrap();
    let igpu_calc_b = upload_bgra_texture(&igpu_dev, W, H, &calc_b).unwrap();
    let igpu_video: Vec<ID3D11Texture2D> = video_bgra
        .iter()
        .map(|b| upload_bgra_texture(&igpu_dev, W, H, b).unwrap())
        .collect();
    let igpu_staging = create_staging(&igpu_dev, &igpu_base);

    // dGPU textures (simulating desktop / dGPU-wired display)
    let dgpu_base = upload_bgra_texture(&dgpu_dev, W, H, &base_bgra).unwrap();
    let dgpu_calc_a = upload_bgra_texture(&dgpu_dev, W, H, &calc_a).unwrap();
    let dgpu_calc_b = upload_bgra_texture(&dgpu_dev, W, H, &calc_b).unwrap();
    let dgpu_video: Vec<ID3D11Texture2D> = video_bgra
        .iter()
        .map(|b| upload_bgra_texture(&dgpu_dev, W, H, b).unwrap())
        .collect();
    let dgpu_staging = create_staging(&dgpu_dev, &dgpu_base);
    let dgpu_upload_tex = create_upload_target(&dgpu_dev, W, H);
    let mut xfer_buf = vec![0u8; (W * H * 4) as usize];

    // Parity verification on discrete GPU vs CPU
    let c0 = cpu.evaluate(&base_bgra, W, H, &[], None);
    let dg0 = dgpu_native.evaluate_texture(&dgpu_base, W, H, &[], None).unwrap();
    let max_rgb_err = (0..TILE_GRID_RGB_BYTES)
        .map(|i| c0.rgb[i].abs_diff(dg0.rgb[i]))
        .max()
        .unwrap();
    let max_luma_err = (0..TILE_GRID_LUMA_BYTES)
        .map(|i| c0.luma[i].abs_diff(dg0.luma[i]))
        .max()
        .unwrap();
    println!("DGPU_PARITY max_rgb_err={} max_luma_err={}", max_rgb_err, max_luma_err);
    assert!(max_rgb_err <= 1 && max_luma_err <= 1);

    let mut run_all = |name: &str, commit_every: usize, mode: &str| {
        cpu.reset();
        igpu.reset();
        dgpu_native.reset();
        dgpu_cross.reset();
        let _ = cpu.evaluate(&base_bgra, W, H, &[], None);
        cpu.commit();
        let _ = igpu.evaluate_texture(&igpu_base, W, H, &[], None).unwrap();
        igpu.commit().unwrap();
        let _ = dgpu_native.evaluate_texture(&dgpu_base, W, H, &[], None).unwrap();
        dgpu_native.commit().unwrap();
        let _ = dgpu_cross.evaluate_texture(&dgpu_base, W, H, &[], None).unwrap();
        dgpu_cross.commit().unwrap();

        for _ in 0..10 {
            let _ = igpu.evaluate_texture(&igpu_base, W, H, &[], None).unwrap();
            let _ = dgpu_native.evaluate_texture(&dgpu_base, W, H, &[], None).unwrap();
        }

        // 1) B1: iGPU same-adapter
        let mut b1_ms = Vec::with_capacity(FRAMES);
        let mut b1_rb = 0u64;
        let t0 = process_cpu_time_secs();
        for i in 0..FRAMES {
            let tex = match mode {
                "static" => &igpu_base,
                "calc" => {
                    if i % 2 == 0 {
                        &igpu_calc_a
                    } else {
                        &igpu_calc_b
                    }
                }
                _ => &igpu_video[i % igpu_video.len()],
            };
            let t = Instant::now();
            let s = igpu.evaluate_texture(tex, W, H, &[], None).unwrap();
            b1_rb += GPU_SUMMARY_BYTES;
            if commit_every > 0 && i % commit_every == 0 && s.changed {
                readback_full_frame(&igpu_ctx, &igpu_staging, tex, &mut xfer_buf);
                b1_rb += FULL_FRAME_BYTES;
                igpu.commit().unwrap();
            }
            b1_ms.push(t.elapsed().as_secs_f64() * 1000.0);
        }
        let b1_cpu = ((process_cpu_time_secs() - t0) / (FRAMES as f64 / 30.0)) * 100.0;
        let b1_mbs = (b1_rb as f64 / (1024.0 * 1024.0)) / (FRAMES as f64 / 30.0);

        // 2) B2-native: dGPU same-adapter (desktop / dGPU-wired display)
        let mut b2n_ms = Vec::with_capacity(FRAMES);
        let mut b2n_rb = 0u64;
        let mut b2n_hits = 0usize;
        let t0 = process_cpu_time_secs();
        for i in 0..FRAMES {
            let tex = match mode {
                "static" => &dgpu_base,
                "calc" => {
                    if i % 2 == 0 {
                        &dgpu_calc_a
                    } else {
                        &dgpu_calc_b
                    }
                }
                _ => &dgpu_video[i % dgpu_video.len()],
            };
            let t = Instant::now();
            let s = dgpu_native.evaluate_texture(tex, W, H, &[], None).unwrap();
            b2n_rb += GPU_SUMMARY_BYTES;
            if s.changed {
                b2n_hits += 1;
            }
            if commit_every > 0 && i % commit_every == 0 && s.changed {
                readback_full_frame(&dgpu_ctx, &dgpu_staging, tex, &mut xfer_buf);
                b2n_rb += FULL_FRAME_BYTES;
                dgpu_native.commit().unwrap();
            }
            b2n_ms.push(t.elapsed().as_secs_f64() * 1000.0);
        }
        let b2n_cpu = ((process_cpu_time_secs() - t0) / (FRAMES as f64 / 30.0)) * 100.0;
        let b2n_mbs = (b2n_rb as f64 / (1024.0 * 1024.0)) / (FRAMES as f64 / 30.0);

        // 3) B2-cross: Optimus cross-adapter (WGC on iGPU -> staging readback -> upload to dGPU -> dGPU CS -> 8 KiB readback)
        let mut b2x_ms = Vec::with_capacity(FRAMES);
        let mut b2x_xfer = 0u64;
        let mut b2x_hits = 0usize;
        let t0 = process_cpu_time_secs();
        for i in 0..FRAMES {
            let src_igpu = match mode {
                "static" => &igpu_base,
                "calc" => {
                    if i % 2 == 0 {
                        &igpu_calc_a
                    } else {
                        &igpu_calc_b
                    }
                }
                _ => &igpu_video[i % igpu_video.len()],
            };
            let t = Instant::now();
            // Step 1: read WGC frame off iGPU
            readback_full_frame(&igpu_ctx, &igpu_staging, src_igpu, &mut xfer_buf);
            b2x_xfer += FULL_FRAME_BYTES;
            // Step 2: upload 8.3 MB frame over PCIe into dGPU VRAM
            unsafe {
                dgpu_ctx.UpdateSubresource(&dgpu_upload_tex, 0, None, xfer_buf.as_ptr().cast(), W * 4, 0);
            }
            b2x_xfer += FULL_FRAME_BYTES;
            // Step 3: run Compute Shader on dGPU + 8 KiB readback
            let s = dgpu_cross.evaluate_texture(&dgpu_upload_tex, W, H, &[], None).unwrap();
            b2x_xfer += GPU_SUMMARY_BYTES;
            if s.changed {
                b2x_hits += 1;
            }
            if commit_every > 0 && i % commit_every == 0 && s.changed {
                // xfer_buf already has the frame on CPU for JPEG encode; just commit GPU prev_tex
                dgpu_cross.commit().unwrap();
            }
            b2x_ms.push(t.elapsed().as_secs_f64() * 1000.0);
        }
        let b2x_cpu = ((process_cpu_time_secs() - t0) / (FRAMES as f64 / 30.0)) * 100.0;
        let b2x_mbs = (b2x_xfer as f64 / (1024.0 * 1024.0)) / (FRAMES as f64 / 30.0);

        println!(
            "MULTI={} | IGPU_P50={:.3}ms P95={:.3}ms CPU={:.2}% RB={:.1}MB/s",
            name,
            percentile_ms(&mut b1_ms, 0.50),
            percentile_ms(&mut b1_ms, 0.95),
            b1_cpu,
            b1_mbs,
        );
        println!(
            "MULTI={} | DGPU_NATIVE_P50={:.3}ms P95={:.3}ms CPU={:.2}% RB={:.1}MB/s HITS={}",
            name,
            percentile_ms(&mut b2n_ms, 0.50),
            percentile_ms(&mut b2n_ms, 0.95),
            b2n_cpu,
            b2n_mbs,
            b2n_hits,
        );
        println!(
            "MULTI={} | DGPU_CROSS_P50={:.3}ms P95={:.3}ms CPU={:.2}% XFER={:.1}MB/s HITS={}",
            name,
            percentile_ms(&mut b2x_ms, 0.50),
            percentile_ms(&mut b2x_ms, 0.95),
            b2x_cpu,
            b2x_mbs,
            b2x_hits,
        );
    };

    run_all("static_1080p", 0, "static");
    run_all("calc_small_change_1080p", 8, "calc");
    run_all("video_30fps_1080p", 8, "video");
}
