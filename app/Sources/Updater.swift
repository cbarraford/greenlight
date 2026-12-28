import CryptoKit
import Security
import SwiftUI

/// Over-the-air updates (issue 817, docs/UPDATES.md): a downloaded Greenlight reads its channel's signed feed, fetches a newer build,
/// checks it, and asks. Only a yes restarts it: the scripts on every host first, then app/update.sh swaps the app.
/// A build from a checkout carries no backend, so none of this runs there.

/// One bug the user hit or reported whose fix is included in an offered update (issue #1159).
struct FixedBug: Equatable, Identifiable {
    let id: String
    let recordIDs: [String]  // what an acknowledgment names: the record and the fix (`<id>@<commit>`)
    let title: String
    let issueNumber: Int?
    let issueURL: URL?
    let prNumber: Int?

    var label: String { issueNumber.map { "#\($0)" } ?? prNumber.map { "#\($0)" } ?? "Issue" }

    static func parse(_ raw: Any?) -> [FixedBug] {
        guard let list = raw as? [[String: Any]] else { return [] }
        return list.compactMap { d in
            guard let id = d["id"] as? String, !id.isEmpty,
                  let title = d["title"] as? String, !title.isEmpty else { return nil }
            let ids = (d["record_ids"] as? [String]).flatMap { $0.isEmpty ? nil : $0 } ?? [id]
            let issueURL = (d["issue_url"] as? String).flatMap(URL.init(string:)).flatMap { $0.scheme == "https" ? $0 : nil }
            return FixedBug(id: id, recordIDs: ids, title: title,
                            issueNumber: d["issue_number"] as? Int, issueURL: issueURL,
                            prNumber: d["pr_number"] as? Int)
        }
    }
    /// Two hosts can each have a record of one bug: it's one row, and both records are told.
    static func merge(_ all: [FixedBug]) -> [FixedBug] {
        all.reduce(into: []) { out, f in
            guard let url = f.issueURL, let i = out.firstIndex(where: { $0.issueURL == url }) else { return out.append(f) }
            let o = out[i]
            out[i] = FixedBug(id: o.id, recordIDs: o.recordIDs + f.recordIDs.filter { !o.recordIDs.contains($0) }, title: o.title,
                              issueNumber: o.issueNumber, issueURL: o.issueURL, prNumber: o.prNumber)
        }
    }
}

/// One build in a channel's feed (scripts/release.py's `feed`).
struct Release: Equatable {
    struct File: Equatable { let url: URL, sha256: String, size: Int }
    var channel = "stable", version = "", build = 0, commit = "", speaks = 1, minMacOS = "0", notes = ""
    let app: File
    var name: String { Self.name(version) }
    /// What a version is called: main-1234-abcdef0 is "Greenlight main build 1234".
    static func name(_ v: String) -> String { "Greenlight " + (v.split(separator: "-").dropFirst().first.flatMap { v.hasPrefix("main-") ? "main build \($0)" : nil } ?? v) }
    /// The notes to read: release.py writes Markdown for GitHub, whose link to the commit is no use here.
    var news: String {
        notes.split(separator: "\n", omittingEmptySubsequences: false).filter { !$0.hasPrefix("Commit: ") }
            .map { $0.hasPrefix("- ") ? "•  " + $0.dropFirst(2) : String($0) }.joined(separator: "\n").trimmed
    }

    /// Nothing in `data` counts until its signature is checked, over the very bytes that are then parsed.
    static func read(_ data: Data, key: Data, channel: String, scheme: String = "https") throws -> Release {
        guard data.count <= 1 << 20, let outer = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let raw = (outer["body"] as? String).flatMap({ Data(base64Encoded: $0) }), let sig = (outer["sig"] as? String).flatMap({ Data(base64Encoded: $0) }),
              let pub = try? Curve25519.Signing.PublicKey(rawRepresentation: key), pub.isValidSignature(sig, for: raw) else { throw Updater.Failure.badSig }
        guard let j = (try? JSONSerialization.jsonObject(with: raw)) as? [String: Any], j["format"] as? Int == 1, j["channel"] as? String == channel,
              let version = j["version"] as? String, let build = j["build"] as? Int, let speaks = j["protocol"] as? Int, let min = j["min_macos"] as? String,
              let a = j["app"] as? [String: Any], let url = (a["url"] as? String).flatMap(URL.init(string:)), url.scheme == scheme,
              let sha = a["sha256"] as? String, let size = a["size"] as? Int, size > 0 else { throw Updater.Failure.badFeed }
        return Release(channel: channel, version: version, build: build, commit: j["commit"] as? String ?? "",
                       speaks: speaks, minMacOS: min, notes: j["notes"] as? String ?? "",
                       app: File(url: url, sha256: sha, size: size))
    }

