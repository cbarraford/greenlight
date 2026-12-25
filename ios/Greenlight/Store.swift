import Foundation
import Observation

/// Where a workspace is: its host's id there, and its own.
struct Place: Hashable, Sendable { let host: URL, id: String }

/// Words put in Chief's field for you to finish.
struct Draft: Equatable { let host: URL, text: String }

/// Everything the screens show: each paired host, its open questions, and the answers on their way.
@Observable @MainActor final class Store {
    struct HostState: Identifiable {
        let host: Host
        var questions: [Question] = []
        var etag: String?
        var updated: Date?      // when the questions were last known to be right
        var trouble: Trouble?
        var fresh = false       // its list is from now: until it has answered since the app was opened, this is what it said last time
        var loftPage = Paged<LoftPage>()
        var boardPage = Paged<BoardPage>()
        var loft: LoftPage? { loftPage.page }
        var round = 0           // goes up on settle, revocation or an answer that waits, so a list asked for before it is dropped
        var fetchSeq = 0        // goes up on each refresh start, so an older GET finishing last is dropped
        var id: URL { host.id }
        /// When all that the Loft shows of it was last known to be right.
        var since: Date? { [updated, loftPage.at].compactMap(\.self).min() }

        /// As this phone last knew it.
        init(host: Host, known: Known) {
            self.host = host
            known.prune(host)
            if let was = known.last([Question].self, "questions", host) { (questions, updated) = was }
            if let was = known.last(LoftPage.self, "loft", host) { loftPage = Paged(page: was.page, at: was.at) }
            if let was = known.last(BoardPage.self, "board", host) { boardPage = Paged(page: was.page, at: was.at) }
        }
    }

    /// A page as the host last sent it, and when it last said so. `failed`: the host answers, but not with this.
    struct Paged<T> { var page: T?, etag: String?, at: Date?, failed = false }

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
        var dropped = false  // says why an answer wasn't sent: what comes next is added to it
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
    var floor = Floor.loft
    var draft: Draft?                                   // for the Chief tab to pick up
    var muted = false                                   // notifications are turned off for Greenlight in Settings
    private(set) var held: [Held] = [] { didSet { known.hold(held, was: oldValue) } }  // answers waiting for their host
    private(set) var away: Away?                        // as the hosts keep them; nil until one has said
    private let vault: any HostVault
    let known: Known
    let every: Duration  // between refreshes
    @ObservationIgnored var watched: () -> Bool = { true }  // whether anyone can see what the app says now

    init(vault: any HostVault = Vault(), known: Known = Known(), every: Duration = .seconds(4)) {
        (self.vault, self.known, self.every) = (vault, known, every)
        reloadVault()
    }

    @discardableResult func reloadVault() -> Bool {
        switch vault.load() {
        case .success(let loaded):
            vaultError = nil
            if hosts.isEmpty {  // locked until the first unlock too
                hosts = loaded.map { HostState(host: $0, known: known) }
                let waiting = known.held
                if !waiting.isEmpty { held = waiting }
            }
            return true
        case .failure(let err):
            vaultError = err
            return false
        }
    }

    /// Every open question you haven't answered as it stands, the longest-waiting first.
    var asked: [Asked] {
        let answered = Dictionary(held.map { ($0.id, $0.q.seen) }) { $1 }
        return hosts.flatMap { h in h.questions.map { Asked(host: h.host, q: $0) } }.filter { answered[$0.id] != $0.q.seen }.sorted { $0.q.asked < $1.q.asked }
    }
    /// What the badge and the notifications go by. Kept apart: an answer that starts or stops waiting moves from one list to the other.
    var counted: [[String]] { [asked.map(\.id), held.map(\.id), loading ? ["loading"] : []] }
    var loading: Bool { hosts.contains { !$0.fresh && $0.trouble == nil } }
    /// A host this phone knows nothing of yet.
    var unheard: Bool { hosts.contains { $0.updated == nil && $0.trouble == nil } }
    /// Still paired, and not known to have revoked this phone: a late reply from any other host is dropped.
    private func paired(_ h: Host) -> Bool { hosts.contains { $0.host == h && $0.trouble != .unpaired } }
    /// Stores a page a screen asked for itself.
    func keep(_ page: (some Encodable)?, _ name: String, _ h: Host) { if paired(h) { known.keep(page, name, h) } }
    func isStale(_ a: Asked) -> Bool { staleSeen[a.id] == a.q.seen }
    func hostState(forAskedID id: String) -> HostState? { hosts.first { id.hasPrefix(Asked.id($0.host, "")) } }

