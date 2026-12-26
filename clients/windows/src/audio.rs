//! OS-neutral Windows audio pipeline: format decoding, 100 Hz high-pass rumble
//! filter, streaming resampler to 24 kHz mono PCM16, local adaptive echo
//! cancellation (NLMS + coarse delay alignment + double-talk protection), and
//! fixed 1024-sample (2048-byte, 2732-char base64) packetization.
//!
//! Privacy: loopback reference samples exist only in ephemeral RAM buffers and
//! are explicitly zeroed on stop or device switch. They never touch disk and
//! never leave the local process.

use std::collections::VecDeque;

/// Target audio rate expected by the FireRedVAD live pipeline (24 kHz mono PCM16).
pub const TARGET_SAMPLE_RATE: u32 = 24_000;
/// Samples per legacy wire packet (1024 @ 24 kHz = 42.67 ms = 2048 bytes PCM16LE).
pub const PACKET_SAMPLES: usize = 1024;
/// Byte length of one legacy mono PCM16LE wire packet.
pub const PACKET_BYTES: usize = PACKET_SAMPLES * 2;
/// Base64 character length of one 2048-byte wire packet (`ceil(2048/3)*4`).
pub const PACKET_BASE64_LEN: usize = 2732;
/// Samples per direct WebSocket binary audio packet (480 @ 24 kHz = 20 ms).
pub const LIVE_PACKET_SAMPLES: usize = 480;
/// Byte length of one direct WebSocket 20 ms mono PCM16LE packet (960 bytes).
pub const LIVE_PACKET_BYTES: usize = LIVE_PACKET_SAMPLES * 2;

/// Sample encoding reported by WASAPI `WAVEFORMATEX` / `WAVEFORMATEXTENSIBLE`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SampleFormat {
    /// 32-bit IEEE floating point (`[-1.0, 1.0]`).
    Float32,
    /// Signed 16-bit integer little-endian PCM.
    Int16,
    /// Signed 24-bit integer little-endian PCM (3 bytes per sample).
    Int24,
    /// Signed 32-bit integer little-endian PCM (or 24-in-32 padded container).
    Int32,
}

/// Describes an active WASAPI hardware stream's sample format.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct StreamFormat {
    pub sample_rate: u32,
    pub channels: u16,
    pub format: SampleFormat,
}

/// Active capture telemetry exposed to UI / diagnostics.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AudioDeviceInfo {
    pub id: String,
    pub name: String,
    pub is_default: bool,
}

/// Hard upper bound (in samples) for resampled hardware-rate playback output
/// (`<= 8 seconds` at `hardware_sample_rate`).
pub fn max_render_pending_samples(hardware_sample_rate: u32) -> usize {
    (hardware_sample_rate.max(TARGET_SAMPLE_RATE) as usize).saturating_mul(8)
}

/// Push resampled output samples into `pending_out`, dropping the oldest samples
/// if the buffer would exceed `cap` so memory stays strictly bounded to `<= 8s`.
pub fn push_render_pending(pending_out: &mut VecDeque<f32>, samples: &[f32], cap: usize) {
    let cap = cap.max(1);
    if samples.len() >= cap {
        pending_out.clear();
        pending_out.extend(samples[samples.len() - cap..].iter().copied());
        return;
    }
    let total = pending_out.len() + samples.len();
    if total > cap {
        let drop_n = total - cap;
        pending_out.drain(0..drop_n);
    }
    pending_out.extend(samples.iter().copied());
}

/// Inspect the playback queue under lock before popping samples:
/// - When `flush_epoch != *seen_flush`, advances `*seen_flush` and returns `true`
///   WITHOUT popping from `queue` so samples pushed AFTER `flush()` (e.g. a new
///   utterance after barge-in) are never pulled into `in_scratch` and discarded.
/// - When `pending_out_len >= pending_out_cap`, pauses draining from `queue` to
///   respect the hardware-rate `<= 8s` bound.
pub fn pop_playback_batch(
    queue: &mut VecDeque<f32>,
    flush_epoch: u64,
    seen_flush: &mut u64,
    pending_out_len: usize,
    pending_out_cap: usize,
    max_take: usize,
    out: &mut Vec<f32>,
) -> bool {
    if flush_epoch != *seen_flush {
        *seen_flush = flush_epoch;
        return true;
    }
    out.clear();
    if pending_out_len >= pending_out_cap {
        return false;
    }
    let take = queue.len().min(max_take);
    for _ in 0..take {
        if let Some(s) = queue.pop_front() {
            out.push(s);
        }
    }
    false
}

/// Mix raw interleaved WASAPI bytes into mono `f32` samples in `[-1.0, 1.0]`.
///
/// Mirrors macOS `PCMConverter`: standard stereo averages L/R, while discrete
/// multi-channel (>2 ch) arrays take channel 0 so unused channels do not
/// attenuate or zero out the speech signal.
pub fn mix_to_mono_f32(raw: &[u8], fmt: StreamFormat, out: &mut Vec<f32>) {
    let ch = fmt.channels.max(1) as usize;
    let bps = match fmt.format {
        SampleFormat::Float32 => 4,
        SampleFormat::Int16 => 2,
        SampleFormat::Int24 => 3,
        SampleFormat::Int32 => 4,
    };
    let stride = ch * bps;
    if stride == 0 || raw.len() < stride {
        return;
    }
    let frames = raw.len() / stride;
    out.reserve(frames);
    let average_stereo = ch == 2;
    for f in 0..frames {
        let base = f * stride;
        let sample = if average_stereo {
            let l = read_sample(&raw[base..base + bps], fmt.format);
            let r = read_sample(&raw[base + bps..base + 2 * bps], fmt.format);
            0.5 * (l + r)
        } else {
            read_sample(&raw[base..base + bps], fmt.format)
        };
        out.push(sample.clamp(-1.0, 1.0));
    }
}