    /// Whether a host's scripts are already this build's, or newer. A main build says its number; two stable ones compare by version.
    /// ponytail: a stable host against a main build can't be told apart, so it gets this build's (update.py refuses to go back a schema).
    func covered(by there: String) -> Bool {
        if there == version { return true }
        let p = there.split(separator: "-")
        if p.first == "main" { return p.count > 1 && Int(p[1]).map { $0 >= build } == true }
        let number = { (s: String) in s.range(of: #"^\d+\.\d+\.\d+$"#, options: .regularExpression) != nil }
        return number(there) && number(version) && there.compare(version, options: .numeric) != .orderedAscending
    }

    enum Fit: Equatable { case fits, install(from: String), no(String) }
    /// Can this build's app work with what's on host `h`, and does that need its scripts updated first? Asked before anyone is prompted.
    func fit(_ f: SetupFacts?, on h: String) -> Fit {
        let there = hostDisplayName(h)
        guard let f else { return .no("Greenlight’s scripts on \(there) are updated first, and \(there) didn’t answer.") }
        guard f.installed, f.at["python3"] != nil else { return .fits }  // nothing there to update: Setup's to sort out
        if f.code == "versions", !covered(by: f.version) { return .install(from: f.version) }
        if f.serves.contains(speaks) { return .fits }
        let old = "\(name) doesn’t work with the scripts on \(there). ", at = hostPaths(for: h).code
        return .no(old + (f.code == "versions" ? "They’re from a newer Greenlight." : f.checkout ? "They’re a git checkout at \(at). Pull there, then check again."
            : "You put them at \(at) yourself. Update them the same way, then check again."))
    }
}

/// Commands a quit would cut short, counted by SSHExecutor: a restart waits for them.
final class LiveActions: @unchecked Sendable {
    static let shared = LiveActions()
    private let lock = NSLock()
    private var n = 0
    var count: Int { lock.withLock { n } }
    func add(_ d: Int) { lock.withLock { n += d } }
    /// Not the dashboard's stream or an outbox's tail, which only read and never end, nor a chat turn, which goes on by itself.
    static func counts(_ verb: String, streams: Bool) -> Bool { !(verb == "dash.stream" || verb.hasPrefix("chat.") || (streams && verb == "shell")) }
}

final class Updater: ObservableObject {
    static let shared = Updater()
    enum Failure: String, Error { case net, noFeed = "no_feed", badSig = "bad_sig", badFeed = "bad_feed", badFile = "bad_file", badTeam = "bad_team", disk }
    enum Hold: String { case voice, action, report, typing, inUse }
    enum Stage: Equatable { case idle, ready, waiting(Hold), applying, failed(String) }

    @Published private(set) var stage = Stage.idle
    @Published private(set) var release: Release?
    @Published private(set) var fixedBugs: [FixedBug] = []
    @Published private(set) var busy = ""
    @Published private(set) var noteTitle = ""
    @Published private(set) var note = ""  // how the last check went, when it isn't "up to date"
    @Published private(set) var checkedAt: Date?
    @Published var auto: Bool = ud.object(forKey: "updateCheck") as? Bool ?? true { didSet { ud.set(auto, forKey: "updateCheck"); if auto, !oldValue { check() } } }
    @Published var channel: String {
        didSet {
            guard channel != oldValue else { return }
            ud.set(channel, forKey: "updateChannel")
            turn += 1; busy = ""; release = nil; fixedBugs = []; staged = nil; note = ""; settle(.idle)
            check(asked: true)
        }
    }

    enum Here { case works, ownBuild, misplaced }
    // what it knows of this app, and what leaves it: the tests swap these
    var here: Here
    var mine = Int(Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String ?? "") ?? 0
    /// release.sh's: macOS takes only numbers in Info.plist, so a main build is 0.0.0 there.
    static let shipped = Bundle.main.url(forResource: "VERSION", withExtension: nil).flatMap { try? String(contentsOf: $0, encoding: .utf8) }?.trimmed ?? ""
    var version = shipped
    var key = Bundle.main.url(forResource: "feed-key", withExtension: "pub").flatMap { try? String(contentsOf: $0, encoding: .utf8) }.map(unhex) ?? Data()
    /// Signed along with the app, so a running one can't be pointed elsewhere.
    var feeds = Bundle.main.object(forInfoDictionaryKey: "GreenlightFeed") as? String ?? "https://github.com/cbarraford/greenlight/releases/download"
    var app = Bundle.main.bundleURL
    var helper = Bundle.main.url(forResource: "update", withExtension: "sh")
    var dir = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0].appendingPathComponent("Greenlight/update")
    var hosts = macSide && !isLocalHost(host) ? [host, "local"] : [host]
    var executor: RemoteExecutor = defaultExecutor
    var genuine: (URL, Int) -> Bool = { Updater.genuine($0, build: $1) }
    var held: (_ clicked: Date, _ away: Bool) -> Hold? = { _, _ in nil }
    var forwards: () -> Int = { 0 }
    var show: (_ key: Bool) -> Void = { _ in }
    var close: () -> Void = {}
    var quit: () -> Void = { NSApp.terminate(nil) }
    var openURL: (URL) -> Void = { u in if !uitest { NSWorkspace.shared.open(u) } }
    var asksFixes = !unittest  // the bugs you hit, on every host (issue 1159)
    var every: TimeInterval = 1, healthy: TimeInterval = 10, period: TimeInterval = 6 * 3600

    private var staged: URL?, turn = 0, timer: Timer?
    private var again = false  // a check from the window that said it failed, which says how this one went too
    private let work = DispatchQueue(label: "greenlight.updater", qos: .utility)
    private lazy var net: URLSession = {
        let c = URLSessionConfiguration.ephemeral
        c.httpAdditionalHeaders = ["User-Agent": "Greenlight"]  // no version, no machine
        return URLSession(configuration: c)
    }()

    init() {
        let ro = (try? Bundle.main.bundleURL.resourceValues(forKeys: [.volumeIsReadOnlyKey]))?.volumeIsReadOnly ?? false
        here = bundledBackend == nil || devDir != nil || uitest || selftest || unittest ? .ownBuild : misplaced(Bundle.main.bundlePath, readOnly: ro) ? .misplaced : .works
        channel = ud.string(forKey: "updateChannel") ?? Self.home(Self.shipped)
    }

    /// The channel a build came from, until you pick one.
    static func home(_ v: String) -> String { v.hasPrefix("main-") ? "main" : "stable" }

    // MARK: launch

    /// At launch: how the last restart went, then the first check, and one every 6 hours.
    func begin() {
        guard here == .works else { return }
        reckon()
        ackOwed()
        if auto { check() }
        timer?.invalidate()
        timer = Timer.scheduledTimer(withTimeInterval: period, repeats: true) { [weak self] _ in self?.ackOwed(); if self?.auto == true { self?.check() } }
    }

    /// `updateTried` is there when a restart was for an update. This build, or a later one: up, once it has run a while. An older
    /// one: update.sh put it back (`failed` says the new one kept crashing), or never got to swap.
    func reckon() {
        let tried = ud.integer(forKey: "updateTried")
        guard tried > 0 else { return }
        if mine >= tried { DispatchQueue.main.asyncAfter(deadline: .now() + healthy) { [weak self] in self?.cameUp() }; return }
        let crashed = (try? String(contentsOf: dir.appendingPathComponent("failed"), encoding: .utf8))?.trimmed == "\(tried)"
        ud.removeObject(forKey: "updateTried")
        ud.removeObject(forKey: "updateAnnouncedFixes")
        if crashed { ud.set(tried, forKey: "updateSkip") }
        event(crashed ? "rollback" : "update_apply", crashed ? "crash_loop" : "not_swapped")
        undoHosts()
        settle(.failed(crashed ? "The new version stopped twice as it opened, so this one is back. Greenlight waits for the next version." : "The new version couldn’t be put in place, so nothing changed."))
        show(false)
    }
    /// Tells update.sh this build works: it throws the old one away. Also on a quit before then, which isn't a crash.
    func cameUp() {
        let tried = ud.integer(forKey: "updateTried")
        guard tried > 0, mine >= tried else { return }
        try? "\(tried)\n".write(to: dir.appendingPathComponent("launched"), atomically: true, encoding: .utf8)
        ud.removeObject(forKey: "updateTried"); ud.removeObject(forKey: "updateUndo")
        ackFixes()
        try? FileManager.default.removeItem(at: dir.appendingPathComponent("dl"))
        event("update_apply", "ok")
    }

    // MARK: check and download

    /// `asked`: you did (Check now), so an answer you put off comes up again.
    func check(asked: Bool = false) {
        guard here == .works, busy.isEmpty else { return }
        switch stage {
        case .idle, .ready: again = false
        case .failed: again = asked; if !asked { return }
        case .waiting, .applying: return
        }
        guard let url = URL(string: "\(feeds)/feed-\(channel)/channel-\(channel).json"), let scheme = url.scheme else { return }
        turn += 1; let t = turn, channel = channel, key = key
        busy = "Checking for updates…"
        var req = URLRequest(url: url); req.cachePolicy = .reloadIgnoringLocalCacheData
        net.dataTask(with: req) { [weak self] d, r, _ in
            let got = Result { () throws -> Release in
                if (r as? HTTPURLResponse)?.statusCode == 404 { throw Failure.noFeed }
                guard let d, (r as? HTTPURLResponse)?.statusCode ?? 200 == 200 else { throw Failure.net }
                return try Release.read(d, key: key, channel: channel, scheme: scheme)
            }
            DispatchQueue.main.async {
                guard let self, t == self.turn else { return }
                self.checkedAt = Date(); self.busy = ""
                switch got {
                case .failure(let e): self.failed(e, "update_check")
                case .success(let r): self.event("update_check", r.build > self.mine ? "newer" : "ok"); self.found(r, asked: asked)
                }
            }
        }.resume()
    }

    private func found(_ r: Release, asked: Bool) {
        note = ""
        guard r.build > mine, r.build != ud.integer(forKey: "updateSkip") else {
            staged = nil; release = nil; fixedBugs = []; settle(.idle)
            if r.build > mine { say("\(r.name) didn’t work here", "It stopped twice as it opened, so Greenlight waits for the next version.") }
            return
        }
        if release == r, staged != nil { return fitHosts(asked: asked) }
        staged = nil; release = r; fixedBugs = []; settle(.idle)
        let v = r.minMacOS.split(separator: ".").compactMap { Int($0) } + [0, 0]
        guard ProcessInfo.processInfo.isOperatingSystemAtLeast(.init(majorVersion: v[0], minorVersion: v[1], patchVersion: 0)) else { return say("\(r.name) is out", "It needs macOS \(r.minMacOS) or later.") }
        guard FileManager.default.isWritableFile(atPath: app.deletingLastPathComponent().path), FileManager.default.isWritableFile(atPath: app.path) else {
            return say("\(r.name) is out", "You can’t change the app in \(app.deletingLastPathComponent().path). Ask whoever installed it to update it.")
        }
        download(r, asked: asked)
    }

    private func download(_ r: Release, asked: Bool) {
        turn += 1; let t = turn, dl = dir.appendingPathComponent("dl"), zip = dl.appendingPathComponent("\(r.build).zip"), t0 = Date()
        busy = "Downloading \(r.name)…"
        let unpack = { [weak self, genuine] (fetched: URL?) in
            let got = Result { () throws -> URL in
                let fm = FileManager.default
                if let fetched {
                    guard Self.matches(fetched, r.app) else { throw Failure.badFile }
                    try? fm.removeItem(at: dl)
                    do { try fm.createDirectory(at: dl, withIntermediateDirectories: true); try fm.moveItem(at: fetched, to: zip) } catch { throw Failure.disk }
                }
                let out = dl.appendingPathComponent("app"), new = out.appendingPathComponent("Greenlight.app")
                try? fm.removeItem(at: out)
                guard Subprocess.runBounded(exe: "/usr/bin/ditto", args: ["-x", "-k", zip.path, out.path], timeout: 300).exitCode == 0 else { throw Failure.disk }
                guard genuine(new, r.build) else { throw Failure.badTeam }
                return new
            }
            DispatchQueue.main.async {
                guard let self, t == self.turn else { return }
                self.busy = ""
                switch got {
                case .failure(let e): self.failed(e, "update_download")
                case .success(let u): self.event("update_download", "ok", since: t0); self.staged = u; self.fitHosts(asked: asked)
                }
            }
        }
        work.async { [weak self] in
            if Self.matches(zip, r.app) { return unpack(nil) }  // fetched before a quit
            self?.net.downloadTask(with: r.app.url) { [weak self] f, resp, _ in
                guard let f, (resp as? HTTPURLResponse)?.statusCode ?? 200 == 200 else {
                    return DispatchQueue.main.async { if let self, t == self.turn { self.busy = ""; self.failed(Failure.net, "update_download") } }
                }
                unpack(f)  // here: the file is gone once this returns
            }.resume()
        }
    }

    /// Asks only when every host can go along, so a yes isn't followed by a no.
    private func fitHosts(asked: Bool) {
        guard let r = release else { return }
        turn += 1; let t = turn
        busy = "Checking \(hosts.map { hostDisplayName($0) }.joined(separator: " and "))…"
        func next(_ left: ArraySlice<String>) {
            guard let h = left.first else {
                loadFixes(for: r) { [weak self] fixes in
                    guard let self, t == self.turn else { return }
                    self.fixedBugs = fixes
                    self.busy = ""; self.settle(.ready)
                    if asked || ud.integer(forKey: "updateLater") != r.build || ud.double(forKey: "updateLaterUntil") < Date().timeIntervalSince1970 { self.show(false) }
                }
                return
            }
            probe(h) { [weak self] f in
                guard let self, t == self.turn else { return }
                if case .no(let why) = r.fit(f, on: h) { self.busy = ""; self.settle(.idle); self.say("\(r.name) is out", why); self.event("update_check", "unfit"); return }
                next(left.dropFirst())
            }
        }
        next(hosts[...])
    }
    private func loadFixes(for r: Release, _ done: @escaping ([FixedBug]) -> Void) {
        var ask: [String: Any] = ["op": "fixes_for_update", "target_version": r.version, "target_build": r.build]
        if !r.commit.isEmpty { ask["target_commit"] = r.commit }
        if !version.isEmpty { ask["current_version"] = version }
        askHosts(ask) { done(FixedBug.merge($0.flatMap { FixedBug.parse($0?["fixes"]) })) }
    }
    /// The fixes the last update prompt named, until every host has noted that you were told. Their footers stay quiet meanwhile.
    var unackedFixes: [String] { ud.stringArray(forKey: "updateAnnouncedFixes") ?? [] }
    /// An acknowledgment that didn't get through: not while a restart is still being judged, as that one may be rolled back.
    private func ackOwed() { if ud.integer(forKey: "updateTried") == 0 { ackFixes() } }
    private func ackFixes() {
        let ids = unackedFixes
        guard !ids.isEmpty else { return }
        askHosts(["op": "ack_fixes", "ids": ids, "version": version, "via": "update_prompt"]) { [weak self] got in
            guard !got.isEmpty, got.allSatisfy({ $0?["ok"] as? Bool == true }), self?.unackedFixes == ids else { return }
            ud.removeObject(forKey: "updateAnnouncedFixes")
        }
    }
    /// diag.py bug on every host at once, as the bugs are kept where they were hit; nil for one that didn't answer.
    private func askHosts(_ ask: [String: Any], _ done: @escaping ([[String: Any]?]) -> Void) {
        guard asksFixes, let data = try? JSONSerialization.data(withJSONObject: ask), !hosts.isEmpty else { return done([]) }
        var got = [[String: Any]?](), left = hosts.count
        for h in hosts {
            executor.run("\(pyCmd(on: h))/diag.py bug", on: h, stdin: String(decoding: data, as: UTF8.self), mux: false) { res in
                got.append((try? JSONSerialization.jsonObject(with: Data(res.stdout.utf8))) as? [String: Any])
                left -= 1
                if left == 0 { done(got) }
            }
        }
    }
    private func probe(_ h: String, _ then: @escaping (SetupFacts?) -> Void) {
        let p = hostPaths(for: h)
        executor.run(SetupFacts.script(code: p.code, home: p.home), on: h, stdin: "", mux: false) { then(SetupFacts($0.stdout)) }
    }

    private func failed(_ e: Error, _ kind: String) {
        let f = e as? Failure ?? .net
        event(kind, f.rawValue)
        settle(staged == nil ? .idle : .ready)
        switch f {
        case .net: say("Couldn’t \(kind == "update_check" ? "check for updates" : "download the update")", "GitHub didn’t answer. " + (auto ? "Greenlight tries again later." : "Check again in a while."))
        case .noFeed: say("No updates yet", "Nothing has been released in this channel.")
        case .badSig, .badFeed, .badFile, .badTeam: say("Turned down an update", "It isn’t signed the way Greenlight’s are, so nothing was installed.")
        case .disk: say("Couldn’t unpack the update", "Make some room on this Mac, then check again.")
        }
    }
    private func say(_ title: String, _ text: String) {
        noteTitle = title; note = text
        if again { again = false; settle(.failed(text)); show(false) }
    }

    // MARK: the restart

    private var clicked = Date()
    private(set) var away = false
    /// Restart now, or (`away`) once you've left the Mac alone for a while. Either waits for what a restart would cut short.
    func restart(away: Bool = false) {
        guard stage == .ready, staged != nil else { return }
        turn += 1; busy = ""; clicked = Date(); self.away = away
        event("update_ask", away ? "idle" : "now")
        tryRestart(turn)
    }
    private func tryRestart(_ t: Int) {
        guard t == turn, let r = release, let staged else { return }
        if let why = held(clicked, away) {
            settle(.waiting(why))
            return DispatchQueue.main.asyncAfter(deadline: .now() + every) { [weak self] in self?.tryRestart(t) }
        }
        settle(.applying)
        work.async { [weak self, genuine] in
            let ok = genuine(staged, r.build)  // again: it has been on the disk since it was checked
            DispatchQueue.main.async {
                guard let self else { return }
                guard ok else { self.staged = nil; return self.stop("The download changed after it was checked, so it wasn’t installed. Check again to fetch a new one.", "bad_team") }
                self.updateHosts(self.hosts[...], r) { why, outcome in
                    if let why { return self.stop(why, outcome) }
                    // the hosts took a while: whatever started since is waited for too
                    DispatchQueue.main.async { if self.held(self.clicked, self.away) != nil { self.tryRestart(t) } else { self.handOver(staged, r) } }
                }
            }
        }
    }
    func later() {
        guard stage == .ready, let r = release else { return }
        ud.set(r.build, forKey: "updateLater"); ud.set(Date().timeIntervalSince1970 + 86400, forKey: "updateLaterUntil")
        event("update_ask", "declined")
        close()
    }
    /// The window's own close button is a Later too, or the end of reading why it didn't work. A wait goes on without it.
    func closed() {
        if case .failed = stage { again = false; settle(staged == nil ? .idle : .ready) } else if stage == .ready, ud.integer(forKey: "updateLater") != release?.build
            || ud.double(forKey: "updateLaterUntil") < Date().timeIntervalSince1970 { later() }
    }
    /// Off a wait.
    func dismiss() {
        guard case .waiting = stage else { return }
        turn += 1; undoHosts(); settle(.ready); later()
    }

    private func updateHosts(_ left: ArraySlice<String>, _ r: Release, _ then: @escaping (String?, String) -> Void) {
        guard let h = left.first, let staged else { return then(nil, "ok") }
        probe(h) { [weak self] f in
            guard let self else { return }
            let there = hostDisplayName(h)
            switch r.fit(f, on: h) {
            case .fits: self.updateHosts(left.dropFirst(), r, then)
            case .no(let why): then(why, "unfit")
            case .install(let from):
                guard let d = try? Data(contentsOf: staged.appendingPathComponent("Contents/Resources/backend.tar.gz")) else { return then("The download is incomplete. Check again.", "disk") }
                var undo = self.undo
                if undo[h] == nil, !from.isEmpty { undo[h] = from; self.undo = undo }
                self.executor.run(SetupState.command(on: h, args: " update"), on: h, stdin: d.base64EncodedString(), mux: false) { res in
                    let j = SetupState.answer(res), why = j["reason"] as? String ?? "no answer"
                    if j["ok"] as? Bool == true { return self.updateHosts(left.dropFirst(), r, then) }
                    then(why == "busy" ? "An automation is still running on \(there). Try again in a few minutes." : "Couldn’t update Greenlight’s scripts on \(there) (\(why)).", why == "busy" ? "busy" : "backend")
                }
            }
        }
    }
    /// The versions the hosts had before this update, while it isn't through.
    private var undo: [String: String] {
        get { ud.dictionary(forKey: "updateUndo") as? [String: String] ?? [:] }
        set { newValue.isEmpty ? ud.removeObject(forKey: "updateUndo") : ud.set(newValue, forKey: "updateUndo") }
    }
    /// ponytail: tried once. A host that's gone by now keeps the newer scripts, which still serve this app, or the version check says so.
    private func undoHosts() {
        for (h, v) in undo {
            let p = hostPaths(for: h)
            executor.run("GREENLIGHT_HOME=\(shellPath(p.home)) GREENLIGHT_SKILL=\(shellPath(p.code)) \(pythonPath(on: h))python3 \(shellPath(p.code))/scripts/update.py swap \(shellQuote(v))",
                         on: h, stdin: "", mux: false) { _ in }
        }
        undo = [:]
    }

    /// launchd runs it, not the app: macOS counts what an app started as part of it, and can end all of that once the app quits.
    private func handOver(_ new: URL, _ r: Release) {
        let log = dir.appendingPathComponent("update.log"), plist = dir.appendingPathComponent("update.plist")
        let label = "\(Bundle.main.bundleIdentifier ?? "greenlight").update.\(getpid())", gui = "gui/\(getuid())"
        let argv = ["/bin/bash", helper?.path ?? "", "\(getpid())", app.path, new.path, dir.path, "\(r.build)"]
        FileManager.default.createFile(atPath: log.path, contents: nil)
        ud.set(r.build, forKey: "updateTried")
        let fixIDs = fixedBugs.flatMap(\.recordIDs)
        if !fixIDs.isEmpty { ud.set(fixIDs, forKey: "updateAnnouncedFixes") } else { ud.removeObject(forKey: "updateAnnouncedFixes") }
        do {
            let job = Updater.job(label, argv, log: log.path, env: ProcessInfo.processInfo.environment)
            try PropertyListSerialization.data(fromPropertyList: job, format: .xml, options: 0).write(to: plist, options: .atomic)
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: plist.path)  // it holds the environment
        } catch { return stop("The update couldn’t start.", "spawn") }
        Updater.launchctl("bootout", "\(gui)/\(label)")  // an earlier try's, done but still loaded
        let ok = Updater.launchctl("bootstrap", gui, plist.path)
        try? FileManager.default.removeItem(at: plist)
        guard ok else { return stop("The update couldn’t start.", "spawn") }
        quit()
        DispatchQueue.main.asyncAfter(deadline: .now() + 70) { [weak self] in self?.stop("Greenlight couldn’t close, so nothing changed.", "no_quit") }  // update.sh gave up at 60
    }
    /// Runs once: no KeepAlive, or a run that gave up would swap the app at some later quit.
    static func job(_ label: String, _ argv: [String], log: String, env: [String: String]) -> [String: Any] {
        ["Label": label, "ProgramArguments": argv, "RunAtLoad": true, "ProcessType": "Interactive",
         "EnvironmentVariables": env, "StandardOutPath": log, "StandardErrorPath": log]
    }
    @discardableResult static func launchctl(_ args: String...) -> Bool {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/launchctl"); p.arguments = args
        p.standardOutput = FileHandle.nullDevice; p.standardError = FileHandle.nullDevice
        do { try p.run() } catch { return false }
        p.waitUntilExit()
        return p.terminationStatus == 0
    }
    private func stop(_ why: String, _ outcome: String) {
        ud.removeObject(forKey: "updateTried")
        ud.removeObject(forKey: "updateAnnouncedFixes")
        event("update_apply", outcome)
        undoHosts(); settle(.failed(why)); show(false)
    }