    /// No host can be reached.
    var offline: Bool { !hosts.isEmpty && hosts.allSatisfy { $0.trouble == .unreachable || $0.trouble == .notRunning } }

    /// How old the oldest part of the Loft is, when that isn't simply now.
    var asOf: Date? { oldest(hosts.map(\.since)) }
    func oldest(_ dates: [Date?]) -> Date? {
        dates.compactMap(\.self).min().flatMap { offline || isOld($0) ? $0 : nil }
    }

    // ---- the Loft, across hosts

    var loadingGoals: Bool { hosts.contains { $0.loft == nil && !$0.loftPage.failed && $0.trouble == nil } }

    /// One goal per id. The same PR open on two hosts is one goal: the copy Chief drives, else the more urgent.
    var goals: [Goal] {
        var best: [String: Goal] = [:]
        for g in hosts.flatMap({ $0.loft?.goals ?? [] }) {
            if let b = best[g.id], (b.driven > 0 ? 0 : 1, b.kind.rank) <= (g.driven > 0 ? 0 : 1, g.kind.rank) { continue }
            best[g.id] = g
        }
        return best.values.sorted { ($0.kind.rank, -$0.moved, $0.id) < ($1.kind.rank, -$1.moved, $1.id) }
    }

    var shipped: [LoftPage.Shipped] {
        var seen: Set<String> = []
        return hosts.flatMap { $0.loft?.shipped ?? [] }.sorted { $0.at > $1.at }.filter { seen.insert($0.id).inserted }
    }

    /// What Chief decided, and the host it did that on.
    struct Decided: Identifiable, Hashable {
        let host: URL, what: LoftPage.Decided
        var id: Self { self }
    }
    var decided: [Decided] { hosts.flatMap { h in (h.loft?.decided ?? []).map { Decided(host: h.id, what: $0) } }.sorted { $0.what.at > $1.what.at } }

    func askChief(_ host: URL, _ text: String) { (draft, floor) = (Draft(host: host, text: text), .chief) }

    /// "Holds up <goal>": the goal's name on the Loft, else what the question says it's about.
    func headline(_ a: Asked) -> String {
        hosts.first { $0.id == a.host.id }?.loft?.goals.first { $0.asks.contains(a.q.id) }.map { "Holds up \($0.title)" } ?? a.q.headline
    }

    /// The workspace a goal's row opens: its most urgent one, on the host this copy came from.
    func place(_ g: Goal) -> Place? {
        guard let id = g.workspaces?.first, let h = hosts.first(where: { $0.loft?.goals.contains(g) == true }) else { return nil }
        return Place(host: h.id, id: id)
    }

    // ---- the Center, across hosts

    var loadingBoard: Bool { hosts.contains { $0.boardPage.page == nil && !$0.boardPage.failed && $0.trouble == nil } }

