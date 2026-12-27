import Foundation
import Observation

/// Where a workspace is: its host's id there, and its own.
struct Place: Hashable, Sendable { let host: URL, id: String }

/// What you've begun to tell a workspace's agent. The store keeps it, so it outlives the screen.
struct Draft {
    var words = ""
    var about: String?    // the question on screen when the words were begun: they answer that one, not a later one
    var note: String?     // why the last message didn't go, or that it did
    var going: Message?   // on its way
    var unsure: Message?  // sent, with no word back: the same again keeps its id
}

/// Everything the screens show: each paired host, its open questions, and the answers on their way.
@Observable @MainActor final class Store {
    struct HostState: Identifiable {
        let host: Host
        var questions: [Question] = []
        var etag: String?
        var updated: Date?      // when the questions were last known to be right
        var trouble: Trouble?
        var loftPage = Paged<LoftPage>()
        var boardPage = Paged<BoardPage>()
        var loft: LoftPage? { loftPage.page }
        var round = 0           // goes up on settle or revocation, so a list asked for before it is dropped
        var fetchSeq = 0        // goes up on each refresh start, so an older GET finishing last is dropped
        var id: URL { host.id }
    }

    /// A page as the host last sent it. `failed`: the host answers, but not with this. `seq` goes up on each fetch, so an older one ending last is dropped.
    struct Paged<T> { var page: T?, etag: String?, failed = false, updated: Date?, seq = 0 }

    /// A workspace and the host it's on.
    struct Spot: Identifiable, Hashable {
        let host: Host, space: Space
        var place: Place { Place(host: host.id, id: space.id) }
        var id: Place { place }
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
    var drafts: [Place: Draft] = [:]
    private(set) var away: Away?                        // as the hosts keep them; nil until one has said
    private let vault: any HostVault
    let every: Duration  // between refreshes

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
    func isStale(_ a: Asked) -> Bool { staleSeen[a.id] == a.q.seen }
    func hostState(forAskedID id: String) -> HostState? { hosts.first { id.hasPrefix(Asked.id($0.host, "")) } }

    // ---- the Loft, across hosts

    /// Nothing to show yet, and a host still to answer. The goals of one that has aren't kept back for the others.
    var loadingGoals: Bool { goals.isEmpty && hosts.contains { $0.loft == nil && !$0.loftPage.failed && $0.trouble == nil } }

    /// One goal per id. The same PR open on two hosts is one goal: the copy Chief drives, else the more urgent.
    var goals: [Goal] {
        var best: [String: Goal] = [:]
        for g in hosts.flatMap({ $0.loft?.goals ?? [] }) {
            if let b = best[g.id], (b.driven > 0 ? 0 : 1, b.kind.rank) <= (g.driven > 0 ? 0 : 1, g.kind.rank) { continue }
            best[g.id] = g
        }
        return best.values.sorted { ($0.kind.rank, -$0.moved, $0.id) < ($1.kind.rank, -$1.moved, $1.id) }
    }

    /// A goal's workspaces on every host that has it, the most urgent first.
    func parts(_ goal: String) -> [Goal.Part] {
        var best: [String: Goal.Part] = [:]
        for p in hosts.flatMap({ $0.loft?.goals ?? [] }).filter({ $0.id == goal }).flatMap({ $0.parts ?? [] }) where p.kind.rank < best[p.id]?.kind.rank ?? .max { best[p.id] = p }
        return best.values.sorted { ($0.kind.rank, $0.id) < ($1.kind.rank, $1.id) }
    }

    /// The open questions a goal waits on, on any host.
    func asked(about goal: String) -> [Asked] {
        asked.filter { a in hosts.first { $0.host == a.host }?.loft?.goals.contains { $0.id == goal && $0.asks.contains(a.q.id) } ?? false }
    }

    var shipped: [LoftPage.Shipped] {
        var seen: Set<String> = []
        return hosts.flatMap { $0.loft?.shipped ?? [] }.sorted { $0.at > $1.at }.filter { seen.insert($0.id).inserted }
    }

