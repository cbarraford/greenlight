import AppIntents
import LocalAuthentication
import SwiftUI
import Testing
import UserNotifications
import WidgetKit
@testable import Greenlight

private extension Glance.Box {
    /// Files in a test's own folder, in place of the Keychain.
    static func files(known: URL, reply: URL) -> Glance.Box {
        Glance.Box(
            loadKnown: {
                (try? Data(contentsOf: known)).flatMap { try? JSONDecoder().decode([String: Glance.Known].self, from: $0) } ?? [:]
            },
            saveKnown: { val in
                try? JSONEncoder().encode(val).write(to: known, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
            },
            loadReply: {
                (try? Data(contentsOf: reply)).flatMap { try? JSONDecoder().decode(Glance.Reply.self, from: $0) }
            },
            saveReply: { val in
                try? JSONEncoder().encode(val).write(to: reply, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
            },
            clearReply: {
                try? FileManager.default.removeItem(at: reply)
            }
        )
    }
}

@MainActor @Suite struct WidgetFace {
    private func host(_ id: String, url: URL? = nil, name: String? = nil) throws -> Host {
        let addr = url?.absoluteString ?? "https://\(id).example.ts.net"
        return try JSONDecoder().decode(Host.self, from: Data(#"{"url":"\#(addr)","name":"\#(name ?? id)","token":"t","device":"\#(id)"}"#.utf8))
    }
    private func question(_ about: String, asked: Int, id: String? = nil, seen: String = "f", text: String = "?",
                          options: [Question.Option] = [], suggest: Question.Suggestion? = nil, typedHeld: String? = "") throws -> Question {
        Question(id: id ?? about, seen: seen, question: text, asked: Double(asked), workspace: "w", goal: about,
                 options: options, suggest: suggest, typed_held: typedHeld)
    }

    @Test func countsEveryHostAndNamesTheOldest() throws {
        let (a, b) = (try host("a"), try host("b")), t0 = Date(timeIntervalSince1970: 1_000_000)
        let first = Glance.look([(a, [try question("Sign-in", asked: 20)]), (b, [try question("Export", asked: 10)])], was: [:], at: t0)
        #expect(first.glance.words == "2 answers needed")
        #expect(first.glance.detail == "Export is waiting")
        #expect(first.glance.oldest?.device == "b")
        #expect(first.glance.oldest?.reachable == true)
        #expect(first.glance.link == AppLink.question(device: "b", id: "Export").url)

        // b stops answering: its last count stands, and says when it's from, with no working buttons
        let later = Glance.look([(a, []), (b, nil)], was: first.known, at: t0 + 600)
        #expect(later.glance.words == "1 answer needed")
        #expect(later.glance.asOf == t0)
        #expect(later.glance.detail?.hasPrefix("As of ") == true && later.glance.detail?.hasSuffix(". Export is waiting") == true)
        #expect(later.glance.oldest?.device == "b")
        #expect(later.glance.oldest?.reachable == false)
        #expect(later.known["b"]?.at == t0)

        // and an unpaired host's count goes with it
        let cleared = Glance.look([(a, [])], was: first.known, at: t0).glance
        #expect(cleared.words == "Nothing needs you")
        #expect(cleared.oldest == nil)
        #expect(cleared.link == AppLink.loft.url)
    }

    @Test func neverClaimsNothingNeedsYouWithoutAnAnswer() throws {
        let down = Glance.look([(try host("a"), nil)], was: [:]).glance
        #expect(down.words == "Can't reach your host")
        #expect(down.link == AppLink.loft.url)
        let unpaired = Glance.look([], was: [:]).glance
        #expect(unpaired.words == "Pair a host")
        #expect(unpaired.link == AppLink.loft.url)
    }

    /// Nothing open and every host answering is the only time it says so: a silent host could need you.
    @Test func aSilentHostBreaksThePromise() throws {
        let hosts = [try host("a"), try host("b")], t0 = Date(timeIntervalSince1970: 1_000_000)
        let quiet = Glance.look([(hosts[0], []), (hosts[1], [])], was: [:], at: t0)
        #expect(quiet.glance.words == "Nothing needs you" && quiet.glance.icon == "check")
        #expect(quiet.glance.detail?.hasPrefix("Checked at ") == true)

        let lost = Glance.look([(hosts[0], []), (hosts[1], nil)], was: quiet.known, at: t0 + 600).glance
        #expect((lost.words, lost.detail, lost.icon) == ("Can't promise quiet", "No answer from b", "alert"))
        #expect(Glance.look([(hosts[0], []), (hosts[1], nil)], was: [:], at: t0).glance.words == "Can't promise quiet", "one that never answered counts too")
        #expect(Glance.look([(hosts[0], nil), (hosts[1], nil)], was: quiet.known, at: t0).glance.detail == "No answer from 2 hosts")
        #expect(Glance.unread(was: quiet.known).words == "Can't promise quiet", "locked: what it knew can't be checked")
        #expect(Glance.look([(hosts[0], []), (hosts[1], [])], was: quiet.known, at: t0 + 900).glance.words == "Nothing needs you")
        #expect(Glance.look([], was: [:], at: t0).glance == Glance(paired: false), "nothing was checked")

        // a question newer than the silent host's last word isn't dated by it
        let mixed = Glance.look([(hosts[0], [try question("Export", asked: 1_003_600)]), (hosts[1], nil)], was: quiet.known, at: t0 + 7200).glance
        #expect(mixed.words == "1 answer needed" && mixed.icon == "needs-fill" && mixed.asOf == t0)
        #expect(mixed.detail?.hasPrefix("As of ") == true && mixed.detail?.hasSuffix(". Export is waiting") == true)
    }

    @Test func pairingsThatCannotBeReadAreNotNone() throws {
        let t0 = Date(timeIntervalSince1970: 1_000_000)
        let q = try question("Export", asked: 10)
        let was = Glance.look([(try host("a"), [q])], was: [:], at: t0).known
        #expect(Glance.unread(was: was) == Glance(count: 1, about: "Export", asOf: t0, oldest: .init(device: "a", hostName: "a", question: q, reachable: false)))
        #expect(Glance.unread(was: [:]).words == "Can't reach your host")
    }

    @Test func whatItKnewSurvivesInItsFile() throws {
        let known = Glance.look([(try host("a"), []), (try host("b"), [try question("Export", asked: 10)])], was: [:]).known
        #expect(try JSONDecoder().decode([String: Glance.Known].self, from: JSONEncoder().encode(known)) == known)
    }

    @Test func appLinksParseSafelyAndNeverAnswer() throws {
        #expect(AppLink(AppLink.loft.url) == .loft)
        #expect(AppLink(try #require(URL(string: "greenlight://pair?url=https://a.example.ts.net&code=abc"))) == nil)  // one of those only ever pairs
        let qLink = AppLink.question(device: "dev-1", id: "abc-2")
        #expect(AppLink(qLink.url) == qLink)
        // Extra parameters are ignored; unknown hosts, schemes, or blank identifiers are refused.
        #expect(AppLink(try #require(URL(string: "greenlight://question?host=dev-1&id=abc-2&answer=Yes"))) == qLink)
        #expect(AppLink(try #require(URL(string: "greenlight://answer?host=dev-1&id=abc-2&choice=Yes"))) == nil)
        #expect(AppLink(try #require(URL(string: "greenlight://question?host=dev-1"))) == nil)
        #expect(AppLink(try #require(URL(string: "greenlight://question?id=abc-2"))) == nil)
        #expect(AppLink(try #require(URL(string: "greenlight://question?host=dev-1&id=%20"))) == nil)
        #expect(AppLink(try #require(URL(string: "greenlight://question?host=%20%0A&id=abc-2"))) == nil)
        #expect(AppLink(try #require(URL(string: "https://example.com/question?host=a&id=b"))) == nil)
    }

    @Test func storeOpenRoutesQuestionAndMarksSettledDoubt() async throws {
        let srv = try LocalHTTP { req in
            guard req.path == "/v1/questions" else { return .json(404, "{}") }
            return .json(200, #"{"questions":[{"id":"q-known","seen":"s","kind":"asked","question":"?","asked":10,"workspace":"w","worktree_id":null,"goal":"Sign-in","step":null,"mr":null,"typed_held":"","options":[]}]}"#)
        }
        defer { srv.stop() }
        let a = try host("a", url: srv.url, name: "studio")
        let vault = StubVault(.failure(.unavailable))
        let store = testStore(vault)
        defer { store.known.forgetAll() }
        #expect(store.vaultError == .unavailable)

        // Recover from .unavailable vault on link open.
        vault.loadResult = .success([a])
        #expect(store.open(.loft) == nil)
        #expect(store.route == .loft)
        #expect(store.hosts.count == 1)

        // Refresh so `fresh` is genuinely true, then verify known vs unknown ids.
        await store.refreshQuestions(a)
        #expect(store.hosts.first?.fresh == true)

        #expect(store.open(.question(device: "a", id: "q-known")) == a)
        #expect(store.route == .answer(Store.Asked.id(a, "q-known")))
        #expect(store.hosts.first?.fresh == true)

        let opened = store.open(.question(device: "a", id: "q-9"))
        #expect(opened == a)
        #expect(store.route == .answer(Store.Asked.id(a, "q-9")))
        #expect(store.hosts.first?.fresh == false)

        // Unknown device opens Loft instead of crashing or routing to a bad screen.
        #expect(store.open(.question(device: "gone", id: "q-9")) == nil)
        #expect(store.route == .loft)
    }

    @Test func answerIntentRequiresUnlockAndIsNotDiscoverable() async throws {
        #expect(AnswerQuestionIntent.authenticationPolicy == .requiresLocalDeviceAuthentication)
        #expect(AnswerQuestionIntent.isDiscoverable == false)
        #expect(AnswerQuestionIntent.refusal(for: NSError(domain: LAErrorDomain, code: LAError.passcodeNotSet.rawValue)) == AnswerQuestionIntent.noPasscode)
        #expect(AnswerQuestionIntent.refusal(for: NSError(domain: LAErrorDomain, code: LAError.biometryLockout.rawValue)) == nil && AnswerQuestionIntent.refusal(for: nil) == nil)
        let prefix = "widget-intent-test-\(UUID().uuidString)-"
        let box = Glance.Box.keychain(prefix: prefix)
        defer { Glance.Box.clearKeychain(prefix: prefix) }
        let reloaded = NSLock()
        nonisolated(unsafe) var kinds: [String] = []
        let intent = AnswerQuestionIntent(device: "missing", questionID: "q", seen: "s", choice: "Yes")
        let fb = await intent.execute(
            box: box,
            passcodeRefusal: { nil },
            loadHosts: { .success([]) },
            send: { _, _, _, _ in .recorded },
            fetch: { _, _ in [] },
            reload: { kind in reloaded.withLock { kinds.append(kind) } }
        )
        #expect(fb.tone == .note && fb.words.contains("no longer paired"))
        #expect(box.loadReply()?.feedback == fb)
        #expect(reloaded.withLock { kinds } == [Glance.widgetKind])
    }

    @Test func visibleOptionsKeepChiefsPickWhenThirdOrLater() throws {
        let opts = [
            Question.Option(label: "First", does: "1", held: nil),
            Question.Option(label: "Second", does: "2", held: nil),
            Question.Option(label: "Third", does: "3", held: nil),
            Question.Option(label: "Fourth", does: "4", held: nil),
        ]
        let qNoPick = try question("Sign-in", asked: 10, id: "q1", options: opts)
        #expect(Face.visibleOptions(for: qNoPick).map(\.label) == ["First", "Second"])

        let qFirstPick = try question("Sign-in", asked: 10, id: "q1a", options: opts, suggest: .init(choice: "First", agree: 4, count: 5))
        #expect(Face.visibleOptions(for: qFirstPick).map(\.label) == ["First", "Second"])

        let qSecondPick = try question("Sign-in", asked: 10, id: "q1b", options: opts, suggest: .init(choice: "Second", agree: 4, count: 5))
        #expect(Face.visibleOptions(for: qSecondPick).map(\.label) == ["First", "Second"])

        let qThirdPick = try question("Sign-in", asked: 10, id: "q2", options: opts, suggest: .init(choice: "Third", agree: 4, count: 5))
        #expect(Face.visibleOptions(for: qThirdPick).map(\.label) == ["First", "Third"])
    }

    private actor CallLog {
        var sent: [(String, String, String)] = []
        var fetched: [([String], String?)] = []
        func record(_ id: String, _ seen: String, _ choice: String) { sent.append((id, seen, choice)) }
        func recordFetch(_ hosts: [Host], _ first: String?) { fetched.append((hosts.map(\.device), first)) }
        func reset() { sent = []; fetched = [] }
        var count: Int { sent.count }
    }

    private final class ClockBox: @unchecked Sendable {
        private let lock = NSLock()
        private var current: Date
        init(_ initial: Date) { self.current = initial }
        var now: Date { lock.withLock { current } }
        func advance(by seconds: TimeInterval) { lock.withLock { current = current.addingTimeInterval(seconds) } }
        func set(_ date: Date) { lock.withLock { current = date } }
    }

    private actor SyncGate {
        private var arrived = false
        private var waiter: CheckedContinuation<Void, Never>?
        private var releaseWaiter: CheckedContinuation<Void, Never>?
        private var released = false

        func arriveAndWait() async {
            arrived = true
            waiter?.resume()
            waiter = nil
            if !released {
                await withCheckedContinuation { releaseWaiter = $0 }
            }
        }

        func waitForArrival() async {
            if !arrived {
                await withCheckedContinuation { waiter = $0 }
            }
        }

        func release() {
            released = true
            releaseWaiter?.resume()
            releaseWaiter = nil
        }
    }

    @Test func widgetAnswerOutcomesAndTimelineTransitions() async throws {
        let dir = URL.temporaryDirectory.appending(path: "widget-test-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let box = Glance.Box.files(known: dir.appending(path: "known.json"), reply: dir.appending(path: "reply.json"))

        let a = try host("a")
        let b = try host("b")
        let opts = [Question.Option(label: "Retry it", does: "Runs again", held: nil),
                    Question.Option(label: "Leave it", does: "Nothing", held: nil)]
        let q1 = try question("Sign-in", asked: 10, id: "q1", seen: "s1", text: "Run the job again?", options: opts)
        let q2 = try question("Export", asked: 20, id: "q2", seen: "s2", text: "Ship the export?", options: opts)
        let clock = ClockBox(Date(timeIntervalSince1970: 1_800_000_000))
        let log = CallLog()

        // 1. Recorded with slow network (6s): feedback window starts AFTER network finishes, and timeline fast path skips fetch.
        let tStart = clock.now
        let recorded = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            box: box, clock: { clock.now },
            passcodeRefusal: { nil },
            loadHosts: { .success([a]) },
            send: { _, id, seen, choice in
                clock.advance(by: 4)
                await log.record(id, seen, choice)
                return .recorded
            },
            fetch: { hosts, first in
                clock.advance(by: 2)
                await log.recordFetch(hosts, first)
                return [(a, [q2])]
            }
        )
        let sentArgs = await log.sent
        #expect(sentArgs.count == 1 && sentArgs[0] == ("q1", "s1", "Retry it"))
        #expect(await log.fetched.first?.1 == "a")
        #expect(recorded.tone == .sent && recorded.words.contains("Retry it"))
        #expect(recorded.until == tStart.addingTimeInterval(9))  // 6s network + full 3s display window

        await log.reset()
        clock.advance(by: 0.5)
        let entries = await Glance.timeline(loadHosts: { [a] }, box: box, clock: { clock.now }, fetch: { hosts in await log.recordFetch(hosts, nil); return [(a, [q2])] })
        #expect(await log.fetched.isEmpty)  // < 2s fast path reuses cached glance
        #expect(entries.count == 2)
        #expect(entries[0].glance.feedback?.tone == .sent)
        #expect(entries[1].date == recorded.until)
        #expect(entries[1].glance.feedback == nil)
        #expect(entries[1].glance.oldest?.question.id == "q2")

        // Fast path is invalidated if hosts change (unpairing drops cached glance & feedback).
        let unpairedNow = await Glance.timeline(loadHosts: { [] }, box: box, clock: { clock.now }, fetch: { _ in [] })
        #expect(unpairedNow.count == 1)
        #expect(unpairedNow[0].glance.words == "Pair a host")
        #expect(unpairedNow[0].glance.feedback == nil)

        // Expired reply is cleaned up once `now >= until`.
        clock.advance(by: 5)
        let afterExpiry = await Glance.timeline(loadHosts: { [a] }, box: box, clock: { clock.now }, fetch: { _ in [(a, [q2])] })
        #expect(afterExpiry.count == 1 && afterExpiry[0].glance.feedback == nil)
        #expect(box.loadReply() == nil)

        // 2. Passed to Chief.
        let passed = await Glance.answer(
            device: "a", questionID: "q2", seen: "s2", choice: "Retry it",
            box: box, clock: { clock.now },
            passcodeRefusal: { nil },
            loadHosts: { .success([a]) },
            send: { _, _, _, _ in .passed },
            fetch: { _, _ in [(a, [])] }
        )
        #expect(passed.tone == .sent && passed.words.contains("Chief"))

        // 3. Changed: never resends, reloads updated question, says why, and doesn't leak note onto unrelated question.
        let q1New = try question("Sign-in", asked: 10, id: "q1", seen: "s1-new", text: "Failed three times. Run again?", options: opts)
        await log.reset()
        let changed = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            box: box, clock: { clock.now },
            passcodeRefusal: { nil },
            loadHosts: { .success([a]) },
            send: { _, id, seen, choice in await log.record(id, seen, choice); return .changed },
            fetch: { _, _ in [(a, [q1New])] }
        )
        #expect(await log.count == 1)
        #expect(changed.tone == .note && changed.words.contains("changed"))
        let changedEntries = await Glance.timeline(loadHosts: { [a] }, box: box, clock: { clock.now }, fetch: { _ in [(a, [q1New])] })
        #expect(changedEntries[0].glance.oldest?.question.seen == "s1-new")
        #expect(changedEntries[0].glance.feedback?.words.contains("changed") == true)

        // After the 2s fast path, if another question is now oldest, the q1 note doesn't attach to q2.
        clock.advance(by: 3)
        let otherQEntries = await Glance.timeline(loadHosts: { [a] }, box: box, clock: { clock.now }, fetch: { _ in [(a, [q2])] })
        #expect(otherQEntries.count == 1 && otherQEntries[0].glance.oldest?.question.id == "q2")
        #expect(otherQEntries[0].glance.feedback == nil)

        // 4. Closed: never resends, reloads, says why.
        await log.reset()
        let closed = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            box: box, clock: { clock.now },
            passcodeRefusal: { nil },
            loadHosts: { .success([a]) },
            send: { _, id, seen, choice in await log.record(id, seen, choice); return .closed },
            fetch: { _, _ in [(a, [])] }
        )
        #expect(await log.count == 1)
        #expect(closed.tone == .note && closed.words.contains("settled"))

        // 5. Held on Mac & explicit server refusal.
        let held = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Merge it",
            box: box, clock: { clock.now },
            passcodeRefusal: { nil },
            loadHosts: { .success([a]) },
            send: { _, _, _, _ in .held("Merges stay on your Mac.") },
            fetch: { _, _ in [(a, [q1])] }
        )
        #expect(held.tone == .note && held.words == "Merges stay on your Mac.")

        let refused = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Merge it",
            box: box, clock: { clock.now },
            passcodeRefusal: { nil },
            loadHosts: { .success([a]) },
            send: { _, _, _, _ throws(Trouble) in throw .refused("Too many requests.") },
            fetch: { _, _ in [(a, [q1])] }
        )
        #expect(refused.tone == .note && refused.words == "Too many requests.")

        // 6. Unreachable & notRunning: honest uncertain wording, doesn't re-fetch dead host, preserves As of & full 10s note after 10s timeout.
        box.clearReply()
        _ = await Glance.timeline(loadHosts: { [a] }, box: box, clock: { clock.now.addingTimeInterval(-300) }, fetch: { _ in [(a, [q1])] })
        await log.reset()
        let tBeforeTimeout = clock.now
        let unreachable = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            box: box, clock: { clock.now },
            passcodeRefusal: { nil },
            loadHosts: { .success([a]) },
            send: { _, _, _, _ throws(Trouble) in clock.advance(by: 10); throw .unreachable },
            fetch: { hosts, first in await log.recordFetch(hosts, first); return [] }
        )
        #expect(await log.fetched.isEmpty)  // sole unreachable host is not re-fetched
        #expect(unreachable.tone == .note && unreachable.words.contains("may not have arrived"))
        #expect(unreachable.until == tBeforeTimeout.addingTimeInterval(20))  // 10s timeout + full 10s display
        let downEntries = await Glance.timeline(loadHosts: { [a] }, box: box, clock: { clock.now }, fetch: { _ in [(a, nil)] })
        #expect(downEntries.count == 2)
        #expect(downEntries[0].glance.oldest?.reachable == false)
        #expect(downEntries[0].glance.asOf != nil)
        #expect(downEntries[0].glance.feedback?.words.contains("may not have arrived") == true)

        await log.reset()
        let notRunning = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            box: box, clock: { clock.now },
            passcodeRefusal: { nil },
            loadHosts: { .success([a, b]) },
            send: { _, _, _, _ throws(Trouble) in throw .notRunning },
            fetch: { hosts, first in await log.recordFetch(hosts, first); return [(b, [q2])] }
        )
        #expect(await log.fetched.first?.0 == ["b"])  // only other host fetched, never dead host `a`
        #expect(notRunning.tone == .note && notRunning.words.contains("may not have arrived"))

