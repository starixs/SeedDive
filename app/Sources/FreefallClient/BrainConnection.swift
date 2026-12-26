import Foundation
import FreefallCore

/// One WebSocket to the brain (`/v1/session`). Text frames are JSON
/// envelopes, binary frames are media. Callbacks arrive on the main queue.
public final class BrainConnection: NSObject, URLSessionWebSocketDelegate {
    public let url: URL
    public var onEvent: ((Envelope) -> Void)?
    public var onMedia: ((MediaFrame) -> Void)?
    public var onOpen: (() -> Void)?
    public var onClose: ((String) -> Void)?
    private let lock = NSLock()
    var task: URLSessionWebSocketTask?
    var session: URLSession?
    private var _isOpen = false
    public var isOpen: Bool { lock.withLock { _isOpen } }
    private var _sentFrames = 0
    public var sentFrames: Int { lock.withLock { _sentFrames } }
    private var _sentEvents = 0
    public var sentEvents: Int { lock.withLock { _sentEvents } }
    private var _droppedFrames = 0
    public var droppedFrames: Int { lock.withLock { _droppedFrames } }
    private var _inFlightVideo = 0
    private var _inFlightAudio = 0
    /// Backpressure caps so a stalled socket cannot accumulate unbounded media buffers.
    public var maxInFlightVideo = 16
    public var maxInFlightAudio = 64

    public init(url: URL) { self.url = url }

    /// Ephemeral session configuration. Loopback brain sockets bypass system
    /// proxies (matching `BrainProcess.probe` and Python `ws_proxy`); remote
    /// sockets keep the system proxy.
    static func sessionConfiguration(for url: URL) -> URLSessionConfiguration {
        let config = URLSessionConfiguration.ephemeral
        if let host = url.host {
            let trimmed = host.hasSuffix(".") ? String(host.dropLast()) : host
            if Disclosure.isLoopback(host: trimmed) {
                config.connectionProxyDictionary = [:]
            }
        }
        return config
    }

    public func connect() {
        guard BrainLaunch.sessionURL(url.absoluteString) != nil else {
            DispatchQueue.main.async { [weak self] in
                self?.onClose?("Remote brain connections must use wss:// (cleartext ws:// is allowed on loopback only)")
            }
            return
        }
        let (oldTask, oldSession, newTask) = lock.withLock { () -> (URLSessionWebSocketTask?, URLSession?, URLSessionWebSocketTask) in
            let oldTask = task
            let oldSession = session
            _isOpen = false
            _inFlightVideo = 0
            _inFlightAudio = 0
            let s = URLSession(configuration: Self.sessionConfiguration(for: url), delegate: self, delegateQueue: nil)
            let t = s.webSocketTask(with: url)
            t.maximumMessageSize = 16 << 20
            session = s
            task = t
            return (oldTask, oldSession, t)
        }
        oldTask?.cancel(with: .normalClosure, reason: nil)
        oldSession?.invalidateAndCancel()
        newTask.resume()
        receive(on: newTask)
    }

    public func close() {
        let (t, s) = lock.withLock { () -> (URLSessionWebSocketTask?, URLSession?) in
            let t = task
            let s = session
            task = nil
            session = nil
            _isOpen = false
            return (t, s)
        }
        t?.cancel(with: .normalClosure, reason: nil)
        s?.invalidateAndCancel()
    }

    /// Tests read outgoing events here (no socket needed).
    var sentTap: ((Envelope) -> Void)?
    /// Tests read outgoing media frames here when no live WebSocket task is attached.
    var mediaTap: ((MediaFrame) -> Void)?
    /// Tests can simulate an async in-flight transport (including backpressure) without a real socket.
    var mediaSender: ((MediaFrame, @escaping (Error?) -> Void) -> Void)?

    public func send(_ env: Envelope) {
        guard let text = try? env.encoded() else { return }
        sendTextFrame(text, event: env)
    }

    func send(elements: AXElements, session: String?, ts: Double) {
        guard let text = try? Envelope.encodedElements(elements, session: session, ts: ts) else { return }
        sendTextFrame(text)
    }

    private func sendTextFrame(_ text: String, event: Envelope? = nil) {
        let t: URLSessionWebSocketTask? = lock.withLock {
            _sentEvents += 1
            return task
        }
        if let sentTap, let captured = event ?? (try? Envelope.decode(text)) { sentTap(captured) }
        guard let t else { return }
        t.send(.string(text)) { [weak self] err in
            if let err { self?.closed("send failed: \(err.localizedDescription)", for: t) }
        }
    }

