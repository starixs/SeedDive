//! Frames of a portal ScreenCast stream from PipeWire (Linux, `pipewire`
//! feature). The PipeWire loop runs on its own thread and keeps the newest
//! frame; capture takes a copy when it needs one.
//!
//! Two formats are offered, both 32-bit RGB: first the plain one, which
//! compositors answer with shared-memory buffers, then the same with the
//! linear DMA-BUF modifier, for compositors such as niri that only share
//! DMA-BUFs and require a modifier (public #1495). A linear DMA-BUF is mapped
//! read-only and copied; tiled layouts are never offered, since the CPU
//! cannot read them as rows of pixels. If no format matches, the stream's
//! error stops capture at once.
//!
//! Building this feature requires libpipewire-0.3 and clang.

use std::cell::RefCell;
use std::rc::Rc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, mpsc};

use pipewire as pw;
use pw::properties::properties;
use pw::spa;
use pw::spa::param::video::VideoFormat;
use pw::spa::pod::Pod;

use crate::pixels::PixelFormat;
use crate::portal::{
    FIRST_FRAME_TIMEOUT, LatestFrame, Link, RemoteNode, Stream, link_target, publish_frame_state, read_frame_state,
    stream_failed, terminate_frame_state, wait_for_first_frame,
};
use crate::portal_dbus::{FrameSource, RawFrame};

type Latest = Arc<Mutex<LatestFrame<RawFrame>>>;

// Spelled out: the `pw::keys` constants for these sit behind newer
// pipewire-rs version features than this crate enables.
const OBJECT_SERIAL: &str = "object.serial";
const TARGET_OBJECT: &str = "target.object";
/// WirePlumber links a stream whose target is missing to the default
/// source (a camera, for video) unless told not to.
const DONT_FALLBACK: &str = "node.dont-fallback";
const DONT_RECONNECT: &str = "node.dont-reconnect";
/// `DRM_FORMAT_MOD_LINEAR`: rows of pixels, the only DMA-BUF layout read here.
const MOD_LINEAR: i64 = 0;
/// `SPA_VIDEO_FLAG_MODIFIER`: the negotiated format carries a modifier.
/// Spelled out: libspa's constant sits behind a version feature.
const VIDEO_FLAG_MODIFIER: u32 = 1 << 2;

pub struct PipeWireFrames {
    latest: Latest,
    stop: pw::channel::Sender<()>,
    stop_requested: Arc<AtomicBool>,
}

impl FrameSource for PipeWireFrames {
    fn latest(&self) -> Result<Option<RawFrame>, String> {
        read_frame_state(&self.latest)
    }
}

impl Drop for PipeWireFrames {
    fn drop(&mut self) {
        self.stop_requested.store(true, Ordering::Release);
        let _ = self.stop.send(());
    }
}

fn layout(f: VideoFormat) -> Option<PixelFormat> {
    // Little-endian 32-bit words: BGRx bytes are B, G, R, x.
    match f {
        VideoFormat::BGRx | VideoFormat::BGRA => Some(PixelFormat::BGRX),
        VideoFormat::RGBx | VideoFormat::RGBA => Some(PixelFormat::RGBX),
        _ => None,
    }
}

/// PipeWire's chunk offset and size limit are relative to the plane's mapping
/// base. Keep the mapping at zero and translate both into descriptor offsets
/// (Freefall #2277 by E55BOMB and the offset comparison by c0d1ngHUB).
fn read_dmabuf_at(fd: i32, base: usize, offset: usize, len: usize, max: usize) -> Option<Vec<u8>> {
    let start = base.checked_add(offset)?;
    let limit = if max > 1 { base.checked_add(max)? } else { max };
    read_dmabuf(fd, start, len, limit)
}