#[inline]
fn read_sample(bytes: &[u8], fmt: SampleFormat) -> f32 {
    match fmt {
        SampleFormat::Float32 => {
            let v = f32::from_le_bytes([bytes[0], bytes[1], bytes[2], bytes[3]]);
            if v.is_finite() { v } else { 0.0 }
        }
        SampleFormat::Int16 => i16::from_le_bytes([bytes[0], bytes[1]]) as f32 / 32768.0,
        SampleFormat::Int24 => {
            let sign = if bytes[2] & 0x80 != 0 { 0xFF } else { 0x00 };
            let v = i32::from_le_bytes([bytes[0], bytes[1], bytes[2], sign]);
            v as f32 / 8_388_608.0
        }
        SampleFormat::Int32 => i32::from_le_bytes([bytes[0], bytes[1], bytes[2], bytes[3]]) as f32 / 2_147_483_648.0,
    }
}

/// Second-order Butterworth high-pass biquad filter (100 Hz cutoff at 24 kHz)
/// to attenuate desk handling rumble and laptop fan hum before AEC and VAD.
#[derive(Debug, Clone)]
pub struct HighPassFilter {
    b0: f32,
    b1: f32,
    b2: f32,
    a1: f32,
    a2: f32,
    z1: f32,
    z2: f32,
}

impl HighPassFilter {
    pub fn new(sample_rate: u32, cutoff_hz: f32) -> Self {
        let fs = (sample_rate.max(8_000)) as f64;
        let fc = (cutoff_hz as f64).clamp(10.0, fs * 0.45);
        let w0 = 2.0 * std::f64::consts::PI * fc / fs;
        let cos_w0 = w0.cos();
        let sin_w0 = w0.sin();
        let q = std::f64::consts::FRAC_1_SQRT_2; // Butterworth Q = 0.7071
        let alpha = sin_w0 / (2.0 * q);
        let a0 = 1.0 + alpha;
        Self {
            b0: (((1.0 + cos_w0) * 0.5) / a0) as f32,
            b1: (-(1.0 + cos_w0) / a0) as f32,
            b2: (((1.0 + cos_w0) * 0.5) / a0) as f32,
            a1: ((-2.0 * cos_w0) / a0) as f32,
            a2: ((1.0 - alpha) / a0) as f32,
            z1: 0.0,
            z2: 0.0,
        }
    }

    pub fn process_in_place(&mut self, samples: &mut [f32]) {
        for x in samples.iter_mut() {
            let input = *x;
            let y = self.b0 * input + self.z1;
            self.z1 = self.b1 * input - self.a1 * y + self.z2;
            self.z2 = self.b2 * input - self.a2 * y;
            *x = y;
        }
    }

    pub fn reset(&mut self) {
        self.z1 = 0.0;
        self.z2 = 0.0;
    }
}

/// Stateful streaming linear resampler with a simple 1-pole pre-filter when
/// downsampling so continuous WASAPI buffers stay phase-coherent across calls.
#[derive(Debug, Clone)]
pub struct LinearResampler {
    src_rate: u32,
    dst_rate: u32,
    phase: f64,
    prev: f32,
    has_prev: bool,
    lp_state: f32,
    lp_alpha: f32,
}

impl LinearResampler {
    pub fn new(src_rate: u32, dst_rate: u32) -> Self {
        let src = src_rate.max(1);
        let dst = dst_rate.max(1);
        // Gentle anti-aliasing 1-pole low-pass when downsampling (e.g. 48k -> 24k).
        let lp_alpha = if src > dst {
            let ratio = dst as f64 / src as f64;
            let rc = 1.0 / (2.0 * std::f64::consts::PI * 0.42 * ratio);
            (1.0 / (rc + 1.0)) as f32
        } else {
            1.0
        };
        Self {
            src_rate: src,
            dst_rate: dst,
            phase: 0.0,
            prev: 0.0,
            has_prev: false,
            lp_state: 0.0,
            lp_alpha,
        }
    }

    pub fn src_rate(&self) -> u32 {
        self.src_rate
    }

    pub fn reset(&mut self, src_rate: u32) {
        *self = Self::new(src_rate, self.dst_rate);
    }

