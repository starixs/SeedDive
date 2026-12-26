//! Native Windows WASAPI microphone capture (`IAudioClient3` low-latency
//! event-driven shared mode + `IMMNotificationClient` hot-plug recovery) and
//! system loopback reference capture (`WASAPI Loopback` + Win10 20348+/Win11
//! `Process Loopback` fallback) feeding local real-time echo cancellation.
//!
//! Privacy & audio quality guarantees:
//! - Opens capture strictly in `eConsole` (ordinary media role), never
//!   `eCommunications`, avoiding unnecessary system attenuation or HFP profile
//!   degradation when using a separate mic alongside Bluetooth output.
//! - System loopback reference audio stays strictly in an ephemeral RAM ring
//!   buffer and is explicitly zeroed on stop or device switch. It is never
//!   written to disk and never transmitted off the machine.

use std::collections::VecDeque;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread::{self, JoinHandle};
use std::time::Duration;

use windows::Win32::Devices::FunctionDiscovery::PKEY_Device_FriendlyName;
use windows::Win32::Foundation::{CloseHandle, HANDLE, PROPERTYKEY, S_FALSE, S_OK, WAIT_OBJECT_0, WAIT_TIMEOUT};
use windows::Win32::Media::Audio::{
    AUDCLNT_BUFFERFLAGS_SILENT, AUDCLNT_E_DEVICE_INVALIDATED, AUDCLNT_SHAREMODE_SHARED,
    AUDCLNT_STREAMFLAGS_EVENTCALLBACK, AUDCLNT_STREAMFLAGS_LOOPBACK, AUDIOCLIENT_ACTIVATION_PARAMS,
    AUDIOCLIENT_ACTIVATION_PARAMS_0, AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK, AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS,
    ActivateAudioInterfaceAsync, DEVICE_STATE, DEVICE_STATE_ACTIVE, EDataFlow, ERole,
    IActivateAudioInterfaceAsyncOperation, IActivateAudioInterfaceCompletionHandler,
    IActivateAudioInterfaceCompletionHandler_Impl, IAudioCaptureClient, IAudioClient, IAudioClient3, IMMDevice,
    IMMDeviceEnumerator, IMMNotificationClient, IMMNotificationClient_Impl, MMDeviceEnumerator,
    PROCESS_LOOPBACK_MODE_EXCLUDE_TARGET_PROCESS_TREE, PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE,
    VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK, WAVE_FORMAT_PCM, WAVEFORMATEX, WAVEFORMATEXTENSIBLE, eCapture, eConsole,
    eRender,
};
use windows::Win32::Media::KernelStreaming::{KSDATAFORMAT_SUBTYPE_PCM, WAVE_FORMAT_EXTENSIBLE};
use windows::Win32::Media::Multimedia::WAVE_FORMAT_IEEE_FLOAT;
use windows::Win32::System::Com::StructuredStorage::{PROPVARIANT, PROPVARIANT_0, PROPVARIANT_0_0, PropVariantClear};
use windows::Win32::System::Com::{
    BLOB, CLSCTX_ALL, COINIT_MULTITHREADED, CoCreateInstance, CoInitializeEx, CoTaskMemAlloc, CoTaskMemFree,
    CoUninitialize, STGM_READ,
};
use windows::Win32::System::Threading::{CreateEventW, SetEvent, WaitForMultipleObjects};
use windows::Win32::System::Variant::VT_BLOB;
use windows::core::{GUID, Interface, PCWSTR, PWSTR, Result as WinResult, implement};

/// `KSDATAFORMAT_SUBTYPE_IEEE_FLOAT` (`{00000003-0000-0010-8000-00aa00389b71}`).
const SUBTYPE_IEEE_FLOAT: GUID = GUID::from_u128(0x0000_0003_0000_0010_8000_00aa_0038_9b71);

use crate::audio::{
    AudioDeviceInfo, HighPassFilter, LinearResampler, LocalAec, PcmPacketizer, SampleFormat, StreamFormat,
    TARGET_SAMPLE_RATE, match_device, mix_to_mono_f32,
};

/// Callback invoked for each 24 kHz mono PCM16 wire packet (2732-char base64)
/// along with its normalized RMS signal level (`0.0..=1.0`).
pub type PacketCallback = Arc<dyn Fn(&str, String, f32) + Send + Sync>;

/// Optional callback invoked when the active capture device changes (e.g.
/// hot-plug recovery) or when an unrecoverable error terminates capture.
pub type StatusCallback = Arc<dyn Fn(&str, &str, &str) + Send + Sync>;

/// Configuration for a single native WASAPI capture session.
#[derive(Clone, Debug)]
pub struct CaptureConfig {
    pub stream_id: String,
    pub device_id: Option<String>,
    pub device_label: Option<String>,
    /// Enable system loopback + local AEC to cancel speaker/TTS playback.
    pub echo_cancel: bool,
    /// Optional PID for Win10 20348+/Win11 Process Loopback (if `None`, uses
    /// universal endpoint loopback; if `Some((pid, include))`, attempts
    /// Process Loopback first and falls back smoothly to endpoint loopback).
    pub process_loopback: Option<(u32, bool)>,
}

/// Summary returned immediately when `NativeAudioService::start` succeeds.
#[derive(Clone, Debug)]
pub struct StartInfo {
    pub mode: &'static str,
    pub device_id: String,
    pub device_name: String,
    pub sample_rate: u32,
    pub low_latency: bool,
    pub loopback_mode: &'static str,
}

