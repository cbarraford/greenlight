import XCTest

/// The host's side of a test: tests/ios_fixture.py's `Control`.
struct HostControl {
    let base: URL
    init(envKey: String = "GL_CONTROL", env: [String: String] = ProcessInfo.processInfo.environment) {
        let all = (env[envKey] ?? "").split(separator: ",")
        // One host for each simulator the tests are spread over, and xcodebuild names those "Clone 2 of …". Without one of its own a test fails, not shares.
        let name = (env["SIMULATOR_DEVICE_NAME"] ?? "").split(separator: " ")
        let mine: Int
        if name.first == "Clone" {
            mine = name.dropFirst().first.flatMap { Int($0) } ?? 0
        } else {
            mine = all.count == 1 ? 1 : 0
        }
        base = (all.indices.contains(mine - 1) ? URL(string: String(all[mine - 1])) : nil) ?? URL(string: "http://127.0.0.1:1")!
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
    var delaying: Bool { get throws { try self("state")["delaying"] as? Bool ?? true } }  // the request that `delay` holds hasn't come yet
    var holding: Int { get throws { try self("state")["holding"] as? Int ?? -1 } }  // requests currently parked in `hold`
    var parked: Int { get throws { try self("state")["parked"] as? Int ?? -1 } }  // looks at Chief that `late` holds
    var phones: Int { get throws { try self("state")["phones"] as? Int ?? -1 } }
}

struct Refused: Error, CustomStringConvertible { let description: String }

/// Parallel simulators must each pick their own host, and fail closed instead of sharing one.
final class HostControlTests: XCTestCase {
    func testPicksOwnHostOrFailsClosed() {
        let one = "http://127.0.0.1:1111", two = "http://127.0.0.1:2222", pair = "\(one),\(two)", dead = "http://127.0.0.1:1"
        XCTAssertEqual(HostControl(env: ["GL_CONTROL": one]).base.absoluteString, one)
        XCTAssertEqual(HostControl(env: ["GL_CONTROL": one, "SIMULATOR_DEVICE_NAME": "gl-ws"]).base.absoluteString, one)
        XCTAssertEqual(HostControl(env: ["GL_CONTROL": one, "SIMULATOR_DEVICE_NAME": "Clone 1 of gl-ws"]).base.absoluteString, one)
        XCTAssertEqual(HostControl(env: ["GL_CONTROL": one, "SIMULATOR_DEVICE_NAME": "Clone 2 of gl-ws"]).base.absoluteString, dead)
        XCTAssertEqual(HostControl(env: ["GL_CONTROL": pair, "SIMULATOR_DEVICE_NAME": "Clone 1 of gl-ws"]).base.absoluteString, one)
        XCTAssertEqual(HostControl(env: ["GL_CONTROL": pair, "SIMULATOR_DEVICE_NAME": "Clone 2 of gl-ws"]).base.absoluteString, two)
        XCTAssertEqual(HostControl(env: ["GL_CONTROL": pair, "SIMULATOR_DEVICE_NAME": "Clone 3 of gl-ws"]).base.absoluteString, dead)
        for bad in ["", "gl-ws", "Clone", "Clone two of gl-ws", "Clone 0 of gl-ws", "Clone -1 of gl-ws"] {
            XCTAssertEqual(HostControl(env: ["GL_CONTROL": pair, "SIMULATOR_DEVICE_NAME": bad]).base.absoluteString, dead, bad)
        }
        XCTAssertEqual(HostControl(env: ["GL_CONTROL": pair]).base.absoluteString, dead)
        XCTAssertEqual(HostControl(env: ["GL_CONTROL": "http://127.0.0.1:bad"]).base.absoluteString, dead)
        XCTAssertEqual(HostControl(env: ["GL_CONTROL": "\(one),http://127.0.0.1:bad", "SIMULATOR_DEVICE_NAME": "Clone 2 of gl-ws"]).base.absoluteString, dead)
    }
}

/// Nothing but the fixture's own option gives a screen longer than 15 s.
final class ShowSecsTests: XCTestCase {
    func testFifteenSecondsUnlessTheFixtureSaysMore() {
        XCTAssertEqual(PhoneTest.showLimit([:]), 15)
        XCTAssertEqual(PhoneTest.showLimit(["GL_SHOW_SECS": "", "GITHUB_ACTIONS": "true"]), 15)
        XCTAssertEqual(PhoneTest.showLimit(["GL_SHOW_SECS": "30"]), 30)
        for bad in ["0", "31", "inf", "nan", "long"] { XCTAssertEqual(PhoneTest.showLimit(["GL_SHOW_SECS": bad]), 15, bad) }
    }
}

extension XCUIElement {
    // XCTest's own waits first look after a whole second, and mostly what they wait for is there already
    func comes(_ secs: TimeInterval) -> Bool { exists || waitForExistence(timeout: secs) }
    func goes(_ secs: TimeInterval) -> Bool { !exists || waitForNonExistence(timeout: secs) }
}

/// What the tests of every screen share: empty hosts for each test, and an app that has never been paired.
@MainActor class PhoneTest: XCTestCase {
    /// How long anything may take to show, unless a test says otherwise: 15 s, or what ios_fixture.py's --show-secs asked for.
    static let showSecs = showLimit(ProcessInfo.processInfo.environment)
    nonisolated static func showLimit(_ env: [String: String]) -> TimeInterval {
        env["GL_SHOW_SECS"].flatMap(TimeInterval.init).flatMap { (15...30).contains($0) ? $0 : nil } ?? 15
    }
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