    /// Every change of stage: with nothing left to say, the window goes.
    private func settle(_ s: Stage) { if stage != s { stage = s }; if s == .idle { close() } }
    private func event(_ kind: String, _ outcome: String, since: Date? = nil) {
        Diag.event(kind, ["channel": channel, "outcome": outcome].merging(since.map { ["secs": Date().timeIntervalSince($0).rounded()] } ?? [:]) { a, _ in a })
    }
    /// --uitest: the window's and the pane's states, none of which it can reach.
    func stub(_ s: Stage, _ r: Release?, busy: String = "", title: String = "", note: String = "", fixes: [FixedBug] = []) {
        here = .works; version = "0.1.0"; noteTitle = title; hosts = []; release = r; fixedBugs = fixes; self.busy = busy; self.note = note; checkedAt = Date(); stage = s
        staged = r == nil ? nil : dir; helper = nil
    }

    // MARK: the checks

    static func matches(_ f: URL, _ want: Release.File) -> Bool {
        guard let h = try? FileHandle(forReadingFrom: f) else { return false }
        defer { try? h.close() }
        var sha = SHA256(), n = 0
        while let d = try? h.read(upToCount: 1 << 20), !d.isEmpty { sha.update(data: d); n += d.count; if n > want.size { return false } }
        return n == want.size && sha.finalize().map { String(format: "%02x", $0) }.joined() == want.sha256
    }