/// Copy from a linear DMA-BUF. Zero means unknown and niri reports one even
/// for a full image (Freefall #1496 and #2005 by pdl-clay). In either case
/// the descriptor must still cover the complete requested range.
fn read_dmabuf(fd: i32, offset: usize, len: usize, max: usize) -> Option<Vec<u8>> {
    use std::os::fd::{AsRawFd, BorrowedFd};

    const PROT_READ: i32 = 1;
    const MAP_SHARED: i32 = 1;
    const MAP_FAILED: *mut std::ffi::c_void = !0usize as *mut std::ffi::c_void;
    const DMA_BUF_IOCTL_SYNC: std::ffi::c_ulong = 0x4008_6200;
    const DMA_BUF_SYNC_READ: u64 = 1 << 0;
    const DMA_BUF_SYNC_END: u64 = 1 << 2;

    #[repr(C)]
    struct DmaBufSync {
        flags: u64,
    }

    unsafe extern "C" {
        fn mmap(
            addr: *mut std::ffi::c_void,
            length: usize,
            prot: i32,
            flags: i32,
            fd: i32,
            offset: i64,
        ) -> *mut std::ffi::c_void;
        fn munmap(addr: *mut std::ffi::c_void, length: usize) -> i32;
        fn ioctl(fd: i32, request: std::ffi::c_ulong, ...) -> i32;
    }

    let map_len = offset.checked_add(len)?;
    if fd < 0 || len == 0 || map_len > isize::MAX as usize || (max > 1 && map_len > max) {
        return None;
    }
    // SAFETY: PipeWire keeps this descriptor open for the buffer callback.
    let borrowed = unsafe { BorrowedFd::borrow_raw(fd) };
    // File owns only the duplicate. metadata() checks size without seeking
    // on the open file description shared with the producer.
    let file = std::fs::File::from(borrowed.try_clone_to_owned().ok()?);
    if map_len as u64 > file.metadata().ok()?.len() {
        return None;
    }
    let fd = file.as_raw_fd();
    // SAFETY: the read-only mapping stays within the checked descriptor.
    // Synchronize the copy and unmap before returning.
    unsafe {
        let ptr = mmap(std::ptr::null_mut(), map_len, PROT_READ, MAP_SHARED, fd, 0);
        if ptr == MAP_FAILED {
            return None;
        }
        let mut sync = DmaBufSync {
            flags: DMA_BUF_SYNC_READ,
        };
        let _ = ioctl(fd, DMA_BUF_IOCTL_SYNC, &mut sync);
        let bytes = std::slice::from_raw_parts((ptr as *const u8).add(offset), len).to_vec();
        sync.flags = DMA_BUF_SYNC_READ | DMA_BUF_SYNC_END;
        let _ = ioctl(fd, DMA_BUF_IOCTL_SYNC, &mut sync);
        munmap(ptr, map_len);
        Some(bytes)
    }
}

/// One `EnumFormat` pod: 32-bit RGB at any size, and with `linear` the
/// linear DMA-BUF modifier, marked mandatory so only a compositor that
/// shares DMA-BUFs matches it.
fn format_pod(linear: bool) -> Result<Vec<u8>, String> {
    use spa::param::format::{FormatProperties, MediaSubtype, MediaType};
    let mut properties = vec![
        spa::pod::property!(FormatProperties::MediaType, Id, MediaType::Video),
        spa::pod::property!(FormatProperties::MediaSubtype, Id, MediaSubtype::Raw),
        spa::pod::property!(
            FormatProperties::VideoFormat,
            Choice,
            Enum,
            Id,
            VideoFormat::BGRx,
            VideoFormat::BGRx,
            VideoFormat::BGRA,
            VideoFormat::RGBx,
            VideoFormat::RGBA
        ),
        spa::pod::property!(
            FormatProperties::VideoSize,
            Choice,
            Range,
            Rectangle,
            spa::utils::Rectangle {
                width: 1920,
                height: 1080
            },
            spa::utils::Rectangle { width: 1, height: 1 },
            spa::utils::Rectangle {
                width: 8192,
                height: 8192
            }
        ),
        spa::pod::property!(
            FormatProperties::VideoFramerate,
            Choice,
            Range,
            Fraction,
            spa::utils::Fraction { num: 5, denom: 1 },
            spa::utils::Fraction { num: 0, denom: 1 },
            spa::utils::Fraction { num: 30, denom: 1 }
        ),
    ];
    if linear {
        properties.push(spa::pod::Property {
            key: FormatProperties::VideoModifier.as_raw(),
            flags: spa::pod::PropertyFlags::MANDATORY,
            value: spa::pod::Value::Long(MOD_LINEAR),
        });
    }
    let obj = spa::pod::Object {
        type_: spa::utils::SpaTypes::ObjectParamFormat.as_raw(),
        id: spa::param::ParamType::EnumFormat.as_raw(),
        properties,
    };
    spa::pod::serialize::PodSerializer::serialize(std::io::Cursor::new(Vec::new()), &spa::pod::Value::Object(obj))
        .map(|v| v.0.into_inner())
        .map_err(|_| "pipewire: format pod".to_string())
}