        // 7. Revoked host (.unpaired): removes revoked host from cached known and still fetches remaining hosts.
        await log.reset()
        let revokedWithOther = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            box: box, clock: { clock.now },
            passcodeRefusal: { nil },
            loadHosts: { .success([a, b]) },
            send: { _, _, _, _ throws(Trouble) in throw .unpaired },
            fetch: { hosts, first in await log.recordFetch(hosts, first); return [(b, [q2])] }
        )
        #expect(await log.fetched.first?.0 == ["b"])
        #expect(revokedWithOther.tone == .note && revokedWithOther.words.contains("no longer knows"))
        #expect(box.loadKnown()?["a"] == nil && box.loadKnown()?["b"]?.oldest?.id == "q2")

        await log.reset()
        let revoked = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            box: box, clock: { clock.now },
            passcodeRefusal: { nil },
            loadHosts: { .success([a]) },
            send: { _, _, _, _ throws(Trouble) in throw .unpaired },
            fetch: { hosts, first in await log.recordFetch(hosts, first); return [] }
        )
        #expect(await log.fetched.isEmpty)
        #expect(revoked.tone == .note && revoked.words.contains("no longer knows"))
        #expect(box.loadKnown()?["a"] == nil)
        let revokedEntries = await Glance.timeline(loadHosts: { [a] }, box: box, clock: { clock.now }, fetch: { _ in [(a, nil)] })
        #expect(revokedEntries.count == 2 && revokedEntries[1].glance == Glance.look([], was: [:], at: clock.now).glance)

        // 8. adjustedWas + Glance.add: host A had 2 questions, answers q1, then A drops off while B has q2 -> B's question is shown, not hidden!
        let q1b = try question("Sign-in 2", asked: 30, id: "q1b", seen: "s1b", text: "Second on A?", options: opts)
        box.clearReply()
        _ = await Glance.timeline(loadHosts: { [a, b] }, box: box, clock: { clock.now }, fetch: { _ in [(a, [q1, q1b]), (b, [q2])] })
        _ = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            box: box, clock: { clock.now },
            passcodeRefusal: { nil },
            loadHosts: { .success([a, b]) },
            send: { _, _, _, _ in .recorded },
            fetch: { _, _ in [(a, nil), (b, [q2])] }
        )
        let afterPartial = await Glance.timeline(loadHosts: { [a, b] }, box: box, clock: { clock.now }, fetch: { _ in [(a, nil), (b, [q2])] })
        #expect(afterPartial[1].glance.count == 2)
        #expect(afterPartial[1].glance.oldest?.device == "b")
        #expect(afterPartial[1].glance.oldest?.question.id == "q2")
        #expect(afterPartial[1].glance.oldest?.reachable == true)
        #expect(afterPartial[1].glance.link == AppLink.question(device: "b", id: "q2").url)
        #expect(afterPartial[1].glance.asOf == clock.now)

        // 9. No passcode, missing local device, unavailable vault, corrupt vault: never send.
        await log.reset()
        let noPass = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            box: box, clock: { clock.now },
            passcodeRefusal: { AnswerQuestionIntent.noPasscode },
            loadHosts: { .success([a]) },
            send: { _, id, seen, choice in await log.record(id, seen, choice); return .recorded },
            fetch: { _, _ in [(a, [q1])] }
        )
        #expect(await log.count == 0)
        #expect(noPass.tone == .note && noPass.words == AnswerQuestionIntent.noPasscode)
        let noPassEntries = await Glance.timeline(loadHosts: { [a] }, box: box, clock: { clock.now }, fetch: { _ in [(a, [q1])] })
        #expect(noPassEntries.count == 2 && noPassEntries[0].glance.feedback?.words == AnswerQuestionIntent.noPasscode)

        await log.reset()
        let unpaired = await Glance.answer(
            device: "missing", questionID: "q1", seen: "s1", choice: "Retry it",
            box: box, clock: { clock.now },
            passcodeRefusal: { nil },
            loadHosts: { .success([a]) },
            send: { _, id, seen, choice in await log.record(id, seen, choice); return .recorded },
            fetch: { _, _ in [(a, [q1])] }
        )
        #expect(await log.count == 0 && unpaired.words.contains("no longer paired"))

        let locked = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            box: box, clock: { clock.now },
            passcodeRefusal: { nil },
            loadHosts: { .failure(.unavailable) },
            send: { _, id, seen, choice in await log.record(id, seen, choice); return .recorded },
            fetch: { _, _ in [(a, [q1])] }
        )
        #expect(await log.count == 0 && locked.words.contains("Unlock"))

        let corrupt = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            box: box, clock: { clock.now },
            passcodeRefusal: { nil },
            loadHosts: { .failure(.corrupt) },
            send: { _, id, seen, choice in await log.record(id, seen, choice); return .recorded },
            fetch: { _, _ in [(a, [q1])] }
        )
        #expect(await log.count == 0 && corrupt.words == Vault.LoadError.corrupt.message)
    }

    @Test func timelineFetchDoesNotOverwriteNewerConcurrentAnswer() async throws {
        let dir = URL.temporaryDirectory.appending(path: "widget-race-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let box = Glance.Box.files(known: dir.appending(path: "known.json"), reply: dir.appending(path: "reply.json"))

        let a = try host("a")
        let q1 = try question("Sign-in", asked: 10, id: "q1", seen: "s1")
        let q2 = try question("Export", asked: 20, id: "q2", seen: "s2")
        let clock = ClockBox(Date(timeIntervalSince1970: 1_800_000_000))

        // Seed an expired reply so `timeline` will want to fetch and later clear it.
        _ = await Glance.answer(
            device: "a", questionID: "q0", seen: "s0", choice: "Retry it",
            box: box, clock: { clock.now },
            passcodeRefusal: { nil }, loadHosts: { .success([a]) },
            send: { _, _, _, _ in .recorded }, fetch: { _, _ in [(a, [q1])] }
        )
        clock.advance(by: 10)  // old reply expired

        let gate = SyncGate()
        let staleFetch = Task {
            await Glance.timeline(loadHosts: { [a] }, box: box, clock: { clock.now }, fetch: { _ in
                await gate.arriveAndWait()
                return [(a, [q1])]  // stale pre-answer list
            })
        }
        await gate.waitForArrival()

        // While the stale refresh is suspended, an interactive answer settles q1 and saves q2 + fresh reply.
        let newer = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            box: box, clock: { clock.now },
            passcodeRefusal: { nil }, loadHosts: { .success([a]) },
            send: { _, _, _, _ in .recorded }, fetch: { _, _ in [(a, [q2])] }
        )
        await gate.release()
        let entries = await staleFetch.value

        #expect(entries.count == 2)
        #expect(entries[0].glance.feedback == newer)
        #expect(entries[1].glance.oldest?.question.id == "q2")
        #expect(box.loadKnown()?["a"]?.oldest?.id == "q2")  // not overwritten with stale q1
        #expect(box.loadReply()?.feedback == newer)  // newer reply was not deleted
    }

    @Test func timelineRaceFallbacksAndMidFetchUnpair() async throws {
        let dir = URL.temporaryDirectory.appending(path: "widget-race-fb-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let a = try host("a")
        let q1 = try question("Sign-in", asked: 10, id: "q1", seen: "s1")
        let q2 = try question("Export", asked: 20, id: "q2", seen: "s2")
        let clock = ClockBox(Date(timeIntervalSince1970: 1_800_000_000))

        // 1. Passcode refusal (nothing `heard`) landing mid-fetch on an empty cache still uses and saves fetched results.
        let box1 = Glance.Box.files(known: dir.appending(path: "k1.json"), reply: dir.appending(path: "r1.json"))
        let gate1 = SyncGate()
        let fetch1 = Task {
            await Glance.timeline(loadHosts: { [a] }, box: box1, clock: { clock.now }, fetch: { _ in
                await gate1.arriveAndWait()
                return [(a, [q2])]
            })
        }
        await gate1.waitForArrival()
        _ = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            box: box1, clock: { clock.now },
            passcodeRefusal: { AnswerQuestionIntent.noPasscode }, loadHosts: { .success([a]) },
            send: { _, _, _, _ in .recorded }, fetch: { _, _ in [] }
        )
        await gate1.release()
        let entries1 = await fetch1.value
        #expect(entries1.count == 2)
        #expect(entries1[0].glance.feedback?.words == AnswerQuestionIntent.noPasscode)
        #expect(entries1[0].glance.oldest?.question.id == "q2")
        #expect(box1.loadKnown()?["a"]?.oldest?.id == "q2")

        // 2. Expired reply cleared by another timeline mid-fetch on an empty cache still uses and saves fetched results.
        let box2 = Glance.Box.files(known: dir.appending(path: "k2.json"), reply: dir.appending(path: "r2.json"))
        box2.saveReply(Glance.Reply(id: UUID(), feedback: .init(tone: .sent, words: "old", until: clock.now.addingTimeInterval(-5)), hostDevices: nil, at: clock.now.addingTimeInterval(-10)))
        let gate2 = SyncGate()
        let fetch2 = Task {
            await Glance.timeline(loadHosts: { [a] }, box: box2, clock: { clock.now }, fetch: { _ in
                await gate2.arriveAndWait()
                return [(a, [q2])]
            })
        }
        await gate2.waitForArrival()
        box2.clearReply()
        await gate2.release()
        let entries2 = await fetch2.value
        #expect(entries2.count == 1)
        #expect(entries2[0].glance.oldest?.question.id == "q2")
        #expect(box2.loadKnown()?["a"]?.oldest?.id == "q2")

        // 3. Unpairing host A while a slow timeline fetch is in flight never resurrects host A.
        let box3 = Glance.Box.files(known: dir.appending(path: "k3.json"), reply: dir.appending(path: "r3.json"))
        let hostsLock = NSLock()
        nonisolated(unsafe) var liveHosts: [Host]? = [a]
        let gate3 = SyncGate()
        let fetch3 = Task {
            await Glance.timeline(loadHosts: { hostsLock.withLock { liveHosts } }, box: box3, clock: { clock.now }, fetch: { _ in
                await gate3.arriveAndWait()
                return [(a, [q1])]
            })
        }
        await gate3.waitForArrival()
        hostsLock.withLock { liveHosts = [] }
        await gate3.release()
        let entries3 = await fetch3.value
        #expect(entries3.count == 1)
        #expect(entries3[0].glance.words == "Pair a host")
        #expect(entries3[0].glance.oldest == nil)
        #expect(box3.loadKnown()?.isEmpty == true)

        // 4. Vault becoming unavailable mid-fetch falls back to unread instead of saving.
        let box4 = Glance.Box.files(known: dir.appending(path: "k4.json"), reply: dir.appending(path: "r4.json"))
        box4.saveKnown(Glance.look([(a, [q1])], was: [:], at: clock.now).known)
        hostsLock.withLock { liveHosts = [a] }
        let gate4 = SyncGate()
        let fetch4 = Task {
            await Glance.timeline(loadHosts: { hostsLock.withLock { liveHosts } }, box: box4, clock: { clock.now }, fetch: { _ in
                await gate4.arriveAndWait()
                return [(a, [q2])]
            })
        }
        await gate4.waitForArrival()
        hostsLock.withLock { liveHosts = nil }
        await gate4.release()
        let entries4 = await fetch4.value
        #expect(entries4.count == 1)
        #expect(entries4[0].glance.oldest?.question.id == "q1")
        #expect(entries4[0].glance.oldest?.reachable == false)
        #expect(box4.loadKnown()?["a"]?.oldest?.id == "q1")

        // 5. Interactive answer + pairing change mid-fetch preserves A's newer answer and uses current clock() as As of fallback for newly paired B.
        let b = try host("b")
        let box5 = Glance.Box.files(known: dir.appending(path: "k5.json"), reply: dir.appending(path: "r5.json"))
        hostsLock.withLock { liveHosts = [a] }
        let gate5 = SyncGate()
        let fetch5 = Task {
            await Glance.timeline(loadHosts: { hostsLock.withLock { liveHosts } }, box: box5, clock: { clock.now }, fetch: { _ in
                await gate5.arriveAndWait()
                return [(a, [q1])]
            })
        }
        await gate5.waitForArrival()
        let answer5At = clock.now
        _ = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            box: box5, clock: { clock.now },
            passcodeRefusal: { nil }, loadHosts: { .success([a]) },
            send: { _, _, _, _ in .recorded }, fetch: { _, _ in [(a, [q2])] }
        )
        clock.advance(by: 1)
        let afterPair5At = clock.now
        hostsLock.withLock { liveHosts = [a, b] }
        await gate5.release()
        let entries5 = await fetch5.value
        #expect(entries5.count == 2)
        #expect(entries5[1].glance.oldest?.question.id == "q2")
        #expect(entries5[1].glance.oldest?.reachable == true)
        #expect(entries5[1].glance.silent == ["b"])
        #expect(entries5[1].glance.asOf == afterPair5At && entries5[1].glance.asOf != answer5At)
        #expect(entries5[1].glance.checked == nil)
        #expect(box5.loadKnown()?["a"]?.oldest?.id == "q2")

        // 6. Unreachable answer on A + unpairing B mid-fetch keeps A unreachable with its cached As of time.
        let box6 = Glance.Box.files(known: dir.appending(path: "k6.json"), reply: dir.appending(path: "r6.json"))
        let cachedAt = clock.now.addingTimeInterval(-300)
        box6.saveKnown(Glance.look([(a, [q1]), (b, [])], was: [:], at: cachedAt).known)
        hostsLock.withLock { liveHosts = [a, b] }
        let gate6 = SyncGate()
        let fetch6 = Task {
            await Glance.timeline(loadHosts: { hostsLock.withLock { liveHosts } }, box: box6, clock: { clock.now }, fetch: { _ in
                await gate6.arriveAndWait()
                return [(a, [q1]), (b, [])]
            })
        }
        await gate6.waitForArrival()
        _ = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            box: box6, clock: { clock.now },
            passcodeRefusal: { nil }, loadHosts: { .success([a, b]) },
            send: { _, _, _, _ throws(Trouble) in throw .unreachable },
            fetch: { _, _ in [(b, [])] }
        )
        hostsLock.withLock { liveHosts = [a] }
        await gate6.release()
        let entries6 = await fetch6.value
        #expect(entries6.count == 2)
        #expect(entries6[1].glance.oldest?.question.id == "q1")
        #expect(entries6[1].glance.oldest?.reachable == false)
        #expect(entries6[1].glance.asOf == cachedAt)

        // 7. Skipped saveIfSafe in answer (failed read + offline B) + unpairing B mid-fetch still preserves A's newer q2 from the reply.
        let box7Lock = NSLock()
        nonisolated(unsafe) var storedReply7: Glance.Reply?
        let box7 = Glance.Box(
            loadKnown: { nil },
            saveKnown: { _ in },
            loadReply: { box7Lock.withLock { storedReply7 } },
            saveReply: { r in box7Lock.withLock { storedReply7 = r } },
            clearReply: { box7Lock.withLock { storedReply7 = nil } }
        )
        hostsLock.withLock { liveHosts = [a, b] }
        let gate7 = SyncGate()
        let fetch7 = Task {
            await Glance.timeline(loadHosts: { hostsLock.withLock { liveHosts } }, box: box7, clock: { clock.now }, fetch: { _ in
                await gate7.arriveAndWait()
                return [(a, [q1]), (b, nil)]
            })
        }
        await gate7.waitForArrival()
        let answer7At = clock.now
        _ = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            box: box7, clock: { clock.now },
            passcodeRefusal: { nil }, loadHosts: { .success([a, b]) },
            send: { _, _, _, _ in .recorded },
            fetch: { _, _ in [(a, [q2]), (b, nil)] }
        )
        clock.advance(by: 1)
        hostsLock.withLock { liveHosts = [a] }
        await gate7.release()
        let entries7 = await fetch7.value
        #expect(entries7.count == 2)
        #expect(entries7[1].glance.oldest?.question.id == "q2")
        #expect(entries7[1].glance.oldest?.reachable == true)
        #expect(entries7[1].glance.silent.isEmpty)
        #expect(entries7[1].glance.asOf == nil)
        #expect(entries7[1].glance.checked == answer7At)

        // 8. Nil-hostDevices reply (vault unavailable mid-fetch) still uses and saves fresh fetched results.
        let box8 = Glance.Box.files(known: dir.appending(path: "k8.json"), reply: dir.appending(path: "r8.json"))
        hostsLock.withLock { liveHosts = [a] }
        let gate8 = SyncGate()
        let fetch8 = Task {
            await Glance.timeline(loadHosts: { hostsLock.withLock { liveHosts } }, box: box8, clock: { clock.now }, fetch: { _ in
                await gate8.arriveAndWait()
                return [(a, [q2])]
            })
        }
        await gate8.waitForArrival()
        _ = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            box: box8, clock: { clock.now },
            passcodeRefusal: { nil }, loadHosts: { .failure(.unavailable) },
            send: { _, _, _, _ in .recorded }, fetch: { _, _ in [] }
        )
        await gate8.release()
        let entries8 = await fetch8.value
        #expect(entries8.count == 2)
        #expect(entries8[1].glance.oldest?.question.id == "q2")
        #expect(entries8[1].glance.oldest?.reachable == true)
        #expect(box8.loadKnown()?["a"]?.oldest?.id == "q2")
    }

    @Test func aFailedKeychainReadNeverClobbersWhatWasKnown() async throws {
        let a = try host("a")
        let q1 = try question("Export", asked: 10, id: "q1")
        let q2 = try question("Sign-in", asked: 20, id: "q2")
        let t0 = Date(timeIntervalSince1970: 1_800_000_000)

        let known = Glance.look([(a, [q1])], was: [:], at: t0).known

        // 1. Nothing saved yet is an empty cache; what is saved comes back, and the next save takes its place.
        let prefix = "widget-read-test-\(UUID().uuidString)-"
        defer { Glance.Box.clearKeychain(prefix: prefix) }
        let box = Glance.Box.keychain(prefix: prefix)
        #expect(box.loadKnown() == [:])
        box.saveKnown(known)
        #expect(box.loadKnown() == known)
        let newer = Glance.look([(a, [q2])], was: [:], at: t0 + 60).known
        box.saveKnown(newer)  // over the first
        #expect(box.loadKnown() == newer)

        // 2. Transient Keychain .failed read skips partial saves in both timeline & answer, but saves when all hosts answer.
        let writeLock = NSLock()
        nonisolated(unsafe) var writtenAccounts: [String] = []
        let failingBox = Glance.Box.keychain(
            prefix: prefix,
            read: { _, _ in .failed },
            write: { _, _, acct in writeLock.withLock { writtenAccounts.append(acct) }; return true },
            delete: { _, _ in }
        )
        #expect(failingBox.loadKnown() == nil)
        _ = await Glance.timeline(loadHosts: { [a] }, box: failingBox, clock: { t0 + 120 }, fetch: { _ in [(a, nil)] })
        #expect(writeLock.withLock { writtenAccounts }.isEmpty)

        _ = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            box: failingBox, clock: { t0 + 120 },
            passcodeRefusal: { nil }, loadHosts: { .success([a]) },
            send: { _, _, _, _ throws(Trouble) in throw .unreachable },
            fetch: { _, _ in [] }
        )
        #expect(writeLock.withLock { writtenAccounts } == [prefix + "reply"])  // reply saved, known NOT clobbered

        _ = await Glance.timeline(loadHosts: { [a] }, box: failingBox, clock: { t0 + 125 }, fetch: { _ in [(a, [q2])] })
        #expect(writeLock.withLock { writtenAccounts }.contains(prefix + "known"))  // full refresh safely saves

        // 3. Sequenced read: pre-fetch read succeeds, post-fetch read fails -> offline host does NOT write stale known.
        let seqLock = NSLock()
        nonisolated(unsafe) var knownReads = 0
        nonisolated(unsafe) var seqWrites = 0
        let seqData = try JSONEncoder().encode(known)
        let seqBox = Glance.Box.keychain(
            prefix: prefix,
            read: { _, acct in
                guard acct == prefix + "known" else { return .notFound }
                let n = seqLock.withLock { knownReads += 1; return knownReads }
                return n == 1 ? .data(seqData) : .failed
            },
            write: { _, _, acct in
                if acct == prefix + "known" { seqLock.withLock { seqWrites += 1 } }
                return true
            },
            delete: { _, _ in }
        )
        _ = await Glance.timeline(loadHosts: { [a] }, box: seqBox, clock: { t0 + 130 }, fetch: { _ in [(a, nil)] })
        #expect(seqLock.withLock { seqWrites } == 0)
    }

    @Test func widgetAnswerAndTimelineOverRealHTTPAndKeychain() async throws {
        let prefix = "widget-test-\(UUID().uuidString)-"
        let box = Glance.Box.keychain(prefix: prefix)
        defer { Glance.Box.clearKeychain(prefix: prefix) }

        let answered = NSLock()
        nonisolated(unsafe) var isSettled = false
        nonisolated(unsafe) var dropCalls = 0
        let srv = try LocalHTTP { req in
            if req.method == "POST", req.path == "/v1/questions/q1/answer" {
                answered.withLock { isSettled = true }
                return .json(200, #"{"did":"tick"}"#)
            }
            if req.method == "POST", req.path == "/v1/questions/q-drop-once/answer" {
                let n = answered.withLock { dropCalls += 1; return dropCalls }
                return n == 1 ? .init(status: 0, headers: [], body: Data()) : .json(200, #"{"did":"tick"}"#)
            }
            if req.method == "POST", req.path == "/v1/questions/q-drop-all/answer" {
                return .init(status: 0, headers: [], body: Data())
            }
            if req.method == "POST", req.path == "/v1/questions/a%2Fb/answer" {
                return .json(200, #"{"did":"tick"}"#)
            }
            if req.method == "GET", req.path == "/v1/questions" {
                let done = answered.withLock { isSettled }
                if done { return .json(200, #"{"questions":[]}"#) }
                return .json(200, #"{"questions":[{"id":"q1","seen":"s1","kind":"asked","question":"Run again?","asked":10,"workspace":"w","worktree_id":null,"goal":"Sign-in","step":null,"mr":null,"typed_held":"","options":[{"label":"Retry it","does":"Runs again","held":null}]}]}"#)
            }
            return .json(404, "{}")
        }
        defer { srv.stop() }
        let a = try host("a", url: srv.url, name: "studio")

        // Path-segment safety: `/` in id is percent-encoded; empty, `.`, and `..` are refused locally without hitting the server.
        let encoded = try await API.answer(a, id: "a/b", seen: "s", "Retry it")
        #expect(encoded == .recorded)
        for bad in ["", " ", ".", ".."] {
            await #expect(throws: Trouble.self) {
                _ = try await API.answer(a, id: bad, seen: "s", "Retry it")
            }
        }

        // Widget retry on dropped reply: default (app) surfaces .unreachable once, widget retry recovers cleanly.
        await #expect(throws: Trouble.unreachable) {
            _ = try await API.answer(a, id: "q-drop-all", seen: "s", "Retry it")
        }
        #expect(srv.requests.filter { $0.path == "/v1/questions/q-drop-all/answer" }.count == 1)
        let recovered = try await API.answer(a, id: "q-drop-once", seen: "s", "Retry it", retryLost: true)
        #expect(recovered == .recorded)
        #expect(srv.requests.filter { $0.path == "/v1/questions/q-drop-once/answer" }.count == 2)

        // Full default API.answer + API.questions path over LocalHTTP and shared Keychain Box.
        let fb = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            box: box,
            passcodeRefusal: { nil },
            loadHosts: { .success([a]) }
        )
        #expect(fb.tone == .sent && fb.words.contains("Retry it"))
        let post = try #require(srv.requests.first { $0.method == "POST" && $0.path == "/v1/questions/q1/answer" })
        let body = try JSONDecoder().decode([String: String].self, from: post.body)
        #expect(body == ["seen": "s1", "answer": "Retry it"])

        let entries = await Glance.timeline(loadHosts: { [a] }, box: box)
        #expect(entries.count == 2)
        #expect(entries[0].glance.feedback?.tone == .sent)
        #expect(entries[1].glance.count == 0)
    }

    /// Pictures of each face, for looking at next to the design.
    @Test func pictures() throws {
        let t0 = Date(timeIntervalSince1970: 1_800_000_000)
        let twoOpts = [Question.Option(label: "Retry it", does: "Runs again", held: nil),
                       Question.Option(label: "Leave it", does: "Nothing", held: nil)]
        let threeOpts = twoOpts + [Question.Option(label: "Skip job", does: "Skips", held: nil)]
        let heldOpts = [Question.Option(label: "Merge it", does: "Merges PR", held: "Merges stay on your Mac.")]
        let qPick = try question("Faster sign-in", asked: 10, id: "q1", text: "The nightly job failed twice. Run it again?",
                                 options: twoOpts, suggest: .init(choice: "Retry it", agree: 4, count: 5))
        let qMore = try question("Faster sign-in", asked: 10, id: "q2", text: "How should Chief finish the release?", options: threeOpts)
        let qHeld = try question("Search index", asked: 10, id: "q3", text: "Merge the search index rewrite?", options: heldOpts, typedHeld: "Merges stay on your Mac.")

        let states: [String: Glance] = [
            "asks": Glance(count: 2, about: "Faster sign-in", oldest: .init(device: "a", hostName: "studio", question: qPick, reachable: true)),
            "clear": Glance(count: 0, checked: t0),
            "lost": Glance(count: 0, asOf: t0, silent: ["studio"]),
            "old": Glance(count: 2, about: "Faster sign-in", asOf: t0, silent: ["studio"], oldest: .init(device: "a", hostName: "studio", question: qPick, reachable: false)),
            "long": Glance(count: 2, about: "Move every customer's saved reports to the new export service without losing their schedules", asOf: t0, silent: ["studio"]),
            "down": Glance(),
            "unpaired": Glance(paired: false),
        ]
        let sizes: [(String, WidgetFamily, CGSize)] = [
            ("small", .systemSmall, .init(width: 170, height: 170)),
            ("medium", .systemMedium, .init(width: 360, height: 169)),
            ("lock", .accessoryRectangular, .init(width: 172, height: 76)),
            ("circle", .accessoryCircular, .init(width: 76, height: 76)),
        ]
        for (state, glance) in states {
            for (size, family, box) in sizes {
                for look in [ColorScheme.light, .dark] {
                    let pad: CGFloat = (family == .systemSmall || family == .systemMedium) ? 16 : 0
                    let face = Face(glance: glance, family: family).padding(pad).frame(width: box.width, height: box.height)
                    let r = ImageRenderer(content: face.background(Color.canvas).environment(\.colorScheme, look))
                    r.scale = 3
                    let png = try #require(r.uiImage?.pngData())
                    Attachment.record(png, named: "shot-widget-\(size)-\(state)-\(look == .dark ? "dark" : "light").png")
                }
            }
        }
        // Extra medium-only states: >2 options, all held, sent confirmation, changed note.
        let mediumOnly: [String: Glance] = [
            "more": Glance(count: 1, about: "Faster sign-in", oldest: .init(device: "a", hostName: "studio", question: qMore, reachable: true)),
            "held": Glance(count: 1, about: "Search index", oldest: .init(device: "a", hostName: "studio", question: qHeld, reachable: true)),
            "sent": Glance(count: 1, about: "Export", feedback: .init(tone: .sent, words: "Sent “Retry it”", until: t0 + 3)),
            "changed": Glance(count: 1, about: "Faster sign-in", oldest: .init(device: "a", hostName: "studio", question: qPick, reachable: true),
                              feedback: .init(tone: .note, words: "The question changed, so your answer wasn't sent.", until: t0 + 10)),
        ]
        for (state, glance) in mediumOnly {
            for look in [ColorScheme.light, .dark] {
                let face = Face(glance: glance, family: .systemMedium).padding(16).frame(width: 360, height: 169)
                let r = ImageRenderer(content: face.background(Color.canvas).environment(\.colorScheme, look))
                r.scale = 3
                let png = try #require(r.uiImage?.pngData())
                Attachment.record(png, named: "shot-widget-medium-\(state)-\(look == .dark ? "dark" : "light").png")
            }
        }
    }

    /// Every text size, on the smallest iPhone's medium widget: words that need more room than there is are cut off at the top and the bottom.
    @Test func mediumWidgetFitsAtEveryTextSize() throws {
        let opts = ["Keep the rows it could read and list the others", "Throw it away and start again", "Ask me later"].map { Question.Option(label: $0, does: "", held: nil) }
        let words = "The import finished with 14 rows it couldn't read. Keep the rows it did read, or throw the import away and start again?"
        let long = try question("Last year's orders, imported from the old shop", asked: 10, id: "q", text: words, options: opts, suggest: .init(choice: opts[0].label, agree: 4, count: 5))
        let held = try question("Search index", asked: 10, id: "h", text: words, options: [.init(label: "Merge it", does: "", held: "Merging stays on your Mac, where you can read the whole change first.")])
        let note = Glance.Feedback(tone: .note, words: "That question was already settled, so your answer wasn't sent.", until: .distantFuture)
        func pick(_ q: Question, _ reachable: Bool = true) -> Glance.Pick { .init(device: "a", hostName: "studio", question: q, reachable: reachable) }
        let states: [String: Glance] = [
            "asks": Glance(count: 12, oldest: pick(long)),
            "note": Glance(count: 12, oldest: pick(long), feedback: note),
            "held": Glance(count: 1, oldest: pick(held)),
            "away": Glance(count: 12, asOf: Date(timeIntervalSince1970: 1_800_000_000), oldest: pick(long, false)),
            "sent": Glance(count: 1, feedback: .init(tone: .sent, words: "Sent “\(opts[0].label)”", until: .distantFuture)),
            "settled": Glance(count: 0, feedback: note),
            "settled-away": Glance(count: 0, asOf: Date(timeIntervalSince1970: 1_800_000_000), silent: ["studio"], feedback: note),
            "unpaired": Glance(paired: false, feedback: note),
            "down": Glance(feedback: note),
            "about": Glance(count: 2, about: "Last year's orders, imported from the old shop"),
        ]
        let room = CGSize(width: 329 - 32, height: 155 - 32)
        for (state, glance) in states {
            for size in DynamicTypeSize.allCases {
                let face = Face(glance: glance, family: .systemMedium).environment(\.dynamicTypeSize, size)
                let needs = UIHostingController(rootView: face).sizeThatFits(in: room)
                // a point more is only rounding to whole pixels
                #expect(needs.height <= room.height + 1 && needs.width <= room.width + 1, "\(state) at \(size) needs \(needs)")
                guard [.large, .xxxLarge, .accessibility5].contains(size) else { continue }
                for look in [ColorScheme.light, .dark] {
                    let r = ImageRenderer(content: face.frame(width: room.width, height: room.height).padding(16).background(Color.canvas).environment(\.colorScheme, look))
                    r.scale = 3
                    Attachment.record(try #require(r.uiImage?.pngData()), named: "shot-widget-fit-\(state)-\(size)-\(look == .dark ? "dark" : "light").png")
                }
            }
        }
    }

    @Test func aPushSaysWhichHostAndQuestion() throws {
        let q = try question("Sign-in", asked: 5)
        let about = Alerts.About(["host": "a", "question": "Sign-in", "ask": String(decoding: try JSONEncoder().encode(q), as: UTF8.self)])
        #expect((about.device, about.id, about.question) == ("a", "Sign-in", q))
        #expect(Alerts.About(["aps": 1, "ask": "{"]).question == nil)
        #expect(!about.chief)
        let chief = Alerts.About(["host": "a", "chief": "chief:d:1"])
        #expect((chief.device, chief.id, chief.chief) == ("a", "chief:d:1", true))
    }

    /// Looking at one host's Chief takes down what that one waits for, and no other's.
    @Test func chiefsNotificationGoesOnlyWhenItsOwnChiefIsOnScreen() throws {
        let a = Alerts.About(["host": "a", "chief": "chief:1"]), q = Alerts.About(["host": "a", "question": "q"])
        func gone(_ n: Alerts.About, closed: Set<String> = [], paired: Set<String> = ["a", "b"], at: String? = nil) throws -> Bool {
            try Alerts.left(n, open: ["a": closed.contains("q") ? [] : [question("q", asked: 5)], "b": []], closed: ["a": closed], paired: paired, chief: at).isEmpty
        }
        #expect(try gone(a, at: "a") && gone(a, closed: ["chief:1"]) && gone(a, paired: ["b"]))
        #expect(try !gone(a) && !gone(a, at: "b"))
        #expect(try !gone(q, at: "a") && gone(q, closed: ["q"]))
    }

    /// Before the first unlock the Keychain can't be read. That isn't having no hosts: what was known stands, with its date.
    @Test func aLockedKeychainForgetsNothing() async throws {
        let dir = URL.temporaryDirectory.appending(path: "widget-locked-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let file = dir.appending(path: "known.json")
        let box = Glance.Box.files(known: file, reply: dir.appending(path: "reply.json"))
        let t0 = Date(timeIntervalSince1970: 1_000_000)
        try JSONEncoder().encode(Glance.look([(try host("a"), [try question("Export", asked: 10)])], was: [:], at: t0).known).write(to: file)
        let entries = await Glance.timeline(loadHosts: { nil }, box: box)
        let locked = try #require(entries.first?.glance)
        #expect((locked.words, locked.about, locked.asOf) == ("1 answer needed", "Export", t0))
        #expect(locked.detail?.hasPrefix("As of ") == true && locked.detail?.contains("waiting") == false)
        #expect(locked.oldest?.reachable == false)
    }

    /// The < 2s post-answer timeline fast path keeps the same checked/silent details as `Glance.look`.
    @Test func timelineFastPathPreservesQuietAndSilentDetails() async throws {
        let dir = URL.temporaryDirectory.appending(path: "widget-fastpath-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let box = Glance.Box.files(known: dir.appending(path: "known.json"), reply: dir.appending(path: "reply.json"))
        let (a, b) = (try host("a"), try host("b"))
        let opts = [Question.Option(label: "Retry it", does: "Runs again", held: nil)]
        let q2 = try question("Export", asked: 20, id: "q2", seen: "s2", text: "Ship it?", options: opts)
        let t0 = Date(timeIntervalSince1970: 1_800_000_000)

        // 1. Quiet after answering: preserves "Checked at ..."
        _ = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            box: box, clock: { t0 }, passcodeRefusal: { nil },
            loadHosts: { .success([a, b]) },
            send: { _, _, _, _ in .recorded },
            fetch: { _, _ in [(a, []), (b, [])] }
        )
        let quiet = await Glance.timeline(loadHosts: { [a, b] }, box: box, clock: { t0 + 0.5 }, fetch: { _ in Issue.record("expected fast path"); return [] })
        #expect(quiet.count == 2)
        #expect(quiet[1].glance.words == "Nothing needs you" && quiet[1].glance.icon == "check")
        #expect(quiet[1].glance.detail?.hasPrefix("Checked at ") == true)

        // 2. Silent host with count == 0: preserves "Can't promise quiet" and "No answer from b"
        _ = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            box: box, clock: { t0 + 10 }, passcodeRefusal: { nil },
            loadHosts: { .success([a, b]) },
            send: { _, _, _, _ in .recorded },
            fetch: { _, _ in [(a, []), (b, nil)] }
        )
        let unsure = await Glance.timeline(loadHosts: { [a, b] }, box: box, clock: { t0 + 10.5 }, fetch: { _ in Issue.record("expected fast path"); return [] })
        #expect(unsure.count == 2)
        #expect(unsure[0].glance.unsure == true)
        #expect((unsure[1].glance.words, unsure[1].glance.detail, unsure[1].glance.icon) == ("Can't promise quiet", "No answer from b", "alert"))

        // 3. Silent host with an open question remaining: preserves "As of .... Export is waiting"
        _ = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            box: box, clock: { t0 + 20 }, passcodeRefusal: { nil },
            loadHosts: { .success([a, b]) },
            send: { _, _, _, _ in .recorded },
            fetch: { _, _ in [(a, [q2]), (b, nil)] }
        )
        let mixed = await Glance.timeline(loadHosts: { [a, b] }, box: box, clock: { t0 + 20.5 }, fetch: { _ in Issue.record("expected fast path"); return [] })
        #expect(mixed.count == 2)
        #expect(mixed[1].glance.words == "1 answer needed" && mixed[1].glance.icon == "needs-fill")
        #expect(mixed[1].glance.detail?.hasPrefix("As of ") == true && mixed[1].glance.detail?.hasSuffix(". Export is waiting") == true)
    }

    // ---- Runway widget (#1200)

    private func track(
        _ id: String,
        title: String,
        kind: RunwayPage.Kind = .track,
        stage: String = "Check",
        pos: Double = 0.5,
        say: String = "Waiting on checks",
        workspace: String = "ws1",
        pr: Int? = nil,
        at: Double = 1_799_999_640,
        askedAt: Double = 0,
        moves: [RunwayPage.Move] = [],
        back: Bool = false
    ) -> RunwayPage.Track {
        RunwayPage.Track(
            id: id, workspace: workspace, pr: pr, ref: pr.map { "#\($0)" } ?? "",
            title: title, kind: kind, say: say, waiting: false, stage: stage,
            pos: pos, back: back, at: at, since: at - 3600, asked_at: askedAt, moves: moves
        )
    }

    @Test func spaceLinksAndLastLookedRoundTrip() throws {
        let link = AppLink.space(device: "dev-1", id: "0123456789abcdef")
        #expect(AppLink(link.url) == link)
        #expect(AppLink(try #require(URL(string: "greenlight://space?host=dev-1"))) == nil)
        #expect(AppLink(try #require(URL(string: "greenlight://space?host=dev-1&id=..%2F..%2Fv1%2Fhost"))) == nil)
        #expect(AppLink(try #require(URL(string: "greenlight://space?host=dev-1&id=a%2Fb"))) == nil)
        #expect(AppLink(try #require(URL(string: "greenlight://space?host=dev-1&id=."))) == nil)
        #expect(AppLink(try #require(URL(string: "greenlight://space?host=dev-1&id=ws%201"))) == nil)

        let badRow = RunwayGlance.Row(
            id: "r #1", device: "a", workspace: "../evil", pr: 1, title: "Bad", kind: .track,
            stage: "Build", pos: 0.1, was: 0.1, back: false, status: "Building", at: 0, since: 0
        )
        #expect(badRow.link == AppLink.loft.url)

        let a = try host("a")
        let store = Store(vault: StubVault(.success([a])), known: Known(name: "test-\(UUID().uuidString)"))
        defer { store.known.forgetAll() }
        #expect(store.open(.space(device: "a", id: "ws-123")) == nil)
        #expect(store.route == .space(Place(host: a.id, id: "ws-123")))
        #expect(store.open(.space(device: "a", id: "../evil")) == nil)
        #expect(store.route == .loft)
        #expect(store.open(.space(device: "unknown", id: "ws-123")) == nil)
        #expect(store.route == .loft)

        let mark = LastLooked(account: "test-last-looked-\(UUID().uuidString)")
        defer { mark.clear() }
        #expect(mark.load() == nil)
        let t0 = Date(timeIntervalSince1970: 1_800_000_000)
        let t1 = t0.addingTimeInterval(300)
        #expect(mark.record(at: t0))
        #expect(mark.load() == t0)
        #expect(mark.record(at: t1))  // exercises SecItemUpdate
        #expect(mark.load() == t1)
        #expect(mark.since(now: t1 + 120) == t1)

        #expect(LastLooked.shouldRecord(wasActive: true, nowActive: false, locked: false))
        #expect(!LastLooked.shouldRecord(wasActive: true, nowActive: false, locked: true))
        #expect(!LastLooked.shouldRecord(wasActive: false, nowActive: false, locked: false))
        #expect(!LastLooked.shouldRecord(wasActive: false, nowActive: true, locked: false))
        #expect(LastLooked.shouldRecordOnUnlock(wasLocked: true, nowLocked: false, existing: nil))
        #expect(!LastLooked.shouldRecordOnUnlock(wasLocked: true, nowLocked: false, existing: t0))
        #expect(!LastLooked.shouldRecordOnUnlock(wasLocked: false, nowLocked: true, existing: nil))

        // Lazy @autoclosure skips Keychain lookup on lock transitions (evaluate outside #expect so Swift Testing doesn't eagerly capture arguments).
        var reads = 0
        func readExisting() -> Date? { reads += 1; return nil }
        let onLock = LastLooked.shouldRecordOnUnlock(wasLocked: false, nowLocked: true, existing: readExisting())
        #expect(!onLock)
        #expect(reads == 0)
        let onUnlock = LastLooked.shouldRecordOnUnlock(wasLocked: true, nowLocked: false, existing: readExisting())
        #expect(onUnlock)
        #expect(reads == 1)
    }

    @Test func runwayWireDecodeAndLiveAPI() async throws {
        let payload = """
        {
          "stages": ["Build", "Review", "Check", "Try it out", "Merge"],
          "tracks": [
            {
              "id": "acme/shop #7",
              "workspace": "0123456789abcdef",
              "pr": 7,
              "ref": "#7",
              "title": "Wire decode",
              "kind": "future_unknown_kind",
              "say": "Waiting on checks",
              "waiting": false,
              "stage": "Check",
              "pos": 0.5,
              "back": false,
              "at": 1799999640,
              "since": 1799996000,
              "asked_at": 0,
              "moves": [{"at": 1799999000, "from": null, "to": 0.5}]
            },
            {
              "id": "acme/shop feat-x",
              "workspace": "fedcba9876543210",
              "pr": null,
              "ref": "",
              "title": "No PR yet",
              "kind": "parked",
              "say": "Parked",
              "waiting": false,
              "stage": "Build",
              "pos": 0.1,
              "back": false,
              "at": 1799999600,
              "since": 1799996000,
              "asked_at": 0,
              "moves": []
            }
          ],
          "merged": [
            {
              "id": "acme/shop #4",
              "pr": 4,
              "ref": "#4",
              "title": "Merged PR",
              "at": 1799999700,
              "checked": 7,
              "part": 0,
              "of": 7,
              "summary": "All checked"
            }
          ]
        }
        """
        let decoded = try JSONDecoder().decode(RunwayPage.self, from: Data(payload.utf8))
        #expect(decoded.stages == RunwayGlance.defaultStages)
        #expect(decoded.tracks.count == 2)
        #expect(decoded.tracks[0].kind == .track)
        #expect(decoded.tracks[0].moves.first?.from == nil && decoded.tracks[0].moves.first?.to == 0.5)
        #expect(decoded.tracks[1].pr == nil && decoded.tracks[1].kind == .parked)
        #expect(decoded.merged.first?.fullyChecked == true)

        let srv = try LocalHTTP(runway: { _ in .json(200, payload) }) { req in
            if req.path == "/v1/questions" { return .json(200, #"{"questions":[]}"#) }
            return .json(404, "{}")
        }
        defer { srv.stop() }
        let partialSrv = try LocalHTTP(runway: { _ in .json(200, payload) }) { _ in .json(500, "{}") }
        defer { partialSrv.stop() }

        let h1 = Host(url: srv.url, name: "mac", token: "tok", device: "dev1")
        let h2 = Host(url: partialSrv.url, name: "mini", token: "tok", device: "dev2")
        let direct = try await API.runway(h1, etag: nil)
        #expect(direct?.0.tracks.count == 2)

        let batch = await API.runways([h1, h2])
        let r1 = try #require(batch.first { $0.host.device == "dev1" })
        let r2 = try #require(batch.first { $0.host.device == "dev2" })
        #expect(r1.runway?.tracks.count == 2 && r1.questions?.isEmpty == true)
        #expect(r2.runway?.tracks.count == 2 && r2.questions == nil)

        // Live RunwayGlance.ask fetch + atomic cache write + unread reload + mergeKnown preserving newer entries.
        let file = URL.temporaryDirectory.appending(path: "runway-ask-\(UUID().uuidString).json")
        defer { try? FileManager.default.removeItem(at: file) }
        let now = Date(timeIntervalSince1970: 1_800_000_000)
        let since = now.addingTimeInterval(-3600)
        let live = await RunwayGlance.ask([h1], file: file, since: since, now: now) { hosts in
            await API.runways(hosts)
        }
        #expect(live.rows.count == 2 && live.questionCount == 0)
        let cached = await RunwayGlance.ask(nil, file: file, since: since, now: now + 60)
        #expect(cached.rows.count == 2 && cached.asOf == now)

        // Concurrent refresh during ask: newer on-disk entry survives, unpaired device is pruned, and missing-from-fresh active device is kept.
        let hOther = Host(url: srv.url, name: "other", token: "tok", device: "dev3")
        _ = await RunwayGlance.ask([h1, hOther], file: file, since: since, now: now) { _ in
            let concurrent: [String: RunwayGlance.Known] = [
                "dev1": .init(page: decoded, runwayAt: now + 30, questions: 3, questionsAt: now + 30),
                "dev3": .init(page: decoded, runwayAt: now + 20, questions: 1, questionsAt: now + 20),
                "unpaired": .init(page: decoded, runwayAt: now + 40, questions: 9, questionsAt: now + 40),
            ]
            try? JSONEncoder().encode(concurrent).write(to: file, options: [.atomic])
            return [(h1, decoded, []), (hOther, nil, nil)]
        }
        let persisted = try JSONDecoder().decode([String: RunwayGlance.Known].self, from: Data(contentsOf: file))
        #expect(persisted["dev1"]?.questions == 3 && persisted["dev1"]?.questionsAt == now + 30)
        #expect(persisted["dev3"]?.questions == 1 && persisted["dev3"]?.runwayAt == now + 20)
        #expect(persisted["unpaired"] == nil)

        // Direct mergeKnown keeps newer fresh over older on-disk and merges runwayAt/questionsAt independently.
        let olderDisk: [String: RunwayGlance.Known] = [
            "dev1": .init(page: decoded, runwayAt: now, questions: 1, questionsAt: now)
        ]
        let newerFresh: [String: RunwayGlance.Known] = [
            "dev1": .init(page: decoded, runwayAt: now + 60, questions: 4, questionsAt: now + 60)
        ]
        let keepFresh = RunwayGlance.mergeKnown(olderDisk, newerFresh, activeDevices: ["dev1"])
        #expect(keepFresh["dev1"]?.questions == 4 && keepFresh["dev1"]?.questionsAt == now + 60 && keepFresh["dev1"]?.runwayAt == now + 60)

        let splitDisk: [String: RunwayGlance.Known] = [
            "dev1": .init(page: decoded, runwayAt: now + 90, questions: 1, questionsAt: now + 10)
        ]
        let splitFresh: [String: RunwayGlance.Known] = [
            "dev1": .init(page: RunwayPage(stages: RunwayGlance.defaultStages, tracks: [], merged: []), runwayAt: now + 30, questions: 5, questionsAt: now + 80)
        ]
        let splitMerged = RunwayGlance.mergeKnown(splitDisk, splitFresh, activeDevices: ["dev1"])
        #expect(splitMerged["dev1"]?.page?.tracks.count == 2 && splitMerged["dev1"]?.runwayAt == now + 90)
        #expect(splitMerged["dev1"]?.questions == 5 && splitMerged["dev1"]?.questionsAt == now + 80)
    }

    @Test func runwayPartialFailuresStaleParkedAndDedup() throws {
        let (a, b) = (try host("a"), try host("b"))
        let now = Date(timeIntervalSince1970: 1_800_000_000)
        let since = now.addingTimeInterval(-3600)
        let sinceSecs = since.timeIntervalSince1970

        let calmTrack = track("r #1", title: "Calm", kind: .track, stage: "Check", pos: 0.5, pr: 1, at: sinceSecs + 60)
        let calmPage = RunwayPage(stages: RunwayGlance.defaultStages, tracks: [calmTrack], merged: [])
        let q = try question("Needs answer", asked: Int(sinceSecs) + 60)

        // 1. First fetch: runway succeeds, questions fails -> never falsely calm ("Nothing needs you").
        let partialNoCache = RunwayGlance.look([(a, calmPage, nil)], was: [:], since: since, at: now)
        #expect(partialNoCache.glance.questionCount == nil)
        #expect(partialNoCache.glance.asOf == now)
        #expect(partialNoCache.glance.attention == .unreachable)
        #expect(partialNoCache.glance.heading == "Can't reach your host")

        // 2. First fetch reverse: runway fails, questions succeeds -> fresh questions preserved.
        let reversePartial = RunwayGlance.look([(a, nil, [q])], was: [:], since: since, at: now)
        #expect(reversePartial.glance.questionCount == 1)
        #expect(reversePartial.glance.asOf == now)
        #expect(reversePartial.glance.heading == "One answer needed")
        #expect(reversePartial.glance.lockLines.bottom.hasPrefix("As of "))

        // 3. Repeated question failures preserve the original questionsAt timestamp.
        let base = RunwayGlance.look([(a, calmPage, [q])], was: [:], since: since, at: now)
        let fail1 = RunwayGlance.look([(a, calmPage, nil)], was: base.known, since: since, at: now + 900)
        #expect(fail1.glance.asOf == now)
        #expect(fail1.known["a"]?.questionsAt == now && fail1.known["a"]?.runwayAt == now + 900)
        let fail2 = RunwayGlance.look([(a, calmPage, nil)], was: fail1.known, since: since, at: now + 1800)
        #expect(fail2.glance.asOf == now)
        #expect(fail2.glance.lockLines.top == "1 answer needed")
        #expect(fail2.glance.lockLines.bottom.hasPrefix("As of "))

        // 4. Stale calm host is never calm on Home Screen or Lock Screen.
        let okCalm = RunwayGlance.look([(a, calmPage, [])], was: [:], since: since, at: now)
        let staleCalm = RunwayGlance.look([(a, nil, nil)], was: okCalm.known, since: since, at: now + 600).glance
        #expect(staleCalm.attention == .stale)
        #expect(staleCalm.heading == "Can't reach your host")
        #expect(staleCalm.subline?.hasPrefix("As of ") == true)
        #expect(staleCalm.lockLines.top == "Can't reach host")
        #expect(staleCalm.lockLines.bottom.hasPrefix("As of "))
        #expect(staleCalm.lockLines.marker == .alert)

        // 5. Parked change needs attention (DESIGN.md §10.19a), yet active .track on another host still beats .parked in dedup.
        let parkedTrack = track("r #2", title: "Parked work", kind: .parked, stage: "Build", pos: 0.1, say: "Parked", pr: 2)
        let parkedGlance = RunwayGlance.look([(a, RunwayPage(stages: RunwayGlance.defaultStages, tracks: [parkedTrack, calmTrack], merged: []), [])], was: [:], since: since, at: now).glance
        #expect(parkedGlance.heading == "One change needs you")
        #expect(parkedGlance.subline == "Chief has the other change.")
        #expect(parkedGlance.lockLines == ("1 needs you", "2 on the way", .diamond))
        #expect(parkedGlance.pickedRows(limit: 1).map(\.id) == ["r #2"])

        let activeCopy = track("r #2", title: "Parked work", kind: .track, stage: "Check", pos: 0.5, say: "Waiting on checks", pr: 2)
        let unparkedDedup = RunwayGlance.look(
            [(a, RunwayPage(stages: RunwayGlance.defaultStages, tracks: [parkedTrack], merged: []), []),
             (b, RunwayPage(stages: RunwayGlance.defaultStages, tracks: [activeCopy], merged: []), [])],
            was: [:], since: since, at: now
        ).glance
        #expect(unparkedDedup.rows.first?.kind == .track && unparkedDedup.heading == "Nothing needs you")

        // 6. Move + off coexistence shares one priority across heading, header attention, and Lock Screen.
        let moveTrack = track("r #3", title: "Ready PR", kind: .move, stage: "Merge", pos: 0.9, say: "Your move", pr: 3)
        let offTrack = track("r #4", title: "Broken PR", kind: .off, stage: "Check", pos: 0.5, say: "Agent stopped", pr: 4)
        let bothGlance = RunwayGlance.look([(a, RunwayPage(stages: RunwayGlance.defaultStages, tracks: [moveTrack, offTrack], merged: []), [])], was: [:], since: since, at: now).glance
        #expect(bothGlance.attention == .move(1))
        #expect(bothGlance.heading == "One change ready for you")
        #expect(bothGlance.lockLines == ("1 ready for you", "2 on the way", .diamond))

        // 7. Merged PR on host A drops stale track on host B (even if track.at > merged.at due to clock skew);
        // non-PR tracks with newer timestamps are kept; merged dedup keeps richest proof AND latest merge timestamp.
        let staleTrackOnB = track("acme/shop #9", title: "Already merged", kind: .needs, stage: "Merge", pos: 0.9, pr: 9, at: sinceSecs + 600)
        let richOldMerge = RunwayPage.Merged(id: "acme/shop #9", pr: 9, ref: "#9", title: "Already merged", at: 0, checked: 7, part: 0, of: 7, summary: "All checked")
        let datedNewMerge = RunwayPage.Merged(id: "acme/shop #9", pr: 9, ref: "#9", title: "Already merged", at: sinceSecs + 500, checked: 5, part: 2, of: 7, summary: "Part")
        let branchTrack = track("acme/shop feat", title: "Branch work", kind: .track, stage: "Build", pos: 0.1, pr: nil, at: sinceSecs + 600)
        let olderBranchMerge = RunwayPage.Merged(id: "acme/shop feat", pr: nil, ref: "", title: "Old feat", at: sinceSecs + 200, checked: 7, part: 0, of: 7, summary: "All checked")
        let mergeDedup = RunwayGlance.look(
            [(a, RunwayPage(stages: RunwayGlance.defaultStages, tracks: [], merged: [richOldMerge, olderBranchMerge]), []),
             (b, RunwayPage(stages: RunwayGlance.defaultStages, tracks: [staleTrackOnB, branchTrack], merged: [datedNewMerge]), [])],
            was: [:], since: since, at: now
        ).glance
        #expect(mergeDedup.rows.map(\.id) == ["acme/shop feat"])
        #expect(mergeDedup.mergedSince == 2 && mergeDedup.fullyCheckedSince == 2)

        // 7b. unread() sets asOf = nil for empty cache and falls back to `at` for undated legacy cache entries so they never appear calm.
        let emptyUnread = RunwayGlance.unread(was: [:], since: since, at: now)
        #expect(emptyUnread.asOf == nil && emptyUnread.attention == .unreachable)
        let undatedKnown: [String: RunwayGlance.Known] = [
            "a": .init(page: calmPage, runwayAt: nil, questions: 0, questionsAt: nil)
        ]
        let undatedUnread = RunwayGlance.unread(was: undatedKnown, since: since, at: now)
        #expect(undatedUnread.asOf == now && undatedUnread.attention == .stale)

        // 8. shortClock keeps overnight (< 24h across midnight) time-only and omits year when older, independent of host TZ/locale.
        let cal = Calendar.current
        let late = try #require(cal.date(from: DateComponents(year: 2026, month: 12, day: 28, hour: 23, minute: 30)))
        let morning = try #require(cal.date(from: DateComponents(year: 2026, month: 12, day: 29, hour: 7, minute: 0)))
        let twoDaysLater = try #require(cal.date(from: DateComponents(year: 2026, month: 12, day: 30, hour: 12, minute: 0)))
        let overnight = RunwayGlance.shortClock(late, relativeTo: morning)
        #expect(overnight == late.formatted(date: .omitted, time: .shortened))
        let older = RunwayGlance.shortClock(late, relativeTo: twoDaysLater)
        #expect(older == late.formatted(.dateTime.month(.abbreviated).day().hour().minute()))
        #expect(!older.contains("2026"))

        // 9. VoiceOver privacy redaction omits change title on locked screens.
        let row = try #require(parkedGlance.rows.first { $0.id == "r #2" })
        #expect(RunwayFace.rowLabel(row, redacted: false).contains("Parked work"))
        #expect(!RunwayFace.rowLabel(row, redacted: true).contains("Parked work"))
        #expect(RunwayFace.rowLabel(row, redacted: true).contains("Build"))
    }

    @Test func runwayRowSelectionOrderAndHeadings() throws {
        let a = try host("a")
        let now = Date(timeIntervalSince1970: 1_800_000_000)
        let since = now.addingTimeInterval(-3600)
        let tracks = [
            track("r #1", title: "Build needs", kind: .needs, stage: "Build", pos: 0.1, say: "Waiting on your answer", workspace: "w1", pr: 1, askedAt: now.timeIntervalSince1970 - 360),
            track("r #2", title: "Review calm", kind: .track, stage: "Review", pos: 0.3, say: "Waiting on review", workspace: "w2", pr: 2),
            track("r #3", title: "Check calm", kind: .track, stage: "Check", pos: 0.5, say: "Waiting on checks", workspace: "w3", pr: 3),
            track("r #4", title: "Try off", kind: .off, stage: "Try it out", pos: 0.7, say: "Agent stopped", workspace: "w4", pr: 4),
            track("r #5", title: "Merge soon", kind: .track, stage: "Merge", pos: 0.9, say: "Ready to merge", workspace: "w5", pr: 5),
        ]
        let merged = [
            RunwayPage.Merged(id: "r #10", pr: 10, ref: "#10", title: "Old merge", at: since.timeIntervalSince1970 - 60, checked: 7, part: 0, of: 7, summary: "All checked"),
            RunwayPage.Merged(id: "r #11", pr: 11, ref: "#11", title: "Checked merge", at: since.timeIntervalSince1970 + 60, checked: 7, part: 0, of: 7, summary: "All checked"),
            RunwayPage.Merged(id: "r #12", pr: 12, ref: "#12", title: "Part merge", at: since.timeIntervalSince1970 + 120, checked: 5, part: 2, of: 7, summary: "2 partly checked"),
        ]
        let page = RunwayPage(stages: RunwayGlance.defaultStages, tracks: tracks, merged: merged)
        let q = try question("Build needs", asked: Int(now.timeIntervalSince1970) - 360)

        let res = RunwayGlance.look([(a, page, [q])], was: [:], since: since, at: now).glance
        #expect(res.heading == "One answer needed")
        #expect(res.subline == "Chief has the other 3 changes.")
        #expect(res.mergedSince == 2)
        #expect(res.fullyCheckedSince == 1)
        #expect(res.lockLines == ("1 answer needed", "5 on the way", .diamond))

        // Medium picks 3: urgent first (needs #1, off #4) then closest to merging (#5), ordered earliest stage first!
        let medium = res.pickedRows(limit: 3)
        #expect(medium.map(\.id) == ["r #1", "r #4", "r #5"])
        #expect(medium[0].link == AppLink.space(device: "a", id: "w1").url)

        // Large keeps all 5 in earliest-stage-first order, with status durations.
        let large = res.pickedRows(limit: 5)
        #expect(large.map(\.id) == ["r #1", "r #2", "r #3", "r #4", "r #5"])
        #expect(large[0].status == "Waiting on your answer, 6m")
        #expect(large[2].status == "Waiting on checks, 6m")

        // Calm heading & Lock Screen when no questions and no urgent tracks.
        let calmPage = RunwayPage(stages: RunwayGlance.defaultStages, tracks: [tracks[1], tracks[2], tracks[4]], merged: [])
        let calm = RunwayGlance.look([(a, calmPage, [])], was: [:], since: since, at: now).glance
        #expect(calm.heading == "Nothing needs you")
        #expect(calm.subline == "Chief has all 3 changes.")
        #expect(calm.lockLines == ("3 on the way", "Nothing needs you", .dot))

        // Off-track heading without open questions.
        let offPage = RunwayPage(stages: RunwayGlance.defaultStages, tracks: [tracks[3], tracks[4]], merged: [])
        let off = RunwayGlance.look([(a, offPage, [])], was: [:], since: since, at: now).glance
        #expect(off.heading == "One change off track")
        #expect(off.subline == "Chief has the other change.")
        #expect(off.lockLines == ("1 off track", "2 on the way", .off))

        // Empty state.
        let empty = RunwayGlance.look([(a, RunwayPage(stages: RunwayGlance.defaultStages, tracks: [], merged: []), [])], was: [:], since: since, at: now).glance
        #expect(empty.heading == "Nothing needs you")
        #expect(empty.subline == "Chief isn't driving anything yet.")
        #expect(empty.lockLines == ("Nothing needs you", "Nothing on the way", .check))

        // Down & unpaired states.
        let down = RunwayGlance.look([(a, nil, nil)], was: [:], since: since, at: now).glance
        #expect(down.heading == "Can't reach your host")
        #expect(down.subline == "Check that Tailscale is on")
        let unpaired = RunwayGlance.look([], was: [:], since: since, at: now).glance
        #expect(unpaired.heading == "Pair a host")
    }

    @Test func runwayDeduplicatesHostsTracksProgressAndFallback() async throws {
        let (a, b) = (try host("a"), try host("b"))
        let now = Date(timeIntervalSince1970: 1_800_000_000)
        let since = now.addingTimeInterval(-3600)
        let sinceSecs = since.timeIntervalSince1970

        // Same PR on two hosts: urgent copy on host b wins and opens host b's workspace.
        let tA = track("acme/shop #7", title: "Shared PR", kind: .track, stage: "Check", pos: 0.5, workspace: "wsA", pr: 7,
                       moves: [.init(at: sinceSecs + 100, from: 0.1, to: 0.5)])
        let tB = track("acme/shop #7", title: "Shared PR", kind: .needs, stage: "Check", pos: 0.5, say: "Waiting on your answer", workspace: "wsB", pr: 7,
                       moves: [.init(at: sinceSecs + 100, from: 0.1, to: 0.5)])
        // Sent back track on host a.
        let tBack = track("acme/shop #8", title: "Sent back PR", kind: .track, stage: "Build", pos: 0.1, say: "Building", workspace: "wsBack", pr: 8,
                          moves: [.init(at: sinceSecs - 200, from: 0.1, to: 0.5), .init(at: sinceSecs + 50, from: 0.5, to: 0.1)])
        let m1 = RunwayPage.Merged(id: "acme/shop #2", pr: 2, ref: "#2", title: "Merged", at: sinceSecs + 200, checked: 3, part: 2, of: 7, summary: "Part")
        let m2 = RunwayPage.Merged(id: "acme/shop #2", pr: 2, ref: "#2", title: "Merged", at: sinceSecs + 200, checked: 7, part: 0, of: 7, summary: "All checked")

        let pageA = RunwayPage(stages: RunwayGlance.defaultStages, tracks: [tA, tBack], merged: [m1])
        let pageB = RunwayPage(stages: RunwayGlance.defaultStages, tracks: [tB], merged: [m2])

        let first = RunwayGlance.look([(a, pageA, []), (b, pageB, [])], was: [:], since: since, at: now)
        #expect(first.glance.rows.count == 2)
        let shared = try #require(first.glance.rows.first { $0.id == "acme/shop #7" })
        #expect(shared.kind == .needs && shared.device == "b" && shared.workspace == "wsB")
        #expect(abs(shared.was - 0.1) < 0.001 && shared.moved)

        let backRow = try #require(first.glance.rows.first { $0.id == "acme/shop #8" })
        #expect(backRow.back && backRow.status.hasPrefix("Sent back to Build"))
        #expect(first.glance.mergedSince == 1 && first.glance.fullyCheckedSince == 1)

        // When host b drops, cached data stands with As of.
        let stale = RunwayGlance.look([(a, pageA, []), (b, nil, nil)], was: first.known, since: since, at: now + 600).glance
        #expect(stale.asOf == now)
        #expect(stale.subline?.hasPrefix("As of ") == true)

        // Locked Keychain preserves cached Runway state.
        let file = URL.temporaryDirectory.appending(path: "runway-\(UUID().uuidString).json")
        defer { try? FileManager.default.removeItem(at: file) }
        try JSONEncoder().encode(first.known).write(to: file)
        let unread = await RunwayGlance.ask(nil, file: file, since: since, now: now + 600)
        #expect(unread.rows.count == 2 && unread.asOf == now)
    }

    @Test func runwayPictures() throws {
        let now = Date(timeIntervalSince1970: 1_800_000_000)
        let since = now.addingTimeInterval(-3600)
        let rows: [RunwayGlance.Row] = [
            .init(id: "r #1", device: "a", workspace: "w1", pr: 1, title: "Sign-in token refresh with a very long change title", kind: .needs, stage: "Review", pos: 0.30, was: 0.10, back: false, status: "Waiting on your answer, 6m", at: 0, since: 0),
            .init(id: "r #2", device: "a", workspace: "w2", pr: 2, title: "Export CSV", kind: .track, stage: "Build", pos: 0.14, was: 0.14, back: true, status: "Sent back to Build, 4m", at: 0, since: 0),
            .init(id: "r #3", device: "a", workspace: "w3", pr: 3, title: "Search index", kind: .track, stage: "Check", pos: 0.52, was: 0.28, back: false, status: "Waiting on checks, 9m", at: 0, since: 0),
            .init(id: "r #4", device: "a", workspace: "w4", pr: 4, title: "Billing webhook", kind: .off, stage: "Try it out", pos: 0.72, was: 0.50, back: false, status: "Agent stopped", at: 0, since: 0),
            .init(id: "r #5", device: "a", workspace: "w5", pr: 5, title: "Faster boot", kind: .track, stage: "Merge", pos: 0.90, was: 0.70, back: false, status: "Ready to merge, 2m", at: 0, since: 0),
        ]
        let calmRows = rows.filter { !$0.kind.pressing }
        let states: [String: RunwayGlance] = [
            "needs": RunwayGlance(questionCount: 1, rows: rows, mergedSince: 4, fullyCheckedSince: 3, since: since, at: now),
            "off": RunwayGlance(questionCount: 0, rows: [rows[3], rows[4]], mergedSince: 1, fullyCheckedSince: 1, since: since, at: now),
            "calm": RunwayGlance(questionCount: 0, rows: calmRows, mergedSince: 4, fullyCheckedSince: 3, since: since, at: now),
            "empty": RunwayGlance(questionCount: 0, rows: [], mergedSince: 0, fullyCheckedSince: 0, since: since, at: now),
            "old": RunwayGlance(questionCount: 1, rows: rows, mergedSince: 4, fullyCheckedSince: 3, since: since, asOf: since, at: now),
            "down": RunwayGlance(since: since, at: now),
        ]
        let sizes: [(String, WidgetFamily, CGSize)] = [
            ("medium", .systemMedium, .init(width: 360, height: 169)),
            ("large", .systemLarge, .init(width: 360, height: 376)),
            ("lock", .accessoryRectangular, .init(width: 172, height: 76)),
        ]
        for (state, glance) in states {
            for (size, family, box) in sizes {
                for look in [ColorScheme.light, .dark] {
                    let pad: CGFloat = family == .accessoryRectangular ? 0 : 16
                    let face = RunwayFace(glance: glance, family: family).padding(pad).frame(width: box.width, height: box.height)
                    let r = ImageRenderer(content: face.background(Color.canvas).environment(\.colorScheme, look))
                    r.scale = 3
                    let png = try #require(r.uiImage?.pngData())
                    Attachment.record(png, named: "shot-runway-\(size)-\(state)-\(look == .dark ? "dark" : "light").png")
                }
            }
        }
        // Compact SE & larger text size checks (no overlap / clipping).
        let compactChecks: [(String, WidgetFamily, CGSize, DynamicTypeSize)] = [
            ("se-medium", .systemMedium, .init(width: 292, height: 141), .large),
            ("se-large", .systemLarge, .init(width: 292, height: 311), .large),
            ("xxxl-medium", .systemMedium, .init(width: 338, height: 158), .xxxLarge),
            ("xxxl-large", .systemLarge, .init(width: 360, height: 376), .xxxLarge),
            ("a11y-medium", .systemMedium, .init(width: 360, height: 169), .accessibility2),
            ("a11y-large", .systemLarge, .init(width: 360, height: 376), .accessibility2),
        ]
        for (tag, family, box, textSize) in compactChecks {
            let face = RunwayFace(glance: states["needs"]!, family: family).padding(16).frame(width: box.width, height: box.height)
            let r = ImageRenderer(content: face.background(Color.canvas).environment(\.dynamicTypeSize, textSize))
            r.scale = 3
            Attachment.record(try #require(r.uiImage?.pngData()), named: "shot-runway-\(tag).png")
        }
    }

    // ---- Center hexes widget (#1201)

    private func space(_ id: String, name: String, state: Space.State, ref: String = "#1", project: String = "acme/shop") -> Space {
        Space(id: id, name: name, title: name, project: project, ref: ref, url: "", state: state, agent: "none", next: "")
    }

    @Test func centerLinksOrderCountsAndMore() async throws {
        #expect(AppLink(AppLink.center.url) == .center)
        let (a, b) = (try host("a"), try host("b"))
        let store = Store(vault: StubVault(.success([a])), known: Known(name: "test-\(UUID().uuidString)"))
        defer { store.known.forgetAll() }
        #expect(store.open(.center) == nil)
        #expect(store.route == .center)

        let t0 = Date(timeIntervalSince1970: 1_800_000_000)
        // Mixed states out of order + duplicate PR #99 on host b (more urgent on b).
        let boardA = BoardPage(workspaces: [
            space("s1", name: "done-ws", state: .done, ref: "#1"),
            space("s2", name: "quiet-ws", state: .quiet, ref: "#2"),
            space("s3", name: "shared-pr", state: .working, ref: "#99"),
            space("s4", name: "needs-ws", state: .needs, ref: "#4"),
            space("s5", name: "ci-ws", state: .ci, ref: "#5"),
            space("s6", name: "crashed-ws", state: .crashed, ref: "#6"),
            space("s7", name: "raised-ws", state: .raised, ref: "#7"),
            space("s8", name: "queued-ws", state: .queued, ref: "#8"),
            space("s9", name: "working-ws", state: .working, ref: "#9"),
            space("s10", name: "extra-1", state: .quiet, ref: "#10"),
        ])
        let boardB = BoardPage(workspaces: [
            space("b1", name: "shared-pr", state: .needs, ref: "#99"),
            space("b2", name: "extra-2", state: .done, ref: "#11"),
            space("b3", name: "extra-3", state: .done, ref: "#12"),
            space("b4", name: "extra-4", state: .done, ref: "#13"),
            space("b5", name: "extra-5", state: .done, ref: "#14"),
            space("b6", name: "extra-6", state: .done, ref: "#15"),
        ])

        let first = CenterGlance.look([(a, .ok(boardA)), (b, .ok(boardB))], was: [:], at: t0)
        // 10 + 6 - 1 duplicate PR #99 = 15 unique workspaces!
        #expect(first.glance.items.count == 15)
        // Most urgent first: two .needs (needs-ws, shared-pr from host b), then .crashed, .raised, .working, .ci, .queued...
        #expect(first.glance.items[0].space.state == .needs)
        #expect(first.glance.items[1].space.state == .needs)
        #expect(first.glance.items[1].device == "b" && first.glance.items[1].link == AppLink.space(device: "b", id: "b1").url)
        #expect(first.glance.items[2].space.state == .crashed)
        #expect(first.glance.items[3].space.state == .raised)
        #expect(first.glance.items[4].space.state == .working)

        // Small fits 8 -> 7 more; Large fits 14 -> 1 more.
        #expect(first.glance.shown(limit: CenterGlance.smallLimit).count == 8)
        #expect(first.glance.moreCount(limit: CenterGlance.smallLimit) == 7)
        #expect(first.glance.moreText(limit: CenterGlance.smallLimit) == "+7 more")
        #expect(first.glance.shown(limit: CenterGlance.largeLimit).count == 14)
        #expect(first.glance.moreCount(limit: CenterGlance.largeLimit) == 1)

        // VoiceOver counts by state (no double-counting wording).
        #expect(first.glance.countsSummary.contains("2 need you"))
        #expect(first.glance.countsSummary.contains("1 crashed"))
        let summary = first.glance.accessibilitySummary(limit: CenterGlance.smallLimit)
        #expect(summary.hasPrefix("Showing 8 of 15. "))
        #expect(summary.contains("2 need you"))

        // Empty, down, unpaired, stale & locked Keychain fallbacks.
        let empty = CenterGlance.look([(a, .ok(BoardPage(workspaces: [])))], was: [:], at: t0).glance
        #expect(empty.loaded && empty.items.isEmpty && empty.countsSummary == "Nothing going on")
        let down = CenterGlance.look([(a, .offline)], was: [:], at: t0).glance
        #expect(!down.loaded && down.countsSummary == "Can't reach your host")
        let unpaired = CenterGlance.look([], was: [:], at: t0).glance
        #expect(!unpaired.paired && unpaired.countsSummary == "Pair a host")

        let stale = CenterGlance.look([(a, .ok(boardA)), (b, .offline)], was: first.known, at: t0 + 600).glance
        #expect(stale.asOf == t0 && stale.items.count == 15)

        // Dedupe edge cases: multiple workspaces for same PR on one host stay, empty project/ref never collide, ties keep pairing order.
        let z = try host("z")
        let sameHostMulti = BoardPage(workspaces: [
            space("m1", name: "pr-one-a", state: .working, ref: "#77"),
            space("m2", name: "pr-one-b", state: .working, ref: "#77"),
            space("m3", name: "no-proj", state: .working, ref: "#1", project: ""),
            space("m4", name: "no-ref", state: .working, ref: ""),
            space("m5", name: "tied", state: .raised, ref: "#50"),
        ])
        let otherHost = BoardPage(workspaces: [
            space("o1", name: "no-proj-b", state: .working, ref: "#1", project: ""),
            space("o2", name: "no-ref-b", state: .working, ref: ""),
            space("o3", name: "tied", state: .raised, ref: "#50"),
        ])
        // Pairing order has z before a: tie on #50 must pick z (matching Store.spots), not lexicographic "a".
        let edge = CenterGlance.look([(z, .ok(sameHostMulti)), (a, .ok(otherHost))], was: [:], at: t0).glance
        #expect(edge.items.filter { $0.space.ref == "#77" }.count == 2)
        #expect(edge.items.filter { $0.space.project.isEmpty }.count == 2)
        #expect(edge.items.filter { $0.space.ref.isEmpty }.count == 2)
        let tied = try #require(edge.items.first { $0.space.ref == "#50" })
        #expect(tied.device == "z")
        #expect(edge.items.filter { $0.space.ref == "#50" }.count == 1)

        // formatAsOf: same day (time only), same year (month + day, no year), different year (includes year).
        let cal = Calendar.current
        let refNow = try #require(cal.date(from: DateComponents(year: 2026, month: 6, day: 15, hour: 15, minute: 30)))
        let sameDay = try #require(cal.date(from: DateComponents(year: 2026, month: 6, day: 15, hour: 9, minute: 5)))
        let sameYear = try #require(cal.date(from: DateComponents(year: 2026, month: 3, day: 4, hour: 9, minute: 5)))
        let priorYear = try #require(cal.date(from: DateComponents(year: 2025, month: 12, day: 28, hour: 9, minute: 5)))
        let fDay = CenterGlance.formatAsOf(sameDay, now: refNow)
        let fYear = CenterGlance.formatAsOf(sameYear, now: refNow)
        let fPrior = CenterGlance.formatAsOf(priorYear, now: refNow)
        let mar = sameYear.formatted(.dateTime.month(.abbreviated))
        let jun = sameDay.formatted(.dateTime.month(.abbreviated))
        #expect(fDay.hasPrefix("As of ") && !fDay.contains("2026") && !fDay.contains(jun))
        #expect(fYear.hasPrefix("As of ") && fYear.contains(mar) && !fYear.contains("2026"))
        #expect(fPrior.hasPrefix("As of ") && fPrior.contains("2025"))

        // Privacy-redacted VoiceOver label omits workspace name while keeping state words.
        let sampleSpace = space("p1", name: "secret-branch", state: .ci, ref: "#4")
        #expect(sampleSpace.widgetLabel(redacted: false) == "secret-branch, CI")
        #expect(sampleSpace.widgetLabel(redacted: true) == "CI")
    }

    @Test func centerAskPersistsFallsBackErasesRevokedAndUnpaired() async throws {
        let (a, b) = (try host("a"), try host("b"))
        let t0 = Date(timeIntervalSince1970: 1_800_000_000)
        let boardA = BoardPage(workspaces: [space("a1", name: "alpha", state: .needs, ref: "#1")])
        let boardB = BoardPage(workspaces: [space("b1", name: "beta", state: .working, ref: "#2")])
        let file = URL.temporaryDirectory.appending(path: "center-\(UUID().uuidString).json")
        defer { try? FileManager.default.removeItem(at: file) }

        // 1. Live fetch persists both hosts to disk.
        let live = await CenterGlance.ask([a, b], file: file, now: t0) { _ in [(a, .ok(boardA)), (b, .ok(boardB))] }
        #expect(live.loaded && live.asOf == nil && live.items.count == 2)

        // 2. Locked Keychain reads persisted cache with its timestamp.
        let locked = await CenterGlance.ask(nil, file: file, now: t0 + 300)
        #expect(locked.items.count == 2 && locked.asOf == t0)

        // 3. Offline host keeps its cached board with As of.
        let offline = await CenterGlance.ask([a, b], file: file, now: t0 + 600) { _ in [(a, .ok(boardA)), (b, .offline)] }
        #expect(offline.items.count == 2 && offline.asOf == t0)

        // 4. Revoked (401) host's cached workspaces are erased from both glance and center.json.
        let revokedOne = await CenterGlance.ask([a, b], file: file, now: t0 + 900) { _ in [(a, .ok(boardA)), (b, .revoked)] }
        #expect(revokedOne.items.map(\.device) == ["a"] && revokedOne.asOf == nil)
        let afterRevoke = await CenterGlance.ask(nil, file: file, now: t0 + 950)
        #expect(afterRevoke.items.map(\.device) == ["a"])

        // 5. All hosts revoked drops all cached data and reports unpaired.
        let revokedAll = await CenterGlance.ask([a], file: file, now: t0 + 1200) { _ in [(a, .revoked)] }
        #expect(!revokedAll.paired && revokedAll.items.isEmpty)
        let afterAllRevoked = await CenterGlance.ask(nil, file: file, now: t0 + 1250)
        #expect(afterAllRevoked.items.isEmpty && !afterAllRevoked.loaded)

        // 6. Unpairing a host drops its cached board.
        _ = await CenterGlance.ask([a, b], file: file, now: t0 + 1500) { _ in [(a, .ok(boardA)), (b, .ok(boardB))] }
        let removedB = await CenterGlance.ask([a], file: file, now: t0 + 1800) { _ in [(a, .ok(boardA))] }
        #expect(removedB.items.map(\.device) == ["a"])
    }

    @Test func centerAskConcurrentRevocationAndUnpairNeverRestoreStaleHost() async throws {
        let (a, b) = (try host("a"), try host("b"))
        let t0 = Date(timeIntervalSince1970: 1_800_000_000)
        let boardA = BoardPage(workspaces: [space("a1", name: "alpha", state: .needs, ref: "#1")])
        let boardB = BoardPage(workspaces: [space("b1", name: "beta", state: .working, ref: "#2")])

        // 1. Overlapping .offline finishing after a concurrent .revoked must not restore revoked workspaces.
        let offlineFile = URL.temporaryDirectory.appending(path: "center-race-offline-\(UUID().uuidString).json")
        defer { try? FileManager.default.removeItem(at: offlineFile) }
        _ = await CenterGlance.ask([a], file: offlineFile, now: t0) { _ in [(a, .ok(boardA))] }

        let offlineGate = AsyncGate()
        let slowOffline = Task {
            await CenterGlance.ask([a], file: offlineFile, now: t0 + 60) { _ in
                await offlineGate.arriveAndWait()
                return [(a, .offline)]
            }
        }
        await offlineGate.waitUntilStarted()
        let revoked1 = await CenterGlance.ask([a], file: offlineFile, now: t0 + 70) { _ in [(a, .revoked)] }
        #expect(!revoked1.paired && revoked1.items.isEmpty)
        await offlineGate.release()
        let staleOffline = await slowOffline.value
        #expect(!staleOffline.paired && staleOffline.items.isEmpty)
        let lockedAfterOffline = await CenterGlance.ask(nil, file: offlineFile, now: t0 + 80)
        #expect(lockedAfterOffline.items.isEmpty && !lockedAfterOffline.loaded)

        // 2. Overlapping delayed .ok finishing after a concurrent .revoked must not restore revoked workspaces.
        let okFile = URL.temporaryDirectory.appending(path: "center-race-ok-\(UUID().uuidString).json")
        defer { try? FileManager.default.removeItem(at: okFile) }
        _ = await CenterGlance.ask([a], file: okFile, now: t0) { _ in [(a, .ok(boardA))] }

        let okGate = AsyncGate()
        let slowOk = Task {
            await CenterGlance.ask([a], file: okFile, now: t0 + 60) { _ in
                await okGate.arriveAndWait()
                return [(a, .ok(boardA))]
            }
        }
        await okGate.waitUntilStarted()
        let revoked2 = await CenterGlance.ask([a], file: okFile, now: t0 + 70) { _ in [(a, .revoked)] }
        #expect(!revoked2.paired && revoked2.items.isEmpty)
        await okGate.release()
        let staleOk = await slowOk.value
        #expect(!staleOk.paired && staleOk.items.isEmpty)
        let lockedAfterOk = await CenterGlance.ask(nil, file: okFile, now: t0 + 80)
        #expect(lockedAfterOk.items.isEmpty && !lockedAfterOk.loaded)

        // 3. A host unpaired mid-fetch is dropped before publishing or caching.
        let unpairFile = URL.temporaryDirectory.appending(path: "center-race-unpair-\(UUID().uuidString).json")
        defer { try? FileManager.default.removeItem(at: unpairFile) }
        _ = await CenterGlance.ask([a, b], file: unpairFile, now: t0) { _ in [(a, .ok(boardA)), (b, .ok(boardB))] }
        let afterUnpair = await CenterGlance.ask([a, b], file: unpairFile, now: t0 + 90, currentHosts: { [a] }) { _ in
            [(a, .ok(boardA)), (b, .ok(boardB))]
        }
        #expect(afterUnpair.items.map(\.device) == ["a"])
        let lockedAfterUnpair = await CenterGlance.ask(nil, file: unpairFile, now: t0 + 100)
        #expect(lockedAfterUnpair.items.map(\.device) == ["a"])
    }

    @Test func apiBoardsDistinguishesOkRevokedAndOfflineInPairingOrder() async throws {
        let okSrv = try LocalHTTP(board: true) { _ in
            .json(200, ##"{"workspaces":[{"id":"w1","name":"sign-in","title":"Sign-in","project":"acme/shop","ref":"#1","url":"","state":"needs","agent":"waiting","next":"Answer"}]}"##)
        }
        let revokedSrv = try LocalHTTP(board: true) { _ in .json(401, #"{"why":"revoked"}"#) }
        let downSrv = try LocalHTTP(board: true) { _ in .json(503, #"{"why":"down"}"#) }
        defer { okSrv.stop(); revokedSrv.stop(); downSrv.stop() }

        let hOk = Host(url: okSrv.url, name: "studio", token: "t", device: "z-ok")
        let hRev = Host(url: revokedSrv.url, name: "mini", token: "t", device: "a-rev")
        let hDown = Host(url: downSrv.url, name: "box", token: "t", device: "m-down")
        let replies = await API.boards([hOk, hRev, hDown])
        #expect(replies.map(\.host.device) == ["z-ok", "a-rev", "m-down"])
        if case .ok(let page) = replies[0].reply {
            #expect(page.workspaces.map(\.name) == ["sign-in"])
        } else {
            Issue.record("expected .ok for 200 board")
        }
        #expect(replies[1].reply == .revoked)
        #expect(replies[2].reply == .offline)
    }

    @Test func centerPictures() throws {
        let t0 = Date(timeIntervalSince1970: 1_800_000_000)
        let raw: [(String, Space.State, String)] = [
            ("sign-in", .needs, "#1"), ("billing", .crashed, "#2"), ("release", .raised, "#3"),
            ("export", .working, "#4"), ("hooks", .working, "#5"), ("search", .working, "#6"),
            ("audit", .ci, "#7"), ("boot", .ci, "#8"), ("tokens", .queued, ""),
            ("cache", .quiet, "#10"), ("docs", .quiet, "#11"), ("clean", .done, "#12"),
            ("lint", .done, "#13"), ("notes", .done, "#14"), ("readme", .done, "#15"),
            ("sync", .done, "#16"),
        ]
        let items = raw.enumerated().map { i, x in
            CenterGlance.Item(device: "a", hostName: "studio", space: space("w\(i)", name: x.0, state: x.1, ref: x.2))
        }
        let states: [String: CenterGlance] = [
            "board": CenterGlance(loaded: true, items: items),
            "old": CenterGlance(loaded: true, items: items, asOf: t0),
            "empty": CenterGlance(loaded: true, items: []),
            "down": CenterGlance(loaded: false),
        ]
        let sizes: [(String, WidgetFamily, CGSize)] = [
            ("small", .systemSmall, .init(width: 170, height: 170)),
            ("large", .systemLarge, .init(width: 360, height: 376)),
        ]
        for (state, glance) in states {
            for (size, family, box) in sizes {
                for look in [ColorScheme.light, .dark] {
                    let face = CenterFace(glance: glance, family: family).padding(16).frame(width: box.width, height: box.height)
                    let r = ImageRenderer(content: face.background(Color.canvas).environment(\.colorScheme, look))
                    r.scale = 3
                    Attachment.record(try #require(r.uiImage?.pngData()), named: "shot-center-\(size)-\(state)-\(look == .dark ? "dark" : "light").png")
                }
            }
        }
        // Tinted Home Screen / StandBy monochrome preview (no colour: icons, CI label + outline weight carry every state).
        for (size, family, box) in sizes {
            let face = CenterFace(glance: states["board"]!, family: family)
                .padding(16)
                .frame(width: box.width, height: box.height)
                .background(Color.canvas)
                .environment(\.colorScheme, .dark)
                .environment(\.widgetMonochrome, true)
            let r = ImageRenderer(content: face)
            r.scale = 3
            Attachment.record(try #require(r.uiImage?.pngData()), named: "shot-center-\(size)-standby.png")
        }
        // Accessibility text sizes (AX2 and AX5) for small and large, plus monochrome CI vs Waiting rows.
        for (tag, a11y) in [("a11y2", DynamicTypeSize.accessibility2), ("a11y5", DynamicTypeSize.accessibility5)] {
            for (size, family, box) in sizes {
                let face = CenterFace(glance: states["old"]!, family: family)
                    .padding(16)
                    .frame(width: box.width, height: box.height)
                    .background(Color.canvas)
                    .environment(\.dynamicTypeSize, a11y)
                let r = ImageRenderer(content: face)
                r.scale = 3
                Attachment.record(try #require(r.uiImage?.pngData()), named: "shot-center-\(size)-\(tag).png")
            }
        }
        let ciAndQuiet = [
            CenterGlance.Item(device: "a", hostName: "studio", space: space("c1", name: "audit", state: .ci, ref: "#7")),
            CenterGlance.Item(device: "a", hostName: "studio", space: space("q1", name: "cache", state: .quiet, ref: "#10")),
        ]
        let a11yMono = CenterFace(glance: CenterGlance(loaded: true, items: ciAndQuiet), family: .systemLarge)
            .padding(16).frame(width: 360, height: 376).background(Color.canvas)
            .environment(\.colorScheme, .dark)
            .environment(\.widgetMonochrome, true)
            .environment(\.dynamicTypeSize, .accessibility3)
        let a11yMonoR = ImageRenderer(content: a11yMono)
        a11yMonoR.scale = 3
        Attachment.record(try #require(a11yMonoR.uiImage?.pngData()), named: "shot-center-large-a11y-standby-ci-quiet.png")

        // Stale 100-workspace small widget (overflow + As of) and 1-workspace centered small widget.
        let hundred = (0..<100).map { i in
            CenterGlance.Item(device: "a", hostName: "studio", space: space("h\(i)", name: "ws-\(i)", state: i == 0 ? .needs : .working, ref: "#\(i + 1)"))
        }
        let stale100 = CenterFace(glance: CenterGlance(loaded: true, items: hundred, asOf: t0), family: .systemSmall)
            .padding(16).frame(width: 170, height: 170).background(Color.canvas)
        let stale100R = ImageRenderer(content: stale100)
        stale100R.scale = 3
        Attachment.record(try #require(stale100R.uiImage?.pngData()), named: "shot-center-small-old-100.png")

        let single = CenterFace(glance: CenterGlance(loaded: true, items: Array(items.prefix(1))), family: .systemSmall)
            .padding(16).frame(width: 170, height: 170).background(Color.canvas)
        let singleR = ImageRenderer(content: single)
        singleR.scale = 3
        Attachment.record(try #require(singleR.uiImage?.pngData()), named: "shot-center-small-single.png")
    }
}

private actor AsyncGate {
    private var started = false
    private var startedWaiter: CheckedContinuation<Void, Never>?
    private var released = false
    private var releaseWaiter: CheckedContinuation<Void, Never>?

    func arriveAndWait() async {
        started = true
        startedWaiter?.resume()
        startedWaiter = nil
        guard !released else { return }
        await withCheckedContinuation { releaseWaiter = $0 }
    }

    func waitUntilStarted() async {
        guard !started else { return }
        await withCheckedContinuation { startedWaiter = $0 }
    }

    func release() {
        released = true
        releaseWaiter?.resume()
        releaseWaiter = nil
    }
}
