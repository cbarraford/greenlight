import Foundation
import Observation

/// Everything the screens show: each paired host, its open questions, and the answers on their way.
@Observable @MainActor final class Store {
    struct HostState: Identifiable {
        let host: Host
        var questions: [Question] = []
        var etag: String?
        var updated: Date?      // when the questions were last known to be right
        var trouble: Trouble?
        var round = 0           // goes up on settle or revocation, so a list asked for before it is dropped
        var fetchSeq = 0        // goes up on each refresh start, so an older GET finishing last is dropped
        var id: URL { host.id }
    }

    /// A question and the host asking it: ids repeat across hosts.
    struct Asked: Identifiable, Hashable {
        let host: Host, q: Question
        var id: String { Asked.id(host, q.id) }
        static func id(_ host: Host, _ question: String) -> String { host.url.absoluteString + "#" + question }
    }

    /// One settled-answer banner, with its own id so repeated identical labels re-announce and reset the timer.
    struct Notice: Equatable, Identifiable {
        let id = UUID()
        let words: String
    }

    enum UnpairOutcome: Equatable {
        case done
        case untold
        case notSaved
    }

    private enum RefreshResult { case applied, superseded, failed }

    struct InFlight: Equatable {
        let host: Host
        let text: String
    }

    private(set) var hosts: [HostState] = []
    private(set) var vaultError: Vault.LoadError?
    private(set) var sending: [String: InFlight] = [:]  // Asked.id → host + answer on its way
    private(set) var notes: [String: String] = [:]      // Asked.id → why its answer wasn't recorded
    private(set) var staleSeen: [String: String] = [:]  // Asked.id → q.seen known to be outdated
    private(set) var unpairing: Set<Host> = []          // hosts with an unpair call in flight
    private(set) var pairing = false                    // a pair call is in flight
    var hostNotice: String?                             // host-management warning kept across navigation
    var done: Notice?                                   // the last answer's result, shown for a few seconds
    var opened: String?                                 // the Asked.id of a notification that was tapped
    var muted = false                                   // notifications are turned off for Greenlight in Settings
    private(set) var away: Away?                        // as the hosts keep them, or an edit on its way there; nil until one has said
    private(set) var awayUnsaved = false                // `away` is an edit no host has taken yet: `follow` tries again
    private var awayWork: Task<Void, Never>?            // the last save or sync of `away`: the next waits for it
    private let vault: any HostVault, every: Duration

    init(vault: any HostVault = Vault(), every: Duration = .seconds(4)) {
        (self.vault, self.every) = (vault, every)
        reloadVault()
    }

    @discardableResult func reloadVault() -> Bool {
        switch vault.load() {
        case .success(let loaded):
            vaultError = nil
            if hosts.isEmpty { hosts = loaded.map { HostState(host: $0) } }
            return true
        case .failure(let err):
            vaultError = err
            return false
        }
    }

    /// Every open question, the longest-waiting first.
    var asked: [Asked] { hosts.flatMap { h in h.questions.map { Asked(host: h.host, q: $0) } }.sorted { $0.q.asked < $1.q.asked } }
    var loading: Bool { hosts.contains { $0.updated == nil && $0.trouble == nil } }
    /// The hosts that answered last time, by this phone's id there.
    var reached: [String] { hosts.filter { $0.updated != nil && $0.trouble == nil }.map(\.host.device) }
    /// What the notifications, the badge and the widget go by.
    var shown: [[String]] { [asked.map(\.id), hosts.map(\.host.device), reached, count.map { ["\($0)"] } ?? []] }
    /// How many answers are needed, or nil while a host that was never reached could have more.
    var count: Int? { hosts.allSatisfy { $0.updated != nil || $0.trouble == .unpaired } ? asked.count : nil }
    func isStale(_ a: Asked) -> Bool { staleSeen[a.id] == a.q.seen }
    func hostState(forAskedID id: String) -> HostState? { hosts.first { id.hasPrefix(Asked.id($0.host, "")) } }

    // ---- hosts

    func pair(_ link: PairLink, phone: String) async throws(Trouble) {
        guard !pairing else { throw .refused("Already pairing a host. Wait a moment and try again.") }
        if vaultError != nil && !reloadVault() {
            throw .refused(vaultError == .corrupt
                ? "Your iPhone couldn't read its saved pairings, so nothing was overwritten. Restart or reinstall the app to reset."
                : "Your iPhone couldn't read its saved pairings right now. Unlock it and try again.")
        }
        pairing = true
        defer { pairing = false }
        let host = try await API.pair(link, phone: phone)
        let replaced = hosts.filter { $0.id == host.id }.map(\.host)
        let kept = hosts.filter { $0.id != host.id } + [HostState(host: host)]
        guard vault.save(kept.map(\.host)) else {
            try? await API.unpair(host)
            throw .refused("Your iPhone couldn't save the pairing. Restart it and pair again.")
        }
        hosts = kept
        hostNotice = nil
        pruneQuestionState(droppingHostURL: host.id)
        for old in replaced where old.token != host.token {
            if (try? await API.unpair(old)) == nil {
                hostNotice = "\(old.name) still lists an older pairing for this iPhone. Check it with phone_api.py devices."
            }
        }
        await refreshHost(host.id)
    }