    /// The lock asks in every test, and hears yes unless the test says otherwise.
    private func arguments(poll: Double, _ more: [String]) -> [String] {
        (vault.isEmpty ? [] : ["-vault", vault]) + ["-poll", "\(poll)", "-still", "yes"] + more + (more.contains("-lock") ? [] : ["-lock", "yes"])
    }

    /// poll: seconds between refreshes. A long one keeps what's on screen while the host moves on.
    func launch(poll: Double = 1, _ more: String...) {
        app.launchArguments = arguments(poll: poll, more)
        app.launch()
    }

    private var normal: [String: [String: CGSize]] = [:]  // each screen's words, and their size at the usual text size
    /// Dark, light, and an accessibility text size: what every screen is looked at in.
    static let looks = [("dark", ["-look", "dark"]), ("light", ["-look", "light"]), ("large", ["-look", "dark", "-UIPreferredContentSizeCategoryName", "UICTContentSizeCategoryAccessibilityL"])]

    func relaunch(_ args: [String]) {
        app.terminate()
        app.launchArguments = arguments(poll: 1, args)
        app.launch()
    }

    /// open: how the link gets to the app. By default the app starts again with it.
    func openPairLink(_ target: HostControl? = nil, open: ((URL) -> Void)? = nil) throws {
        let h = target ?? host
        let before = try h.phones
        let c = try h("code")
        var link = URLComponents(string: "greenlight://pair")!
        link.queryItems = [.init(name: "url", value: c["url"] as? String), .init(name: "code", value: c["code"] as? String)]
        if let open { open(link.url!) } else { app.open(link.url!) }
        see(app.staticTexts["Pair a host"])
        XCTAssertEqual(app.textFields["Address"].value as? String, c["url"] as? String)
        XCTAssertEqual(try h.phones, before, "a link alone pairs nothing")
    }

    func pair(_ target: HostControl? = nil, open: ((URL) -> Void)? = nil) throws {
        try openPairLink(target, open: open)
        let button = app.buttons["pair"]
        try until("pairing button ready", Self.showSecs) { button.isEnabled && button.isHittable }
        button.tap()
        XCTAssertTrue(app.buttons["pair"].goes(Self.showSecs), "the pairing sheet stayed open")  // it covers the tabs
    }