struct ComGuard {
    should_uninit: bool,
}
impl ComGuard {
    fn init() -> Self {
        // SAFETY: per-thread COM MTA initialization; only balance with CoUninitialize
        // when CoInitializeEx succeeded (S_OK or S_FALSE). On RPC_E_CHANGED_MODE the
        // thread already owns another COM apartment (e.g. Tauri's STA) that we must
        // not tear down.
        let hr = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) };
        Self {
            should_uninit: hr == S_OK || hr == S_FALSE,
        }
    }
}
impl Drop for ComGuard {
    fn drop(&mut self) {
        if self.should_uninit {
            // SAFETY: balances a matching S_OK / S_FALSE `CoInitializeEx` on this thread.
            unsafe {
                CoUninitialize();
            }
        }
    }
}

struct EventHandle(HANDLE);
impl EventHandle {
    fn create(manual_reset: bool) -> Result<Self, String> {
        // SAFETY: creates an unnamed Win32 event object owned by this RAII wrapper.
        let h = unsafe { CreateEventW(None, manual_reset, false, PCWSTR::null()) }
            .map_err(|e| format!("wasapi: CreateEventW: {e}"))?;
        Ok(Self(h))
    }

    fn signal(&self) {
        // SAFETY: handle is valid for the lifetime of `self`.
        unsafe {
            let _ = SetEvent(self.0);
        }
    }

    fn raw(&self) -> HANDLE {
        self.0
    }
}
// SAFETY: Win32 event HANDLEs are thread-safe kernel objects.
unsafe impl Send for EventHandle {}
unsafe impl Sync for EventHandle {}

impl Drop for EventHandle {
    fn drop(&mut self) {
        if !self.0.is_invalid() {
            // SAFETY: owns the handle created in `create`.
            unsafe {
                let _ = CloseHandle(self.0);
            }
        }
    }
}

/// Ephemeral bounded ring buffer holding resampled 24 kHz mono far-end loopback
/// samples purely in RAM. Zeroed unconditionally on drop and clear.
struct LoopbackRing {
    buf: Mutex<VecDeque<f32>>,
    max_samples: usize,
}

impl LoopbackRing {
    fn new(max_samples: usize) -> Self {
        Self {
            buf: Mutex::new(VecDeque::with_capacity(max_samples)),
            max_samples,
        }
    }

    fn push(&self, samples: &[f32]) {
        if samples.is_empty() {
            return;
        }
        let Ok(mut q) = self.buf.lock() else { return };
        for &s in samples {
            if q.len() >= self.max_samples {
                q.pop_front();
            }
            q.push_back(s);
        }
    }

    /// Pop exactly `count` aligned reference samples, padding with silence (`0.0`)
    /// if the render endpoint is currently silent/idle.
    fn pop_into(&self, count: usize, out: &mut Vec<f32>) {
        out.clear();
        out.reserve(count);
        if let Ok(mut q) = self.buf.lock() {
            // Trim stale excess latency beyond ~120 ms so echo stays tightly aligned.
            let max_backlog = count.saturating_add(TARGET_SAMPLE_RATE as usize / 8);
            while q.len() > max_backlog {
                q.pop_front();
            }
            let take = count.min(q.len());
            for _ in 0..take {
                out.push(q.pop_front().unwrap_or(0.0));
            }
        }
        if out.len() < count {
            out.resize(count, 0.0);
        }
    }

    fn clear(&self) {
        if let Ok(mut q) = self.buf.lock() {
            for v in q.iter_mut() {
                *v = 0.0;
            }
            q.clear();
        }
    }
}

impl Drop for LoopbackRing {
    fn drop(&mut self) {
        self.clear();
    }
}

/// Device route-change listener registered with `IMMDeviceEnumerator`.
/// Signals the capture/loopback workers to rebuild streams on unplug, replug,
/// default device switch, or sleep/wake invalidation.
#[implement(IMMNotificationClient)]
struct RouteChangeNotifier {
    capture_dirty: Arc<AtomicBool>,
    render_dirty: Arc<AtomicBool>,
    wake_capture: Arc<EventHandle>,
}

impl IMMNotificationClient_Impl for RouteChangeNotifier_Impl {
    fn OnDeviceStateChanged(&self, _pwstrdeviceid: &PCWSTR, _dwnewstate: DEVICE_STATE) -> WinResult<()> {
        self.capture_dirty.store(true, Ordering::Release);
        self.render_dirty.store(true, Ordering::Release);
        self.wake_capture.signal();
        Ok(())
    }

    fn OnDeviceAdded(&self, _pwstrdeviceid: &PCWSTR) -> WinResult<()> {
        self.capture_dirty.store(true, Ordering::Release);
        self.wake_capture.signal();
        Ok(())
    }

    fn OnDeviceRemoved(&self, _pwstrdeviceid: &PCWSTR) -> WinResult<()> {
        self.capture_dirty.store(true, Ordering::Release);
        self.render_dirty.store(true, Ordering::Release);
        self.wake_capture.signal();
        Ok(())
    }

    fn OnDefaultDeviceChanged(&self, flow: EDataFlow, role: ERole, _pwstrdefaultdeviceid: &PCWSTR) -> WinResult<()> {
        if role == eConsole {
            if flow == eCapture {
                self.capture_dirty.store(true, Ordering::Release);
                self.wake_capture.signal();
            } else if flow == eRender {
                self.render_dirty.store(true, Ordering::Release);
            }
        }
        Ok(())
    }

    fn OnPropertyValueChanged(&self, _pwstrdeviceid: &PCWSTR, _key: &PROPERTYKEY) -> WinResult<()> {
        Ok(())
    }
}

/// MTA-agile COM pointer wrapper for transferring an activated `IAudioClient`
/// from the `ActivateAudioInterfaceAsync` completion callback back to our MTA
/// loopback worker thread.
struct SendAudioClient(IAudioClient);
// SAFETY: both the callback and loopback worker run in the process MTA
// (`COINIT_MULTITHREADED`), so `IAudioClient` is safe to transfer across threads.
unsafe impl Send for SendAudioClient {}