    pub fn process(&mut self, input: &[f32], out: &mut Vec<f32>) {
        if input.is_empty() {
            return;
        }
        if self.src_rate == self.dst_rate {
            out.extend_from_slice(input);
            self.prev = *input.last().unwrap_or(&0.0);
            self.has_prev = true;
            return;
        }
        let step = self.src_rate as f64 / self.dst_rate as f64;
        let expected = ((input.len() as f64) / step).ceil() as usize + 2;
        out.reserve(expected);

        // Apply gentle low-pass when downsampling, then interpolate across [prev, input[0..n]].
        let mut filtered: Vec<f32> = Vec::with_capacity(input.len());
        if self.lp_alpha < 0.999 {
            for &s in input {
                self.lp_state += self.lp_alpha * (s - self.lp_state);
                filtered.push(self.lp_state);
            }
        } else {
            filtered.extend_from_slice(input);
        }

        let mut prev = if self.has_prev { self.prev } else { filtered[0] };
        let mut pos = self.phase;
        let len_f = filtered.len() as f64;
        while pos < len_f {
            let i = pos.floor() as usize;
            let frac = (pos - i as f64) as f32;
            let s0 = if i == 0 { prev } else { filtered[i - 1] };
            let s1 = filtered[i];
            out.push(s0 + (s1 - s0) * frac);
            pos += step;
        }
        prev = *filtered.last().unwrap_or(&prev);
        self.prev = prev;
        self.has_prev = true;
        self.phase = pos - len_f;
    }
}

/// Local real-time Acoustic Echo Canceller (AEC):
///
/// 1. Tracks coarse speaker-to-mic acoustic/driver latency up to 120 ms via a
///    decimated cross-correlation lag estimator so laptop speaker paths align
///    automatically even when WASAPI capture and loopback clocks start apart.
/// 2. Runs a 768-tap (32 ms @ 24 kHz) Normalized LMS adaptive filter centered
///    around the estimated lag to subtract linear speaker echo.
/// 3. Uses a correlation + energy double-talk detector to freeze filter
///    adaptation during user speech so the owner's CAM++ voiceprint is never
///    distorted.
/// 4. Applies gentle residual echo suppression only when far-end speaker audio
///    is active and no near-end double-talk is present.
pub struct LocalAec {
    filter_len: usize,
    max_delay: usize,
    /// Ephemeral history of far-end loopback samples (`max_delay + filter_len`).
    far_hist: Vec<f32>,
    far_pos: usize,
    /// Adaptive FIR weights modelling the acoustic echo path.
    weights: Vec<f32>,
    /// Current coarse delay offset (samples into `far_hist`).
    delay_samples: usize,
    /// Decimated (4x -> 6 kHz) buffers for lightweight periodic lag tracking.
    decim_counter: usize,
    decim_far: VecDeque<f32>,
    decim_near: VecDeque<f32>,
    samples_since_lag: usize,
    /// Smoothed power envelopes for double-talk detection and residual gating.
    far_env: f32,
    near_env: f32,
    err_env: f32,
    echo_env: f32,
    /// Residual suppression gain smoothed to avoid pumping artifacts.
    gain: f32,
    /// Diagnostic counters.
    processed_samples: u64,
    far_active_samples: u64,
}

impl Default for LocalAec {
    fn default() -> Self {
        Self::new()
    }
}

impl LocalAec {
    /// 768 taps @ 24 kHz = 32 ms linear tail; up to 2400 samples (100 ms) coarse lag.
    pub const FILTER_LEN: usize = 768;
    pub const MAX_DELAY_SAMPLES: usize = 2400;
    const DECIM: usize = 4;
    const LAG_WINDOW_DECIM: usize = 1200; // 200 ms @ 6 kHz
    const LAG_UPDATE_INTERVAL: usize = 4800; // every 200 ms @ 24 kHz

    pub fn new() -> Self {
        let hist_len = Self::MAX_DELAY_SAMPLES + Self::FILTER_LEN + 64;
        Self {
            filter_len: Self::FILTER_LEN,
            max_delay: Self::MAX_DELAY_SAMPLES,
            far_hist: vec![0.0; hist_len],
            far_pos: 0,
            weights: vec![0.0; Self::FILTER_LEN],
            delay_samples: 0,
            decim_counter: 0,
            decim_far: VecDeque::with_capacity(Self::LAG_WINDOW_DECIM + 64),
            decim_near: VecDeque::with_capacity(Self::LAG_WINDOW_DECIM + 64),
            samples_since_lag: 0,
            far_env: 0.0,
            near_env: 0.0,
            err_env: 0.0,
            echo_env: 0.0,
            gain: 1.0,
            processed_samples: 0,
            far_active_samples: 0,
        }
    }

    /// Explicitly zero every ephemeral loopback buffer and filter state.
    pub fn clear(&mut self) {
        self.far_hist.fill(0.0);
        self.far_pos = 0;
        self.weights.fill(0.0);
        self.delay_samples = 0;
        self.decim_counter = 0;
        for v in &mut self.decim_far {
            *v = 0.0;
        }
        self.decim_far.clear();
        for v in &mut self.decim_near {
            *v = 0.0;
        }
        self.decim_near.clear();
        self.samples_since_lag = 0;
        self.far_env = 0.0;
        self.near_env = 0.0;
        self.err_env = 0.0;
        self.echo_env = 0.0;
        self.gain = 1.0;
    }

    pub fn estimated_delay_samples(&self) -> usize {
        self.delay_samples
    }

    pub fn stats(&self) -> (u64, u64) {
        (self.processed_samples, self.far_active_samples)
    }

