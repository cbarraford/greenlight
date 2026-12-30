import SwiftUI
import Testing
import UserNotifications
import WidgetKit
@testable import Greenlight

@MainActor @Suite struct WidgetFace {
    private func host(_ id: String) throws -> Host {
        try JSONDecoder().decode(Host.self, from: Data(#"{"url":"https://\#(id).example.ts.net","name":"\#(id)","token":"t","device":"\#(id)"}"#.utf8))
    }
    private func question(_ about: String, asked: Int) throws -> Question {
        try JSONDecoder().decode(Question.self, from: Data("""
            {"id":"\(about)","seen":"f","kind":"asked","question":"?","asked":\(asked),"workspace":"w","worktree_id":null,"goal":"\(about)","step":null,"mr":null,"typed_held":"","options":[]}
            """.utf8))
    }

    @Test func countsEveryHostAndNamesTheOldest() throws {
        let (a, b) = (try host("a"), try host("b")), t0 = Date(timeIntervalSince1970: 1_000_000)
        let first = Glance.look([(a, [try question("Sign-in", asked: 20)]), (b, [try question("Export", asked: 10)])], was: [:], at: t0)
        #expect(first.glance.words == "2 answers needed")
        #expect(first.glance.detail == "Export is waiting")

        // b stops answering: its last count stands, and says when it's from
        let later = Glance.look([(a, []), (b, nil)], was: first.known, at: t0 + 600)
        #expect(later.glance.words == "1 answer needed")
        #expect(later.glance.asOf == t0)
        #expect(later.glance.detail?.hasPrefix("As of ") == true && later.glance.detail?.hasSuffix(". Export is waiting") == true)
        #expect(later.known["b"]?.at == t0)

        // and an unpaired host's count goes with it
        #expect(Glance.look([(a, [])], was: first.known, at: t0).glance.words == "Nothing needs you")
    }

    @Test func neverClaimsNothingNeedsYouWithoutAnAnswer() throws {
        #expect(Glance.look([(try host("a"), nil)], was: [:]).glance.words == "Can't reach your host")
        #expect(Glance.look([], was: [:]).glance.words == "Pair a host")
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
        let was = Glance.look([(try host("a"), [try question("Export", asked: 10)])], was: [:], at: t0).known
        #expect(Glance.unread(was: was) == Glance(count: 1, about: "Export", asOf: t0))
        #expect(Glance.unread(was: [:]).words == "Can't reach your host")
    }

    @Test func whatItKnewSurvivesInItsFile() throws {
        let known = Glance.look([(try host("a"), []), (try host("b"), [try question("Export", asked: 10)])], was: [:]).known
        #expect(try JSONDecoder().decode([String: Glance.Known].self, from: JSONEncoder().encode(known)) == known)
    }

    /// Pictures of each face, for looking at next to the design.
    @Test func pictures() throws {
        let states = ["asks": Glance(count: 2, about: "Faster sign-in"), "clear": Glance(count: 0, checked: Date(timeIntervalSince1970: 1_800_000_000)),
                      "lost": Glance(count: 0, asOf: Date(timeIntervalSince1970: 1_800_000_000), silent: ["studio"]), "old": Glance(count: 2, about: "Faster sign-in", asOf: Date(timeIntervalSince1970: 1_800_000_000), silent: ["studio"]),
                      "long": Glance(count: 2, about: "Move every customer's saved reports to the new export service without losing their schedules", asOf: Date(timeIntervalSince1970: 1_800_000_000), silent: ["studio"]),
                      "down": Glance(), "unpaired": Glance(paired: false)]
        let sizes: [(String, WidgetFamily, CGSize)] = [("small", .systemSmall, .init(width: 170, height: 170)), ("lock", .accessoryRectangular, .init(width: 172, height: 76)),
                                                       ("circle", .accessoryCircular, .init(width: 76, height: 76))]
        for (state, glance) in states {
            for (size, family, box) in sizes {
                for look in [ColorScheme.light, .dark] {
                    let face = Face(glance: glance, family: family).padding(family == .systemSmall ? 16 : 0).frame(width: box.width, height: box.height)
                    let r = ImageRenderer(content: face.background(Color.canvas).environment(\.colorScheme, look))
                    r.scale = 3
                    let png = try #require(r.uiImage?.pngData())
                    Attachment.record(png, named: "shot-widget-\(size)-\(state)-\(look == .dark ? "dark" : "light").png")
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
        let file = URL.temporaryDirectory.appending(path: UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: file) }
        let t0 = Date(timeIntervalSince1970: 1_000_000)
        try JSONEncoder().encode(Glance.look([(try host("a"), [try question("Export", asked: 10)])], was: [:], at: t0).known).write(to: file)
        let locked = await Glance.ask(nil, file: file)
        #expect((locked.words, locked.about, locked.asOf) == ("1 answer needed", "Export", t0))
        #expect(locked.detail?.hasPrefix("As of ") == true && locked.detail?.contains("waiting") == false)
    }
}