    /// The unpacked app is whole, is build `build`, and is by whoever signed the one that's running (`by`). A signed release takes only
    /// its own team's. An ad hoc one has no team to compare, so there it's the feed's signature that vouches for the maker.
    static func genuine(_ app: URL, build: Int, by mine: SecStaticCode? = running()) -> Bool {
        var new: SecStaticCode?, req: SecRequirement?
        guard let mine, let me = signer(mine), SecStaticCodeCreateWithPath(app as CFURL, [], &new) == errSecSuccess, let new else { return false }
        if !me.team.isEmpty { guard SecCodeCopyDesignatedRequirement(mine, [], &req) == errSecSuccess, req != nil else { return false } }
        let all = SecCSFlags(rawValue: kSecCSStrictValidate | kSecCSCheckNestedCode | kSecCSCheckAllArchitectures)
        guard SecStaticCodeCheckValidity(new, all, req) == errSecSuccess, signer(new)?.id == me.id else { return false }
        let info = (try? Data(contentsOf: app.appendingPathComponent("Contents/Info.plist"))).flatMap { try? PropertyListSerialization.propertyList(from: $0, format: nil) } as? [String: Any]
        return info?["CFBundleVersion"] as? String == "\(build)"
    }
    static func running() -> SecStaticCode? {
        var me: SecCode?, s: SecStaticCode?
        guard SecCodeCopySelf([], &me) == errSecSuccess, let me, SecCodeCopyStaticCode(me, [], &s) == errSecSuccess else { return nil }
        return s
    }
    static func signer(_ c: SecStaticCode) -> (id: String, team: String)? {
        var d: CFDictionary?
        guard SecCodeCopySigningInformation(c, SecCSFlags(rawValue: kSecCSSigningInformation), &d) == errSecSuccess, let i = d as? [String: Any],
              let id = i[kSecCodeInfoIdentifier as String] as? String else { return nil }
        return (id, i[kSecCodeInfoTeamIdentifier as String] as? String ?? "")
    }