    /// Process a chunk of near-end mic samples in place using time-aligned
    /// far-end loopback reference samples (`far.len() == near.len()`).
    pub fn process_in_place(&mut self, near: &mut [f32], far: &[f32]) {
        debug_assert_eq!(near.len(), far.len());
        let len = near.len().min(far.len());
        if len == 0 {
            return;
        }
        let hist_len = self.far_hist.len();
        let n_taps = self.filter_len;

        // Track decimated streams for coarse acoustic delay estimation.
        for i in 0..len {
            if self.decim_counter == 0 {
                if self.decim_far.len() >= Self::LAG_WINDOW_DECIM {
                    self.decim_far.pop_front();
                }
                if self.decim_near.len() >= Self::LAG_WINDOW_DECIM {
                    self.decim_near.pop_front();
                }
                self.decim_far.push_back(far[i]);
                self.decim_near.push_back(near[i]);
            }
            self.decim_counter = (self.decim_counter + 1) % Self::DECIM;
        }
        self.samples_since_lag += len;
        if self.samples_since_lag >= Self::LAG_UPDATE_INTERVAL
            && self.decim_far.len() >= Self::LAG_WINDOW_DECIM
            && self.far_env > 1e-5
        {
            self.samples_since_lag = 0;
            self.update_coarse_delay();
        }

        // Process sample-by-sample NLMS with double-talk protection.
        const MU: f32 = 0.35;
        const EPS: f32 = 1e-4;
        const FAR_ACTIVE_THRESH: f32 = 2e-5;

        let delay = self.delay_samples;
        for i in 0..len {
            let x = far[i];
            let d = near[i];
            self.far_hist[self.far_pos] = x;

            self.far_env = 0.995 * self.far_env + 0.005 * (x * x);
            self.near_env = 0.995 * self.near_env + 0.005 * (d * d);
            self.processed_samples += 1;

            let far_active = self.far_env > FAR_ACTIVE_THRESH;
            if !far_active {
                // Unity pass-through when speakers are silent: zero impact on voiceprint.
                self.gain = 0.95 * self.gain + 0.05 * 1.0;
                self.err_env = 0.995 * self.err_env + 0.005 * (d * d);
                self.echo_env *= 0.99;
                near[i] = d * self.gain;
                self.far_pos = (self.far_pos + 1) % hist_len;
                continue;
            }
            self.far_active_samples += 1;

            // Compute predicted echo `y = w^T x_delayed` and reference energy `norm`.
            let start = (self.far_pos + hist_len - delay) % hist_len;
            let mut y = 0.0f32;
            let mut norm = EPS;
            let mut p = start;
            for w in &self.weights {
                let xv = self.far_hist[p];
                y += (*w) * xv;
                norm += xv * xv;
                p = if p == 0 { hist_len - 1 } else { p - 1 };
            }

            let err = d - y;
            self.echo_env = 0.995 * self.echo_env + 0.005 * (y * y);
            self.err_env = 0.995 * self.err_env + 0.005 * (err * err);

            // Double-talk detector: freeze adaptation if residual power strongly
            // exceeds far-end energy or predicted echo energy (user speaking over audio).
            let near_much_louder = self.near_env > 4.0 * self.far_env.max(1e-5);
            let strong_double_talk = self.echo_env > 1e-5 && self.err_env > 2.2 * self.echo_env && self.err_env > 1e-4;
            if !near_much_louder && !strong_double_talk {
                let step = (MU * err) / norm;
                let mut p = start;
                for w in &mut self.weights {
                    let xv = self.far_hist[p];
                    *w = (*w * 0.999995 + step * xv).clamp(-4.0, 4.0);
                    p = if p == 0 { hist_len - 1 } else { p - 1 };
                }
            }

            // Gentle residual echo suppressor (only when filter has locked onto echo
            // and near-end user is not speaking over it).
            let target_gain = if !strong_double_talk && self.echo_env > 2e-5 {
                let ratio = self.err_env / (self.err_env + 1.8 * self.echo_env + 1e-6);
                ratio.clamp(0.18, 1.0)
            } else {
                1.0
            };
            let coeff = if target_gain < self.gain { 0.02 } else { 0.08 };
            self.gain += coeff * (target_gain - self.gain);
            near[i] = (err * self.gain).clamp(-1.0, 1.0);

            self.far_pos = (self.far_pos + 1) % hist_len;
        }
        let _ = n_taps;
    }

    fn update_coarse_delay(&mut self) {
        let max_lag_d = self.max_delay / Self::DECIM;
        let n = self.decim_far.len().min(self.decim_near.len());
        if n <= max_lag_d + 64 {
            return;
        }
        let far_slice: Vec<f32> = self.decim_far.iter().copied().collect();
        let near_slice: Vec<f32> = self.decim_near.iter().copied().collect();

        let eval_len = n - max_lag_d;
        let near_tail = &near_slice[max_lag_d..max_lag_d + eval_len];
        let near_pow: f32 = near_tail.iter().map(|v| v * v).sum();
        if near_pow < 1e-4 {
            return;
        }

        let mut best_corr = 0.0f32;
        let mut best_lag_d = 0usize;
        // Search every 2 decimated steps (~1.33 ms resolution); NLMS covers +/- 32 ms around it.
        let mut lag = 0usize;
        while lag <= max_lag_d {
            let start = max_lag_d - lag;
            let mut dot = 0.0f32;
            let mut far_pow = 1e-6f32;
            for k in 0..eval_len {
                let f = far_slice[start + k];
                dot += f * near_tail[k];
                far_pow += f * f;
            }
            let corr = dot.abs() / (far_pow * near_pow).sqrt();
            if corr > best_corr {
                best_corr = corr;
                best_lag_d = lag;
            }
            lag += 2;
        }

        // Only shift coarse delay if a strong acoustic correlation peak moved
        // outside the currently covered adaptive filter window.
        if best_corr > 0.25 {
            let peak_samples = best_lag_d * Self::DECIM;
            // Anchor filter slightly before the peak so pre-ringing & direct path fit inside.
            let desired = peak_samples.saturating_sub(64).min(self.max_delay);
            if desired.abs_diff(self.delay_samples) > 192 {
                self.delay_samples = desired;
                self.weights.fill(0.0);
            }
        }
    }
}