/// The formats offered, in order of preference: shared memory first, as
/// before #1495, so compositors that offer both keep giving it; then linear
/// DMA-BUF for those that require a modifier.
fn format_pods() -> Result<[Vec<u8>; 2], String> {
    Ok([format_pod(false)?, format_pod(true)?])
}

/// Whether a negotiated format names the linear modifier. A format with no
/// modifier reads as modifier 0 too, so the flag is checked first.
fn is_linear(info: spa::param::video::VideoInfoRaw) -> bool {
    info.flags().bits() & VIDEO_FLAG_MODIFIER != 0 && info.modifier() == MOD_LINEAR as u64
}

struct Negotiated {
    format: Option<PixelFormat>,
    size: [u32; 2],
    /// The format carries the linear modifier, so a DMA-BUF buffer is rows
    /// of pixels. A DMA-BUF under any other format is not read.
    linear: bool,
}

impl PipeWireFrames {
    pub fn start(fd: zbus::zvariant::OwnedFd, portal_stream: &Stream) -> Result<PipeWireFrames, String> {
        let portal_stream = portal_stream.clone();
        let fd: std::os::fd::OwnedFd = fd.into();
        let latest: Latest = Arc::new(Mutex::new(LatestFrame::Pending));
        let stop_requested = Arc::new(AtomicBool::new(false));
        let (stop, stop_rx) = pw::channel::channel::<()>();
        let (ready_tx, ready_rx) = mpsc::channel();
        let shared = latest.clone();
        let stop_worker = Arc::clone(&stop_requested);
        std::thread::Builder::new()
            .name("freefall-pipewire".into())
            .spawn(move || {
                let fail = |tx: &mpsc::Sender<Result<(), String>>, e: pw::Error| {
                    let _ = tx.send(Err(format!("pipewire: {e}")));
                };
                pw::init();
                let mainloop = match pw::main_loop::MainLoopRc::new(None) {
                    Ok(m) => m,
                    Err(e) => return fail(&ready_tx, e),
                };
                let context = match pw::context::ContextRc::new(&mainloop, None) {
                    Ok(c) => c,
                    Err(e) => return fail(&ready_tx, e),
                };
                let core = match context.connect_fd_rc(fd, None) {
                    Ok(c) => c,
                    Err(e) => return fail(&ready_tx, e),
                };
                // Stop works from here on, the registry roundtrip included.
                let quit = mainloop.clone();
                let _stop = stop_rx.attach(mainloop.loop_(), move |_| quit.quit());
                let link = match remote_nodes(&mainloop, &core) {
                    Ok(Some(remote)) => link_target(&portal_stream, &remote),
                    Ok(None) => return,
                    Err(e) => Err(format!("pipewire: {e}")),
                };
                let link = match link {
                    Ok(l) => l,
                    Err(e) => {
                        let _ = ready_tx.send(Err(e));
                        return;
                    }
                };
                let mut props = properties! {
                    *pw::keys::MEDIA_TYPE => "Video",
                    *pw::keys::MEDIA_CATEGORY => "Capture",
                    *pw::keys::MEDIA_ROLE => "Screen",
                    DONT_FALLBACK => "true",
                    DONT_RECONNECT => "true",
                };
                let target = match link {
                    Link::Serial(serial) => {
                        props.insert(TARGET_OBJECT, serial.to_string());
                        None
                    }
                    Link::Node(node) => Some(node),
                };
                let stream = match pw::stream::StreamBox::new(&core, "freefall-capture", props) {
                    Ok(s) => s,
                    Err(e) => return fail(&ready_tx, e),
                };
                let had_first_frame = Arc::new(AtomicBool::new(false));
                let first_frame = ready_tx.clone();
                let first_seen_proc = Arc::clone(&had_first_frame);
                let failed = ready_tx.clone();
                let state_cb = Arc::clone(&shared);
                let stop_cb = Arc::clone(&stop_worker);
                let first_cb = Arc::clone(&had_first_frame);
                let quit_cb = mainloop.clone();
                let shared_proc = Arc::clone(&shared);
                let listener = stream
                    .add_local_listener_with_user_data(Negotiated {
                        format: None,
                        size: [0, 0],
                        linear: false,
                    })
                    .state_changed(move |_, _, old, new| {
                        // Format negotiation failure or mid-session stream error / disconnect:
                        // surface terminal state immediately so PortalCapture::grab never
                        // keeps serving a frozen old frame.
                        match new {
                            pw::stream::StreamState::Error(e) => {
                                let msg = stream_failed(&e);
                                eprintln!("ERROR stardive pipewire_state state=error old={old:?} detail={msg}");
                                terminate_frame_state(&state_cb, msg, &failed);
                                quit_cb.quit();
                            }
                            pw::stream::StreamState::Unconnected
                                if !stop_cb.load(Ordering::Acquire)
                                    && (first_cb.load(Ordering::Acquire)
                                        || matches!(
                                            old,
                                            pw::stream::StreamState::Paused | pw::stream::StreamState::Streaming
                                        )) =>
                            {
                                let msg =
                                    "pipewire: the capture stream disconnected (Unconnected); capture stopped".into();
                                eprintln!("ERROR stardive pipewire_state state=unconnected old={old:?}");
                                terminate_frame_state(&state_cb, msg, &failed);
                                quit_cb.quit();
                            }
                            _ => {}
                        }
                    })
                    .param_changed(|_, n, id, param| {
                        let Some(param) = param else { return };
                        if id != spa::param::ParamType::Format.as_raw() {
                            return;
                        }
                        let mut info = spa::param::video::VideoInfoRaw::default();
                        if info.parse(param).is_ok() {
                            n.format = layout(info.format());
                            n.size = [info.size().width, info.size().height];
                            n.linear = is_linear(info);
                        }
                    })
                    .process(move |stream, n| {
                        let Some(format) = n.format else { return };
                        let Some(mut buffer) = stream.dequeue_buffer() else {
                            return;
                        };
                        let datas = buffer.datas_mut();
                        let Some(d) = datas.first_mut() else { return };
                        let (offset, size, stride) = {
                            let c = d.chunk();
                            (c.offset() as usize, c.size() as usize, c.stride())
                        };
                        let [w, h] = n.size;
                        if w == 0 || h == 0 {
                            return;
                        }
                        let stride = if stride > 0 { stride as usize } else { w as usize * 4 };
                        let needed = stride * (h as usize - 1) + w as usize * 4;
                        let data = if let Some(bytes) = d.data() {
                            let end = offset.saturating_add(size).min(bytes.len());
                            if end <= offset || end - offset < needed {
                                return;
                            }
                            bytes[offset..end].to_vec()
                        } else if n.linear && d.type_() == spa::buffer::DataType::DmaBuf {
                            let base = d.as_raw().mapoffset as usize;
                            let max = d.as_raw().maxsize as usize;
                            let Some(bytes) = read_dmabuf_at(d.fd(), base, offset, needed, max) else {
                                return;
                            };
                            bytes
                        } else {
                            return;
                        };
                        let frame = RawFrame {
                            width: w,
                            height: h,
                            stride,
                            format,
                            data,
                        };
                        first_seen_proc.store(true, Ordering::Release);
                        publish_frame_state(&shared_proc, frame, &first_frame);
                    })
                    .register();
                let _listener = match listener {
                    Ok(l) => l,
                    Err(e) => return fail(&ready_tx, e),
                };
                let pods = match format_pods() {
                    Ok(p) => p,
                    Err(e) => {
                        let _ = ready_tx.send(Err(e));
                        return;
                    }
                };
                let (Some(plain), Some(linear)) = (Pod::from_bytes(&pods[0]), Pod::from_bytes(&pods[1])) else {
                    let _ = ready_tx.send(Err("pipewire: format pod".into()));
                    return;
                };
                let mut params = [plain, linear];
                if let Err(e) = stream.connect(
                    spa::utils::Direction::Input,
                    target,
                    pw::stream::StreamFlags::AUTOCONNECT | pw::stream::StreamFlags::MAP_BUFFERS,
                    &mut params,
                ) {
                    return fail(&ready_tx, e);
                }
                mainloop.run();
                if !stop_worker.load(Ordering::Acquire) {
                    terminate_frame_state(
                        &shared,
                        "pipewire: capture loop ended unexpectedly; capture stopped".into(),
                        &ready_tx,
                    );
                }
            })
            .map_err(|e| format!("pipewire thread: {e}"))?;
        // Construct before waiting so Drop also stops the loop on timeout.
        let frames = PipeWireFrames {
            latest,
            stop,
            stop_requested,
        };
        wait_for_first_frame(&ready_rx, FIRST_FRAME_TIMEOUT)?;
        Ok(frames)
    }
}