/// Completion handler for `ActivateAudioInterfaceAsync` (Process Loopback).
#[implement(IActivateAudioInterfaceCompletionHandler)]
struct ProcessLoopbackActivator {
    done: Arc<(Mutex<Option<WinResult<SendAudioClient>>>, Condvar)>,
}

impl IActivateAudioInterfaceCompletionHandler_Impl for ProcessLoopbackActivator_Impl {
    fn ActivateCompleted(
        &self,
        operation: windows::core::Ref<'_, IActivateAudioInterfaceAsyncOperation>,
    ) -> WinResult<()> {
        let outcome: WinResult<SendAudioClient> = (|| unsafe {
            let op = operation
                .as_ref()
                .ok_or_else(|| windows::core::Error::from_hresult(windows::Win32::Foundation::E_POINTER))?;
            let mut hr = S_OK;
            let mut activated = None;
            op.GetActivateResult(&mut hr, &mut activated)?;
            hr.ok()?;
            let unk = activated
                .ok_or_else(|| windows::core::Error::from_hresult(windows::Win32::Foundation::E_NOINTERFACE))?;
            unk.cast::<IAudioClient>().map(SendAudioClient)
        })();
        let (lock, cv) = &*self.done;
        if let Ok(mut guard) = lock.lock() {
            *guard = Some(outcome);
            cv.notify_all();
        }
        Ok(())
    }
}

/// Enumerate active WASAPI audio capture (microphone) endpoints.
pub fn list_capture_devices() -> Result<Vec<AudioDeviceInfo>, String> {
    let _com = ComGuard::init();
    unsafe {
        let enumerator: IMMDeviceEnumerator = CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL)
            .map_err(|e| format!("wasapi: IMMDeviceEnumerator: {e}"))?;
        let default_id = enumerator
            .GetDefaultAudioEndpoint(eCapture, eConsole)
            .ok()
            .and_then(|d| device_id_string(&d));
        let collection = enumerator
            .EnumAudioEndpoints(eCapture, DEVICE_STATE_ACTIVE)
            .map_err(|e| format!("wasapi: EnumAudioEndpoints: {e}"))?;
        let count = collection.GetCount().map_err(|e| format!("wasapi: GetCount: {e}"))?;
        let mut out = Vec::with_capacity(count as usize);
        for i in 0..count {
            let Ok(dev) = collection.Item(i) else { continue };
            let Some(id) = device_id_string(&dev) else { continue };
            let name = device_friendly_name(&dev).unwrap_or_else(|| format!("Microphone {}", i + 1));
            let is_default = default_id.as_deref() == Some(id.as_str());
            out.push(AudioDeviceInfo { id, name, is_default });
        }
        Ok(out)
    }
}

unsafe fn device_id_string(dev: &IMMDevice) -> Option<String> {
    let raw: PWSTR = unsafe { dev.GetId().ok()? };
    let s = unsafe { raw.to_string().ok() };
    unsafe {
        CoTaskMemFree(Some(raw.0.cast()));
    }
    s
}

unsafe fn device_friendly_name(dev: &IMMDevice) -> Option<String> {
    let store = unsafe { dev.OpenPropertyStore(STGM_READ).ok()? };
    let mut prop = unsafe { store.GetValue(&PKEY_Device_FriendlyName).ok()? };
    let text = prop.to_string();
    unsafe {
        let _ = PropVariantClear(&mut prop);
    }
    let trimmed = text.trim();
    if trimmed.is_empty() {
        None
    } else {
        Some(trimmed.to_string())
    }
}

/// Parse a WASAPI `WAVEFORMATEX` / `WAVEFORMATEXTENSIBLE` mix format.
unsafe fn parse_wave_format(ptr: *const WAVEFORMATEX) -> Result<StreamFormat, String> {
    if ptr.is_null() {
        return Err("wasapi: null WAVEFORMATEX".into());
    }
    let wf = unsafe { &*ptr };
    let sample_rate = wf.nSamplesPerSec;
    let channels = wf.nChannels;
    let bits = wf.wBitsPerSample;
    let tag = wf.wFormatTag as u32;

    let format = if tag == WAVE_FORMAT_IEEE_FLOAT {
        SampleFormat::Float32
    } else if tag == WAVE_FORMAT_PCM {
        match bits {
            16 => SampleFormat::Int16,
            24 => SampleFormat::Int24,
            32 => SampleFormat::Int32,
            other => return Err(format!("wasapi: unsupported PCM bit depth {other}")),
        }
    } else if tag == WAVE_FORMAT_EXTENSIBLE {
        let ext = unsafe { &*(ptr.cast::<WAVEFORMATEXTENSIBLE>()) };
        let sub = ext.SubFormat;
        if sub == SUBTYPE_IEEE_FLOAT {
            SampleFormat::Float32
        } else if sub == KSDATAFORMAT_SUBTYPE_PCM {
            match bits {
                16 => SampleFormat::Int16,
                24 => SampleFormat::Int24,
                32 => SampleFormat::Int32,
                other => return Err(format!("wasapi: unsupported extensible PCM bit depth {other}")),
            }
        } else {
            return Err(format!("wasapi: unsupported extensible subtype {sub:?}"));
        }
    } else {
        return Err(format!("wasapi: unsupported wave format tag {tag}"));
    };

    Ok(StreamFormat {
        sample_rate,
        channels,
        format,
    })
}

struct OpenedCapture {
    client: IAudioClient,
    capture: IAudioCaptureClient,
    format: StreamFormat,
    device_id: String,
    device_name: String,
    low_latency: bool,
}