/// Accumulates 24 kHz mono `f32` samples and emits exact 1024-sample (2048-byte)
/// PCM16LE packets ready for `live_pcm` / `bridge.py`.
#[derive(Debug, Default)]
pub struct PcmPacketizer {
    pending: Vec<i16>,
}

impl PcmPacketizer {
    pub fn new() -> Self {
        Self {
            pending: Vec::with_capacity(PACKET_SAMPLES * 2),
        }
    }

    pub fn clear(&mut self) {
        self.pending.fill(0);
        self.pending.clear();
    }

    /// Push 24 kHz `f32` samples and invoke `emit` with `(base64_pcm, rms)` for
    /// every complete 1024-sample packet.
    pub fn push<F>(&mut self, samples: &[f32], mut emit: F)
    where
        F: FnMut(String, f32),
    {
        for &s in samples {
            let scaled = (s * 32768.0).round().clamp(-32768.0, 32767.0) as i16;
            self.pending.push(scaled);
        }
        let mut raw = [0u8; PACKET_BYTES];
        while self.pending.len() >= PACKET_SAMPLES {
            let mut sum_sq = 0.0f64;
            for (idx, &sample) in self.pending[..PACKET_SAMPLES].iter().enumerate() {
                let le = sample.to_le_bytes();
                raw[idx * 2] = le[0];
                raw[idx * 2 + 1] = le[1];
                let f = sample as f64 / 32768.0;
                sum_sq += f * f;
            }
            self.pending.drain(..PACKET_SAMPLES);
            let rms = (sum_sq / PACKET_SAMPLES as f64).sqrt() as f32;
            emit(encode_base64(&raw), rms);
        }
    }
}

/// Accumulates 24 kHz mono `f32` samples and emits exact 20 ms (480-sample /
/// 960-byte) raw little-endian PCM16 packets for direct WebSocket binary frames
/// (`MediaKind::AudioIn`, kind 2).
#[derive(Debug, Default)]
pub struct Pcm20msPacketizer {
    pending: Vec<i16>,
}

impl Pcm20msPacketizer {
    pub fn new() -> Self {
        Self {
            pending: Vec::with_capacity(LIVE_PACKET_SAMPLES * 2),
        }
    }

    pub fn clear(&mut self) {
        self.pending.fill(0);
        self.pending.clear();
    }

    /// Push 24 kHz mono `f32` samples and invoke `emit` with `(pcm16le_960b, rms)`
    /// for every complete 20 ms frame.
    pub fn push<F>(&mut self, samples: &[f32], mut emit: F)
    where
        F: FnMut(Vec<u8>, f32),
    {
        for &s in samples {
            let scaled = (s * 32768.0).round().clamp(-32768.0, 32767.0) as i16;
            self.pending.push(scaled);
        }
        while self.pending.len() >= LIVE_PACKET_SAMPLES {
            let mut raw = vec![0u8; LIVE_PACKET_BYTES];
            let mut sum_sq = 0.0f64;
            for (idx, &sample) in self.pending[..LIVE_PACKET_SAMPLES].iter().enumerate() {
                let le = sample.to_le_bytes();
                raw[idx * 2] = le[0];
                raw[idx * 2 + 1] = le[1];
                let f = sample as f64 / 32768.0;
                sum_sq += f * f;
            }
            self.pending.drain(..LIVE_PACKET_SAMPLES);
            let rms = (sum_sq / LIVE_PACKET_SAMPLES as f64).sqrt() as f32;
            emit(raw, rms);
        }
    }
}

/// Decode little-endian 16-bit mono PCM bytes into normalized `f32` samples in `[-1.0, 1.0]`.
pub fn pcm16_mono_to_f32(pcm: &[u8], out: &mut Vec<f32>) {
    let samples = pcm.len() / 2;
    out.reserve(samples);
    for chunk in pcm.chunks_exact(2) {
        let s = i16::from_le_bytes([chunk[0], chunk[1]]);
        out.push((s as f32 / 32768.0).clamp(-1.0, 1.0));
    }
}