/// The nodes the portal's PipeWire remote lists, after one core roundtrip.
/// `None` when the loop was stopped first.
fn remote_nodes(
    mainloop: &pw::main_loop::MainLoopRc,
    core: &pw::core::CoreRc,
) -> Result<Option<Vec<RemoteNode>>, pw::Error> {
    let registry = core.get_registry_rc()?;
    let nodes = Rc::new(RefCell::new(Vec::new()));
    let seen = nodes.clone();
    let _registry_listener = registry
        .add_listener_local()
        .global(move |g| {
            if g.type_ == pw::types::ObjectType::Node {
                let serial = g.props.and_then(|p| p.get(OBJECT_SERIAL)).and_then(|s| s.parse().ok());
                seen.borrow_mut().push(RemoteNode { id: g.id, serial });
            }
        })
        .register();
    let done = Rc::new(RefCell::new(false));
    let pending = core.sync(0)?;
    let (flag, quit) = (done.clone(), mainloop.clone());
    let _core_listener = core
        .add_listener_local()
        .done(move |id, seq| {
            if id == pw::core::PW_ID_CORE && seq == pending {
                *flag.borrow_mut() = true;
                quit.quit();
            }
        })
        .register();
    mainloop.run();
    if !*done.borrow() {
        return Ok(None);
    }
    Ok(Some(nodes.take()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use spa::param::format::FormatProperties;
    use spa::pod::deserialize::PodDeserializer;
    use spa::pod::{Property, PropertyFlags, Value};

    fn properties(bytes: &[u8]) -> (u32, Vec<Property>) {
        let (_, value) = PodDeserializer::deserialize_from::<Value>(bytes).expect("pod parses");
        let Value::Object(obj) = value else {
            panic!("not an object: {value:?}")
        };
        assert_eq!(obj.type_, spa::utils::SpaTypes::ObjectParamFormat.as_raw());
        (obj.id, obj.properties)
    }

    fn find(props: &[Property], key: FormatProperties) -> Option<&Property> {
        props.iter().find(|p| p.key == key.as_raw())
    }

    #[test]
    fn the_plain_format_is_offered_first_and_linear_dma_buf_second() {
        // public #1495: niri marks Video:modifier mandatory, so an offer
        // without one never links. Both offers keep the same RGB layouts.
        let [plain, linear] = format_pods().unwrap();
        for bytes in [&plain, &linear] {
            let (id, props) = properties(bytes);
            assert_eq!(id, spa::param::ParamType::EnumFormat.as_raw());
            let Some(Property {
                value: Value::Choice(spa::pod::ChoiceValue::Id(choice)),
                ..
            }) = find(&props, FormatProperties::VideoFormat)
            else {
                panic!("no VideoFormat choice: {props:?}")
            };
            let spa::utils::ChoiceEnum::Enum { alternatives, .. } = &choice.1 else {
                panic!("VideoFormat is not an enum: {choice:?}")
            };
            let formats: Vec<_> = alternatives.iter().map(|id| VideoFormat::from_raw(id.0)).collect();
            assert_eq!(
                formats,
                [
                    VideoFormat::BGRx,
                    VideoFormat::BGRA,
                    VideoFormat::RGBx,
                    VideoFormat::RGBA
                ]
            );
            for f in formats {
                assert!(layout(f).is_some(), "{f:?} offered but not readable");
            }
        }
        let (_, plain) = properties(&plain);
        assert!(find(&plain, FormatProperties::VideoModifier).is_none());

        let (_, linear) = properties(&linear);
        let modifier = find(&linear, FormatProperties::VideoModifier).expect("modifier offered");
        // Linear only: a tiled or implicit layout would be read as garbage.
        assert_eq!(modifier.value, Value::Long(MOD_LINEAR));
        assert!(modifier.flags.contains(PropertyFlags::MANDATORY));
    }

    fn negotiated(modifier: Option<i64>) -> spa::param::video::VideoInfoRaw {
        use spa::param::format::{MediaSubtype, MediaType};
        let mut properties = vec![
            spa::pod::property!(FormatProperties::MediaType, Id, MediaType::Video),
            spa::pod::property!(FormatProperties::MediaSubtype, Id, MediaSubtype::Raw),
            spa::pod::property!(FormatProperties::VideoFormat, Id, VideoFormat::BGRx),
            spa::pod::property!(
                FormatProperties::VideoSize,
                Rectangle,
                spa::utils::Rectangle {
                    width: 640,
                    height: 480
                }
            ),
        ];
        if let Some(m) = modifier {
            properties.push(Property::new(FormatProperties::VideoModifier.as_raw(), Value::Long(m)));
        }
        let obj = spa::pod::Object {
            type_: spa::utils::SpaTypes::ObjectParamFormat.as_raw(),
            id: spa::param::ParamType::Format.as_raw(),
            properties,
        };
        let bytes =
            spa::pod::serialize::PodSerializer::serialize(std::io::Cursor::new(Vec::new()), &Value::Object(obj))
                .unwrap()
                .0
                .into_inner();
        let mut info = spa::param::video::VideoInfoRaw::default();
        info.parse(Pod::from_bytes(&bytes).unwrap()).unwrap();
        assert_eq!(info.size().width, 640);
        info
    }

    #[test]
    fn only_a_linear_modifier_lets_a_dma_buf_be_read() {
        assert!(is_linear(negotiated(Some(MOD_LINEAR))));
        // No modifier (shared memory, or an implicit DMA-BUF layout).
        assert!(!is_linear(negotiated(None)));
        // DRM_FORMAT_MOD_INVALID and a tiled modifier (I915_FORMAT_MOD_X_TILED).
        assert!(!is_linear(negotiated(Some(0x00ff_ffff_ffff_ffff))));
        assert!(!is_linear(negotiated(Some(0x0100_0000_0000_0001))));
    }

    #[test]
    fn a_mapped_buffer_copies_only_the_asked_bytes() {
        // A plain file maps like a DMA-BUF; the sync ioctl fails on it and
        // is ignored, as on a buffer that needs no sync.
        use std::io::{Seek, SeekFrom, Write};
        use std::os::fd::AsRawFd;
        let path = std::env::temp_dir().join(format!("freefall-dmabuf-{}", std::process::id()));
        let mut file = std::fs::File::create(&path).unwrap();
        let empty = std::fs::File::open(&path).unwrap();
        assert_eq!(read_dmabuf(empty.as_raw_fd(), 0, 1, 1), None);
        let bytes: Vec<u8> = (0..=250).cycle().take(8192).collect();
        file.write_all(&bytes).unwrap();
        let mut file = std::fs::File::open(&path).unwrap();
        file.seek(SeekFrom::Start(37)).unwrap();
        let fd = file.as_raw_fd();
        assert_eq!(read_dmabuf(fd, 10, 20, 8192).unwrap(), bytes[10..30]);
        assert_eq!(read_dmabuf(fd, 4096, 4096, 0).unwrap(), bytes[4096..]);
        assert_eq!(read_dmabuf(fd, 0, bytes.len(), 1).unwrap(), bytes);
        assert_eq!(read_dmabuf(fd, 10, 20, 1).unwrap(), bytes[10..30]);
        // The second half of the fixture has different bytes at the same chunk offset.
        assert_ne!(bytes[7..27], bytes[4103..4123]);
        for max in [0, 1, 27] {
            assert_eq!(read_dmabuf_at(fd, 4096, 7, 20, max).unwrap(), bytes[4103..4123]);
        }
        assert_eq!(read_dmabuf_at(fd, 4096, 7, 20, 26), None);
        assert_eq!(read_dmabuf_at(fd, 4096, 7, 4089, 1).unwrap(), bytes[4103..]);
        assert_eq!(read_dmabuf_at(fd, 4096, 7, 4090, 1), None);
        assert_eq!(read_dmabuf_at(fd, usize::MAX, 1, 1, 0), None);
        assert_eq!(read_dmabuf_at(fd, usize::MAX, 0, 1, 2), None);
        assert_eq!(read_dmabuf(fd, 4096, 4097, 1), None);
        assert_eq!(file.stream_position().unwrap(), 37);
        // Past the buffer's size, empty, or no descriptor: nothing is mapped.
        assert_eq!(read_dmabuf(fd, 4096, 4097, 8192), None);
        assert_eq!(read_dmabuf(fd, 0, 0, 8192), None);
        assert_eq!(read_dmabuf(-1, 0, 4, 8192), None);
        assert_eq!(read_dmabuf(fd, usize::MAX, 2, 0), None);
        let _ = std::fs::remove_file(&path);
    }
}