unsafe fn select_capture_device(
    enumerator: &IMMDeviceEnumerator,
    requested_id: Option<&str>,
    requested_label: Option<&str>,
) -> Result<(IMMDevice, String, String), String> {
    let has_specific =
        requested_id.is_some_and(|s| !s.trim().is_empty()) || requested_label.is_some_and(|s| !s.trim().is_empty());

    if has_specific {
        let devices = list_capture_devices()?;
        let chosen =
            match_device(&devices, requested_id, requested_label).ok_or_else(|| "device_not_found".to_string())?;
        let wide: Vec<u16> = chosen.id.encode_utf16().chain(std::iter::once(0)).collect();
        let dev = unsafe { enumerator.GetDevice(PCWSTR(wide.as_ptr())) }.map_err(|_| "device_not_found".to_string())?;
        return Ok((dev, chosen.id.clone(), chosen.name.clone()));
    }

    let dev = unsafe { enumerator.GetDefaultAudioEndpoint(eCapture, eConsole) }
        .map_err(|e| format!("wasapi: no default capture device: {e}"))?;
    let id = unsafe { device_id_string(&dev) }.unwrap_or_default();
    let name = unsafe { device_friendly_name(&dev) }.unwrap_or_else(|| "System Default Microphone".into());
    Ok((dev, id, name))
}

unsafe fn open_capture_stream(
    enumerator: &IMMDeviceEnumerator,
    requested_id: Option<&str>,
    requested_label: Option<&str>,
    data_event: HANDLE,
) -> Result<OpenedCapture, String> {
    let (device, device_id, device_name) = unsafe { select_capture_device(enumerator, requested_id, requested_label) }?;
    let client: IAudioClient = unsafe { device.Activate(CLSCTX_ALL, None) }
        .map_err(|e| format!("wasapi: activate capture IAudioClient: {e}"))?;
    let mix_ptr = unsafe { client.GetMixFormat() }.map_err(|e| format!("wasapi: GetMixFormat: {e}"))?;
    let format = unsafe { parse_wave_format(mix_ptr) };

    let mut low_latency = false;
    let init_res = (|| -> Result<(), String> {
        let _ = format.as_ref().map_err(|e| e.clone())?;
        // Prefer IAudioClient3 low-latency event-driven shared mode when supported.
        if let Ok(client3) = client.cast::<IAudioClient3>() {
            let mut default_period = 0u32;
            let mut fundamental_period = 0u32;
            let mut min_period = 0u32;
            let mut max_period = 0u32;
            if unsafe {
                client3.GetSharedModeEnginePeriod(
                    mix_ptr,
                    &mut default_period,
                    &mut fundamental_period,
                    &mut min_period,
                    &mut max_period,
                )
            }
            .is_ok()
                && min_period > 0
            {
                // Target ~10 ms period (aligned to fundamental_period, clamped to [min, default]).
                let target_10ms = (format.as_ref().unwrap().sample_rate / 100).max(min_period);
                let aligned = if fundamental_period > 0 {
                    let mult = target_10ms.div_ceil(fundamental_period);
                    (mult * fundamental_period).clamp(min_period, default_period.max(min_period))
                } else {
                    min_period
                };
                if unsafe {
                    client3.InitializeSharedAudioStream(AUDCLNT_STREAMFLAGS_EVENTCALLBACK, aligned, mix_ptr, None)
                }
                .is_ok()
                {
                    low_latency = true;
                    return Ok(());
                }
            }
        }
        // Universal fallback: standard WASAPI event-driven shared mode (20 ms buffer).
        unsafe {
            client.Initialize(
                AUDCLNT_SHAREMODE_SHARED,
                AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
                200_000, // 20 ms in 100-ns units
                0,
                mix_ptr,
                None,
            )
        }
        .map_err(|e| format!("wasapi: capture Initialize: {e}"))
    })();

    unsafe {
        CoTaskMemFree(Some(mix_ptr.cast()));
    }
    init_res?;
    let format = format?;

    unsafe { client.SetEventHandle(data_event) }.map_err(|e| format!("wasapi: SetEventHandle: {e}"))?;
    let capture: IAudioCaptureClient =
        unsafe { client.GetService() }.map_err(|e| format!("wasapi: capture GetService: {e}"))?;
    unsafe { client.Start() }.map_err(|e| format!("wasapi: capture Start: {e}"))?;

    Ok(OpenedCapture {
        client,
        capture,
        format,
        device_id,
        device_name,
        low_latency,
    })
}

struct OpenedLoopback {
    client: IAudioClient,
    capture: IAudioCaptureClient,
    format: StreamFormat,
    mode: &'static str,
}

