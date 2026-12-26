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
        var id: String { host.url.absoluteString + "#" + q.id }
    }

    /// One settled-answer banner, with its own id so repeated identical labels re-announce and reset the timer.
    struct Notice: Equatable, Identifiable {
        let id = UUID()
        let words: String
    }

    struct InFlight: Equatable {
        let host: Host
        let text: String
    }

    private static let changedLoadedNote = "The question changed, so your answer wasn't sent. This is what it asks now."

    private(set) var hosts: [HostState] = []
    private(set) var vaultError: Vault.LoadError?
    private(set) var sending: [String: InFlight] = [:]  // Asked.id → host + answer on its way
    private(set) var notes: [String: String] = [:]      // Asked.id → why its answer wasn't recorded
    private(set) var staleSeen: [String: String] = [:]  // Asked.id → q.seen known to be outdated
    private(set) var unpairing: Set<Host> = []          // hosts with an unpair call in flight
    private(set) var pairing = false                    // a pair call is in flight
    private(set) var hostNotices: [Host: String] = [:]  // Host (incl. token) → unresolved host-management notice
    var done: Notice?                                   // the last answer's result, shown for a few seconds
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

    /// Explicitly deletes the stored Keychain item (after user confirmation) to recover from a corrupt vault.
    @discardableResult func resetVault() -> Bool {
        guard vaultError == .corrupt, vault.clear() else { return false }
        vaultError = nil
        hosts = []
        hostNotices = [:]
        pruneQuestionState()
        return true
    }

    func dismissHostNotice(_ host: Host) { hostNotices[host] = nil }

    /// Every open question, the longest-waiting first.
    var asked: [Asked] { hosts.flatMap { h in h.questions.map { Asked(host: h.host, q: $0) } }.sorted { $0.q.asked < $1.q.asked } }
    var loading: Bool { hosts.contains { $0.updated == nil && $0.trouble == nil } }
    func isStale(_ a: Asked) -> Bool { staleSeen[a.id] == a.q.seen }
    func hostState(forAskedID id: String) -> HostState? { hosts.first { id.hasPrefix($0.host.url.absoluteString + "#") } }

    // ---- hosts

    func pair(_ link: PairLink, phone: String) async throws(Trouble) {
        guard !pairing else { throw .refused("Already pairing a host. Wait a moment and try again.") }
        if let err = vaultError, !reloadVault() {
            throw .refused((vaultError ?? err).message)
        }
        pairing = true
        defer { pairing = false }
        let host = try await API.pair(link, phone: phone, held: hosts.first { $0.host.url == link.url }?.host.token)
        let replaced = hosts.filter { $0.id == host.id }.map(\.host)
        let kept = hosts.filter { $0.id != host.id } + [HostState(host: host)]
        guard vault.save(kept.map(\.host)) else {
            try? await API.unpair(host)
            throw .refused("Your iPhone couldn't save the pairing. Restart it and pair again.")
        }
        hosts = kept
        pruneQuestionState()
        for old in replaced where old.token != host.token {
            if (try? await API.unpair(old)) == nil {
                hostNotices[old] = "\(old.name) still lists an older pairing for this iPhone. Check it with phone_api.py devices."
            } else {
                hostNotices[old] = nil
            }
        }
        await refreshHost(host)
    }

    /// Takes the host off this phone, recording a per-pairing notice if saving or remote revocation failed.
    func unpair(_ host: Host) async {
        guard !unpairing.contains(host) else { return }
        unpairing.insert(host)
        defer { unpairing.remove(host) }
        let told = (try? await API.unpair(host)) != nil
        let remaining = hosts.filter { $0.host != host }
        if remaining.count == hosts.count { return }  // already removed or replaced while waiting
        guard vault.save(remaining.map(\.host)) else {
            hostNotices[host] = "Your iPhone couldn't remove \(host.name) from its saved pairings. Try again."
            return
        }
        hosts = remaining
        pruneQuestionState()
        if !told {
            hostNotices[host] = "\(host.name) couldn't be told, so it still lists this iPhone. Take it off there with phone_api.py revoke."
        } else {
            hostNotices[host] = nil
        }
    }

    // ---- questions

    /// Keeps the list current while the app is open.
    func follow() async {
        while !Task.isCancelled {
            if vaultError == .unavailable { reloadVault() }
            await refresh()
            try? await Task.sleep(for: every)
        }
    }

    func refresh() async {
        await withTaskGroup { group in
            for host in hosts.map(\.host) { group.addTask { _ = await self.refreshHost(host) } }
        }
    }

    /// Returns true if this refresh was superseded by another refresh, settle, or host change.
    @discardableResult private func refreshHost(_ host: Host) async -> Bool {
        guard let idx = hosts.firstIndex(where: { $0.host == host }) else { return true }
        hosts[idx].fetchSeq += 1
        let was = hosts[idx]
        let got: Result<(questions: [Question], etag: String?)?, Trouble>
        do throws(Trouble) { got = .success(try await API.questions(was.host, etag: was.etag)) } catch { got = .failure(error) }
        // it may have been unpaired, paired again, answered, revoked or superseded by a newer refresh meanwhile
        guard !Task.isCancelled,
              let i = hosts.firstIndex(where: { $0.host == was.host }),
              hosts[i].round == was.round,
              hosts[i].fetchSeq == was.fetchSeq else { return true }
        switch got {
        case .success(let new):
            if let new {
                var seenIDs = Set<String>()
                hosts[i].questions = new.questions.filter { seenIDs.insert($0.id).inserted }
                hosts[i].etag = new.etag
            }
            hosts[i].updated = .now
            hosts[i].trouble = nil
            // Reconcile any stale questions on this host now that the server confirmed current state
            for q in hosts[i].questions {
                let aid = Asked(host: hosts[i].host, q: q).id
                if let oldSeen = staleSeen.removeValue(forKey: aid) {
                    notes[aid] = q.seen != oldSeen ? Self.changedLoadedNote : nil
                }
            }
            pruneQuestionState()
        case .failure(let t):
            if t == .unpaired {
                markUnpaired(was.host)
            } else {
                hosts[i].trouble = t
                pruneQuestionState()
            }
        }
        return false
    }

    /// Sends one answer. True once the question is settled, by this answer or another.
    @discardableResult func answer(_ a: Asked, _ text: String) async -> Bool {
        guard sending[a.id] == nil, !isStale(a), hosts.contains(where: { $0.host == a.host }) else { return false }
        let flight = InFlight(host: a.host, text: text)
        sending[a.id] = flight
        notes[a.id] = nil
        defer { if sending[a.id] == flight { sending[a.id] = nil } }
        let outcome: Outcome
        do throws(Trouble) { outcome = try await API.answer(a.host, a.q, text) } catch {
            guard hosts.contains(where: { $0.host == a.host }) else { return false }
            switch error {
            case .unpaired:
                markUnpaired(a.host)
            case .unreachable, .notRunning:
                if asked.contains(where: { $0.id == a.id && $0.host == a.host }) {
                    notes[a.id] = "Couldn't reach \(a.host.name), so your answer may not have arrived. Send it again: it counts once."
                }
            case .refused(let why):
                if asked.contains(where: { $0.id == a.id && $0.host == a.host }) { notes[a.id] = why }
            }
            return false
        }
        guard hosts.contains(where: { $0.host == a.host }) else { return false }
        switch outcome {
        case .recorded: settle(a, "Answered: \(text)")
        case .closed: settle(a, "That was already settled.")
        case .changed:
            staleSeen[a.id] = a.q.seen
            let superseded = await refreshHost(a.host)
            if superseded, hosts.contains(where: { $0.host == a.host }) {
                _ = await refreshHost(a.host)
            }
            guard let hostState = hosts.first(where: { $0.host == a.host }) else { return false }
            if hostState.trouble == .unpaired { return false }
            guard let now = asked.first(where: { $0.id == a.id && $0.host == a.host }) else {
                staleSeen[a.id] = nil
                done = Notice(words: "That was already settled.")
                return true
            }
            if now.q.seen != a.q.seen {
                staleSeen[a.id] = nil
                notes[a.id] = Self.changedLoadedNote
            } else if staleSeen[a.id] != nil {
                notes[a.id] = "The question changed, so your answer wasn't sent. Couldn't load the updated question yet."
            } else {
                notes[a.id] = "The question changed, so your answer wasn't sent. Try again."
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

    private func pruneQuestionState() {
        let open = Dictionary(asked.map { ($0.id, $0.q.seen) }, uniquingKeysWith: { _, new in new })
        let active = Set(hosts.map(\.host))
        sending = sending.filter { active.contains($0.value.host) }
        notes = notes.filter { open[$0.key] != nil }
        staleSeen = staleSeen.filter { open[$0.key] == $0.value }
    }
}
