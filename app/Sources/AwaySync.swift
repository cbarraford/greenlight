import Foundation

/// Away hours as every device keeps them (scripts/away.py, config.json `away` on each host): the newest edit, by `at`, wins.
/// `tz` is the zone of whoever edited them, for a host that has to know when to hold a push; this Mac goes by its own clock.
struct SharedAway: Codable, Equatable {
    var enabled: Bool, start: Int, end: Int, tz: String, interrupt: [String], at: Double

    static let key = "awayShared"  // what every host was last told, or told us
    static func saved(_ defaults: UserDefaults = ud) -> SharedAway? { defaults.data(forKey: key).flatMap { try? JSONDecoder().decode(Self.self, from: $0) } }
    func save(_ defaults: UserDefaults = ud) { defaults.set(try? JSONEncoder().encode(self), forKey: Self.key) }

    init(_ a: AwayHours, tz: String = TimeZone.current.identifier, at: Double) {
        (enabled, start, end, self.tz, interrupt, self.at) = (a.enabled, a.startMinutes, a.endMinutes, tz, a.interruptKinds.sorted(), at)
    }
    var hours: AwayHours { AwayHours(enabled: enabled, startMinutes: AwayHours.clampMinutes(start), endMinutes: AwayHours.clampMinutes(end), interruptKinds: AwayHours.normalizeKinds(interrupt)) }

    /// A host took `sent`, at an earlier time when this Mac's clock runs ahead. Go by that one, or a later edit on the phone would lose to it.
    static func kept(_ kept: SharedAway, sent: SharedAway, _ defaults: UserDefaults = ud) {
        guard kept.at < sent.at, kept.hours == sent.hours, saved(defaults) == sent else { return }
        kept.save(defaults)
    }

    /// This Mac's hours: as last shared, or a new edit made `now`, and later than what it changes also when a host's clock is ahead. Never shared before: 1, older than any edit and newer than a host nobody set.
    static func mine(_ a: AwayHours, saved: SharedAway?, now: Double) -> SharedAway {
        guard let s = saved else { return SharedAway(a, at: 1) }
        let h = s.hours
        return (h.enabled, h.startMinutes, h.endMinutes, Set(h.interruptKinds)) == (a.enabled, a.startMinutes, a.endMinutes, Set(a.interruptKinds)) ? s : SharedAway(a, at: max(now, s.at + 0.001))
    }
}

extension Core {
    private var awayHosts: [String] { macSide && !sameHost(host, "local") ? [host, "local"] : [host] }

    /// The hours changed here (or a host's were just applied, which changes nothing): tell the hosts about an edit.
    func shareAway() {
        let was = SharedAway.saved(), mine = SharedAway.mine(settings.awayHoursConfig, saved: was, now: Date().timeIntervalSince1970)
        guard mine != was else { return }
        mine.save()
        awayHosts.forEach { sendAway(mine, to: $0) }
    }

    /// Settle with `h` once its outbox is being read: at launch, and after either side was away.
    func syncAway(with h: String) {
        guard !unittest && !uitest else { return }
        shareAway()  // an edit made just before the last quit
        executor.run("\(pyCmd(on: h))/away.py show", on: h) { [weak self] r in  // a host on an older Greenlight has no away.py: nothing to share
            if r.succeeded, let theirs = r.decode(SharedAway.self) { self?.meetAway(theirs, from: h) }
        }
    }

    func meetAway(_ theirs: SharedAway, from h: String) {
        shareAway()  // an edit made here in the last second isn't shared yet, and `theirs` mustn't undo it
        guard let mine = SharedAway.saved() else { return }
        guard theirs.at > mine.at else {
            if mine.at > theirs.at { sendAway(mine, to: h) }
            return
        }
        theirs.save()  // first: the changes below then read as already shared
        let a = theirs.hours
        if settings.awayHoursEnabled != a.enabled { settings.awayHoursEnabled = a.enabled }
        if settings.awayStartMinutes != a.startMinutes { settings.awayStartMinutes = a.startMinutes }
        if settings.awayEndMinutes != a.endMinutes { settings.awayEndMinutes = a.endMinutes }
        if Set(settings.awayInterruptKinds) != Set(a.interruptKinds) { settings.awayInterruptKinds = a.interruptKinds }
        awayHosts.filter { !sameHost($0, h) }.forEach { sendAway(theirs, to: $0) }
    }