/// Attempt Win10 Build 20348+ / Win11 Process Loopback for a specific PID,
/// returning `None` cleanly on older Windows builds or permission refusal.
unsafe fn try_open_process_loopback(pid: u32, include_tree: bool) -> Option<OpenedLoopback> {
    if pid == 0 {
        return None;
    }
    let activation = AUDIOCLIENT_ACTIVATION_PARAMS {
        ActivationType: AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK,
        Anonymous: AUDIOCLIENT_ACTIVATION_PARAMS_0 {
            ProcessLoopbackParams: AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS {
                TargetProcessId: pid,
                ProcessLoopbackMode: if include_tree {
                    PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE
                } else {
                    PROCESS_LOOPBACK_MODE_EXCLUDE_TARGET_PROCESS_TREE
                },
            },
        },
    };
    // Allocate the VT_BLOB payload on the COM task heap so `PROPVARIANT::drop`
    // (`PropVariantClear` -> `CoTaskMemFree`) always frees valid COM memory
    // instead of attempting to free a stack address (`0xC0000374` heap corruption).
    let size = std::mem::size_of::<AUDIOCLIENT_ACTIVATION_PARAMS>();
    let blob_ptr = unsafe { CoTaskMemAlloc(size) }.cast::<AUDIOCLIENT_ACTIVATION_PARAMS>();
    if blob_ptr.is_null() {
        return None;
    }
    // SAFETY: `blob_ptr` is non-null, properly aligned for COM heap allocations,
    // and sized for `AUDIOCLIENT_ACTIVATION_PARAMS`; ownership transfers to `prop`.
    unsafe {
        std::ptr::write(blob_ptr, activation);
    }
    let mut prop = PROPVARIANT::default();
    let inner = PROPVARIANT_0_0 {
        vt: VT_BLOB,
        wReserved1: 0,
        wReserved2: 0,
        wReserved3: 0,
        Anonymous: windows::Win32::System::Com::StructuredStorage::PROPVARIANT_0_0_0 {
            blob: BLOB {
                cbSize: size as u32,
                pBlobData: blob_ptr.cast(),
            },
        },
    };
    prop.Anonymous = PROPVARIANT_0 {
        Anonymous: std::mem::ManuallyDrop::new(inner),
    };

    let done = Arc::new((Mutex::new(None), Condvar::new()));
    let handler: IActivateAudioInterfaceCompletionHandler = ProcessLoopbackActivator { done: done.clone() }.into();

    let _op = unsafe {
        ActivateAudioInterfaceAsync(
            VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK,
            &IAudioClient::IID,
            Some(&prop),
            &handler,
        )
    }
    .ok()?;

    let client = {
        let (lock, cv) = &*done;
        let guard = lock.lock().ok()?;
        let (mut guard, _) = cv
            .wait_timeout_while(guard, Duration::from_millis(400), |g| g.is_none())
            .ok()?;
        guard.take()?.ok()?.0
    };

    // Process loopback uses caller-supplied format (24 kHz mono PCM16 directly!).
    let wf = WAVEFORMATEX {
        wFormatTag: WAVE_FORMAT_PCM as u16,
        nChannels: 1,
        nSamplesPerSec: TARGET_SAMPLE_RATE,
        nAvgBytesPerSec: TARGET_SAMPLE_RATE * 2,
        nBlockAlign: 2,
        wBitsPerSample: 16,
        cbSize: 0,
    };
    unsafe {
        client
            .Initialize(
                AUDCLNT_SHAREMODE_SHARED,
                AUDCLNT_STREAMFLAGS_LOOPBACK,
                200_000,
                0,
                &wf,
                None,
            )
            .ok()?;
    }
    let capture: IAudioCaptureClient = unsafe { client.GetService().ok()? };
    unsafe { client.Start().ok()? };
    Some(OpenedLoopback {
        client,
        capture,
        format: StreamFormat {
            sample_rate: TARGET_SAMPLE_RATE,
            channels: 1,
            format: SampleFormat::Int16,
        },
        mode: "process_loopback",
    })
}

/// Open universal WASAPI system render loopback (`eRender`, `eConsole`).
unsafe fn open_endpoint_loopback(enumerator: &IMMDeviceEnumerator) -> Result<OpenedLoopback, String> {
    let dev = unsafe { enumerator.GetDefaultAudioEndpoint(eRender, eConsole) }
        .map_err(|e| format!("wasapi: no default render device: {e}"))?;
    let client: IAudioClient = unsafe { dev.Activate(CLSCTX_ALL, None) }
        .map_err(|e| format!("wasapi: activate loopback IAudioClient: {e}"))?;
    let mix_ptr = unsafe { client.GetMixFormat() }.map_err(|e| format!("wasapi: loopback GetMixFormat: {e}"))?;
    let format = unsafe { parse_wave_format(mix_ptr) };
    let init = unsafe {
        client.Initialize(
            AUDCLNT_SHAREMODE_SHARED,
            AUDCLNT_STREAMFLAGS_LOOPBACK,
            200_000,
            0,
            mix_ptr,
            None,
        )
    }
    .map_err(|e| format!("wasapi: loopback Initialize: {e}"));
    unsafe {
        CoTaskMemFree(Some(mix_ptr.cast()));
    }
    init?;
    let format = format?;
    let capture: IAudioCaptureClient =
        unsafe { client.GetService() }.map_err(|e| format!("wasapi: loopback GetService: {e}"))?;
    unsafe { client.Start() }.map_err(|e| format!("wasapi: loopback Start: {e}"))?;
    Ok(OpenedLoopback {
        client,
        capture,
        format,
        mode: "endpoint_loopback",
    })
}

/// Drain all currently queued WASAPI packets from `capture` into `out_mono`.
unsafe fn drain_capture_packets(
    capture: &IAudioCaptureClient,
    format: StreamFormat,
    out_mono: &mut Vec<f32>,
) -> Result<(), windows::core::Error> {
    let bps = match format.format {
        SampleFormat::Float32 | SampleFormat::Int32 => 4usize,
        SampleFormat::Int16 => 2usize,
        SampleFormat::Int24 => 3usize,
    };
    let frame_bytes = format.channels.max(1) as usize * bps;

    loop {
        let next = unsafe { capture.GetNextPacketSize()? };
        if next == 0 {
            break;
        }
        let mut data_ptr: *mut u8 = std::ptr::null_mut();
        let mut frames = 0u32;
        let mut flags = 0u32;
        unsafe {
            capture.GetBuffer(&mut data_ptr, &mut frames, &mut flags, None, None)?;
        }
        if frames > 0 {
            if (flags & AUDCLNT_BUFFERFLAGS_SILENT.0 as u32) != 0 || data_ptr.is_null() {
                out_mono.resize(out_mono.len() + frames as usize, 0.0);
            } else {
                let byte_len = frames as usize * frame_bytes;
                // SAFETY: WASAPI guarantees `data_ptr` is valid for `frames * frame_bytes` until ReleaseBuffer.
                let slice = unsafe { std::slice::from_raw_parts(data_ptr, byte_len) };
                mix_to_mono_f32(slice, format, out_mono);
            }
        }
        unsafe {
            capture.ReleaseBuffer(frames)?;
        }
    }
    Ok(())
}

struct ActiveSession {
    stream_id: String,
    stop_flag: Arc<AtomicBool>,
    stop_event: Arc<EventHandle>,
    capture_thread: Option<JoinHandle<()>>,
    loopback_thread: Option<JoinHandle<()>>,
    ring: Arc<LoopbackRing>,
}