    /// Takes the host off this phone, distinguishing local save failure from remote revocation failure.
    @discardableResult func unpair(_ host: Host) async -> UnpairOutcome {
        guard !unpairing.contains(host) else { return .done }
        unpairing.insert(host)
        defer { unpairing.remove(host) }
        let told = (try? await API.unpair(host)) != nil
        let remaining = hosts.filter { $0.host != host }
        if remaining.count == hosts.count { return told ? .done : .untold }  // already removed or replaced while waiting
        guard vault.save(remaining.map(\.host)) else {
            hostNotice = "Your iPhone couldn't remove \(host.name) from its saved pairings. Try again."
            return .notSaved
        }
        hosts = remaining
        pruneQuestionState()
        if !told {
            hostNotice = "\(host.name) couldn't be told, so it still lists this iPhone. Take it off there with phone_api.py revoke."
            return .untold
        }
        hostNotice = nil
        return .done
    }

    // ---- questions

    /// Keeps the list current while the app is open.
    func follow() async {
        while !Task.isCancelled {
            await refresh()
            if awayUnsaved, !reached.isEmpty { await syncAway() }
            try? await Task.sleep(for: every)
        }
    }

    /// Every host's questions, or only `one`'s.
    func refresh(_ one: Host? = nil) async {
        if vaultError == .unavailable { reloadVault() }  // the Keychain can't be read before the first unlock
        await withTaskGroup { group in
            for id in hosts.map(\.id) where one == nil || one?.id == id { group.addTask { _ = await self.refreshHost(id) } }
        }
    }

    @discardableResult private func refreshHost(_ id: URL) async -> RefreshResult {
        guard let idx = hosts.firstIndex(where: { $0.id == id }) else { return .superseded }
        hosts[idx].fetchSeq += 1
        let was = hosts[idx]
        let got: Result<(questions: [Question], etag: String?)?, Trouble>
        do throws(Trouble) { got = .success(try await API.questions(was.host, etag: was.etag)) } catch { got = .failure(error) }
        // it may have been unpaired, paired again, answered, revoked or superseded by a newer refresh meanwhile
        guard !Task.isCancelled,
              let i = hosts.firstIndex(where: { $0.host == was.host }),
              hosts[i].round == was.round,
              hosts[i].fetchSeq == was.fetchSeq else { return .superseded }
        switch got {
        case .success(let new):
            if let new { (hosts[i].questions, hosts[i].etag) = (new.questions, new.etag) }
            hosts[i].updated = .now
            hosts[i].trouble = nil
            pruneQuestionState()
            return .applied
        case .failure(let t):
            if t == .unpaired {
                markUnpaired(was.host)
            } else {
                hosts[i].trouble = t
                pruneQuestionState()
            }
            return .failed
        }
    }

    /// Sends one answer. True once the question is settled, by this answer or another.
    @discardableResult func answer(_ a: Asked, _ text: String) async -> Bool {
        guard sending[a.id] == nil, !isStale(a) else { return false }
        let flight = InFlight(host: a.host, text: text)
        sending[a.id] = flight
        notes[a.id] = nil
        defer { if sending[a.id] == flight { sending[a.id] = nil } }
        let outcome: Outcome
        do throws(Trouble) { outcome = try await API.answer(a.host, a.q, text) } catch {
            if error == .unpaired {
                markUnpaired(a.host)
            } else if asked.contains(where: { $0.id == a.id && $0.host == a.host }) {
                notes[a.id] = switch error {
                case .unreachable, .notRunning: "Couldn't reach \(a.host.name), so your answer may not have arrived. Send it again: it counts once."
                case .unpaired: "\(a.host.name) no longer knows this iPhone. Pair it again."
                case .refused(let why): why
                }
            }
            return false
        }
        switch outcome {
        case .recorded: settle(a, "Answered: \(text)")
        case .closed: settle(a, "That was already settled.")
        case .changed:
            staleSeen[a.id] = a.q.seen
            let heard = hosts.first { $0.host == a.host }?.updated
            var res = await refreshHost(a.host.id)
            if res == .superseded, hosts.contains(where: { $0.host == a.host }) {
                res = await refreshHost(a.host.id)
            }
            guard let hostState = hosts.first(where: { $0.host == a.host }) else { return false }
            if hostState.trouble == .unpaired { return false }
            guard let now = asked.first(where: { $0.id == a.id && $0.host == a.host }) else {
                staleSeen[a.id] = nil
                guard hostState.updated != heard else { return false }  // that's an old list, or none: it says nothing
                done = Notice(words: "That was already settled.")
                return true
            }
            if res == .applied, now.q.seen != a.q.seen {
                staleSeen[a.id] = nil
                notes[a.id] = "The question changed, so your answer wasn't sent. This is what it asks now."
            } else {
                notes[a.id] = "The question changed, so your answer wasn't sent. Couldn't load the updated question yet."
            }
            return false
        case .held(let why):
            if asked.contains(where: { $0.id == a.id && $0.host == a.host }) { notes[a.id] = why }
            return false
        }
        return true
    }

