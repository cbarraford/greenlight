import AppIntents
import SwiftUI
import Testing
import UserNotifications
import WidgetKit
@testable import Greenlight

@MainActor @Suite struct WidgetFace {
    private func host(_ id: String) throws -> Host {
        try JSONDecoder().decode(Host.self, from: Data(#"{"url":"https://\#(id).example.ts.net","name":"\#(id)","token":"t","device":"\#(id)"}"#.utf8))
    }
    private func question(_ about: String, asked: Int, id: String? = nil, seen: String = "f", text: String = "?",
                          options: [Question.Option] = [], suggest: Question.Suggestion? = nil, typedHeld: String? = "") throws -> Question {
        Question(id: id ?? about, seen: seen, question: text, asked: Double(asked), workspace: "w", goal: about,
                 options: options, suggest: suggest, typed_held: typedHeld)
    }

    private struct FakeVault: HostVault {
        let result: Result<[Host], Vault.LoadError>
        func load() -> Result<[Host], Vault.LoadError> { result }
        func save(_: [Host]) -> Bool { true }
        func clear() -> Bool { true }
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
        let qLink = AppLink.question(device: "dev-1", id: "abc-2")
        #expect(AppLink(qLink.url) == qLink)
        // Extra parameters are ignored; unknown hosts or schemes are refused.
        #expect(AppLink(try #require(URL(string: "greenlight://question?host=dev-1&id=abc-2&answer=Yes"))) == qLink)
        #expect(AppLink(try #require(URL(string: "greenlight://answer?host=dev-1&id=abc-2&choice=Yes"))) == nil)
        #expect(AppLink(try #require(URL(string: "greenlight://question?host=dev-1"))) == nil)
        #expect(AppLink(try #require(URL(string: "greenlight://question?id=abc-2"))) == nil)
        #expect(AppLink(try #require(URL(string: "https://example.com/question?host=a&id=b"))) == nil)
    }

    @Test func storeOpenRoutesQuestionAndMarksSettledDoubt() throws {
        let a = try host("a")
        let store = Store(vault: FakeVault(result: .success([a])), known: Known(name: "test-\(UUID().uuidString)"))
        defer { store.known.forgetAll() }

        #expect(store.open(.loft) == nil)
        #expect(store.route == .loft)

        let opened = store.open(.question(device: "a", id: "q-9"))
        #expect(opened == a)
        #expect(store.route == .answer(Store.Asked.id(a, "q-9")))
        #expect(store.hosts.first?.fresh == false)

        // Unknown device opens Loft instead of crashing or routing to a bad screen.
        #expect(store.open(.question(device: "gone", id: "q-9")) == nil)
        #expect(store.route == .loft)
    }

    @Test func answerIntentRequiresUnlock() {
        #expect(AnswerQuestionIntent.authenticationPolicy == .requiresLocalDeviceAuthentication)
    }

    private actor CallLog {
        var sent: [(String, String, String)] = []
        func record(_ id: String, _ seen: String, _ choice: String) { sent.append((id, seen, choice)) }
        func reset() { sent = [] }
        var count: Int { sent.count }
    }

    @Test func widgetAnswerOutcomesAndTimelineTransitions() async throws {
        let dir = URL.temporaryDirectory.appending(path: "widget-test-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let knownFile = dir.appending(path: "known.json")
        let replyFile = dir.appending(path: "reply.json")

        let a = try host("a")
        let opts = [Question.Option(label: "Retry it", does: "Runs again", held: nil),
                    Question.Option(label: "Leave it", does: "Nothing", held: nil)]
        let q1 = try question("Sign-in", asked: 10, id: "q1", seen: "s1", text: "Run the job again?", options: opts)
        let q2 = try question("Export", asked: 20, id: "q2", seen: "s2", text: "Ship the export?", options: opts)
        let t0 = Date(timeIntervalSince1970: 1_800_000_000)
        let log = CallLog()

        // 1. Recorded: sends seen, shows confirmation then transitions to next question.
        let recorded = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            knownFile: knownFile, replyFile: replyFile, now: t0,
            passcodeRefusal: { nil },
            loadHosts: { .success([a]) },
            send: { _, id, seen, choice in await log.record(id, seen, choice); return .recorded },
            fetch: { _ in [(a, [q2])] }
        )
        let sentArgs = await log.sent
        #expect(sentArgs.count == 1 && sentArgs[0] == ("q1", "s1", "Retry it"))
        #expect(recorded.tone == .sent && recorded.words.contains("Retry it"))
        let entries = await Glance.timeline(hosts: [a], knownFile: knownFile, replyFile: replyFile, now: t0, fetch: { _ in [(a, [q2])] })
        #expect(entries.count == 2)
        #expect(entries[0].glance.feedback?.tone == .sent)
        #expect(entries[1].date == recorded.until)
        #expect(entries[1].glance.feedback == nil)
        #expect(entries[1].glance.oldest?.question.id == "q2")

        // 2. Passed to Chief.
        let passed = await Glance.answer(
            device: "a", questionID: "q2", seen: "s2", choice: "Retry it",
            knownFile: knownFile, replyFile: replyFile, now: t0,
            passcodeRefusal: { nil },
            loadHosts: { .success([a]) },
            send: { _, _, _, _ in .passed },
            fetch: { _ in [(a, [])] }
        )
        #expect(passed.tone == .sent && passed.words.contains("Chief"))

        // 3. Changed: never resends, reloads updated question, says why.
        let q1New = try question("Sign-in", asked: 10, id: "q1", seen: "s1-new", text: "Failed three times. Run again?", options: opts)
        await log.reset()
        let changed = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            knownFile: knownFile, replyFile: replyFile, now: t0,
            passcodeRefusal: { nil },
            loadHosts: { .success([a]) },
            send: { _, id, seen, choice in await log.record(id, seen, choice); return .changed },
            fetch: { _ in [(a, [q1New])] }
        )
        #expect(await log.count == 1)
        #expect(changed.tone == .note && changed.words.contains("changed"))
        let changedEntries = await Glance.timeline(hosts: [a], knownFile: knownFile, replyFile: replyFile, now: t0, fetch: { _ in [(a, [q1New])] })
        #expect(changedEntries[0].glance.oldest?.question.seen == "s1-new")
        #expect(changedEntries[0].glance.feedback?.words.contains("changed") == true)

        // 4. Closed: never resends, reloads, says why.
        await log.reset()
        let closed = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            knownFile: knownFile, replyFile: replyFile, now: t0,
            passcodeRefusal: { nil },
            loadHosts: { .success([a]) },
            send: { _, id, seen, choice in await log.record(id, seen, choice); return .closed },
            fetch: { _ in [(a, [])] }
        )
        #expect(await log.count == 1)
        #expect(closed.tone == .note && closed.words.contains("settled"))

        // 5. Held on Mac.
        let held = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Merge it",
            knownFile: knownFile, replyFile: replyFile, now: t0,
            passcodeRefusal: { nil },
            loadHosts: { .success([a]) },
            send: { _, _, _, _ in .held("Merges stay on your Mac.") },
            fetch: { _ in [(a, [q1])] }
        )
        #expect(held.tone == .note && held.words == "Merges stay on your Mac.")