impl ActiveSession {
    fn shutdown_inner(&mut self) {
        self.stop_flag.store(true, Ordering::Release);
        self.stop_event.signal();
        if let Some(h) = self.capture_thread.take() {
            let _ = h.join();
        }
        if let Some(h) = self.loopback_thread.take() {
            let _ = h.join();
        }
        self.ring.clear();
    }

    fn shutdown(mut self) {
        self.shutdown_inner();
    }
}

impl Drop for ActiveSession {
    fn drop(&mut self) {
        self.shutdown_inner();
    }
}

#[derive(Default)]
struct ServiceState {
    active: Option<ActiveSession>,
    /// Monotonic generation bumped on every `start()` and matching `stop()`,
    /// ensuring concurrent `start()`/`stop()` calls can never install an
    /// outdated session or leak capture/loopback worker threads.
    generation: u64,
    pending_stream_id: Option<String>,
}

/// Thread-safe singleton service owning the active native WASAPI capture +
/// loopback + local AEC session (managed by Tauri state or standalone tests).
pub struct NativeAudioService {
    state: Mutex<ServiceState>,
    packets_sent: Arc<AtomicU64>,
}

impl Default for NativeAudioService {
    fn default() -> Self {
        Self::new()
    }
}

impl NativeAudioService {
    pub fn new() -> Self {
        Self {
            state: Mutex::new(ServiceState::default()),
            packets_sent: Arc::new(AtomicU64::new(0)),
        }
    }

    pub fn list_devices(&self) -> Result<Vec<AudioDeviceInfo>, String> {
        list_capture_devices()
    }

    pub fn packets_sent(&self) -> u64 {
        self.packets_sent.load(Ordering::Relaxed)
    }

    /// Stop any running session (or only the matching `stream_id` if provided).
    pub fn stop(&self, stream_id: Option<&str>) {
        let prev = {
            let mut st = self.state.lock().unwrap_or_else(|e| e.into_inner());
            let matches_active = match (&st.active, stream_id) {
                (Some(s), Some(target)) => s.stream_id == target,
                (Some(_), None) => true,
                (None, _) => false,
            };
            let matches_pending = match (&st.pending_stream_id, stream_id) {
                (Some(p), Some(target)) => p == target,
                (_, None) => true,
                (None, _) => false,
            };
            if stream_id.is_none() || matches_active || matches_pending {
                st.generation = st.generation.wrapping_add(1);
            }
            if matches_pending {
                st.pending_stream_id = None;
            }
            if matches_active { st.active.take() } else { None }
        };
        if let Some(session) = prev {
            session.shutdown();
        }
    }

    fn clear_pending_if_current(&self, my_gen: u64) {
        let mut st = self.state.lock().unwrap_or_else(|e| e.into_inner());
        if st.generation == my_gen {
            st.pending_stream_id = None;
        }
    }

    /// Start native WASAPI mic capture (and optional loopback + local AEC).
    /// Blocks briefly until the capture stream is initialized and started so
    /// device errors (`device_not_found`, etc.) are reported synchronously.
    pub fn start(
        &self,
        config: CaptureConfig,
        on_packet: PacketCallback,
        on_status: Option<StatusCallback>,
    ) -> Result<StartInfo, String> {
        let (my_gen, prev) = {
            let mut st = self.state.lock().unwrap_or_else(|e| e.into_inner());
            st.generation = st.generation.wrapping_add(1);
            let next_gen = st.generation;
            st.pending_stream_id = Some(config.stream_id.clone());
            (next_gen, st.active.take())
        };
        if let Some(session) = prev {
            session.shutdown();
        }

        let stop_flag = Arc::new(AtomicBool::new(false));
        let stop_event = match EventHandle::create(true) {
            Ok(ev) => Arc::new(ev),
            Err(err) => {
                self.clear_pending_if_current(my_gen);
                return Err(err);
            }
        };
        let capture_dirty = Arc::new(AtomicBool::new(false));
        let render_dirty = Arc::new(AtomicBool::new(false));
        let ring = Arc::new(LoopbackRing::new(TARGET_SAMPLE_RATE as usize)); // 1s max RAM ring
        let packets_sent = self.packets_sent.clone();
        packets_sent.store(0, Ordering::Relaxed);

        let (ready_tx, ready_rx) = std::sync::mpsc::sync_channel::<Result<StartInfo, String>>(1);

        // Optional Stage 2 loopback reader thread (runs only when echo_cancel is enabled).
        let (lb_mode_tx, lb_mode_rx) = std::sync::mpsc::sync_channel::<&'static str>(1);
        let loopback_thread = if config.echo_cancel {
            let stop_flag_lb = stop_flag.clone();
            let render_dirty_lb = render_dirty.clone();
            let ring_lb = ring.clone();
            let proc_lb = config.process_loopback;
            match thread::Builder::new()
                .name("stardive-wasapi-loopback".into())
                .spawn(move || {
                    run_loopback_worker(stop_flag_lb, render_dirty_lb, ring_lb, proc_lb, lb_mode_tx);
                }) {
                Ok(h) => Some(h),
                Err(e) => {
                    self.clear_pending_if_current(my_gen);
                    return Err(format!("wasapi: spawn loopback thread: {e}"));
                }
            }
        } else {
            let _ = lb_mode_tx.send("off");
            None
        };

        let loopback_mode = lb_mode_rx.recv_timeout(Duration::from_millis(600)).unwrap_or("off");

        let stop_flag_cap = stop_flag.clone();
        let stop_event_cap = stop_event.clone();
        let capture_dirty_cap = capture_dirty.clone();
        let render_dirty_cap = render_dirty.clone();
        let ring_cap = ring.clone();
        let cfg_cap = config.clone();

        let capture_thread = match thread::Builder::new()
            .name("stardive-wasapi-mic".into())
            .spawn(move || {
                run_capture_worker(
                    cfg_cap,
                    loopback_mode,
                    stop_flag_cap,
                    stop_event_cap,
                    capture_dirty_cap,
                    render_dirty_cap,
                    ring_cap,
                    packets_sent,
                    on_packet,
                    on_status,
                    ready_tx,
                );
            }) {
            Ok(h) => h,
            Err(e) => {
                stop_flag.store(true, Ordering::Release);
                stop_event.signal();
                if let Some(lb) = loopback_thread {
                    let _ = lb.join();
                }
                ring.clear();
                self.clear_pending_if_current(my_gen);
                return Err(format!("wasapi: spawn capture thread: {e}"));
            }
        };

        let start_info = match ready_rx.recv_timeout(Duration::from_secs(3)) {
            Ok(Ok(info)) => info,
            Ok(Err(err)) => {
                stop_flag.store(true, Ordering::Release);
                stop_event.signal();
                let _ = capture_thread.join();
                if let Some(lb) = loopback_thread {
                    let _ = lb.join();
                }
                ring.clear();
                self.clear_pending_if_current(my_gen);
                return Err(err);
            }
            Err(_) => {
                stop_flag.store(true, Ordering::Release);
                stop_event.signal();
                let _ = capture_thread.join();
                if let Some(lb) = loopback_thread {
                    let _ = lb.join();
                }
                ring.clear();
                self.clear_pending_if_current(my_gen);
                return Err("wasapi: capture startup timed out".into());
            }
        };

        let session = ActiveSession {
            stream_id: config.stream_id,
            stop_flag,
            stop_event,
            capture_thread: Some(capture_thread),
            loopback_thread,
            ring,
        };
        let (superseded, to_shutdown) = {
            let mut st = self.state.lock().unwrap_or_else(|e| e.into_inner());
            if st.generation != my_gen {
                (true, Some(session))
            } else {
                st.pending_stream_id = None;
                (false, st.active.replace(session))
            }
        };
        if let Some(old) = to_shutdown {
            old.shutdown();
        }
        if superseded {
            return Err("wasapi: capture superseded before start completed".into());
        }
        Ok(start_info)
    }
}