    /// What a restart now would cut short. Times are seconds ago; `clicked`: when you said yes.
    static func hold(voice: Bool, actions: Int, report: Bool, typed: TimeInterval, touched: TimeInterval, clicked: TimeInterval, away: Bool) -> Hold? {
        voice ? .voice : actions > 0 ? .action : report ? .report : typed < min(10, clicked) ? .typing : away && touched < 300 ? .inUse : nil
    }
    static func hold(voice: Bool, clicked: Date, away: Bool) -> Hold? {
        let ago = { (t: CGEventType) in CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: t) }
        return hold(voice: voice, actions: LiveActions.shared.count, report: BugReportState.shared.unsaved, typed: ago(.keyDown),
                    touched: ago(CGEventType(rawValue: ~0)!), clicked: -clicked.timeIntervalSinceNow, away: away)  // ~0: any input
    }
}

func unhex(_ s: String) -> Data {
    let c = Array(s.trimmed)
    let bytes: [UInt8] = stride(from: 0, to: c.count - 1, by: 2).compactMap { i in UInt8(String(c[i ... i + 1]), radix: 16) }
    return Data(bytes)
}

/// The question, then how the restart is going (§10.15).
struct UpdateView: View {
    @ObservedObject var settings: AppSettings
    @ObservedObject var ui = Updater.shared