    /// Every workspace, the most urgent first. The same PR open on two hosts is one: the more urgent copy.
    var spots: [Spot] {
        var best: [String: Spot] = [:]
        for h in hosts {
            for s in h.boardPage.page?.workspaces ?? [] {
                let key = s.project + (s.ref.isEmpty ? "/" + s.name : s.ref)
                if let b = best[key], b.space.state.rank <= s.state.rank { continue }
                best[key] = Spot(host: h.host, space: s)
            }
        }
        return best.values.sorted { ($0.space.state.rank, $0.space.name, $0.host.name) < ($1.space.state.rank, $1.space.name, $1.host.name) }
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
        let kept = hosts.filter { $0.id != host.id } + [HostState(host: host, known: known)]
        guard vault.save(kept.map(\.host)) else {
            try? await API.unpair(host)
            throw .refused("Your iPhone couldn't save the pairing. Restart it and pair again.")
        }
        replaced.forEach(known.forget)  // an answer that waits stays: it goes only to the same question
        hosts = kept
        hostNotice = nil
        pruneQuestionState(droppingHostURL: host.id)
        for old in replaced where old.token != host.token {
            if (try? await API.unpair(old)) == nil {
                hostNotice = "\(old.name) still lists an older pairing for this iPhone. Check it with phone_api.py devices."
            }
        }
        await refresh(host.id)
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
        forget(host)
        pruneQuestionState()
        if !told {
            hostNotice = "\(host.name) couldn't be told, so it still lists this iPhone. Take it off there with phone_api.py revoke."
            return .untold
        }
        hostNotice = nil
        return .done
    }

    private func forget(_ h: Host) {
        known.forget(h)
        held.removeAll { $0.host == h.id }
    }

    // ---- questions

    /// Keeps the list current while the app is open.
    func follow() async {
        defer { for i in hosts.indices { hosts[i].fresh = false } }  // it's in the background now, and time passes
        while !Task.isCancelled {
            await refresh()
            try? await Task.sleep(for: every)
        }
    }

    func refresh() async {
        if vaultError == .unavailable { reloadVault() }  // the Keychain can't be read before the first unlock
        await withTaskGroup { group in
            for id in hosts.map(\.id) { group.addTask { await self.refresh(id) } }
        }
    }

    private func refresh(_ id: URL) async {
        async let goals: Void = refreshLoft(id)
        async let board: Void = refreshBoard(id)
        await refreshHost(id)
        _ = await (goals, board)
    }

    private func refreshLoft(_ id: URL) async { await refresh(id, "loft", \.loftPage) { h, etag throws(Trouble) in try await API.loft(h, etag: etag) } }
    private func refreshBoard(_ id: URL) async { await refresh(id, "board", \.boardPage) { h, etag throws(Trouble) in try await API.board(h, etag: etag) } }