fn run_loopback_worker(
    stop_flag: Arc<AtomicBool>,
    render_dirty: Arc<AtomicBool>,
    ring: Arc<LoopbackRing>,
    process_loopback: Option<(u32, bool)>,
    mode_tx: std::sync::mpsc::SyncSender<&'static str>,
) {
    let _com = ComGuard::init();
    let enumerator: Option<IMMDeviceEnumerator> =
        unsafe { CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL).ok() };

    let open_any = || -> Option<OpenedLoopback> {
        if let Some((pid, include)) = process_loopback
            && let Some(lb) = unsafe { try_open_process_loopback(pid, include) }
        {
            return Some(lb);
        }
        enumerator
            .as_ref()
            .and_then(|e| unsafe { open_endpoint_loopback(e).ok() })
    };

    let mut current = open_any();
    let _ = mode_tx.send(current.as_ref().map_or("unavailable", |c| c.mode));

    let mut resampler = current
        .as_ref()
        .map(|c| LinearResampler::new(c.format.sample_rate, TARGET_SAMPLE_RATE))
        .unwrap_or_else(|| LinearResampler::new(TARGET_SAMPLE_RATE, TARGET_SAMPLE_RATE));
    let mut mono = Vec::with_capacity(2048);
    let mut resampled = Vec::with_capacity(2048);

    while !stop_flag.load(Ordering::Acquire) {
        if render_dirty.swap(false, Ordering::AcqRel) || current.is_none() {
            if let Some(old) = current.take() {
                unsafe {
                    let _ = old.client.Stop();
                }
            }
            ring.clear();
            current = open_any();
            if let Some(c) = current.as_ref() {
                resampler.reset(c.format.sample_rate);
            } else {
                thread::sleep(Duration::from_millis(120));
                continue;
            }
        }

        if let Some(lb) = current.as_ref() {
            mono.clear();
            match unsafe { drain_capture_packets(&lb.capture, lb.format, &mut mono) } {
                Ok(()) => {
                    if !mono.is_empty() {
                        resampled.clear();
                        resampler.process(&mono, &mut resampled);
                        ring.push(&resampled);
                    }
                }
                Err(e) if e.code() == AUDCLNT_E_DEVICE_INVALIDATED => {
                    render_dirty.store(true, Ordering::Release);
                    continue;
                }
                Err(_) => {
                    render_dirty.store(true, Ordering::Release);
                    continue;
                }
            }
        }
        thread::sleep(Duration::from_millis(10));
    }

    if let Some(old) = current.take() {
        unsafe {
            let _ = old.client.Stop();
        }
    }
    ring.clear();
}