    var body: some View {
        let _ = settings.look
        VStack(spacing: 0) {
            Rectangle().fill(line).frame(height: 1)
            switch ui.stage {
            case .ready: ask
            case .waiting(let why): message("waiting", Self.waiting(why), Self.waits(why))
            case .applying: message(nil, "Updating Greenlight", "It closes and opens again by itself.")
            case .failed(let why): message("crashed", "Couldn’t update Greenlight", why)
            case .idle: Spacer()
            }
            Rectangle().fill(line).frame(height: 1)
            footer
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity).background(bg).tint(accent)
        .background(Button("") { ui.close() }.keyboardShortcut(.cancelAction).opacity(0).accessibilityHidden(true))
    }

    static func waiting(_ h: Updater.Hold) -> String { h == .inUse ? "Restarting when you’re away" : "Waiting to restart" }
    static func waits(_ h: Updater.Hold) -> String {
        switch h {
        case .voice: "Waiting for your voice session to end."
        case .action: "Waiting for a running action to finish."
        case .report: "Waiting for you to file or close your bug report."
        case .typing: "Waiting for you to stop typing."
        case .inUse: "Waiting until you’ve left this Mac alone for 5 minutes."
        }
    }
    /// The promise is what tests/test_uitest_relaunch.py checks, and the forwards are what it can't keep.
    static func safe(forwards n: Int) -> String {
        "Restarting is safe: your agents keep running, and your windows, terminals, chats and drafts come back where you left them."
            + (n == 0 ? "" : n == 1 ? " Your open port forward closes." : " Your \(n) open port forwards close.")
    }
    private var ask: some View {
        VStack(alignment: .leading, spacing: DS.Space.s16) {
            VStack(alignment: .leading, spacing: DS.Space.s4) {
                Text("\(ui.release?.name ?? "Greenlight") is ready").font(ds(DS.TypeRole.titleSm)).foregroundColor(fg).accessibilityAddTraits(.isHeader)
                Text(Self.safe(forwards: ui.forwards())).font(ds(DS.TypeRole.body)).foregroundColor(sub).fixedSize(horizontal: false, vertical: true)
            }
            if !ui.fixedBugs.isEmpty { fixedSection }
            if let n = ui.release?.news, !n.isEmpty {
                VStack(alignment: .leading, spacing: DS.Space.s8) {
                    Text("What’s new").font(ds(DS.TypeRole.label)).foregroundColor(fg)
                    ScrollView {
                        Text(verbatim: n).font(ds(DS.TypeRole.body)).foregroundColor(sub).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                            .padding(DS.Space.s12).frame(maxWidth: .infinity, alignment: .leading)
                    }.background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(Color(DS.Palette.bgSunken, dark: isDark)))
                        .overlay(RoundedRectangle(cornerRadius: DS.Radius.sm).strokeBorder(edge)).background(UITestTag(id: "update:notes"))
                }
            } else { Spacer(minLength: 0) }
        }.padding(DS.Space.s16).frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }
    private var fixedSection: some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            Text(ui.fixedBugs.count == 1 ? "This update fixes a problem you ran into" : "This update fixes \(ui.fixedBugs.count) problems you ran into")
                .font(ds(DS.TypeRole.label)).monospacedDigit().foregroundColor(fg)
            Group {
                if ui.fixedBugs.count > 3 {
                    ScrollView { fixedRows.padding(DS.Space.s12) }.frame(maxHeight: 112)
                } else {
                    fixedRows.padding(DS.Space.s12)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(surface))
            .overlay(RoundedRectangle(cornerRadius: DS.Radius.sm).strokeBorder(edge))
            .background(UITestTag(id: "update:fixes"))
        }
    }
    private var fixedRows: some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            ForEach(ui.fixedBugs) { fix in
                HStack(alignment: .firstTextBaseline, spacing: DS.Space.s8) {
                    Image(ds: "done", size: iconSize(DS.TypeRole.body.size))
                        .foregroundColor(Color(DS.Palette.statusDoneFg, dark: isDark))
                        .accessibilityHidden(true)
                    Text(verbatim: fix.title).font(ds(DS.TypeRole.body)).foregroundColor(fg).fixedSize(horizontal: false, vertical: true)
                    Spacer(minLength: DS.Space.s8)
                    if let url = fix.issueURL {
                        Button { ui.openURL(url) } label: {
                            HStack(spacing: DS.Space.s2) {
                                Text(fix.label).monospacedDigit()
                                Image(ds: "external", size: iconSize(DS.TypeRole.caption.size))
                            }.font(ds(DS.TypeRole.caption)).foregroundColor(Color(accentSet.fg, dark: isDark))
                                .frame(minHeight: DS.Space.s24).contentShape(Rectangle())
                        }.buttonStyle(.plain).padding(.vertical, -DS.Space.s4).accessibilityLabel("Open \(fix.label) on GitHub")
                    }
                }
            }
        }.frame(maxWidth: .infinity, alignment: .leading)
    }
    private func message(_ icon: String?, _ title: String, _ text: String) -> some View {
        VStack(spacing: DS.Space.s8) {
            if let icon { Image(ds: icon, size: DS.Space.s16 + DS.Space.s4).foregroundColor(faint).accessibilityHidden(true) } else { ProgressView().controlSize(.small) }
            Text(title).font(ds(DS.TypeRole.titleSm)).foregroundColor(fg)
            Text(text).font(ds(DS.TypeRole.body)).foregroundColor(dim).frame(maxWidth: 360).fixedSize(horizontal: false, vertical: true)
        }.multilineTextAlignment(.center).padding(DS.Space.s16).frame(maxWidth: .infinity, maxHeight: .infinity)
    }
    private var footer: some View {
        HStack(spacing: DS.Space.s8) {
            Spacer(minLength: 0)
            switch ui.stage {
            case .ready:
                Button("Later") { ui.later() }.help("Asks again tomorrow").background(UITestTag(id: "update:later"))
                Button("When idle") { ui.restart(away: true) }.help("Restarts once you’ve left this Mac alone for 5 minutes").background(UITestTag(id: "update:idle"))
                Button("Restart now") { ui.restart() }.buttonStyle(SolidButton()).keyboardShortcut(.defaultAction).background(UITestTag(id: "update:now"))
            case .waiting: Button("Don’t restart") { ui.dismiss() }.background(UITestTag(id: "update:cancel"))
            case .failed:
                Button("Close") { ui.close() }.background(UITestTag(id: "update:close"))
                Button("Check again") { ui.check(asked: true) }.buttonStyle(SolidButton()).keyboardShortcut(.defaultAction).disabled(!ui.busy.isEmpty).background(UITestTag(id: "update:again"))
            case .applying, .idle: Button("Later") {}.disabled(true).hidden()  // the bar keeps its height
            }
        }.padding(.horizontal, DS.Space.s16).padding(.vertical, DS.Space.s12)
    }
}

