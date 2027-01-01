import Foundation
import Testing
@preconcurrency import UserNotifications
@testable import Greenlight

/// What a push becomes, what takes it down, and away hours across hosts. The hosts are real servers on this machine.
@MainActor @Suite(.serialized) struct Pushes {
    private func server(_ questions: [String]) throws -> LocalHTTP {
        let list = questions.map { questionJSON(id: $0, text: "Run \($0)?") }.joined(separator: ",")
        return try LocalHTTP { _ in .json(200, #"{"questions":[\#(list)]}"#) }
    }
    private func host(_ srv: LocalHTTP, _ id: String) -> Host { Host(url: srv.url, name: id, token: "t", device: id) }
    private func question(_ id: String) throws -> Question { try JSONDecoder().decode(Question.self, from: Data(questionJSON(id: id, text: "Run \(id)?").utf8)) }

    /// A push as the host sends it (phone_push.payload).
    private func came(_ device: String, _ ids: [String]) -> UNMutableNotificationContent {
        let c = UNMutableNotificationContent()
        (c.title, c.body, c.sound) = ("Greenlight", "Something needs your answer.", .default)
        c.userInfo = ["host": device].merging(ids.count == 1 ? ["question": ids[0]] : ["questions": ids] as [String: Any]) { $1 }
        return c
    }

    @Test func aPushGetsTheWordsOfWhatIsStillOpen() async throws {
        let a = try server(["q-1", "q-2", "q-9"]), b = try server(["q-5"])
        defer { a.stop(); b.stop() }
        let one = came("a", ["q-1"])
        await Alerts.fill(one, hosts: [host(a, "a"), host(b, "b")])
        #expect((one.title, one.body, one.subtitle) == ("Holds up fix", "Run q-1?", "a"))
        #expect(one.badge == 4)

        let several = came("a", ["q-0", "q-1", "q-2"])  // q-0 closed on the way; q-9 waits in the Decision Queue
        await Alerts.fill(several, hosts: [host(a, "a")])
        #expect((several.title, several.body) == ("Two answers needed", "Run q-1?\nRun q-2?"))
        #expect(Alerts.About(several.userInfo).several == ["q-1", "q-2"])

        for ids in [["q-0"], ["q-0", "q-7"]] {
            let late = came("a", ids)
            await Alerts.fill(late, hosts: [host(a, "a")])
            #expect(late.title == "Already settled" && late.sound == nil)
        }
    }

    @Test func aQuestionListedTwiceCountsOnceEverywhere() async throws {
        let a = try server(["q-1", "q-1"])
        defer { a.stop() }
        let push = came("a", ["q-1"]), store = testStore(StubVault(.success([host(a, "a")])))
        await Alerts.fill(push, hosts: [host(a, "a")])
        await store.refresh()
        #expect(push.badge == 1 && store.count == 1)
        #expect(Glance.look(await API.questions([host(a, "a")]), was: [:]).glance.count == 1)
    }

    @Test func aPushFromAHostThatIsDownStaysAsItCame() async throws {
        let a = try server([]), b = try server([])
        defer { a.stop() }
        let gone = host(b, "b")
        b.stop()
        let c = came("b", ["q-1"])
        await Alerts.fill(c, hosts: [host(a, "a"), gone])
        #expect(c.body == "Something needs your answer." && c.sound != nil && c.badge == nil)
    }

    @Test func whatTakesANotificationDown() throws {
        let one = Alerts.About(came("a", ["q-1"]).userInfo), two = Alerts.About(came("a", ["q-1", "q-2"]).userInfo)
        let other = try question("q-9"), second = try question("q-2")
        func left(_ a: Alerts.About, _ open: [String: [Question]], closed: Set<String> = [], by device: String = "a", paired: Set<String> = ["a"]) -> Set<String> {
            Alerts.left(a, open: open, closed: [device: closed], paired: paired)
        }
        #expect(left(one, ["a": [other]]).isEmpty && left(two, ["a": [other]]).isEmpty)
        #expect(left(two, ["a": [second, other]]) == ["q-2"])
        #expect(left(one, [:]) == ["q-1"] && left(two, [:]) == ["q-1", "q-2"], "a host that didn't answer settles nothing")
        #expect(left(one, [:], closed: ["q-1"]).isEmpty && left(two, [:], closed: ["q-1"]) == ["q-2"], "but its own word that they closed does")
        #expect(left(two, [:], closed: ["q-1"], by: "b") == ["q-1", "q-2"], "another host's word counts for its own")
        #expect(left(two, ["a": [second]], closed: ["q-2"]) == ["q-2"], "asked again since: the list is newer than the word")
        #expect(left(one, ["a": [try question("q-1")]], paired: []).isEmpty)

        let was = came("a", ["q-1", "q-2"])
        was.badge = 2
        let c = try #require(Alerts.trimmed(was, to: ["q-2"], open: [second, other]))
        #expect((c.title, c.body) == ("One answer needed", "Run q-2?") && c.sound == nil && c.badge == nil)
        #expect(Alerts.trimmed(c, to: ["q-2"], open: [second, other]) == nil, "once is enough")
        #expect(Alerts.trimmed(was, to: [], open: [other]) == nil && Alerts.trimmed(came("a", ["q-2"]), to: ["q-2"], open: [second]) == nil)
        // one after the other, with the host out of reach
        let blind = try #require(Alerts.trimmed(was, to: ["q-2"], open: nil))
        #expect(blind.title == "One answer needed" && left(Alerts.About(blind.userInfo), [:], closed: ["q-2"]).isEmpty)
    }

    @Test func theBadgeWaitsForEveryHost() async throws {
        let a = try server(["q-1"]), b = try server([])
        defer { a.stop() }
        let store = testStore(StubVault(.success([host(a, "a"), host(b, "b")])))
        #expect(store.count == nil && store.reached == [])
        b.stop()
        await store.refresh()
        #expect(store.count == nil && store.reached == ["a"], "b could have more")
        let alone = testStore(StubVault(.success([host(a, "a")])))
        await alone.refreshQuestions(host(a, "a"))
        #expect(alone.count == 1)
    }

    @Test func aHostThatForgotThisPhoneHoldsNothingBack() async throws {
        let srv = try LocalHTTP { _ in .json(401, "{}") }
        defer { srv.stop() }
        let a = host(srv, "studio"), store = testStore(StubVault(.success([a]))), before = store.shown
        await store.refresh()
        #expect(store.count == 0 && store.shown != before, "or the badge it had would stay")
        let asked = Store.Asked(host: a, q: try question("q-1"))
        #expect(await store.answer(asked, "Retry it") == false)
        #expect(store.why(asked) == "studio no longer knows this iPhone. Pair it again.")
    }

    @Test func aHostThatIsDownIsSaidToBe() async throws {
        let srv = try LocalHTTP { _ in .json(200, "{}") }
        let a = host(srv, "studio"), store = testStore(StubVault(.success([a])))
        srv.stop()
        await store.refreshQuestions(a)
        let asked = Store.Asked(host: a, q: try question("q-1"))
        #expect(await store.answer(asked, "Retry it") && store.held.map(\.answer) == ["Retry it"], "it waits for its host")
        #expect(store.why(asked).hasPrefix("studio couldn't be reached"))
        let unpaired = testStore(StubVault(.success([])))
        #expect(await unpaired.answer(asked, "Retry it") == false)
        #expect(unpaired.held.isEmpty, "nothing waits for a host this phone isn't paired with")
    }

    /// A Lock Screen answer can start the app: its list is empty because nothing was loaded, not because the question is settled.
    @Test func anAnswerToAChangedQuestionIsNotSettledByAnEmptyList() async throws {
        let srv = try LocalHTTP { $0.method == "POST" ? .json(409, #"{"did":"changed","why":"it changed"}"#) : .json(500, "{}") }
        defer { srv.stop() }
        let store = testStore(StubVault(.success([host(srv, "a")])))
        #expect(await store.answer(.init(host: host(srv, "a"), q: try question("q-1")), "Retry it") == false)
    }

    /// The app slept through q-1: its list is an old one, and the new one doesn't come.
    @Test func anOldListSettlesNothingEither() async throws {
        let lists = Counter()
        let srv = try LocalHTTP { r in
            if r.method == "POST" { return .json(409, #"{"did":"changed","why":"it changed"}"#) }
            return lists.next() == 1 ? .json(200, #"{"questions":[]}"#) : .json(500, "{}")
        }
        defer { srv.stop() }
        let store = testStore(StubVault(.success([host(srv, "a")])))
        await store.refresh()
        #expect(await store.answer(.init(host: host(srv, "a"), q: try question("q-1")), "Retry it") == false)
    }

    // ---- the Notify extension: the simulator never starts it, so these do

    private final class Shown: @unchecked Sendable {
        private let lock = NSLock()
        private var kept: [(body: String, badge: NSNumber?)] = []
        func add(_ c: UNNotificationContent) { lock.withLock { kept.append((c.body, c.badge)) } }
        var bodies: [String] { lock.withLock { kept.map(\.body) } }
        var badges: [NSNumber?] { lock.withLock { kept.map(\.badge) } }
        func first() async { while bodies.isEmpty, !Task.isCancelled { try? await Task.sleep(for: .milliseconds(10)) } }
    }
    /// `expire`: iOS runs out of patience while the host has the request in hand.
    private func push(_ hosts: Result<[Host], Vault.LoadError>, expire: AsyncGate? = nil) async throws -> Shown {
        let n = Notify(), shown = Shown()
        n.vault = StubVault(hosts)
        n.didReceive(UNNotificationRequest(identifier: "p", content: came("a", ["q-1"]), trigger: nil)) { shown.add($0) }
        if let expire {
            try await expire.waitEntered()
            n.serviceExtensionTimeWillExpire()
            expire.open()
        }
        await shown.first()
        try? await Task.sleep(for: .milliseconds(700))  // long enough for a second one to come
        return shown
    }

    @Test(.timeLimit(.minutes(1))) func theExtensionShowsAPushOnce() async throws {
        let srv = try server(["q-1"])
        let gate = AsyncGate(), slow = try LocalHTTP { _ in gate.blockRequest(); return .json(200, #"{"questions":[\#(questionJSON(text: "Run q-1?"))]}"#) }
        defer { gate.openAll(); srv.stop(); slow.stop() }
        #expect(try await push(.success([host(srv, "a")])).bodies == ["Run q-1?"])
        #expect(try await push(.success([host(slow, "a")]), expire: gate).bodies == ["Something needs your answer."])
        #expect(try await push(.failure(.unavailable)).bodies == ["Something needs your answer."])
        #expect(try await push(.failure(.unavailable)).badges == [nil], "no badge from a count nobody gave")
    }

    // ---- away hours

    /// A host's /v1/away, as away.py keeps it: the newest edit stands.
    private final class Hours: @unchecked Sendable {
        private let lock = NSLock()
        private var kept: Away
        private let clock: Double?  // its own time, for one that lags behind
        init(_ a: Away, clock: Double? = nil) { (kept, self.clock) = (a, clock) }
        func edit(_ a: Away) { lock.withLock { kept = a } }
        var now: Away { lock.withLock { kept } }
        func reply(_ r: LocalHTTP.Req) -> LocalHTTP.Resp {
            lock.withLock {
                if r.method == "POST", var new = try? JSONDecoder().decode(Away.self, from: r.body) {
                    new.at = min(new.at, clock ?? new.at)
                    if new.at > kept.at { kept = new }
                }
                return .json(200, String(decoding: (try? JSONEncoder().encode(kept)) ?? Data(), as: UTF8.self))
            }
        }
    }
    nonisolated private func away(_ start: Int, tz: String = TimeZone.current.identifier, at: Double) -> Away { Away(enabled: true, start: start, end: 480, tz: tz, interrupt: [], at: at) }

    @Test func theNewestHoursReachEveryHost() async throws {
        let old = Hours(away(60, at: 100)), new = Hours(away(120, at: 200))
        let a = try LocalHTTP { old.reply($0) }, b = try LocalHTTP { new.reply($0) }
        defer { a.stop(); b.stop() }
        let store = testStore(StubVault(.success([host(a, "a"), host(b, "b")])))
        await store.syncAway()
        #expect(old.now == away(120, at: 200) && new.now == old.now && store.away == old.now)
        await store.setAway(away(300, at: 0))
        #expect(old.now.start == 300 && new.now == old.now && store.away == old.now && old.now.at > 200)
    }

    @Test func anEditNoHostTookIsSentLaterAndLosesToANewerOne() async throws {
        let hours = Hours(away(60, at: 100)), up = Counter()  // the first two requests fail
        let a = try LocalHTTP { up.next() <= 2 ? .json(500, "{}") : hours.reply($0) }
        defer { a.stop() }
        let store = testStore(StubVault(.success([host(a, "a")])))
        await store.setAway(away(300, at: 0))
        #expect(store.awayUnsaved && store.away?.start == 300)
        await store.syncAway()
        #expect(store.awayUnsaved)
        await store.syncAway()
        #expect(!store.awayUnsaved && hours.now.start == 300 && store.away == hours.now)

        let later = Hours(away(90, at: Date.now.timeIntervalSince1970 + 50)), once = Counter()
        let b = try LocalHTTP { once.next() == 1 ? .json(500, "{}") : later.reply($0) }
        defer { b.stop() }
        let other = testStore(StubVault(.success([host(b, "b")])))
        await other.setAway(away(300, at: 0))
        await other.syncAway()
        #expect(!other.awayUnsaved && other.away?.start == 90 && later.now.start == 90)
    }

    /// The failure was over before the app next asked for its questions, so it never saw the host go.
    @Test(.timeLimit(.minutes(1))) func anUnsavedEditIsTriedAgainWhileTheAppIsOpen() async throws {
        let hours = Hours(away(60, at: 100)), saves = Counter()
        let a = try LocalHTTP { r in
            if r.path == "/v1/questions" { return .json(200, #"{"questions":[]}"#) }
            return r.method == "POST" && saves.next() == 1 ? .json(500, "{}") : hours.reply(r)
        }
        defer { a.stop() }
        let store = testStore(StubVault(.success([host(a, "a")])), every: .milliseconds(20))
        await store.refresh()
        await store.setAway(away(300, at: 0))
        #expect(store.awayUnsaved)
        let open = Task { await store.follow() }
        while store.awayUnsaved { try await Task.sleep(for: .milliseconds(10)) }
        open.cancel()
        #expect(hours.now.start == 300)
    }

    /// away.py keeps an edit from a clock that runs ahead at its own time. Going by the phone's, it would undo what's edited elsewhere next.
    @Test func aPhoneWhoseClockIsAheadGoesByTheHosts() async throws {
        let hours = Hours(away(60, at: 100), clock: 1000), saves = Counter()
        let a = try LocalHTTP { r in r.method == "POST" && saves.next() == 1 ? .json(500, "{}") : hours.reply(r) }
        defer { a.stop() }
        let store = testStore(StubVault(.success([host(a, "a")])))
        await store.setAway(away(300, at: 0))
        #expect(store.awayUnsaved && store.away?.start == 300)
        await store.setAway(away(320, at: 0))  // the one that failed isn't newer for its later time
        #expect(!store.awayUnsaved && store.away == hours.now && hours.now.start == 320 && hours.now.at == 1000)
        hours.edit(away(90, at: 1010))  // on the Mac
        await store.syncAway()
        #expect(store.away?.start == 90 && hours.now.start == 90)
    }

    /// Another device's edit lands between this phone's question and its save: the reply says so.
    @Test func anEditThatLosesOnTheWayIsNotShownAsSaved() async throws {
        let hours = Hours(away(60, at: 100)), saves = Counter()
        let a = try LocalHTTP { r in
            if r.method == "POST", saves.next() == 1 { return .json(500, "{}") }
            if r.method == "POST" { hours.edit(self.away(90, at: Date.now.timeIntervalSince1970 + 50)) }
            return hours.reply(r)
        }
        defer { a.stop() }
        let store = testStore(StubVault(.success([host(a, "a")])))
        await store.setAway(away(300, at: 0))
        await store.syncAway()
        #expect(!store.awayUnsaved && store.away?.start == 90)
    }

    /// The save has reached the host and its reply is slow; meanwhile the Mac edits, and the app syncs.
    @Test func aSyncDuringASaveDoesNotSendTheSaveAgain() async throws {
        let hours = Hours(away(60, at: 100), clock: 1000), gate = AsyncGate(), saves = Counter()
        let a = try LocalHTTP { r in
            let reply = hours.reply(r)
            if r.method == "POST", saves.next() == 1 { gate.blockRequest() }
            return reply
        }
        defer { gate.openAll(); a.stop() }
        let store = testStore(StubVault(.success([host(a, "a")])))
        let save = Task { await store.setAway(away(300, at: 0)) }
        try await gate.waitEntered()
        hours.edit(away(90, at: 1010))
        let sync = Task { await store.syncAway() }
        try await Task.sleep(for: .milliseconds(200))
        gate.open()
        await save.value
        await sync.value
        #expect(!gate.timedOut)
        #expect(hours.now.start == 90 && store.away?.start == 90)
    }

    /// The first save fails, late; the second was made meanwhile.
    @Test func theLastOfTwoQuickEditsStands() async throws {
        let hours = Hours(away(60, at: 100)), gate = AsyncGate(), saves = Counter()
        let a = try LocalHTTP { r in
            guard r.method == "POST", saves.next() == 1 else { return hours.reply(r) }
            gate.blockRequest()
            return .json(500, "{}")
        }
        defer { gate.openAll(); a.stop() }
        let store = testStore(StubVault(.success([host(a, "a")])))
        let first = Task { await store.setAway(away(300, at: 0)) }
        try await gate.waitEntered()
        let second = Task { await store.setAway(away(320, at: 0)) }
        try await Task.sleep(for: .milliseconds(200))
        gate.open()
        await first.value
        await second.value
        #expect(!gate.timedOut)
        #expect(hours.now.start == 320 && store.away == hours.now && !store.awayUnsaved)
    }

    /// A host with a fast clock made the hours that this phone changes next.
    @Test func anEditIsLaterThanWhatItChanges() async throws {
        let hours = Hours(away(60, at: Date.now.timeIntervalSince1970 + 50))
        let a = try LocalHTTP { hours.reply($0) }
        defer { a.stop() }
        let store = testStore(StubVault(.success([host(a, "a")])))
        await store.syncAway()
        await store.setAway(away(300, at: 0))
        #expect(hours.now.start == 300 && store.away == hours.now)
    }

    /// Saved on a, which is away now. b can't take it: it fails, and then its clock is behind its own hours. Neither makes the edit unsaved or undoes it here.
    @Test func whatOneHostSavedStaysSaved() async throws {
        let up = Counter(), old = Hours(away(120, at: 950), clock: 900), posts = Counter()
        let a = try LocalHTTP { r in up.next() == 1 ? .json(200, String(decoding: r.body, as: UTF8.self)) : .json(500, "{}") }
        let b = try LocalHTTP { r in r.method == "POST" && posts.next() <= 2 ? .json(500, "{}") : old.reply(r) }
        defer { a.stop(); b.stop() }
        let store = testStore(StubVault(.success([host(a, "a"), host(b, "b")])))
        await store.setAway(away(300, at: 0))
        #expect(!store.awayUnsaved)
        for _ in 0..<2 {
            await store.syncAway()
            #expect(!store.awayUnsaved && store.away?.start == 300)
        }
        #expect(old.now.start == 120)
    }

    @Test func aPhoneInAnotherZoneSaysSoWithoutPassingForAnEdit() async throws {
        let elsewhere = TimeZone.current.identifier == "Pacific/Apia" ? "Europe/Berlin" : "Pacific/Apia"
        let hours = Hours(away(60, tz: elsewhere, at: 100)), unset = Hours(away(180, tz: "", at: 0))
        let a = try LocalHTTP { hours.reply($0) }, b = try LocalHTTP { unset.reply($0) }
        defer { a.stop(); b.stop() }
        await testStore(StubVault(.success([host(a, "a")]))).syncAway()
        #expect(hours.now.tz == TimeZone.current.identifier && hours.now.start == 60)
        #expect(hours.now.at > 100 && hours.now.at < 101, "an edit made at 101 on a host that's away still wins")
        await testStore(StubVault(.success([host(b, "b")]))).syncAway()
        #expect(unset.now.at == 0, "nobody has set hours there, and this isn't setting them")
    }

    @Test func notificationsOffSkipsRegistrationWithoutAffectingDefault() {
        #expect(Push.wantsRegistration(enabled: true, argument: nil))
        #expect(Push.wantsRegistration(enabled: true, argument: "on"))
        #expect(!Push.wantsRegistration(enabled: true, argument: "off"))
        #expect(!Push.wantsRegistration(enabled: false, argument: nil))
    }
}
