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

    public func send(_ env: Envelope) {
        guard let text = try? env.encoded() else { return }
        let t: URLSessionWebSocketTask? = lock.withLock {
            _sentEvents += 1
            return task
        }
        sentTap?(env)
        guard let t else { return }
        t.send(.string(text)) { [weak self] err in
            if let err { self?.closed("send failed: \(err.localizedDescription)", for: t) }
        }
    }

    public func send(media: MediaFrame, completion: ((Bool) -> Void)? = nil) {
        let isVideo = media.kind == .jpeg || media.kind == .displaySegment
        let t: URLSessionWebSocketTask? = lock.withLock {
            if isVideo {
                guard _inFlightVideo < maxInFlightVideo else {
                    _droppedFrames += 1
                    return nil
                }
                _sentFrames += 1
                if task != nil { _inFlightVideo += 1 }
            } else {
                guard _inFlightAudio < maxInFlightAudio else {
                    _droppedFrames += 1
                    return nil
                }
                _sentFrames += 1
                if task != nil { _inFlightAudio += 1 }
            }
            return task
        }
        guard let t else { completion?(false); return }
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