/// macOS greys a prominent button in a window you're not in, and this window opens behind yours: its primary keeps the accent.
struct SolidButton: ButtonStyle {
    func makeBody(configuration c: Configuration) -> some View { Face(c: c) }
    private struct Face: View {
        let c: Configuration
        @Environment(\.isEnabled) private var on
        var body: some View {
            c.label.font(ds(DS.TypeRole.body)).foregroundColor(Color(accentSet.onSolid, dark: isDark)).padding(.horizontal, DS.Space.s12).padding(.vertical, DS.Space.s4)
                .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(Color(c.isPressed ? accentSet.hover : accentSet.solid, dark: isDark)))
                .opacity(on ? 1 : 0.5).contentShape(Rectangle())
        }
    }
}

extension SettingsView {
    var updates: some View { UpdatesPane(ui: Updater.shared, pane: self) }
}
/// Settings › Updates: a view of its own, for the updater's changes to redraw it.
struct UpdatesPane: View {
    @ObservedObject var ui: Updater
    let pane: SettingsView

    var body: some View {
        switch ui.here {
        case .ownBuild: pane.box { pane.row("This Greenlight doesn’t update itself", "You built it from a checkout. Pull there and build it again.") { EmptyView() } }
        case .misplaced: pane.box { pane.row("Move Greenlight to Applications to get updates", "It’s running from a place macOS can take away. Quit it, drag it into Applications, then open it from there.") { EmptyView() } }
        case .works:
            pane.box {
                pane.row(status.0, status.1) {
                    HStack(spacing: DS.Space.s8) {
                        if !ui.busy.isEmpty { ProgressView().controlSize(.small) }
                        if ui.stage == .ready { Button("Restart…") { ui.show(true) }.background(UITestTag(id: "updates:restart")) } else if case .waiting = ui.stage {
                            Button("Don’t restart") { ui.dismiss() }.background(UITestTag(id: "updates:cancel"))
                        } else {
                            Button("Check now") { ui.check(asked: true) }.disabled(!ui.busy.isEmpty || ui.stage == .applying).background(UITestTag(id: "updates:check"))
                        }
                    }
                }
                pane.row("Check for updates", "At launch and every 6 hours, from GitHub. Greenlight asks before it restarts.") {
                    Toggle("Check for updates", isOn: $ui.auto).labelsHidden().toggleStyle(.switch)
                }
                pane.row("Channel", ui.channel == "main" ? "Every change, as soon as it’s merged." : "Tested releases." + (Updater.home(ui.version) == "main" ? " You stay on this build until a newer one." : "")) {
                    Picker("Channel", selection: $ui.channel) { Text("Stable").tag("stable"); Text("Main").tag("main") }.labelsHidden().pickerStyle(.segmented).fixedSize()
                }
            }
        }
    }
    private var status: (String, String) {
        let have = "You have \(Release.name(ui.version))."
        if !ui.busy.isEmpty { return (ui.busy, have) }
        switch ui.stage {
        case .ready: return ("\(ui.release?.name ?? "An update") is ready", have)
        case .waiting(let h): return (UpdateView.waiting(h), UpdateView.waits(h))
        case .applying: return ("Updating Greenlight", have)
        case .failed(let why): return ("Couldn’t update Greenlight", why)
        case .idle: break
        }
        if !ui.note.isEmpty { return (ui.noteTitle, ui.note) }
        guard let at = ui.checkedAt else { return ("Not checked yet", have) }
        return ("Greenlight is up to date", have + " Checked \(ago(at) == "now" ? "just now" : ago(at)).")
    }
}
