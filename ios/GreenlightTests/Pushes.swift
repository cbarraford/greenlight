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
        func settled(_ a: Alerts.About, _ open: [String: [Question]], closed: Set<String> = [], paired: Set<String> = ["a"]) -> Bool {
            Alerts.settled(a, open: open, closed: closed, paired: paired)
        }
        #expect(settled(one, ["a": [other]]) && settled(two, ["a": [other]]))
        #expect(!settled(two, ["a": [second, other]]))
        #expect(!settled(one, [:]) && !settled(two, [:]) && !settled(two, [:], closed: ["q-1"]), "a host that didn't answer settles nothing")
        #expect(settled(one, [:], closed: ["q-1"]) && settled(two, [:], closed: ["q-1", "q-2"]), "but its own word that they closed does")
        #expect(settled(one, ["a": [try question("q-1")]], paired: []))

        let left = try #require(Alerts.trimmed(came("a", ["q-1", "q-2"]), open: ["a": [second, other]]))
        #expect((left.title, left.body) == ("One answer needed", "Run q-2?") && left.sound == nil)
        #expect(Alerts.trimmed(left, open: ["a": [second, other]]) == nil, "once is enough")
        #expect(Alerts.trimmed(came("a", ["q-1", "q-2"]), open: [:]) == nil)
    }

    @Test func theBadgeWaitsForEveryHost() async throws {
        let a = try server(["q-1"]), b = try server([])
        defer { a.stop() }
        let store = Store(vault: StubVault(.success([host(a, "a"), host(b, "b")])), every: .seconds(600))
        #expect(store.count == nil && store.reached == [])
        b.stop()
        await store.refresh()
        #expect(store.count == nil && store.reached == ["a"], "b could have more")
        let alone = Store(vault: StubVault(.success([host(a, "a")])), every: .seconds(600))
        await alone.refresh(host(a, "a"))
        #expect(alone.count == 1)
    }

    /// A Lock Screen answer can start the app: its list is empty because nothing was loaded, not because the question is settled.
    @Test func anAnswerToAChangedQuestionIsNotSettledByAnEmptyList() async throws {
        let srv = try LocalHTTP { $0.method == "POST" ? .json(409, #"{"did":"changed","why":"it changed"}"#) : .json(500, "{}") }
        defer { srv.stop() }
        let store = Store(vault: StubVault(.success([host(srv, "a")])), every: .seconds(600))
        #expect(await store.answer(.init(host: host(srv, "a"), q: try question("q-1")), "Retry it") == false)
    }

    // ---- away hours

    /// A host's /v1/away, as away.py keeps it: the newest edit stands.
    private final class Hours: @unchecked Sendable {
        private let lock = NSLock()
        private var kept: Away
        init(_ a: Away) { kept = a }
        var now: Away { lock.withLock { kept } }
        func reply(_ r: LocalHTTP.Req) -> LocalHTTP.Resp {
            lock.withLock {
                if r.method == "POST", let new = try? JSONDecoder().decode(Away.self, from: r.body), new.at > kept.at { kept = new }
                return .json(200, String(decoding: (try? JSONEncoder().encode(kept)) ?? Data(), as: UTF8.self))
            }
        }
    }
    private func away(_ start: Int, tz: String = TimeZone.current.identifier, at: Double) -> Away { Away(enabled: true, start: start, end: 480, tz: tz, interrupt: [], at: at) }

    @Test func theNewestHoursReachEveryHost() async throws {
        let old = Hours(away(60, at: 100)), new = Hours(away(120, at: 200))
        let a = try LocalHTTP { old.reply($0) }, b = try LocalHTTP { new.reply($0) }
        defer { a.stop(); b.stop() }
        let store = Store(vault: StubVault(.success([host(a, "a"), host(b, "b")])), every: .seconds(600))
        await store.syncAway()
        #expect(old.now == away(120, at: 200) && new.now == old.now && store.away == old.now)
        #expect(await store.setAway(away(300, at: 0)))
        #expect(old.now.start == 300 && new.now == old.now && store.away == old.now && old.now.at > 200)
    }

    @Test func aPhoneInAnotherZoneSaysSoWithoutPassingForAnEdit() async throws {
        let elsewhere = TimeZone.current.identifier == "Pacific/Apia" ? "Europe/Berlin" : "Pacific/Apia"
        let hours = Hours(away(60, tz: elsewhere, at: 100)), unset = Hours(away(180, tz: "", at: 0))
        let a = try LocalHTTP { hours.reply($0) }, b = try LocalHTTP { unset.reply($0) }
        defer { a.stop(); b.stop() }
        await Store(vault: StubVault(.success([host(a, "a")])), every: .seconds(600)).syncAway()
        #expect(hours.now.tz == TimeZone.current.identifier && hours.now.start == 60)
        #expect(hours.now.at > 100 && hours.now.at < 101, "an edit made at 101 on a host that's away still wins")
        await Store(vault: StubVault(.success([host(b, "b")])), every: .seconds(600)).syncAway()
        #expect(unset.now.at == 0, "nobody has set hours there, and this isn't setting them")
    }
}