    /// Replaces what a field says, and waits until it says so: `typeText` can return while the simulator is still typing.
    func fill(_ field: String, _ text: String, line: UInt = #line) {
        let f = app.textFields[field]
        see(f, line: line)
        f.tap()
        let old = f.value as? String ?? "", had = old == f.placeholderValue ? "" : old
        if !had.isEmpty { f.coordinate(withNormalizedOffset: CGVector(dx: 0.95, dy: 0.5)).tap() }  // past the words, so the deletes start at their end
        f.typeText(String(repeating: XCUIKeyboardKey.delete.rawValue, count: had.count) + text)
        let ok = f.value as? String == text || XCTWaiter.wait(for: [expectation(for: NSPredicate(format: "value == %@", text), evaluatedWith: f)], timeout: Self.showSecs) == .completed
        XCTAssertTrue(ok, "\(field) says \(f.value ?? "nothing"), not \(text)", line: line)
    }

    /// Pairs again without leaving the running app, from the Loft. Opening a link starts it afresh in a test, and what it held in memory is gone.
    func pairByHand() throws {
        app.buttons["Hosts"].tap()
        app.buttons["Pair another host…"].tap()
        let c = try host("code")
        fill("Address", try XCTUnwrap(c["url"] as? String))
        fill("Code", try XCTUnwrap(c["code"] as? String))
        app.buttons["pair"].tap()
        XCTAssertTrue(app.buttons["pair"].goes(Self.showSecs), "the pairing sheet stayed open")
        app.navigationBars.buttons.firstMatch.tap()
    }

    func see(_ e: XCUIElement, _ secs: TimeInterval = showSecs, line: UInt = #line) {
        XCTAssertTrue(e.comes(secs), "\(e) never showed\n\(app.debugDescription)", line: line)
    }

    func title(_ words: String, line: UInt = #line) {
        let wanted = app.staticTexts.matching(NSPredicate(format: "identifier == 'title' AND label == %@", words)).firstMatch
        guard !wanted.comes(Self.showSecs) else { return }
        let t = app.staticTexts["title"].firstMatch
        XCTFail("the title is \((try? t.snapshot())?.label ?? "gone"), not \(words)", line: line)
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
        var found: [String] = []
        // Clipped text goes last, on its own: that check changes the text size, which scrolls the page to its top, and contrast is measured where the words were
        for kinds: XCUIAccessibilityAuditType in [[.contrast, .elementDetection, .hitRegion, .sufficientElementDescription, .trait], .textClipped] {
            try app.performAccessibilityAudit(for: kinds) { issue in
                let e = issue.element
                let fine = switch issue.auditType {
                case .contrast: e?.isEnabled == false || e?.label == "Cancel"  // a control that's off, and the system's own glass button
                case .textClipped: e?.elementType == .textField  // one line that scrolls
                case .sufficientElementDescription: e?.label == "127.0.0.1"  // the test host's address
                default: false
                }
                if !fine && !known(issue) { found.append("\(screen)-\(look): \(issue.compactDescription) \(e.map { "[\($0.label)] \($0.frame)" } ?? "")") }
                return true
            }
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
            if !e.exists || !e.isHittable || e.frame.maxY > edge { found.append("\(screen)-\(look): never clear of the bar [\(w)] \(e.frame)") }
        }
        try app.performAccessibilityAudit(for: .contrast) { i in
            if let e = i.element, under.contains(e.label) { found.append("\(screen)-\(look): \(i.compactDescription) [\(e.label)] \(e.frame)") }
            return true
        }
        app.swipeDown()
        return found
    }

    /// For the screens that scroll under the tab bar. Apple's audit takes the bar's colours for the words', so what it says about
    /// contrast is measured again in the picture; words that are wholly under a bar are looked at once they're scrolled into view.
    func readable() -> (XCUIAccessibilityAuditIssue) -> Bool {
        let shot = app.screenshot().image
        return { i in i.auditType == .contrast && i.element.map { !$0.isHittable || self.contrast(shot, $0.frame) >= 4.5 } ?? false }
    }

    /// `readable`, and only for what the tab bar lies over. The bar's own words, and everything clear of it, are Apple's to judge.
    /// `covered` records each exempted element so the caller can scroll it clear of the bar and audit it directly.
    func underTheBar(_ covered: @escaping (XCUIElement) -> Void = { _ in }) -> (XCUIAccessibilityAuditIssue) -> Bool {
        let fine = readable(), bar = app.tabBars.firstMatch.frame, own = Set(app.tabBars.buttons.allElementsBoundByIndex.map(\.label))
        return { i in
            guard fine(i), let e = i.element, !e.label.isEmpty, e.frame.intersects(bar), !own.contains(e.label) else { return false }
            covered(e)
            return true
        }
    }

