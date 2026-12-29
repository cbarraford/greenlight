import XCTest

/// The Answers needed widget, added to the Home Screen from the gallery as a person adds it: what its buttons send and what a tap opens.
/// The widget runs outside the app and reads the pairing the app keeps, so these use that one and not a test's own.
@MainActor final class AnswersOnHome: PhoneTest {
    private let phone = XCUIApplication(bundleIdentifier: "com.apple.springboard")

    /// Also after a failure: a widget or an open gallery left behind would be in the next test's way.
    override func tearDown() {
        continueAfterFailure = true
        nonisolated(unsafe) let me = self  // XCTest calls this on the main thread; an async one that fails a check hangs it
        MainActor.assumeIsolated { me.removeWidgets() }
        super.tearDown()
    }

    func testTheMediumWidgetAnswersAndMovesOn() throws {
        let first = try XCTUnwrap(host("ask", ["name": "job", "mins": "20", "workspace": "nightly"])["id"] as? String)
        try host.ask("long", mins: 5)
        try ready("Two answers needed")
        try addWidget("Medium")
        see(widget("The nightly job failed twice"), 60)
        XCTAssertTrue(widget("1 of 2").exists)
        snap("answers-home-medium")

        widget("The nightly job failed twice").tap()  // beside the buttons: it opens the question and answers nothing
        see(app.staticTexts["1 of 2"])
        see(choice("Retry it"))
        XCTAssertEqual(try host.answers, [])

        XCUIDevice.shared.press(.home)
        app.terminate()  // or it hears of the change, and has the widget drawn again
        try host("change", ["id": first])  // the widget still shows the old words
        press(answer("Retry it"))
        see(widget("your answer wasn't sent"), 30)
        snap("answers-home-changed")
        XCTAssertEqual(try host.answers, [])
        see(widget("failed three times"), 30)

        press(answer("Retry it"))
        see(widget("Sent “Retry it”"), 30)
        snap("answers-home-sent")
        try until("the answer is on the host") { try host.answers == ["Retry it, phone"] }
        see(widget("The import finished with 14 rows"), 30)
        snap("answers-home-next")

        try host("stop")
        press(answer("Throw it away and start again"))
        see(widget("Can't reach studio"), 60)
        see(widget("As of "), 30)
        XCTAssertFalse(answer("Throw it away and start again").exists, "a host that's away can't be answered")
        snap("answers-home-away")
        try host("start")
        XCTAssertEqual(try host.answers, ["Retry it, phone"])
    }

    func testTheSmallWidgetOpensTheQuestionThenTheLoft() throws {
        let id = try host.ask("job")
        try ready("One answer needed")
        try addWidget("Small")
        let waiting = widget("1 answer needed")
        see(waiting, 60)
        snap("answers-home-small")
        waiting.tap()
        see(app.buttons["send"])
        see(choice("Retry it"))
        XCTAssertEqual(try host.answers, [])

        try host("answer", ["id": id, "text": "Leave it"])
        see(app.staticTexts["This one is settled"], 30)
        XCUIDevice.shared.press(.home)
        let clear = widget("Nothing needs you")
        see(clear, 60)
        clear.tap()
        title("Nothing needs you")
    }

    // ---- the Home Screen

    /// Pairs the app, and answers what iOS asks.
    private func ready(_ words: String) throws {
        vault = ""
        launch("-fresh", "1")
        try pair()
        title(words)
        let allow = phone.alerts.buttons["Allow"]
        if allow.waitForExistence(timeout: 8) { allow.tap() }  // asked once for each install, after the host first answers
        removeWidgets()  // one that a killed run left behind
    }

    private func widget(_ words: String) -> XCUIElement {
        phone.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS %@", words)).firstMatch
    }

    private func answer(_ label: String) -> XCUIElement {
        phone.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", label)).firstMatch
    }

    /// On the question's own page in the app, where an answer also says what it does.
    private func choice(_ label: String) -> XCUIElement {
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", label)).firstMatch
    }

    private func addWidget(_ size: String) throws {
        openGallery()
        try XCTUnwrap(found(), "the gallery never found Greenlight").tap()
        let add = phone.buttons.matching(NSPredicate(format: "label CONTAINS 'Add Widget'")).firstMatch
        see(add)
        // Its sizes are its pages, smallest first
        if size == "Medium" {
            phone.coordinate(withNormalizedOffset: CGVector(dx: 0.8, dy: 0.55))
                .press(forDuration: 0.05, thenDragTo: phone.coordinate(withNormalizedOffset: CGVector(dx: 0.15, dy: 0.55)))
            RunLoop.current.run(until: .now + 1)
        }
        snap("answers-gallery-\(size.lowercased())")
        add.tap()
        press(phone.buttons["Done"])
        let w = try XCTUnwrap(installed, "no widget on the Home Screen")
        XCTAssertEqual(w.frame.width > 220, size == "Medium", "another size was added: \(w.frame)")
    }

    /// Greenlight in the gallery, opened again when it isn't there: right after an install on a busy Mac it once stayed empty for a minute.
    private func found() -> XCUIElement? {
        for _ in 0..<5 {
            let search = phone.searchFields.firstMatch
            see(search)
            search.tap()
            search.typeText("Greenlight")
            // The search field and the app's icon behind the gallery say Greenlight too: the result is the one just under the field
            let named = phone.descendants(matching: .any).matching(NSPredicate(format: "label == 'Greenlight'")), edge = search.frame.maxY, end = Date.now + 15
            while Date.now < end {
                if let r = named.allElementsBoundByIndex.first(where: { $0.frame.minY >= edge && $0.frame.minY < edge + 150 && $0.isHittable }) { return r }
                RunLoop.current.run(until: .now + 0.5)
            }
            XCUIDevice.shared.press(.home)  // closes the gallery
            RunLoop.current.run(until: .now + 1)
            openGallery()
        }
        return nil
    }

    private func openGallery() {
        phone.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.75)).press(forDuration: 2)  // an empty part of the Home Screen
        press(phone.buttons["Edit"])
        press(phone.buttons["Add Widget"])
    }

    /// A widget of the app's, whatever it says: it has the app's name, as its icon has, and is wider.
    private var installed: XCUIElement? {
        phone.icons.matching(NSPredicate(format: "label == 'Greenlight'")).allElementsBoundByIndex.first { $0.frame.width > 120 }
    }

    private func removeWidgets() {
        XCUIDevice.shared.press(.home)  // closes the gallery too
        RunLoop.current.run(until: .now + 1)
        for _ in 0..<4 {
            guard var w = installed else { return }
            for _ in 0..<3 where w.frame.minX >= phone.frame.width {  // Home, pressed on the Home Screen, turns to its first page
                phone.swipeLeft()
                RunLoop.current.run(until: .now + 1)
                w = installed ?? w
            }
            w.press(forDuration: 1.5)
            press(phone.buttons["Remove Widget"])
            press(phone.alerts.buttons["Remove"])
            RunLoop.current.run(until: .now + 1)
        }
        XCTAssertNil(installed, "the widget is still on the Home Screen")
    }

    private func press(_ b: XCUIElement, line: UInt = #line) {
        XCTAssertTrue(b.comes(15), "\(b) never showed\n\(phone.debugDescription)", line: line)
        b.tap()
    }

    /// The whole screen: `shot` takes only the app's.
    private func snap(_ name: String) {
        let a = XCTAttachment(screenshot: XCUIScreen.main.screenshot())
        a.name = "shot-" + name
        a.lifetime = .keepAlways
        add(a)
    }
}
