import XCTest

/// The host's side of a test: tests/ios_fixture.py's `Control`.
struct HostControl {
    let base: URL
    init(envKey: String = "GL_CONTROL") {
        base = URL(string: ProcessInfo.processInfo.environment[envKey] ?? "http://127.0.0.1:1")!
    }

    @discardableResult func callAsFunction(_ path: String, _ args: [String: String] = [:]) throws -> [String: Any] {
        var r = URLRequest(url: base.appending(path: path))
        r.httpMethod = "POST"
        r.httpBody = try JSONEncoder().encode(args)
        let done = DispatchSemaphore(value: 0)
        nonisolated(unsafe) var out: (Data?, URLResponse?, Error?)
        URLSession.shared.dataTask(with: r) { out = ($0, $1, $2); done.signal() }.resume()
        done.wait()
        if let e = out.2 { throw e }
        let text = String(decoding: out.0 ?? Data(), as: UTF8.self)
        guard (out.1 as? HTTPURLResponse)?.statusCode == 200 else { throw Refused(description: "\(path): \(text)") }  // not an assert: setUp calls this
        return try JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: Any] ?? [:]
    }

    @discardableResult func ask(_ name: String, mins: Int = 12, id: String = "") throws -> String {
        var args = ["name": name, "mins": "\(mins)"]
        if !id.isEmpty { args["id"] = id }
        return try XCTUnwrap(self("ask", args)["id"] as? String)
    }
    var answers: [String] { get throws { try self("state")["answers"] as? [String] ?? [] } }
    var typed: [String] { get throws { try self("state")["typed"] as? [String] ?? [] } }
    var heard: Int { get throws { try self("state")["heard"] as? Int ?? -1 } }  // messages Chief got
    var phones: Int { get throws { try self("state")["phones"] as? Int ?? -1 } }
}

struct Refused: Error, CustomStringConvertible { let description: String }

/// What the tests of every screen share: empty hosts for each test, and an app that has never been paired.
@MainActor class PhoneTest: XCTestCase {
    let host = HostControl(envKey: "GL_CONTROL")
    let host2 = HostControl(envKey: "GL_CONTROL2")
    let app = XCUIApplication()
    var vault = ""

    override func setUp() async throws {
        continueAfterFailure = false
        vault = UUID().uuidString
        try host("reset")
        if ProcessInfo.processInfo.environment["GL_CONTROL2"] != nil {
            try host2("reset")
        }
    }

    /// poll: seconds between refreshes. A long one keeps what's on screen while the host moves on.
    func launch(poll: Int = 1, _ more: String...) {
        app.launchArguments = (vault.isEmpty ? ["-unlocked", "1"] : ["-vault", vault]) + ["-poll", "\(poll)"] + more
        app.launch()
    }

    private var normal: [String: [String: CGSize]] = [:]  // each screen's words, and their size at the usual text size
    /// Dark, light, and an accessibility text size: what every screen is looked at in.
    static let looks = [("dark", ["-look", "dark"]), ("light", ["-look", "light"]), ("large", ["-look", "dark", "-UIPreferredContentSizeCategoryName", "UICTContentSizeCategoryAccessibilityL"])]

    func relaunch(_ args: [String]) {
        app.terminate()
        app.launchArguments = ["-vault", vault, "-poll", "1"] + args
        app.launch()
    }

    func openPairLink(_ target: HostControl? = nil) throws {
        let h = target ?? host
        let before = try h.phones
        let c = try h("code")
        var link = URLComponents(string: "greenlight://pair")!
        link.queryItems = [.init(name: "url", value: c["url"] as? String), .init(name: "code", value: c["code"] as? String)]
        app.open(link.url!)
        see(app.staticTexts["Pair a host"])
        XCTAssertEqual(app.textFields["Address"].value as? String, c["url"] as? String)
        XCTAssertEqual(try h.phones, before, "a link alone pairs nothing")
    }

    func pair(_ target: HostControl? = nil) throws {
        try openPairLink(target)
        app.buttons["pair"].tap()
        XCTAssertTrue(app.buttons["pair"].waitForNonExistence(timeout: 15), "the pairing sheet stayed open")  // it covers the tabs
    }

    func see(_ e: XCUIElement, _ secs: TimeInterval = 15, line: UInt = #line) {
        XCTAssertTrue(e.waitForExistence(timeout: secs), "\(e) never showed\n\(app.debugDescription)", line: line)
    }

    func title(_ words: String, line: UInt = #line) {
        let t = app.staticTexts["title"]
        see(t, line: line)
        let ok = XCTWaiter.wait(for: [expectation(for: NSPredicate(format: "label == %@", words), evaluatedWith: t)], timeout: 15) == .completed
        XCTAssertTrue(ok, "the title is \(t.exists ? t.label : "gone"), not \(words)", line: line)
    }

    func shot(_ name: String) {
        let a = XCTAttachment(screenshot: app.screenshot())
        a.name = "shot-" + name
        a.lifetime = .keepAlways
        add(a)
    }

