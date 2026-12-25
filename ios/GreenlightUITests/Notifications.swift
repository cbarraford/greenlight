import XCTest

/// Pushes, as the host sends them. The simulator can't start the Notify extension, so the app collects them and fills them in with
/// the same code (Push.swift). They use the pairing Notify reads and not one of their own.
@MainActor final class Notifications: PhoneTest {
    private let phone = XCUIApplication(bundleIdentifier: "com.apple.springboard")

    /// Paired and allowed to notify. Each test calls it: a check that fails inside an async `setUp` hangs XCTest for good.
    private func start() throws {
        vault = ""
        launch("-fresh", "1", "-pushes", host.base.absoluteString)
        try pair()
        let allow = phone.alerts.buttons["Allow"]  // asked once for each install
        if allow.waitForExistence(timeout: 5) { allow.tap() }
        title("Nothing needs you")
        try until("the host knows where to push") { try host("state")["pushes"] as? Int == 1 }
    }

    override func tearDown() async throws {
        phone.terminate()  // leaves Notification Center and the Lock Screen
    }

    func testAnswerFromTheLockScreen() throws {
        try start()
        lock()
        try host.ask("job")
        let n = notification("The nightly job failed twice")
        see(n, 30)
        attach("push-lock")
        open(n)
        XCTAssertTrue(phone.buttons["Leave it"].exists)
        XCTAssertTrue(phone.buttons["Remind me in an hour"].exists)
        attach("push-actions")
        phone.buttons["Retry it"].tap()
        try until("the answer is on the host") { try host.answers == ["Retry it, phone"] }
    }

    func testReplyInYourOwnWords() throws {
        try start()
        lock()
        try host.ask("job")
        let n = notification("The nightly job failed twice")
        see(n, 30)
        open(n)
        see(phone.buttons["Reply…"])
        phone.buttons["Reply…"].tap()
        phone.typeText("Only the lint job")
        phone.buttons["Send"].tap()
        try until("the answer is on the host") { try host.answers == ["Only the lint job, phone"] }
    }

    /// With the host out of reach the answer waits, and says so for as long as it does.
    func testAnAnswerWaitsForItsHostAndSaysSo() throws {
        try start()
        lock()
        try host.ask("job")
        let n = notification("The nightly job failed twice")
        see(n, 30)
        try host("stop")
        open(n)
        phone.buttons["Retry it"].tap()
        let waits = notification("Your answer isn't sent yet")
        see(waits, 30)
        attach("push-waiting")
        app.activate()  // not by a tap on it: that alone takes it down
        XCTAssertTrue(app.wait(for: .runningForeground, timeout: 15))
        see(app.staticTexts["Not sent yet"])
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Take back your answer'")).firstMatch.tap()
        XCTAssertTrue(app.staticTexts["Not sent yet"].waitForNonExistence(timeout: 15))
        lock()
        phone.swipeUp()  // the ones it has shown before are below
        XCTAssertTrue(notification("Your answer isn't sent yet").waitForNonExistence(timeout: 30))
        XCTAssertEqual(try host.answers, [])
    }

    func testAnAnswerOnTheMacTakesItDown() throws {
        try start()
        lock()
        let id = try host.ask("job")
        see(notification("The nightly job failed twice"), 30)
        try host("answer", ["id": id, "text": "Leave it"])
        XCTAssertTrue(notification("The nightly job failed twice").waitForNonExistence(timeout: 30))
    }

    func testAQuestionThatChangedTakesNoAnswer() throws {
        try start()
        lock()
        let id = try host.ask("job")
        let n = notification("The nightly job failed twice")
        see(n, 30)
        try host("change", ["id": id])
        open(n)
        phone.buttons["Retry it"].tap()
        see(notification("Your answer wasn't recorded"), 30)
        XCTAssertEqual(try host.answers, [])
    }

    func testATapOpensTheQuestionAndAMergeHasNoButton() throws {
        try start()
        XCUIDevice.shared.press(.home)
        try host.ask("merge")
        let n = notification("on your Mac")
        see(n, 30)
        attach("push-merge")
        n.tap()
        XCTAssertTrue(app.wait(for: .runningForeground, timeout: 15))
        see(app.staticTexts["Merge the search index rewrite?"])
        XCTAssertFalse(app.buttons["send"].exists)
    }

    // ----

    private func lock() {
        XCUIDevice.shared.perform(NSSelectorFromString("pressLockButton"))
    }

    /// Shows the buttons. A long press does that on a phone but not in the simulator; a swipe and View does it in both.
    private func open(_ n: XCUIElement) {
        for _ in 0..<6 {
            n.swipeLeft()
            let view = phone.buttons["View"]
            guard view.waitForExistence(timeout: 2) else { continue }  // the first swipe may only light a dimmed Lock Screen
            view.tap()
            if phone.buttons["Retry it"].waitForExistence(timeout: 6) { return }
        }
        XCTFail("the notification's buttons never showed")
    }

    private func notification(_ words: String) -> XCUIElement {
        phone.descendants(matching: .any).matching(NSPredicate(format: "identifier BEGINSWITH 'NotificationShortLookView' AND label CONTAINS %@", words)).firstMatch
    }

    private func attach(_ name: String) {
        let a = XCTAttachment(screenshot: XCUIScreen.main.screenshot())
        (a.name, a.lifetime) = ("shot-" + name, .keepAlways)
        add(a)
    }
}