    /// Enqueues a binary media frame on the active WebSocket task.
    /// Returns `true` only when the frame was accepted into the transport queue;
    /// returns `false` (without incrementing `sentFrames`) when no socket task is
    /// connected or when the in-flight backpressure cap is reached.
    @discardableResult
    public func send(media: MediaFrame, completion: ((Bool) -> Void)? = nil) -> Bool {
        let isVideo = media.kind == .jpeg || media.kind == .displaySegment
        enum DispatchPlan {
            case rejected
            case live(URLSessionWebSocketTask, ((MediaFrame) -> Void)?)
            case customSender((MediaFrame, @escaping (Error?) -> Void) -> Void, ((MediaFrame) -> Void)?)
            case offlineTap((MediaFrame) -> Void)
        }
        let plan: DispatchPlan = lock.withLock {
            if let activeTask = task {
                if isVideo {
                    guard _inFlightVideo < maxInFlightVideo else {
                        _droppedFrames += 1
                        return .rejected
                    }
                    _inFlightVideo += 1
                } else {
                    guard _inFlightAudio < maxInFlightAudio else {
                        _droppedFrames += 1
                        return .rejected
                    }
                    _inFlightAudio += 1
                }
                _sentFrames += 1
                return .live(activeTask, mediaTap)
            }
            if let sender = mediaSender {
                if isVideo {
                    guard _inFlightVideo < maxInFlightVideo else {
                        _droppedFrames += 1
                        return .rejected
                    }
                    _inFlightVideo += 1
                } else {
                    guard _inFlightAudio < maxInFlightAudio else {
                        _droppedFrames += 1
                        return .rejected
                    }
                    _inFlightAudio += 1
                }
                _sentFrames += 1
                return .customSender(sender, mediaTap)
            }
            if let tap = mediaTap {
                if isVideo {
                    guard _inFlightVideo < maxInFlightVideo else {
                        _droppedFrames += 1
                        return .rejected
                    }
                } else {
                    guard _inFlightAudio < maxInFlightAudio else {
                        _droppedFrames += 1
                        return .rejected
                    }
                }
                _sentFrames += 1
                return .offlineTap(tap)
            }
            // No live socket (`task == nil`): do not increment `_sentFrames`.
            return .rejected
        }
        switch plan {
        case .rejected:
            completion?(false)
            return false
        case .offlineTap(let tap):
            tap(media)
            completion?(true)
            return true
        case .customSender(let sender, let tap):
            tap?(media)
            sender(media) { [weak self] err in
                self?.lock.withLock {
                    if isVideo { self?._inFlightVideo = max(0, (self?._inFlightVideo ?? 0) - 1) }
                    else { self?._inFlightAudio = max(0, (self?._inFlightAudio ?? 0) - 1) }
                }
                completion?(err == nil)
            }
            return true
        case .live(let t, let tap):
            tap?(media)
            t.send(.data(media.encoded())) { [weak self] err in
                if let self {
                    self.lock.withLock {
                        if self.task === t {
                            if isVideo { self._inFlightVideo = max(0, self._inFlightVideo - 1) }
                            else { self._inFlightAudio = max(0, self._inFlightAudio - 1) }
                        }
                    }
                    if let err { self.closed("send failed: \(err.localizedDescription)", for: t) }
                }
                completion?(err == nil)
            }
            return true
        }
    }

    func receive(on t: URLSessionWebSocketTask) {
        t.receive { [weak self] result in
            guard let self else { return }
            switch result {
            case .failure(let e):
                self.closed(e.localizedDescription, for: t)
            case .success(let msg):
                if case .string(let s) = msg, let env = try? Envelope.decode(s) {
                    DispatchQueue.main.async {
                        guard self.lock.withLock({ self.task === t }) else { return }
                        self.onEvent?(env)
                    }
                } else if case .data(let d) = msg, let m = try? MediaFrame.decode(d) {
                    DispatchQueue.main.async {
                        guard self.lock.withLock({ self.task === t }) else { return }
                        self.onMedia?(m)
                    }
                }
                if self.lock.withLock({ self.task === t }) { self.receive(on: t) }
            }
        }
    }

    func closed(_ why: String, for activeTask: URLSessionWebSocketTask? = nil) {
        let (fire, s) = lock.withLock { () -> (Bool, URLSession?) in
            if let activeTask, task !== activeTask { return (false, nil) }
            guard _isOpen || task != nil else { return (false, nil) }
            _isOpen = false
            task = nil
            let old = session
            session = nil
            return (true, old)
        }
        guard fire else { return }
        s?.invalidateAndCancel()
        DispatchQueue.main.async {
            guard self.lock.withLock({ self.task == nil }) else { return }
            self.onClose?(why)
        }
    }

    public func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask, didOpenWithProtocol protocol: String?) {
        let opened = lock.withLock { () -> Bool in
            guard task === webSocketTask else { return false }
            _isOpen = true
            return true
        }
        guard opened else { return }
        DispatchQueue.main.async {
            guard self.lock.withLock({ self.task === webSocketTask }) else { return }
            self.onOpen?()
        }
    }

    public func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask,
                           didCloseWith closeCode: URLSessionWebSocketTask.CloseCode, reason: Data?)
    {
        let r = reason.map { String(decoding: $0, as: UTF8.self) } ?? ""
        closed("closed (\(closeCode.rawValue))\(r.isEmpty ? "" : ": " + r)", for: webSocketTask)
    }
}
