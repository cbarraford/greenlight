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

    private var normal: [String: [String: CGFloat]] = [:]  // each screen's words, and how tall they stand at the usual size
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
    func audit(_ screen: String, _ look: String, known: @escaping (XCUIAccessibilityAuditIssue) -> Bool = { _ in false }) throws -> [String] {
        var found: [String] = []
        try app.performAccessibilityAudit(for: [.contrast, .elementDetection, .hitRegion, .sufficientElementDescription, .textClipped, .trait]) { issue in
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
        // Apple's own check calls every scaled token size "partially unsupported", so whether the words grow is measured
        let heights = texts(try app.snapshot())
        if look == "large" { found += heights.filter { $0.value < (normal[screen]?[$0.key] ?? 0) * 1.3 }.map { "\(screen): doesn't grow with the text size [\($0.key)]" } }
        if look == "dark" { normal[screen] = heights }
        return found
    }

    private func texts(_ e: XCUIElementSnapshot) -> [String: CGFloat] {
        e.children.map(texts).reduce(e.elementType == .staticText ? [e.label: e.frame.height] : [:]) { $0.merging($1) { a, _ in a } }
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