    func wait(note words: String, line: UInt = #line) {
        let n = app.descendants(matching: .any).matching(NSPredicate(format: "identifier == 'note' AND label CONTAINS %@", words)).firstMatch
        see(n, line: line)
    }

    /// What Apple's accessibility audit finds on this screen, all of it. `known`: what a new screen's own test says is right as it is, and why.
    /// `wide`: one line may grow in width alone, as in a button with a fixed height, and a navigation bar's title keeps its size.
    func audit(_ screen: String, _ look: String, wide: Bool = false, known: @escaping (XCUIAccessibilityAuditIssue) -> Bool = { _ in false }) throws -> [String] {
        var found = try issues([.contrast, .elementDetection, .hitRegion, .sufficientElementDescription, .textClipped, .trait]) { issue in
            let e = issue.element
            let fine = switch issue.auditType {
            case .contrast: e?.isEnabled == false || e?.label == "Cancel"  // a control that's off, and the system's own glass button
            case .textClipped: e?.elementType == .textField  // one line that scrolls
            case .sufficientElementDescription: e?.label == "127.0.0.1"  // the test host's address
            default: false
            }
            return fine || known(issue) ? nil : "\(screen)-\(look): \(issue.compactDescription) \(e.map { "[\($0.label)] \($0.frame)" } ?? "(\(issue.detailedDescription))")"
        }
        // Apple's own check calls every scaled token size "partially unsupported", so whether the words grow is measured
        let bars = wide ? Set(app.navigationBars.staticTexts.allElementsBoundByIndex.map(\.label)) : [], sizes = texts(try app.snapshot()).filter { !bars.contains($0.key) }
        if look == "large" {
            found += sizes.filter { let was = normal[screen]?[$0.key] ?? .zero; return $0.value.height < was.height * 1.3 && !(wide && $0.value.width >= was.width * 1.3) }
                .map { "\(screen): doesn't grow with the text size [\($0.key)]" }
        }
        if look == "dark" { normal[screen] = sizes }
        return found
    }

    /// Apple's audit, with what `say` makes of each issue (nil: nothing wrong). On a busy machine it gives up, or mixes up the text sizes it
    /// tries and finds words that belong to no element: it's asked three times, and what's really wrong is there each time.
    private func issues(_ types: XCUIAccessibilityAuditType, _ say: @escaping (XCUIAccessibilityAuditIssue) -> String?) throws -> [String] {
        for left in [2, 1, 0] {
            var found: [String] = [], unnamed = false
            do {
                try app.performAccessibilityAudit(for: types) { i in
                    if let s = say(i) { found.append(s); unnamed = unnamed || i.element == nil }
                    return true
                }
                if !unnamed || left == 0 { return found }
            } catch let e as NSError where e.code == -56 && left > 0 {}  // "Audit failed to complete in time"
        }
        return []
    }

    private func texts(_ e: XCUIElementSnapshot) -> [String: CGSize] {
        e.children.map(texts).reduce(e.elementType == .staticText ? [e.label: e.frame.size] : [:]) { $0.merging($1) { a, _ in a } }
    }

    /// `audit`, where words lie partly under what's fixed to the bottom of the screen (the tab bar, or Send above it). Their contrast can't be
    /// told until they're clear of it, so they're scrolled up and checked there: nothing found in the open is let off.
    func auditScrolled(_ screen: String, _ look: String) throws -> [String] {
        let edge = [app.tabBars.firstMatch, app.buttons["send"]].filter(\.exists).map(\.frame.minY).min() ?? .infinity
        var under: Set<String> = []
        var found = try audit(screen, look) { i in
            guard i.auditType == .contrast, let e = i.element, e.frame.maxY > edge else { return false }
            under.insert(e.label)
            return true
        }
        guard !under.isEmpty else { return found }
        app.swipeUp()
        for w in under {
            let e = app.descendants(matching: .any).matching(NSPredicate(format: "label == %@", w)).firstMatch
            let settled = Date.now + 5  // the swipe may still be moving the page
            while e.frame.maxY > edge, .now < settled {}
            if e.frame.maxY > edge { found.append("\(screen)-\(look): never clear of the bar [\(w)] \(e.frame)") }
        }
        found += try issues(.contrast) { i in
            i.element.flatMap { under.contains($0.label) ? "\(screen)-\(look): \(i.compactDescription) [\($0.label)] \($0.frame)" : nil }
        }
        app.swipeDown()
        return found
    }

    /// For the screens that scroll under the tab bar. Apple's audit takes the bar's colours for the words', so what it says about
    /// contrast is measured again in the picture; words that are wholly under a bar are looked at once they're scrolled into view.
    func readable() -> (XCUIAccessibilityAuditIssue) -> Bool {
        // the picture is taken when the audit speaks: it may have scrolled the page by then
        { i in i.auditType == .contrast && i.element.map { !$0.isHittable || self.contrast(self.app.screenshot().image, $0.frame) >= 4.5 } ?? false }
    }

