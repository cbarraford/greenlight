import Foundation

/// What each host last said, on this phone, for when it can't be reached. Never a token or a terminal's text.
/// iOS keeps these files locked until the first unlock after a restart, like the pairings. They're in no backup.
struct Known: Sendable {
    let root: URL

    init(name: String = "known") {
        root = URL.applicationSupportDirectory.appending(path: name)
        ready()
    }

    /// The folder, in no backup. Asked before each write too: a push can start the app while the disk is still locked.
    private func ready() {
        guard !FileManager.default.fileExists(atPath: root.path) else { return }
        try? FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        var (r, no) = (root, URLResourceValues())
        no.isExcludedFromBackup = true
        try? r.setResourceValues(no)
    }

    /// A new pairing is a new folder. Both names come from a host, so nothing in them may be read as a path.
    private func folder(_ h: Host) -> URL { root.appending(path: Known.plain("host " + h.device)) }
    private func file(_ h: Host, _ page: String) -> URL { folder(h).appending(path: Known.plain(page)) }
    private static func plain(_ s: String) -> String { s.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? "_" }

    /// `page` as the host had it `at` that time, or nil when it's still the one kept before. The file's date is when that was last so.
    func keep(_ page: (some Encodable)?, _ name: String, _ h: Host, at was: Date = .now) {
        let at = file(h, name)
        if let page {
            ready()
            try? FileManager.default.createDirectory(at: folder(h), withIntermediateDirectories: true)
            guard (try? JSONEncoder().encode(page).write(to: at, options: .atomic)) != nil else { return }  // the page before keeps its date
        }
        try? FileManager.default.setAttributes([.modificationDate: was], ofItemAtPath: at.path)
    }

    func last<T: Decodable>(_: T.Type, _ name: String, _ h: Host) -> (page: T, at: Date)? {
        let from = file(h, name)
        guard let data = try? Data(contentsOf: from), let page = try? JSONDecoder().decode(T.self, from: data),
              let at = (try? FileManager.default.attributesOfItem(atPath: from.path))?[.modificationDate] as? Date else { return nil }
        return (page, at)
    }

    func forget(_ h: Host) { try? FileManager.default.removeItem(at: folder(h)) }

    /// Drops workspaces nobody has opened for a week: most are finished and gone.
    func prune(_ h: Host, now: Date = .now) {
        for f in (try? FileManager.default.contentsOfDirectory(at: folder(h), includingPropertiesForKeys: [.contentModificationDateKey])) ?? [] where f.lastPathComponent.hasPrefix("space") {
            if let at = try? f.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate, now.timeIntervalSince(at) > 7 * 86400 { try? FileManager.default.removeItem(at: f) }
        }
    }

    // ---- answers that couldn't be sent

    private var waiting: URL { root.appending(path: "held") }
    var held: [Held] {
        get { (try? JSONDecoder().decode([Held].self, from: Data(contentsOf: waiting))) ?? [] }
        nonmutating set {
            ready()
            do { try JSONEncoder().encode(newValue).write(to: waiting, options: .atomic) } catch {
                try? FileManager.default.removeItem(at: waiting)  // no room, say: an answer you took back must not go after a restart
            }
        }
    }
}

/// An answer given while its host couldn't be reached. It's sent only to the question that was on screen.
struct Held: Codable, Identifiable, Hashable, Sendable {
    let host: URL, q: Question, answer: String
    var id: String { host.absoluteString + "#" + q.id }

    enum Now: Equatable { case same, changed, closed }
    /// How its question stands among those the host has open.
    func now(_ open: [Question]) -> Now {
        guard let q = open.first(where: { $0.id == self.q.id }) else { return .closed }
        return q.seen == self.q.seen ? .same : .changed
    }
}

/// Whether this iPhone is on a tailnet: Tailscale's tunnel has an address in 100.64.0.0/10 while it's on.
enum Tailscale {
    static var on: Bool {
        #if targetEnvironment(simulator)
        return GreenlightApp.argument("tailscale") != "off"  // the simulator has the Mac's own networks
        #else
        var first: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&first) == 0, let head = first else { return true }
        defer { freeifaddrs(head) }
        return sequence(first: head, next: { $0.pointee.ifa_next }).contains { i in
            let i = i.pointee
            guard let a = i.ifa_addr, a.pointee.sa_family == UInt8(AF_INET), String(cString: i.ifa_name).hasPrefix("utun") else { return false }
            return a.withMemoryRebound(to: sockaddr_in.self, capacity: 1) { tailnet(UInt32(bigEndian: $0.pointee.sin_addr.s_addr)) }
        }
        #endif
    }
    static func tailnet(_ ip: UInt32) -> Bool { ip >> 22 == 100 << 2 | 1 }  // carriers use the same range, but not on a tunnel
}