        // 6. Unreachable host: keeps last known question with As of and no working buttons.
        _ = await Glance.timeline(hosts: [a], knownFile: knownFile, replyFile: replyFile, now: t0 - 300, fetch: { _ in [(a, [q1])] })
        let unreachable = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            knownFile: knownFile, replyFile: replyFile, now: t0,
            passcodeRefusal: { nil },
            loadHosts: { .success([a]) },
            send: { _, _, _, _ throws(Trouble) in throw .unreachable },
            fetch: { _ in [(a, nil)] }
        )
        #expect(unreachable.tone == .note && unreachable.words.contains("Can't reach"))
        let downEntries = await Glance.timeline(hosts: [a], knownFile: knownFile, replyFile: replyFile, now: t0, fetch: { _ in [(a, nil)] })
        #expect(downEntries[0].glance.oldest?.reachable == false)
        #expect(downEntries[0].glance.asOf != nil)

        // 7. No passcode: refuses without calling host.
        await log.reset()
        let noPass = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            knownFile: knownFile, replyFile: replyFile, now: t0,
            passcodeRefusal: { Passcode.missing },
            loadHosts: { .success([a]) },
            send: { _, id, seen, choice in await log.record(id, seen, choice); return .recorded },
            fetch: { _ in [(a, [q1])] }
        )
        #expect(await log.count == 0)
        #expect(noPass.tone == .note && noPass.words == Passcode.missing)

        // 8. Unpaired host & locked vault: never send.
        await log.reset()
        let unpaired = await Glance.answer(
            device: "missing", questionID: "q1", seen: "s1", choice: "Retry it",
            knownFile: knownFile, replyFile: replyFile, now: t0,
            passcodeRefusal: { nil },
            loadHosts: { .success([a]) },
            send: { _, id, seen, choice in await log.record(id, seen, choice); return .recorded },
            fetch: { _ in [(a, [q1])] }
        )
        #expect(await log.count == 0 && unpaired.words.contains("no longer paired"))

        let locked = await Glance.answer(
            device: "a", questionID: "q1", seen: "s1", choice: "Retry it",
            knownFile: knownFile, replyFile: replyFile, now: t0,
            passcodeRefusal: { nil },
            loadHosts: { .failure(.unavailable) },
            send: { _, id, seen, choice in await log.record(id, seen, choice); return .recorded },
            fetch: { _ in [(a, [q1])] }
        )
        #expect(await log.count == 0 && locked.words.contains("Unlock"))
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
            "sent": Glance(count: 1, about: "Export", feedback: .init(tone: .sent, words: "Sent “Retry it”", at: t0, until: t0 + 3)),
            "changed": Glance(count: 1, about: "Faster sign-in", oldest: .init(device: "a", hostName: "studio", question: qPick, reachable: true),
                              feedback: .init(tone: .note, words: "The question changed, so your answer wasn't sent.", at: t0, until: t0 + 10)),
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
        let file = URL.temporaryDirectory.appending(path: UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: file) }
        let t0 = Date(timeIntervalSince1970: 1_000_000)
        try JSONEncoder().encode(Glance.look([(try host("a"), [try question("Export", asked: 10)])], was: [:], at: t0).known).write(to: file)
        let locked = await Glance.ask(nil, file: file)
        #expect((locked.words, locked.about, locked.asOf) == ("1 answer needed", "Export", t0))
        #expect(locked.detail?.hasPrefix("As of ") == true && locked.detail?.contains("waiting") == false)
        #expect(locked.oldest?.reachable == false)
    }
}
