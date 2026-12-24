import Foundation

enum SkydiveReplay: Equatable {
    case idle, connecting, requested, unconfirmed
    case recording(Episode), closing(Episode), ready(Episode)

    struct Episode: Equatable {
        let id: String

        init?(_ id: String) {
            guard id.wholeMatch(of: #/ep-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}/#) != nil else { return nil }
            self.id = id
        }
    }

    mutating func acknowledge(_ id: String?) {
        guard self == .requested else { return }
        guard let id = id.flatMap(Episode.init) else {
            self = .unconfirmed
            return
        }
        self = .recording(id)
    }

    mutating func disconnected() {
        switch self {
        case .connecting, .requested, .recording, .closing: self = .unconfirmed
        default: break
        }
    }

    mutating func stop(waitForReply: Bool) {
        switch self {
        case .recording(let id): self = waitForReply ? .closing(id) : .ready(id)
        case .closing(let id) where !waitForReply: self = .ready(id)
        case .connecting, .requested: self = .unconfirmed
        default: break
        }
    }

    static let root = URL.applicationSupportDirectory.appending(path: "StarDive/Skydive Replays")

    // Recheck on click. The service replaces index.html when the stream closes.
    func destination(folder: Bool, root: URL = Self.root, saved: URL? = nil) -> URL? {
        guard root.isFileURL else { return nil }
        var url = root.deletingLastPathComponent()
        func valid(_ type: URLFileResourceType) -> Bool {
            guard let values = try? url.resourceValues(forKeys: [.fileResourceTypeKey, .isAliasFileKey, .isSymbolicLinkKey]) else { return false }
            return values.fileResourceType == type && values.isAliasFile != true && values.isSymbolicLink != true
        }
        guard valid(.directory) else { return nil }
        url = root
        guard valid(.directory) else { return nil }
        if folder { return url }
        if let saved {
            let name = saved.deletingLastPathComponent().lastPathComponent
            guard saved.isFileURL, name.wholeMatch(of: #/run-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}/#) != nil,
                  saved.path == root.appending(path: name).appending(path: "index.html").path else { return nil }
            url.append(path: name)
        } else {
            guard case .ready(let episode) = self else { return nil }
            url.append(path: episode.id)
        }
        guard valid(.directory) else { return nil }
        url.append(path: "index.html")
        return valid(.regular) ? url : nil
    }
}