    var decided: [LoftPage.Decided] { hosts.flatMap { $0.loft?.decided ?? [] }.sorted { $0.at > $1.at } }

    /// "Holds up <goal>": the goal's name on the Loft, else what the question says it's about.
    func headline(_ a: Asked) -> String {
        hosts.first { $0.id == a.host.id }?.loft?.goals.first { $0.asks.contains(a.q.id) }.map { "Holds up \($0.title)" } ?? a.q.headline
    }

    /// The workspace a part's row opens, on the host this copy of it came from.
    func place(_ p: Goal.Part, of goal: String) -> Place? {
        guard let id = p.workspace, let h = hosts.first(where: { $0.loft?.goals.contains { $0.id == goal && $0.parts?.contains(p) == true } == true }) else { return nil }
        return Place(host: h.id, id: id)
    }

    // ---- the Center, across hosts

    var loadingBoard: Bool { hosts.contains { $0.boardPage.page == nil && !$0.boardPage.failed && $0.trouble == nil } }

    /// Every workspace, the most urgent first. The same PR open on two hosts is shown from the one where it's more urgent, but a host with several on it keeps them all.
    var spots: [Spot] {
        let all = hosts.flatMap { h in (h.boardPage.page?.workspaces ?? []).map { Spot(host: h.host, space: $0) } }
        func pr(_ s: Spot) -> String { s.space.project + s.space.ref }
        var best: [String: Spot] = [:], count: [String: Int] = [:]
        for s in all { count["\(s.host.id) \(pr(s))", default: 0] += 1 }
        for s in all where !s.space.ref.isEmpty {
            if let b = best[pr(s)], b.space.state.rank <= s.space.state.rank { continue }
            best[pr(s)] = s
        }
        return all.filter { s in best[pr(s)].map { $0.host.id == s.host.id } ?? true || count["\(s.host.id) \(pr(s))", default: 0] > 1 }
            .sorted { ($0.space.state.rank, $0.space.name, $0.host.name, $0.space.id) < ($1.space.state.rank, $1.space.name, $1.host.name, $1.space.id) }
    }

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
        dropDrafts(host.id)
        hostNotice = nil
        pruneQuestionState(droppingHostURL: host.id)
        for old in replaced where old.token != host.token {
            if (try? await API.unpair(old)) == nil {
                hostNotice = "\(old.name) still lists an older pairing for this iPhone. Check it with phone_api.py devices."
            }
        }
        Task { await refreshPages(host.id) }  // the sheet closes on the questions, however long the board takes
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
        dropDrafts(host.id)
        pruneQuestionState()
        if !told {
            hostNotice = "\(host.name) couldn't be told, so it still lists this iPhone. Take it off there with phone_api.py revoke."
            return .untold
        }
        hostNotice = nil
        return .done
    }

    /// A new pairing is a new phone to the host, so it can't tell that a message was sent before.
    private func dropDrafts(_ host: URL) { drafts = drafts.filter { $0.key.host != host } }

    // ---- questions

    /// Keeps the lists current while the app is open. Each at its own pace: a slow board never holds up a new question.
    func follow() async {
        async let pages: Void = poll { await self.refreshPages() }
        await poll { await self.refreshQuestions() }
        await pages
    }

    private func poll(_ refresh: () async -> Void) async {
        while !Task.isCancelled {
            await refresh()
            try? await Task.sleep(for: every)
        }
    }

    func refresh() async {
        async let pages: Void = refreshPages()
        await refreshQuestions()
        await pages
    }

    private func refreshQuestions() async { await eachHost { await self.refreshHost($0) } }
    private func refreshPages() async { await eachHost { await self.refreshPages($0) } }

    private func eachHost(_ refresh: @escaping @MainActor (URL) async -> Void) async {
        if vaultError == .unavailable { reloadVault() }  // the Keychain can't be read before the first unlock
        await withTaskGroup { group in
            for id in hosts.map(\.id) { group.addTask { await refresh(id) } }
        }
    }