#[allow(clippy::too_many_arguments)]
fn run_capture_worker(
    config: CaptureConfig,
    loopback_mode: &'static str,
    stop_flag: Arc<AtomicBool>,
    stop_event: Arc<EventHandle>,
    capture_dirty: Arc<AtomicBool>,
    render_dirty: Arc<AtomicBool>,
    ring: Arc<LoopbackRing>,
    packets_sent: Arc<AtomicU64>,
    on_packet: PacketCallback,
    on_status: Option<StatusCallback>,
    ready_tx: std::sync::mpsc::SyncSender<Result<StartInfo, String>>,
) {
    let _com = ComGuard::init();
    let enumerator: IMMDeviceEnumerator = match unsafe { CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL) } {
        Ok(e) => e,
        Err(e) => {
            let _ = ready_tx.send(Err(format!("wasapi: IMMDeviceEnumerator: {e}")));
            return;
        }
    };

    let data_event = match EventHandle::create(false) {
        Ok(ev) => Arc::new(ev),
        Err(e) => {
            let _ = ready_tx.send(Err(e));
            return;
        }
    };

    // Register hot-plug / default-device change notifier (non-fatal if registration fails).
    let notifier: IMMNotificationClient = RouteChangeNotifier {
        capture_dirty: capture_dirty.clone(),
        render_dirty: render_dirty.clone(),
        wake_capture: data_event.clone(),
    }
    .into();
    let notifier_registered = unsafe { enumerator.RegisterEndpointNotificationCallback(&notifier).is_ok() };

    let initial = match unsafe {
        open_capture_stream(
            &enumerator,
            config.device_id.as_deref(),
            config.device_label.as_deref(),
            data_event.raw(),
        )
    } {
        Ok(cap) => cap,
        Err(e) => {
            if notifier_registered {
                unsafe {
                    let _ = enumerator.UnregisterEndpointNotificationCallback(&notifier);
                }
            }
            let _ = ready_tx.send(Err(e));
            return;
        }
    };

    let aec_active = config.echo_cancel && matches!(loopback_mode, "endpoint_loopback" | "process_loopback");
    let _ = ready_tx.send(Ok(StartInfo {
        mode: if aec_active { "wasapi_aec" } else { "wasapi" },
        device_id: initial.device_id.clone(),
        device_name: initial.device_name.clone(),
        sample_rate: initial.format.sample_rate,
        low_latency: initial.low_latency,
        loopback_mode,
    }));

    let mut resampler = LinearResampler::new(initial.format.sample_rate, TARGET_SAMPLE_RATE);
    let mut current = Some(initial);
    let mut high_pass = HighPassFilter::new(TARGET_SAMPLE_RATE, 100.0);
    let mut aec = LocalAec::new();
    let mut packetizer = PcmPacketizer::new();

    let mut mono = Vec::with_capacity(2048);
    let mut resampled = Vec::with_capacity(2048);
    let mut ref_buf = Vec::with_capacity(2048);

    let handles = [stop_event.raw(), data_event.raw()];

    while !stop_flag.load(Ordering::Acquire) {
        if capture_dirty.swap(false, Ordering::AcqRel) {
            if let Some(old) = current.take() {
                unsafe {
                    let _ = old.client.Stop();
                }
                // Drop the old IAudioCaptureClient/IAudioClient before reopening so
                // Bluetooth/USB drivers that reject overlapping clients can reinitialize.
            }
            // Retry route recovery with stepped backoff (100 ms -> 250 ms -> 500 ms -> 1 s -> 1 s)
            // because USB/Bluetooth endpoint switches often transiently fail right after arrival.
            const RECONNECT_BACKOFF_MS: [u32; 5] = [100, 250, 500, 1000, 1000];
            let stop_only = [stop_event.raw()];
            let mut reconnected = false;
            let mut last_err: Option<String> = None;
            for &delay_ms in &RECONNECT_BACKOFF_MS {
                let waited = unsafe { WaitForMultipleObjects(&stop_only, false, delay_ms) };
                if stop_flag.load(Ordering::Acquire) || waited == WAIT_OBJECT_0 {
                    break;
                }
                capture_dirty.store(false, Ordering::Release);
                match unsafe {
                    open_capture_stream(
                        &enumerator,
                        config.device_id.as_deref(),
                        config.device_label.as_deref(),
                        data_event.raw(),
                    )
                } {
                    Ok(rebuilt) => {
                        resampler.reset(rebuilt.format.sample_rate);
                        high_pass.reset();
                        aec.clear();
                        packetizer.clear();
                        ring.clear();
                        if let Some(cb) = &on_status {
                            cb(&config.stream_id, "reconnected", &rebuilt.device_name);
                        }
                        current = Some(rebuilt);
                        reconnected = true;
                        break;
                    }
                    Err(e) => {
                        last_err = Some(e);
                    }
                }
            }
            if stop_flag.load(Ordering::Acquire) {
                break;
            }
            if !reconnected {
                if let Some(cb) = &on_status {
                    cb(
                        &config.stream_id,
                        "error",
                        last_err.as_deref().unwrap_or("wasapi: capture reconnect failed"),
                    );
                }
                break;
            }
        }

        // Wait on either stop signal or WASAPI buffer-ready event (event-driven, zero spin).
        let wait = unsafe { WaitForMultipleObjects(&handles, false, 150) };
        if stop_flag.load(Ordering::Acquire) || wait == WAIT_OBJECT_0 {
            break;
        }
        if wait == WAIT_TIMEOUT && !capture_dirty.load(Ordering::Acquire) {
            continue;
        }

        let Some(cap) = current.as_ref() else {
            break;
        };
        mono.clear();
        match unsafe { drain_capture_packets(&cap.capture, cap.format, &mut mono) } {
            Ok(()) => {
                if mono.is_empty() {
                    continue;
                }
                resampled.clear();
                resampler.process(&mono, &mut resampled);
                high_pass.process_in_place(&mut resampled);
                if aec_active {
                    ring.pop_into(resampled.len(), &mut ref_buf);
                    aec.process_in_place(&mut resampled, &ref_buf);
                }
                packetizer.push(&resampled, |b64, rms| {
                    packets_sent.fetch_add(1, Ordering::Relaxed);
                    on_packet(&config.stream_id, b64, rms);
                });
            }
            Err(e) if e.code() == AUDCLNT_E_DEVICE_INVALIDATED => {
                capture_dirty.store(true, Ordering::Release);
            }
            Err(e) => {
                if let Some(cb) = &on_status {
                    cb(&config.stream_id, "error", &format!("wasapi: read failed: {e}"));
                }
                break;
            }
        }
    }

    if let Some(old) = current.take() {
        unsafe {
            let _ = old.client.Stop();
        }
    }
    aec.clear();
    packetizer.clear();
    ring.clear();
    if notifier_registered {
        unsafe {
            let _ = enumerator.UnregisterEndpointNotificationCallback(&notifier);
        }
    }
}