    /// Four bytes a pixel (red, green, blue, unused) for this part of the picture.
    private func pixels(_ shot: UIImage, _ part: CGRect) -> [UInt8] {
        let r = part.applying(.init(scaleX: shot.scale, y: shot.scale)).integral
        guard let cut = shot.cgImage?.cropping(to: r) else { return [] }
        var px = [UInt8](repeating: 0, count: cut.width * cut.height * 4)
        guard let c = CGContext(data: &px, width: cut.width, height: cut.height, bitsPerComponent: 8, bytesPerRow: cut.width * 4, space: CGColorSpace(name: CGColorSpace.sRGB)!, bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue) else { return [] }
        c.draw(cut, in: CGRect(x: 0, y: 0, width: cut.width, height: cut.height))
        return px
    }

    /// The contrast between the commonest colour in this part of the picture and the one furthest from it, as WCAG counts it.
    private func contrast(_ shot: UIImage, _ part: CGRect) -> Double {
        let px = pixels(shot, part)
        guard !px.isEmpty else { return 0 }
        func linear(_ v: UInt8) -> Double { let s = Double(v) / 255; return s <= 0.04045 ? s / 12.92 : pow((s + 0.055) / 1.055, 2.4) }
        let light = stride(from: 0, to: px.count, by: 4).map { 0.2126 * linear(px[$0]) + 0.7152 * linear(px[$0 + 1]) + 0.0722 * linear(px[$0 + 2]) }
        guard let back = Dictionary(grouping: light, by: { ($0 * 500).rounded() }).max(by: { $0.value.count < $1.value.count })?.value.first else { return 0 }
        let ratios = light.map { (max($0, back) + 0.05) / (min($0, back) + 0.05) }.sorted()
        return ratios[ratios.count * 99 / 100]  // not the last few: one stray pixel isn't a letter
    }

    /// Drags a scrolling page and checks that content above the tab bar moved while every pixel behind and beside the tab bar stayed put.
    func stopsAtTabBar(_ name: String, down: Bool = false, line: UInt = #line) {
        let bar = app.tabBars.firstMatch.frame
        XCTAssertGreaterThan(bar.height, 20, "\(name): no tab bar", line: line)
        let screen = app.frame
        let above = CGRect(x: 0, y: screen.height * 0.25, width: screen.width, height: max(20, bar.minY - screen.height * 0.25 - 4))
        // Skip the top 16 pt bevel of the floating Liquid Glass pill, which refracts bright edges above bar.minY by up to ~19 RGB.
        let below = CGRect(x: 0, y: bar.minY + 16, width: screen.width, height: max(10, screen.maxY - bar.minY - 16))
        // Drag in the right margin gutter (inside the 16 pt horizontal padding) so the gesture never lands on a button or left-edge back swipe.
        let from = app.coordinate(withNormalizedOffset: .init(dx: 0.97, dy: down ? 0.40 : 0.60))
        let to = app.coordinate(withNormalizedOffset: .init(dx: 0.97, dy: down ? 0.60 : 0.40))
        func drag() { from.press(forDuration: 0.05, thenDragTo: to, withVelocity: .slow, thenHoldForDuration: 0.2); RunLoop.current.run(until: .now + 1.2) }
        if down { drag() }  // anchored at the bottom: pull earlier lines under the bar first
        let before = app.screenshot().image
        var after = before
        func changed(_ rect: CGRect) -> Double {
            let a = pixels(before, rect), b = pixels(after, rect)
            XCTAssertTrue(!a.isEmpty && a.count == b.count, "\(name): couldn't crop screenshot \(rect)", line: line)
            guard !a.isEmpty, a.count == b.count else { return 1 }
            var diff = 0
            for i in stride(from: 0, to: a.count, by: 4) {
                let dr = abs(Int(a[i]) - Int(b[i]))
                let dg = abs(Int(a[i + 1]) - Int(b[i + 1]))
                let db = abs(Int(a[i + 2]) - Int(b[i + 2]))
                if max(dr, max(dg, db)) > 6 { diff += 1 }
            }
            return Double(diff) / Double(a.count / 4)
        }
        for _ in 0..<2 {
            drag()
            after = app.screenshot().image
            if changed(above) > 0.01 { break }
        }
        shot("tabbar-" + name)
        XCTAssertGreaterThan(changed(above), 0.01, "\(name): page didn't scroll, so nothing was proved", line: line)
        XCTAssertLessThan(changed(below), 0.002, "\(name): scrolled content showed through or beside the tab bar", line: line)
    }

    /// Asks the host, or anything else that takes a moment, until it's so.
    func until(_ what: String, _ secs: TimeInterval = 30, line: UInt = #line, _ so: () throws -> Bool) throws {
        let end = Date.now + secs
        while try !so() {
            guard Date.now < end else { return XCTFail("never: \(what)", line: line) }
            RunLoop.current.run(until: .now + 0.3)
        }
    }
}
