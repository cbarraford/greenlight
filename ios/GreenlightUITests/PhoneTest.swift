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

    /// The lock asks in every test, and hears yes unless the test says otherwise.
    private func arguments(poll: Int, _ more: [String]) -> [String] {
        (vault.isEmpty ? [] : ["-vault", vault]) + ["-poll", "\(poll)"] + more + (more.contains("-lock") ? [] : ["-lock", "yes"])
    }

    /// poll: seconds between refreshes. A long one keeps what's on screen while the host moves on.
    func launch(poll: Int = 1, _ more: String...) {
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

    /// Replaces what a field says, and waits until it says so: `typeText` can return while the simulator is still typing.
    func fill(_ field: String, _ text: String, line: UInt = #line) {
        let f = app.textFields[field]
        see(f, line: line)
        f.tap()
        let old = f.value as? String ?? "", had = old == f.placeholderValue ? "" : old
        if !had.isEmpty { f.coordinate(withNormalizedOffset: CGVector(dx: 0.95, dy: 0.5)).tap() }  // past the words, so the deletes start at their end
        f.typeText(String(repeating: XCUIKeyboardKey.delete.rawValue, count: had.count) + text)
        let ok = XCTWaiter.wait(for: [expectation(for: NSPredicate(format: "value == %@", text), evaluatedWith: f)], timeout: 15) == .completed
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
        XCTAssertTrue(app.buttons["pair"].waitForNonExistence(timeout: 15), "the pairing sheet stayed open")
        app.navigationBars.buttons.firstMatch.tap()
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

    private func elementFrames(_ e: XCUIElementSnapshot) -> [String: [CGRect]] {
        var out: [String: [CGRect]] = e.label.isEmpty ? [:] : ["\(e.elementType.rawValue)|\(e.label)": [e.frame]]
        for child in e.children {
            out.merge(elementFrames(child), uniquingKeysWith: +)
        }
        return out
    }

    /// `readable`, and only for what the top chrome or the bottom tab bar clips after scrolling.
    /// The tab bar's own words, and everything clear of both bars, stay under Apple's contrast check.
    /// On Xcode 27.2, `performAccessibilityAudit` can scroll a scrolled `ScrollView` back to the top
    /// mid-audit (or report pre-scroll frames against scrolled pixels); when an element's frame shifts
    /// from its pre-audit snapshot, `readsWell` measures it in the pictures.
    /// Words that stayed under a bar can't be: what `underTheBar` collected is measured by its caller once it's scrolled clear.
    func underBars(top: CGFloat) throws -> (XCUIAccessibilityAuditIssue) -> Bool {
        let preShot = app.screenshot().image
        let screen = CGRect(origin: .zero, size: preShot.size)
        let bar = app.tabBars.firstMatch.frame
        let own = Set(app.tabBars.buttons.allElementsBoundByIndex.map(\.label))
        let preFrames = elementFrames(try app.snapshot())
        let staticPrefix = "\(XCUIElement.ElementType.staticText.rawValue)|"
        let anchor: (label: String, y: CGFloat)? = preFrames
            .filter { $0.key.hasPrefix(staticPrefix) && $0.value.count == 1 && $0.value[0].minY >= top && $0.value[0].maxY <= bar.minY }
            .sorted { $0.key < $1.key }
            .first
            .map { (String($0.key.dropFirst(staticPrefix.count)), $0.value[0].minY) }
        return { i in
            guard i.auditType == .contrast, let e = i.element, !own.contains(e.label) else { return false }
            let liveFrame = e.frame
            let candidates = preFrames["\(e.elementType.rawValue)|\(e.label)"] ?? []
            let unchanged = candidates.contains { abs($0.minY - liveFrame.minY) <= 1 && abs($0.minX - liveFrame.minX) <= 1 }
            if unchanged || candidates.isEmpty {
                let visible = liveFrame.intersection(screen)  // words that weren't there before the audit are only in a new picture
                guard !e.isHittable || (!visible.isEmpty && self.contrast(unchanged ? preShot : self.app.screenshot().image, visible) >= 4.5) else { return false }
                return liveFrame.minY < top || liveFrame.intersects(bar)
            }
            let delta = anchor.map { a in
                let e = self.app.staticTexts[a.label].firstMatch
                return e.exists ? e.frame.minY - a.y : 0
            } ?? 0
            let moved = abs(delta) > 1
            guard let preFrame = candidates.first(where: { c in
                abs(c.minX - liveFrame.minX) <= 2 && abs(c.width - liveFrame.width) <= 2 && abs(c.height - liveFrame.height) <= 2
                    && (!moved || abs((c.minY + delta) - liveFrame.minY) <= 2)
            }) else { return false }
            let open = CGRect(x: 0, y: top, width: screen.width, height: max(0, bar.minY - top))
            return self.readsWell(was: preFrame, in: preShot, now: liveFrame, in: self.app.screenshot().image, hittable: e.isHittable, open: open, moved: moved)
        }
    }

    /// Whether the pictures prove that words which changed place read well: 4.5 or more wherever they can be seen, now and before.
    /// They can be seen if they can be touched, or if their middle is in the `open` between the bars, whatever else stops a tap.
    /// Words that can't be seen now (off the screen or under a bar) count by where they were, and only if the page is known to have
    /// `moved`: without that, the frame before may be another element's with the same label. No measurement is no proof.
    func readsWell(was: CGRect, in before: UIImage, now: CGRect, in after: UIImage, hittable: Bool, open: CGRect, moved: Bool) -> Bool {
        let visible = hittable || open.contains(CGPoint(x: now.midX, y: now.midY))
        let wasSeen = was.intersection(CGRect(origin: .zero, size: before.size)), seen = now.intersection(CGRect(origin: .zero, size: after.size))
        guard visible ? !seen.isEmpty : moved && !wasSeen.isEmpty else { return false }
        return (!visible || contrast(after, seen) >= 4.5) && (wasSeen.isEmpty || contrast(before, wasSeen) >= 4.5)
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

    /// Asks the host, or anything else that takes a moment, until it's so.
    func until(_ what: String, _ secs: TimeInterval = 30, line: UInt = #line, _ so: () throws -> Bool) throws {
        let end = Date.now + secs
        while try !so() {
            guard Date.now < end else { return XCTFail("never: \(what)", line: line) }
            RunLoop.current.run(until: .now + 0.3)
        }
    }
}
