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

    /// This Mac's hours: as last shared, or a new edit made `now`. Never shared before: 1, older than any edit and newer than a host nobody set.
    static func mine(_ a: AwayHours, saved: SharedAway?, now: Double) -> SharedAway {
        guard let s = saved else { return SharedAway(a, at: 1) }
        let h = s.hours
        return (h.enabled, h.startMinutes, h.endMinutes, Set(h.interruptKinds)) == (a.enabled, a.startMinutes, a.endMinutes, Set(a.interruptKinds)) ? s : SharedAway(a, at: now)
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
        let mine = SharedAway.saved() ?? SharedAway.mine(settings.awayHoursConfig, saved: nil, now: 0)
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
        executor.run("\(pyCmd(on: h))/away.py set \(shellQuote(String(decoding: d, as: UTF8.self)))", on: h) { _ in }  // missed: the next syncAway sends it
    }
}
