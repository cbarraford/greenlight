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
        var round = 0           // goes up with each answer, so a list asked for before it is dropped
        var id: URL { host.id }
    }

    /// A question and the host asking it: ids repeat across hosts.
    struct Asked: Identifiable, Hashable {
        let host: Host, q: Question
        var id: String { host.url.absoluteString + "#" + q.id }
    }

    private(set) var hosts: [HostState]
    private(set) var sending: [String: String] = [:]    // Asked.id → the answer on its way
    private(set) var notes: [String: String] = [:]      // Asked.id → why its answer wasn't recorded
    var done: String?                                   // the last answer's result, shown for a few seconds
    private let vault: Vault, every: Duration

    init(vault: Vault = Vault(), every: Duration = .seconds(4)) {
        (self.vault, self.every) = (vault, every)
        hosts = vault.load().map { HostState(host: $0) }
    }

    /// Every open question, the longest-waiting first.
    var asked: [Asked] { hosts.flatMap { h in h.questions.map { Asked(host: h.host, q: $0) } }.sorted { $0.q.asked < $1.q.asked } }
    var loading: Bool { hosts.contains { $0.updated == nil && $0.trouble == nil } }

    // ---- hosts

    func pair(_ link: PairLink, phone: String) async throws(Trouble) {
        let host = try await API.pair(link, phone: phone)
        let kept = hosts.filter { $0.id != host.id } + [HostState(host: host)]
        guard vault.save(kept.map(\.host)) else {
            try? await API.unpair(host)
            throw .refused("Your iPhone couldn't save the pairing. Restart it and pair again.")
        }
        hosts = kept
        await refresh(host.id)
    }

    /// Takes the host off this phone. False when the host couldn't be told, so it still lists the phone.
    func unpair(_ host: Host) async -> Bool {
        let told = (try? await API.unpair(host)) != nil
        hosts.removeAll { $0.id == host.id }
        return vault.save(hosts.map(\.host)) && told
    }

    // ---- questions

    /// Keeps the list current while the app is open.
    func follow() async {
        while !Task.isCancelled {
            await refresh()
            try? await Task.sleep(for: every)
        }
    }

    func refresh() async {
        await withTaskGroup { group in
            for id in hosts.map(\.id) { group.addTask { await self.refresh(id) } }
        }
    }

    private func refresh(_ id: URL) async {
        guard let was = hosts.first(where: { $0.id == id }) else { return }
        let got: Result<(questions: [Question], etag: String?)?, Trouble>
        do throws(Trouble) { got = .success(try await API.questions(was.host, etag: was.etag)) } catch { got = .failure(error) }
        // it may have been unpaired, paired again or answered meanwhile
        guard !Task.isCancelled, let i = hosts.firstIndex(where: { $0.host == was.host }), hosts[i].round == was.round else { return }
        switch got {
        case .success(let new):
            if let new { (hosts[i].questions, hosts[i].etag) = (new.questions, new.etag) }
            hosts[i].updated = .now
            hosts[i].trouble = nil
        case .failure(let t):
            hosts[i].trouble = t
            if t == .unpaired { (hosts[i].questions, hosts[i].etag) = ([], nil) }
        }
        let open = Set(asked.map(\.id))
        notes = notes.filter { open.contains($0.key) }
    }

    /// Sends one answer. True once the question is settled, by this answer or another.
    @discardableResult func answer(_ a: Asked, _ text: String) async -> Bool {
        guard sending[a.id] == nil else { return false }
        sending[a.id] = text
        notes[a.id] = nil
        defer { sending[a.id] = nil }
        let outcome: Outcome
        do throws(Trouble) { outcome = try await API.answer(a.host, a.q, text) } catch {
            notes[a.id] = switch error {
            case .unreachable, .notRunning: "Couldn't reach \(a.host.name), so your answer may not have arrived. Send it again: it counts once."
            case .unpaired: "\(a.host.name) no longer knows this iPhone. Pair it again."
            case .refused(let why): why
            }
            return false
        }
        switch outcome {
        case .recorded: settle(a, "Answered: \(text)")
        case .closed: settle(a, "That was already settled.")
        case .changed:
            await refresh(a.host.id)
            notes[a.id] = "The question changed, so your answer wasn't sent. This is what it asks now."
            return false
        case .held(let why):
            notes[a.id] = why
            return false
        }
        return true
    }

    private func settle(_ a: Asked, _ words: String) {
        if let i = hosts.firstIndex(where: { $0.id == a.host.id }) {
            hosts[i].questions.removeAll { $0.id == a.q.id }
            hosts[i].etag = nil
            hosts[i].round += 1
        }
        done = words
    }
}
