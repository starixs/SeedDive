//! Binary media frames: `[1 byte kind][8 bytes float64 ts][4 bytes uint32 seq][payload]`,
//! header big endian (struct `>BdI`, 13 bytes).

pub const HEADER_BYTES: usize = 13;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum MediaKind {
    /// Client -> brain JPEG screen frame.
    ScreenFrame = 1,
    /// Client -> brain PCM16 24 kHz mono audio.
    AudioIn = 2,
    /// Brain -> client PCM16 24 kHz mono agent voice.
    VoiceOut = 3,
    /// Owner-only client -> brain. Neither Rust desktop client advertises this.
    DisplaySegment = 4,
}

impl MediaKind {
    pub fn from_byte(b: u8) -> Option<MediaKind> {
        match b {
            1 => Some(MediaKind::ScreenFrame),
            2 => Some(MediaKind::AudioIn),
            3 => Some(MediaKind::VoiceOut),
            4 => Some(MediaKind::DisplaySegment),
            _ => None,
        }
    }
}

pub fn encode(kind: MediaKind, ts: f64, seq: u32, payload: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(HEADER_BYTES + payload.len());
    out.push(kind as u8);
    out.extend_from_slice(&ts.to_be_bytes());
    out.extend_from_slice(&seq.to_be_bytes());
    out.extend_from_slice(payload);
    out
}

pub fn decode(frame: &[u8]) -> Result<(MediaKind, f64, u32, &[u8]), String> {
    if frame.len() < HEADER_BYTES {
        return Err("short media frame".into());
    }
    let kind = MediaKind::from_byte(frame[0]).ok_or("unknown media kind")?;
    let ts = f64::from_be_bytes(frame[1..9].try_into().unwrap());
    let seq = u32::from_be_bytes(frame[9..13].try_into().unwrap());
    if !ts.is_finite() || ts < 0.0 {
        return Err("invalid media timestamp".into());
    }
    if kind == MediaKind::DisplaySegment {
        let body = &frame[HEADER_BYTES..];
        if body.len() < 17 {
            return Err("short display segment".into());
        }
        let number = |i: usize| u32::from_be_bytes(body[i..i + 4].try_into().unwrap());
        let offset = number(4);
        let length = number(8);
        let prefix = if offset == 0 { 49 } else { 17 };
        let count = body.len().saturating_sub(prefix);
        if number(0) == 0
            || number(13) == 0
            || !(2..=4).contains(&body[12])
            || length > 4 << 20
            || !(1..=8192).contains(&count)
            || count > length.saturating_sub(offset) as usize
        {
            return Err("invalid display segment".into());
        }
    }
    Ok((kind, ts, seq, &frame[HEADER_BYTES..]))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn round_trip_matches_python_struct_layout() {
        let f = encode(MediaKind::ScreenFrame, 0.5, 17, b"jpeg");
        // struct.pack(">BdI", 1, 0.5, 17) in Python
        assert_eq!(&f[..13], &[1, 0x3f, 0xe0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 17]);
        let (k, ts, seq, p) = decode(&f).unwrap();
        assert_eq!((k, ts, seq, p), (MediaKind::ScreenFrame, 0.5, 17, &b"jpeg"[..]));
        assert!(decode(&f[..5]).is_err());
        assert!(decode(&encode(MediaKind::VoiceOut, f64::NAN, 1, b"")).is_err());
    }

    #[test]
    fn display_segment_has_a_distinct_source_counter_and_a_bounded_body() {
        let mut payload = vec![0, 0, 0, 7, 0, 0, 0, 0, 0, 0, 0, 3, 2, 0, 0, 0, 1];
        payload.extend_from_slice(&[0u8; 32]);
        payload.extend_from_slice(b"abc");
        let packet = |p: &[u8]| encode(MediaKind::DisplaySegment, 0.5, 9, p);
        assert_eq!(decode(&packet(&payload)).unwrap().2, 9);
        assert!(decode(&packet(&payload[..49])).is_err());
        payload[16] = 0;
        assert!(decode(&packet(&payload)).is_err());
        assert!(decode(&packet(&payload[..8])).is_err());
    }
}