    private func refresh<T: Codable & Sendable>(_ id: URL, _ name: String, _ at: WritableKeyPath<HostState, Paged<T>>, _ get: (Host, String?) async throws(Trouble) -> (T, etag: String?)?) async {
        guard let was = hosts.first(where: { $0.id == id }) else { return }
        let got: Result<(T, etag: String?)?, Trouble>
        do throws(Trouble) { got = .success(try await get(was.host, was[keyPath: at].etag)) } catch { got = .failure(error) }
        guard !Task.isCancelled, paired(was.host), let i = hosts.firstIndex(where: { $0.host == was.host }) else { return }
        if case .success(let new) = got { known.keep(new?.0, name, was.host) }
        switch got {
        case .success(let new?): hosts[i][keyPath: at] = Paged(page: new.0, etag: new.etag, at: .now)
        case .success(nil): (hosts[i][keyPath: at].at, hosts[i][keyPath: at].failed) = (.now, false)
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
        guard !Task.isCancelled, let i = hosts.firstIndex(where: { $0.host == was.host }) else { return .superseded }
        if case .failure(.unpaired) = got {  // true of this pairing however old the request is
            markUnpaired(was.host)
            return .failed
        }
        guard hosts[i].round == was.round,
              hosts[i].fetchSeq == was.fetchSeq else { return .superseded }
        switch got {
        case .success(let new):
            if let new { (hosts[i].questions, hosts[i].etag) = (new.questions, new.etag) }
            known.keep(new?.questions, "questions", was.host)
            (hosts[i].updated, hosts[i].trouble, hosts[i].fresh) = (.now, nil, true)
            pruneQuestionState()
            await deliver(was.host)
            return .applied
        case .failure(let t):
            hosts[i].trouble = t
            pruneQuestionState()
            return .failed
        }
    }

    /// Sends the answers that waited for this host, each only if its question is still the one that was answered.
    private func deliver(_ to: Host) async {
        for h in held where h.host == to.id && sending[h.id] == nil && held.contains(h) {
            // while the last one went, the host may have been paired again or lost: then its list says nothing about this one
            guard let host = hosts.first(where: { $0.host == to && $0.fresh && $0.trouble == nil }) else { return }
            switch h.now(host.questions) {
            case .same:
                await answer(Asked(host: to, q: h.q), h.answer, again: true)
                if held.contains(h) { return }  // out of reach again: the rest would each wait as long to find that out
            case _ where !watched(): break  // it says why once you can read it
            case .changed:
                takeBack(h)
                notes[h.id] = "The question changed before your answer could be sent, so it wasn't. This is what it asks now."
            case .closed:
                takeBack(h)
                say("“\(h.q.question)” is settled. Your answer arrived, or another came first.", dropped: true)
            }
        }
    }

    /// Shows how an answer ended. Why one was dropped is said only here, so nothing replaces that before you've read it.
    private func say(_ words: String, dropped: Bool = false) {
        let more = dropped || done?.dropped == true
        done = Notice(words: more ? [done?.words, words].compactMap(\.self).joined(separator: "\n") : words, dropped: more)
    }

    func takeBack(_ h: Held) { held.removeAll { $0.id == h.id } }

    /// Sends one answer, or holds it until its host can be reached. True once there's nothing left to do here: it's settled or held.
    /// `again`: it was held, and its host's list has just come in.
    @discardableResult func answer(_ a: Asked, _ text: String, again: Bool = false) async -> Bool {
        guard sending[a.id] == nil, !isStale(a) else { return false }
        let flight = InFlight(host: a.host, text: text)
        sending[a.id] = flight
        notes[a.id] = nil
        defer { if sending[a.id] == flight { sending[a.id] = nil } }
        let outcome: Outcome
        do throws(Trouble) { outcome = try await API.answer(a.host, a.q, text) } catch {
            let rest = held.filter { $0.id != a.id }
            if error == .unpaired {
                markUnpaired(a.host)
            } else if paired(a.host) {
                if case .refused(let why) = error {
                    held = rest
                    if asked.contains(where: { $0.id == a.id }) { notes[a.id] = why }
                } else {  // it may have arrived all the same: the host counts the same answer once
                    held = rest + [Held(host: a.host.id, q: a.q, answer: text)]
                    // answered on a notification, a question can be newer than its host's list, and than one that's on its way
                    if let i = hosts.firstIndex(where: { $0.host == a.host }), (!again && !watched()) || !hosts[i].questions.contains(where: { $0.id == a.q.id && $0.seen == a.q.seen }) {
                        hosts[i].fresh = false
                        hosts[i].round += 1
                    }
                    return true
                }
            }
            return false
        }
        held.removeAll { $0.id == a.id }
        switch outcome {
        case .recorded: settle(a, "Answered: \(text)")
        case .passed: settle(a, "Chief has your answer: \(text)")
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
                say("That was already settled.")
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
            (hosts[i].loftPage, hosts[i].boardPage, hosts[i].updated) = (Paged(), Paged(), nil)
            hosts[i].round += 1
            forget(host)
        }
        pruneQuestionState()
    }

    private func settle(_ a: Asked, _ words: String) {
        guard let i = hosts.firstIndex(where: { $0.host == a.host }) else { return }
        hosts[i].questions.removeAll { $0.id == a.q.id }
        hosts[i].etag = nil
        hosts[i].round += 1
        if let at = hosts[i].updated { known.keep(hosts[i].questions, "questions", a.host, at: at) }  // the others are no newer for it
        pruneQuestionState()
        say(words)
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