/// Encode mono `f32` samples (already at `fmt.sample_rate`) into interleaved
/// WASAPI hardware render bytes matching `fmt.channels` and `fmt.format`.
pub fn write_mono_f32_to_output(mono: &[f32], fmt: StreamFormat, out: &mut [u8]) {
    let ch = fmt.channels.max(1) as usize;
    let bps = match fmt.format {
        SampleFormat::Float32 | SampleFormat::Int32 => 4usize,
        SampleFormat::Int16 => 2usize,
        SampleFormat::Int24 => 3usize,
    };
    let stride = ch * bps;
    let frames = mono.len().min(out.len() / stride.max(1));
    for (f, &raw_sample) in mono.iter().take(frames).enumerate() {
        let s = if raw_sample.is_finite() {
            raw_sample.clamp(-1.0, 1.0)
        } else {
            0.0
        };
        let base = f * stride;
        for c in 0..ch {
            let offset = base + c * bps;
            match fmt.format {
                SampleFormat::Float32 => {
                    out[offset..offset + 4].copy_from_slice(&s.to_le_bytes());
                }
                SampleFormat::Int16 => {
                    let v = (s * 32767.0).round().clamp(-32768.0, 32767.0) as i16;
                    out[offset..offset + 2].copy_from_slice(&v.to_le_bytes());
                }
                SampleFormat::Int24 => {
                    let v = (s * 8_388_607.0).round().clamp(-8_388_608.0, 8_388_607.0) as i32;
                    let le = v.to_le_bytes();
                    out[offset..offset + 3].copy_from_slice(&le[..3]);
                }
                SampleFormat::Int32 => {
                    let v = (s * 2_147_483_647.0).round().clamp(-2_147_483_648.0, 2_147_483_647.0) as i32;
                    out[offset..offset + 4].copy_from_slice(&v.to_le_bytes());
                }
            }
        }
    }
}

/// Zero-dependency standard RFC 4648 base64 encoder.
pub fn encode_base64(input: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(input.len().div_ceil(3) * 4);
    for chunk in input.chunks(3) {
        let b0 = chunk[0] as u32;
        let b1 = if chunk.len() > 1 { chunk[1] as u32 } else { 0 };
        let b2 = if chunk.len() > 2 { chunk[2] as u32 } else { 0 };
        let triple = (b0 << 16) | (b1 << 8) | b2;
        out.push(TABLE[((triple >> 18) & 0x3F) as usize] as char);
        out.push(TABLE[((triple >> 12) & 0x3F) as usize] as char);
        if chunk.len() > 1 {
            out.push(TABLE[((triple >> 6) & 0x3F) as usize] as char);
        } else {
            out.push('=');
        }
        if chunk.len() > 2 {
            out.push(TABLE[(triple & 0x3F) as usize] as char);
        } else {
            out.push('=');
        }
    }
    out
}