    /// Its goals and its workspaces: the two pages read from its board.
    private func refreshPages(_ id: URL) async {
        async let goals: Void = refresh(id, \.loftPage) { h, etag throws(Trouble) in try await API.loft(h, etag: etag) }
        await refresh(id, \.boardPage) { h, etag throws(Trouble) in try await API.board(h, etag: etag) }
        await goals
    }

    private func refresh<T: Sendable>(_ id: URL, _ at: WritableKeyPath<HostState, Paged<T>>, _ get: (Host, String?) async throws(Trouble) -> (T, etag: String?)?) async {
        guard let at0 = hosts.firstIndex(where: { $0.id == id }) else { return }
        hosts[at0][keyPath: at].seq += 1
        let was = hosts[at0], seq = was[keyPath: at].seq
        let got: Result<(T, etag: String?)?, Trouble>
        do throws(Trouble) { got = .success(try await get(was.host, was[keyPath: at].etag)) } catch { got = .failure(error) }
        // as in refreshHost: revoked, answered or superseded meanwhile
        guard !Task.isCancelled, let i = hosts.firstIndex(where: { $0.host == was.host }),
              hosts[i].round == was.round, hosts[i][keyPath: at].seq == seq else { return }
        switch got {
        case .success(let new?): hosts[i][keyPath: at] = Paged(page: new.0, etag: new.etag, updated: .now, seq: seq)
        case .success(nil): (hosts[i][keyPath: at].failed, hosts[i][keyPath: at].updated) = (false, .now)
        case .failure(.unpaired): markUnpaired(was.host)
        case .failure: hosts[i][keyPath: at].failed = true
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
            var res = await refreshHost(a.host.id)
            if res == .superseded, hosts.contains(where: { $0.host == a.host }) {
                res = await refreshHost(a.host.id)
            }
            guard let hostState = hosts.first(where: { $0.host == a.host }) else { return false }
            if hostState.trouble == .unpaired { return false }
            guard let now = asked.first(where: { $0.id == a.id && $0.host == a.host }) else {
                staleSeen[a.id] = nil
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
            (hosts[i].loftPage, hosts[i].boardPage) = (Paged(), Paged())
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

    // ---- away hours

    /// The newest edit on any host, passed on to a host that missed it. This phone knows best which time zone you're in.
    func syncAway() async {
        let all = await each { h in try? await API.away(h) }
        guard var newest = all.compactMap(\.1).max(by: { $0.at < $1.at }) else { return }
        if let away, away.at > newest.at { newest = away }  // saved while the hosts were being asked
        if newest.at > 0, newest.tz != TimeZone.current.identifier { (newest.tz, newest.at) = (TimeZone.current.identifier, Date.now.timeIntervalSince1970) }
        away = newest
        for (h, theirs) in all where newest.at > 0 && theirs != nil && theirs != newest { _ = try? await API.setAway(h, newest) }
    }

    /// Saves an edit on every host. False when none of them took it; one that was away gets it from the next `syncAway`.
    func setAway(_ new: Away) async -> Bool {
        var edit = new
        (edit.tz, edit.at) = (TimeZone.current.identifier, Date.now.timeIntervalSince1970)
        let sent = edit
        guard let stands = await each({ h in try? await API.setAway(h, sent) }).compactMap(\.1).max(by: { $0.at < $1.at }) else { return false }
        if stands.at >= away?.at ?? 0 { away = stands }  // not when a later edit was saved first
        return true
    }

    private func each<T: Sendable>(_ ask: @escaping @Sendable (Host) async -> T?) async -> [(Host, T?)] {
        await withTaskGroup(of: (Host, T?).self) { group in
            for h in hosts.map(\.host) { group.addTask { (h, await ask(h)) } }
            var out: [(Host, T?)] = []
            for await one in group { out.append(one) }
            return out
        }
    }
}