    private func markUnpaired(_ host: Host) {
        if let i = hosts.firstIndex(where: { $0.host == host }) {
            hosts[i].trouble = .unpaired
            hosts[i].questions = []
            hosts[i].etag = nil
            hosts[i].round += 1
        }
        pruneQuestionState()
    }

    private func settle(_ a: Asked, _ words: String) {
        guard let i = hosts.firstIndex(where: { $0.host == a.host }) else { return }
        hosts[i].questions.removeAll { $0.id == a.q.id }
        hosts[i].etag = nil
        hosts[i].round += 1
        pruneQuestionState()
        done = Notice(words: words)
    }

    private func pruneQuestionState(droppingHostURL: URL? = nil) {
        let prefix = droppingHostURL.map { $0.absoluteString + "#" }
        let open = Dictionary(uniqueKeysWithValues: asked.map { ($0.id, $0.q.seen) })
        if let prefix {
            sending = sending.filter { !$0.key.hasPrefix(prefix) }
        } else {
            let active = Set(hosts.map(\.host))
            sending = sending.filter { active.contains($0.value.host) }
        }
        notes = notes.filter { key, _ in
            if let prefix, key.hasPrefix(prefix) { return false }
            return open[key] != nil
        }
        staleSeen = staleSeen.filter { key, seen in
            if let prefix, key.hasPrefix(prefix) { return false }
            return open[key] == seen
        }
    }

    /// Why an answer given outside the app wasn't recorded.
    func why(_ a: Asked) -> String {
        if let note = notes[a.id] { return note }
        return switch hosts.first(where: { $0.host == a.host })?.trouble {
        case .unpaired: "\(a.host.name) no longer knows this iPhone. Pair it again."
        case .unreachable, .notRunning: "\(a.host.name) couldn't be reached. Open Greenlight and answer it there."
        case .refused(let why): why
        case nil: "Open Greenlight and answer it there."
        }
    }

    // ---- away hours

    /// The newest edit on any host, passed on to a host that missed it. This phone knows best which time zone you're in.
    func syncAway() async {
        await inTurn { [self] in
            let all = await each(hosts.map(\.host)) { h in try? await API.away(h) }
            guard var newest = all.compactMap(\.1).max(by: { $0.at < $1.at }) else { return }
            if let away, away.at > newest.at { newest = away }  // still unsaved, or saved on a host that's away
            if newest.at > 0, newest.tz != TimeZone.current.identifier { (newest.tz, newest.at) = (TimeZone.current.identifier, newest.at + 0.001) }  // not now: a real edit on a host that's away is later
            away = newest
            if all.contains(where: { $0.1 == newest }) { awayUnsaved = false }
            guard newest.at > 0 else { return }
            let stands = await send(newest, to: all.filter { $0.1 != nil && $0.1 != newest }.map(\.0))
            // hours another host has kept stay, whatever this one says: with its clock put back it refuses them and answers with older ones
            if let stands, awayUnsaved || stands.at > newest.at { (away, awayUnsaved) = (stands, false) }
        }
    }

    /// Saves an edit on every host. One that's away gets it from a later `syncAway`.
    func setAway(_ new: Away) async {
        var edit = new
        (edit.tz, edit.at) = (TimeZone.current.identifier, max(Date.now.timeIntervalSince1970, (away?.at ?? 0) + 0.001))  // later than what it changes, also when a host's clock is ahead
        await inTurn { [self, edit] in
            if let stands = await send(edit, to: hosts.map(\.host)) { (away, awayUnsaved) = (stands, false) } else if edit.at > away?.at ?? 0 { (away, awayUnsaved) = (edit, true) }
        }
    }

    /// What stands on the hosts now, the newest of it: `edit`, at the host's own time when this phone's clock is ahead, or a later one. nil: none answered.
    private func send(_ edit: Away, to missed: [Host]) async -> Away? {
        await each(missed) { h in try? await API.setAway(h, edit) }.compactMap(\.1).max { $0.at < $1.at }
    }

    /// One at a time, and to the end though its screen has gone: two at once could put an older edit over a newer one.
    private func inTurn(_ work: @escaping @MainActor () async -> Void) async {
        let last = awayWork
        let mine = Task { await last?.value; await work() }
        awayWork = mine
        await mine.value
    }

    private func each<T: Sendable>(_ hosts: [Host], _ ask: @escaping @Sendable (Host) async -> T?) async -> [(Host, T?)] {
        await withTaskGroup(of: (Host, T?).self) { group in
            for h in hosts { group.addTask { (h, await ask(h)) } }
            var out: [(Host, T?)] = []
            for await one in group { out.append(one) }
            return out
        }
    }
}