/// Match a user-requested device name/id against the active WASAPI device list.
pub fn match_device<'a>(
    devices: &'a [AudioDeviceInfo],
    requested_id: Option<&str>,
    requested_label: Option<&str>,
) -> Option<&'a AudioDeviceInfo> {
    if let Some(id) = requested_id.map(str::trim).filter(|s| !s.is_empty())
        && let Some(found) = devices.iter().find(|d| d.id == id)
    {
        return Some(found);
    }
    if let Some(label) = requested_label.map(str::trim).filter(|s| !s.is_empty()) {
        let needle = label.to_ascii_lowercase();
        if let Some(found) = devices.iter().find(|d| d.name.to_ascii_lowercase() == needle) {
            return Some(found);
        }
        if let Some(found) = devices
            .iter()
            .find(|d| d.name.to_ascii_lowercase().contains(&needle) || needle.contains(&d.name.to_ascii_lowercase()))
        {
            return Some(found);
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mix_to_mono_handles_stereo_float_and_discrete_multichannel() {
        let mut stereo = Vec::new();
        stereo.extend_from_slice(&0.5f32.to_le_bytes());
        stereo.extend_from_slice(&(-0.1f32).to_le_bytes());
        let mut out = Vec::new();
        mix_to_mono_f32(
            &stereo,
            StreamFormat {
                sample_rate: 48_000,
                channels: 2,
                format: SampleFormat::Float32,
            },
            &mut out,
        );
        assert_eq!(out.len(), 1);
        assert!((out[0] - 0.2).abs() < 1e-6);

        // Discrete 4-channel microphone array takes ch0 so silent ch1..ch3 do not attenuate.
        let mut quad = Vec::new();
        quad.extend_from_slice(&16384i16.to_le_bytes());
        quad.extend_from_slice(&0i16.to_le_bytes());
        quad.extend_from_slice(&0i16.to_le_bytes());
        quad.extend_from_slice(&0i16.to_le_bytes());
        out.clear();
        mix_to_mono_f32(
            &quad,
            StreamFormat {
                sample_rate: 48_000,
                channels: 4,
                format: SampleFormat::Int16,
            },
            &mut out,
        );
        assert_eq!(out.len(), 1);
        assert!((out[0] - 0.5).abs() < 1e-4);
    }

    #[test]
    fn high_pass_attenuates_dc_and_preserves_speech_band() {
        let mut hp = HighPassFilter::new(TARGET_SAMPLE_RATE, 100.0);
        let mut dc = vec![0.6f32; 4800];
        hp.process_in_place(&mut dc);
        let tail_abs = dc[3600..].iter().map(|v| v.abs()).fold(0.0f32, f32::max);
        assert!(tail_abs < 0.01, "expected DC rejected, got {tail_abs}");

        hp.reset();
        let mut tone: Vec<f32> = (0..4800)
            .map(|i| (2.0 * std::f32::consts::PI * 1000.0 * i as f32 / TARGET_SAMPLE_RATE as f32).sin() * 0.5)
            .collect();
        hp.process_in_place(&mut tone);
        let tail_rms = (tone[2400..].iter().map(|v| v * v).sum::<f32>() / 2400.0).sqrt();
        assert!(tail_rms > 0.33, "expected 1 kHz speech preserved, got rms={tail_rms}");
    }

    #[test]
    fn streaming_resampler_maintains_rate_and_continuity() {
        for &src_rate in &[48_000u32, 44_100, 16_000, 24_000] {
            let mut rs = LinearResampler::new(src_rate, TARGET_SAMPLE_RATE);
            let total_in = src_rate as usize; // 1.0 second
            let mut out = Vec::new();
            for chunk in (0..total_in).step_by(480) {
                let end = (chunk + 480).min(total_in);
                let block: Vec<f32> = (chunk..end)
                    .map(|i| (2.0 * std::f32::consts::PI * 440.0 * i as f32 / src_rate as f32).sin() * 0.5)
                    .collect();
                rs.process(&block, &mut out);
            }
            let diff = out.len().abs_diff(TARGET_SAMPLE_RATE as usize);
            assert!(
                diff <= 8,
                "src_rate={src_rate}: expected ~{TARGET_SAMPLE_RATE} samples, got {}",
                out.len()
            );
        }
    }

    #[test]
    fn packetizer_emits_exact_2732_char_base64_packets() {
        let mut pkt = PcmPacketizer::new();
        let mut emitted = Vec::new();
        let samples = vec![0.25f32; PACKET_SAMPLES * 2 + 123];
        pkt.push(&samples, |b64, rms| emitted.push((b64, rms)));
        assert_eq!(emitted.len(), 2);
        for (b64, rms) in &emitted {
            assert_eq!(b64.len(), PACKET_BASE64_LEN);
            assert!(b64.bytes().all(|b| b.is_ascii_alphanumeric() || b"+/=".contains(&b)));
            assert!((*rms - 0.25).abs() < 0.01);
        }
        assert_eq!(encode_base64(b"StarDive"), "U3RhckRpdmU=");
    }

    #[test]
    fn packetizer_20ms_emits_exact_960_byte_raw_pcm16le_packets() {
        let mut pkt = Pcm20msPacketizer::new();
        let mut emitted = Vec::new();
        let samples = vec![0.5f32; LIVE_PACKET_SAMPLES * 3 + 77];
        pkt.push(&samples, |raw, rms| emitted.push((raw, rms)));
        assert_eq!(emitted.len(), 3);
        for (raw, rms) in &emitted {
            assert_eq!(raw.len(), LIVE_PACKET_BYTES);
            assert!((*rms - 0.5).abs() < 0.01);
            let first = i16::from_le_bytes([raw[0], raw[1]]);
            assert!((first - 16384).abs() <= 1);
        }
        pkt.clear();
        let mut after_clear = Vec::new();
        pkt.push(&vec![0.0f32; LIVE_PACKET_SAMPLES - 1], |raw, rms| {
            after_clear.push((raw, rms));
        });
        assert!(after_clear.is_empty());
    }

    #[test]
    fn voice_playback_converts_pcm16_to_stereo_float32_and_int16() {
        let mut pcm = Vec::new();
        pcm.extend_from_slice(&16384i16.to_le_bytes());
        pcm.extend_from_slice(&(-16384i16).to_le_bytes());
        let mut mono = Vec::new();
        pcm16_mono_to_f32(&pcm, &mut mono);
        assert_eq!(mono.len(), 2);
        assert!((mono[0] - 0.5).abs() < 1e-4);
        assert!((mono[1] + 0.5).abs() < 1e-4);

        let mut stereo_f32 = vec![0u8; 2 * 2 * 4];
        write_mono_f32_to_output(
            &mono,
            StreamFormat {
                sample_rate: 48_000,
                channels: 2,
                format: SampleFormat::Float32,
            },
            &mut stereo_f32,
        );
        let l0 = f32::from_le_bytes(stereo_f32[0..4].try_into().unwrap());
        let r0 = f32::from_le_bytes(stereo_f32[4..8].try_into().unwrap());
        let l1 = f32::from_le_bytes(stereo_f32[8..12].try_into().unwrap());
        assert!((l0 - 0.5).abs() < 1e-4 && (r0 - 0.5).abs() < 1e-4);
        assert!((l1 + 0.5).abs() < 1e-4);

        let mut stereo_i16 = vec![0u8; 2 * 2 * 2];
        write_mono_f32_to_output(
            &mono,
            StreamFormat {
                sample_rate: 24_000,
                channels: 2,
                format: SampleFormat::Int16,
            },
            &mut stereo_i16,
        );
        let s0 = i16::from_le_bytes(stereo_i16[0..2].try_into().unwrap());
        let s1 = i16::from_le_bytes(stereo_i16[2..4].try_into().unwrap());
        assert!((s0 - 16384).abs() <= 2 && s0 == s1);
    }

    #[test]
    fn local_aec_cancels_delayed_speaker_echo_and_preserves_near_end_speech() {
        let mut aec = LocalAec::new();
        let n = TARGET_SAMPLE_RATE as usize * 2; // 2.0 seconds
        // Deterministic pseudo-speech broadband far-end signal (video/TTS playback).
        let mut rng = 0x1234_5678u32;
        let far: Vec<f32> = (0..n)
            .map(|i| {
                rng = rng.wrapping_mul(1664525).wrapping_add(1013904223);
                let white = ((rng >> 16) as f32 / 32768.0) - 1.0;
                let env = 0.5 + 0.5 * (2.0 * std::f32::consts::PI * 3.0 * i as f32 / TARGET_SAMPLE_RATE as f32).sin();
                white * 0.35 * env
            })
            .collect();

        // Simulate realistic laptop speaker -> mic acoustic path (35 ms delay + multi-tap reflection).
        let acoustic_delay = 840usize; // 35 ms @ 24 kHz
        let mut mic = vec![0.0f32; n];
        for i in acoustic_delay + 48..n {
            mic[i] = 0.65 * far[i - acoustic_delay] - 0.22 * far[i - acoustic_delay - 19]
                + 0.11 * far[i - acoustic_delay - 47];
        }
        let mic_echo_pow: f32 = mic[n / 2..].iter().map(|v| v * v).sum::<f32>() / (n / 2) as f32;

        // Feed in realistic 10 ms blocks (240 samples).
        for start in (0..n).step_by(240) {
            let end = (start + 240).min(n);
            aec.process_in_place(&mut mic[start..end], &far[start..end]);
        }
        let residual_pow: f32 = mic[n / 2..].iter().map(|v| v * v).sum::<f32>() / (n / 2) as f32;
        let erle_db = 10.0 * (mic_echo_pow / residual_pow.max(1e-9)).log10();
        assert!(
            erle_db > 15.0,
            "expected strong echo suppression (>15 dB ERLE), got {erle_db:.2} dB (delay={})",
            aec.estimated_delay_samples()
        );

        // Now verify silent far-end passes near-end voice through transparently.
        let silent = vec![0.0f32; 4800];
        let speech_ref: Vec<f32> = (0..4800)
            .map(|i| (2.0 * std::f32::consts::PI * 300.0 * i as f32 / TARGET_SAMPLE_RATE as f32).sin() * 0.4)
            .collect();
        let mut speech = speech_ref.clone();
        for start in (0..4800).step_by(240) {
            aec.process_in_place(&mut speech[start..start + 240], &silent[start..start + 240]);
        }
        let tail_err: f32 = speech[2400..]
            .iter()
            .zip(&speech_ref[2400..])
            .map(|(a, b)| (a - b).abs())
            .fold(0.0f32, f32::max);
        assert!(
            tail_err < 0.02,
            "silent far-end must pass owner voice without distortion, max err={tail_err}"
        );
    }

    #[test]
    fn match_device_prefers_exact_id_then_label_match() {
        let list = vec![
            AudioDeviceInfo {
                id: "{0.0.1.00000000}.{aaa}".into(),
                name: "Microphone Array (Realtek(R) Audio)".into(),
                is_default: true,
            },
            AudioDeviceInfo {
                id: "{0.0.1.00000000}.{bbb}".into(),
                name: "USB Condenser Mic".into(),
                is_default: false,
            },
        ];
        assert_eq!(
            match_device(&list, Some("{0.0.1.00000000}.{bbb}"), None).map(|d| d.name.as_str()),
            Some("USB Condenser Mic")
        );
        assert_eq!(
            match_device(&list, Some("webview-opaque-hash"), Some("USB Condenser Mic")).map(|d| d.id.as_str()),
            Some("{0.0.1.00000000}.{bbb}")
        );
        assert_eq!(match_device(&list, Some("missing"), Some("Nonexistent Mic")), None);
    }

    #[test]
    fn playback_flush_preserves_post_flush_samples_and_pending_out_caps_at_8s() {
        let mut queue: VecDeque<f32> = VecDeque::new();
        let mut seen_flush = 0u64;
        let mut scratch = Vec::new();
        let cap_48k = max_render_pending_samples(48_000);
        assert_eq!(cap_48k, 48_000 * 8);

        // Simulate flush() having already cleared old samples and incremented epoch to 1,
        // followed immediately by the first 170 ms (4080 samples @ 24 kHz) of a new reply.
        let flush_epoch = 1u64;
        for i in 0..4080 {
            queue.push_back(i as f32 * 0.0001);
        }

        // First worker poll sees flushed=true and MUST NOT consume the new post-flush samples.
        let flushed = pop_playback_batch(&mut queue, flush_epoch, &mut seen_flush, 0, cap_48k, 4096, &mut scratch);
        assert!(flushed);
        assert_eq!(seen_flush, 1);
        assert!(scratch.is_empty());
        assert_eq!(queue.len(), 4080, "post-flush samples must stay intact in queue");

        // Next iteration drains the post-flush samples cleanly without losing the first 170 ms.
        let flushed2 = pop_playback_batch(&mut queue, flush_epoch, &mut seen_flush, 0, cap_48k, 4096, &mut scratch);
        assert!(!flushed2);
        assert_eq!(scratch.len(), 4080);
        assert_eq!(scratch[0], 0.0);

        // When pending_out reaches cap, pop_playback_batch pauses draining from queue.
        queue.push_back(0.5);
        let flushed3 = pop_playback_batch(
            &mut queue,
            flush_epoch,
            &mut seen_flush,
            cap_48k,
            cap_48k,
            4096,
            &mut scratch,
        );
        assert!(!flushed3);
        assert!(scratch.is_empty());
        assert_eq!(queue.len(), 1);

        // push_render_pending enforces the hardware-rate cap and retains freshest samples.
        let mut pending_out = VecDeque::new();
        push_render_pending(&mut pending_out, &[1.0, 2.0, 3.0], 4);
        push_render_pending(&mut pending_out, &[4.0, 5.0, 6.0], 4);
        assert_eq!(pending_out.into_iter().collect::<Vec<_>>(), vec![3.0, 4.0, 5.0, 6.0]);
    }
}