    /// `readable`, and only for what the top chrome or the bottom tab bar clips after scrolling.
    /// The tab bar's own words, and everything clear of both bars, stay under Apple's contrast check.
    func underBars(top: CGFloat) -> (XCUIAccessibilityAuditIssue) -> Bool {
        let fine = readable(), bar = app.tabBars.firstMatch.frame, own = Set(app.tabBars.buttons.allElementsBoundByIndex.map(\.label))
        return { i in
            guard fine(i), let e = i.element, !own.contains(e.label) else { return false }
            return e.frame.minY < top || e.frame.intersects(bar)
        }
    }

    /// This part of the picture, four bytes a pixel: red, green, blue and nothing.
    private func pixels(_ shot: UIImage, _ part: CGRect) -> [UInt8] {
        let r = part.applying(.init(scaleX: shot.scale, y: shot.scale)).integral
        guard let cut = shot.cgImage?.cropping(to: r) else { return [] }
        var px = [UInt8](repeating: 0, count: cut.width * cut.height * 4)
        guard let c = CGContext(data: &px, width: cut.width, height: cut.height, bitsPerComponent: 8, bytesPerRow: cut.width * 4, space: CGColorSpace(name: CGColorSpace.sRGB)!, bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue) else { return [] }
        c.draw(cut, in: CGRect(x: 0, y: 0, width: cut.width, height: cut.height))
        return px
    }

    /// How many pixels of the tab bar are the amber of "needs you", and how many the system's red.
    func badge() -> (amber: Int, red: Int) {
        let px = pixels(app.screenshot().image, app.tabBars.firstMatch.frame)
        return stride(from: 0, to: px.count, by: 4).reduce(into: (0, 0)) { n, i in
            guard px[i] > 220, px[i + 2] < 100 else { return }
            if (130...175).contains(px[i + 1]) { n.0 += 1 } else if px[i + 1] < 100 { n.1 += 1 }
        }
    }

    /// The contrast between the commonest colour in this part of the picture and the one furthest from it, as WCAG counts it.
    func contrast(_ shot: UIImage, _ part: CGRect) -> Double {
        let px = pixels(shot, part)
        func linear(_ v: UInt8) -> Double { let s = Double(v) / 255; return s <= 0.04045 ? s / 12.92 : pow((s + 0.055) / 1.055, 2.4) }
        let light = stride(from: 0, to: px.count, by: 4).map { 0.2126 * linear(px[$0]) + 0.7152 * linear(px[$0 + 1]) + 0.0722 * linear(px[$0 + 2]) }
        guard let back = Dictionary(grouping: light, by: { ($0 * 500).rounded() }).max(by: { $0.value.count < $1.value.count })?.value.first else { return 0 }
        let ratios = light.map { (max($0, back) + 0.05) / (min($0, back) + 0.05) }.sorted()
        return ratios[ratios.count * 99 / 100]  // not the last few: one stray pixel isn't a letter
    }

    private func staticTextFrames(_ e: XCUIElementSnapshot) -> [CGRect] {
        e.children.flatMap(staticTextFrames) + (e.elementType == .staticText ? [e.frame] : [])
    }

    /// Scrolls on until no line is half under the status bar, where iOS blurs it.
    func clearOfTheClock() {
        let bar = XCUIApplication(bundleIdentifier: "com.apple.springboard").statusBars.firstMatch.frame.maxY
        for _ in 0..<12 {
            let frames = (try? staticTextFrames(app.snapshot())) ?? []
            guard frames.contains(where: { $0.minY < bar && $0.maxY > bar - 24 }) else { return }
            let from = app.coordinate(withNormalizedOffset: .init(dx: 0.5, dy: 0.6))
            from.press(forDuration: 0.05, thenDragTo: from.withOffset(.init(dx: 0, dy: -24)), withVelocity: .slow, thenHoldForDuration: 0.2)
        }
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