    private func sendAway(_ a: SharedAway, to h: String) {
        guard !unittest && !uitest, let d = try? JSONEncoder().encode(a) else { return }
        executor.run("\(pyCmd(on: h))/away.py set \(shellQuote(String(decoding: d, as: UTF8.self)))", on: h) { [weak self] r in  // missed: the next syncAway sends it
            if r.succeeded, let kept = r.decode(SharedAway.self) { self?.awayKept(kept, sent: a, on: h) }
        }
    }

    /// What stands on a host that was sent `sent`: a later edit this Mac hadn't heard of, or `sent` itself.
    func awayKept(_ kept: SharedAway, sent: SharedAway, on h: String) {
        if kept.at > sent.at { meetAway(kept, from: h) } else { SharedAway.kept(kept, sent: sent) }
    }

    // MARK: Desktop projects sync (projects.json → host's $GREENLIGHT_HOME/projects.json for the phone API)

    /// Debounced, timestamped push of saved desktop projects to every connected host (local Mac and remote host).
    func shareProjects(_ data: Data, debounce: TimeInterval = 0.6, now: Double = Date().timeIntervalSince1970, force: Bool = false) {
        guard force || (!unittest && !uitest) else { return }
        let at = max(now, projectsSync.lastAt + 0.001)
        projectsSync.lastAt = at
        projectsSync.debounceWork?.cancel()
        let send = { [weak self] in
            guard let self else { return }
            self.projectsSync.debounceWork = nil
            self.awayHosts.forEach { self.sendProjects(data, at: at, to: $0) }
        }
        if debounce <= 0 {
            send()
        } else {
            let work = DispatchWorkItem(block: send)
            projectsSync.debounceWork = work
            DispatchQueue.main.asyncAfter(deadline: .now() + debounce, execute: work)
        }
    }

    /// Sends this Mac's saved projects.json to `h` on connect when the file exists here, carrying its mtime so an older Mac never overwrites a newer host copy.
    func syncProjects(with h: String, file: URL? = nil, force: Bool = false) {
        guard force || (!unittest && !uitest) else { return }
        let url = file ?? support.appendingPathComponent("projects.json")
        let readAndSend = { [weak self] in
            guard let fh = try? FileHandle(forReadingFrom: url) else { return }
            defer { try? fh.close() }
            var st = stat()
            guard fstat(fh.fileDescriptor, &st) == 0, let data = try? fh.readToEnd() else { return }
            let mtime = Double(st.st_mtimespec.tv_sec) + Double(st.st_mtimespec.tv_nsec) / 1_000_000_000.0
            let at = max(0.0, mtime)
            let dispatch: () -> Void = { self?.sendProjects(data, at: at, to: h) }
            if Thread.isMainThread { dispatch() } else { DispatchQueue.main.async(execute: dispatch) }
        }
        if force {
            readAndSend()
        } else {
            DispatchQueue.global(qos: .utility).async(execute: readAndSend)
        }
    }

    static func isMissingProjectsScript(_ r: RPCResult) -> Bool {
        r.exitCode == 127 || (r.exitCode == 2 && r.stderrTail.contains("projects.py") && r.stderrTail.contains("No such file"))
    }

    /// Serializes per-host sends and coalesces overlapping saves so only the newest edit lands last.
    func sendProjects(_ data: Data, at: Double = Date().timeIntervalSince1970, to h: String) {
        guard let body = String(data: data, encoding: .utf8) else { return }
        let key = hostNorm(h)
        if projectsSync.inFlight.contains(key) {
            if let cur = projectsSync.pending[key], at < cur.at { return }
            projectsSync.pending[key] = (data, at, h)
            return
        }
        projectsSync.inFlight.insert(key)
        let stamp = String(format: "%.3f", at)
        _ = executor.run("\(pyCmd(on: h))/projects.py set --at \(stamp)", on: h, stdin: body) { [weak self] r in
            guard let self else { return }
            if !r.succeeded && !Self.isMissingProjectsScript(r) {
                Diag.event("action", ["cmd": "projects_sync_err"])
            }
            self.projectsSync.inFlight.remove(key)
            if let next = self.projectsSync.pending.removeValue(forKey: key) {
                self.sendProjects(next.data, at: next.at, to: next.host)
            }
        }
    }
}

/// Per-Core state for debouncing and serializing desktop projects sync without cluttering Core.swift.
final class ProjectsSyncState {
    var debounceWork: DispatchWorkItem?
    var lastAt: Double = 0
    var inFlight: Set<String> = []
    var pending: [String: (data: Data, at: Double, host: String)] = [:]
}
