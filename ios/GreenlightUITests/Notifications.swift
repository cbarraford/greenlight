import XCTest

/// Pushes, as the host sends them. The simulator can't start the Notify extension, so the app collects them and fills them in with
/// the same code (Push.swift). They use the pairing Notify reads and not one of their own.
@MainActor final class Notifications: PhoneTest {
    private let phone = XCUIApplication(bundleIdentifier: "com.apple.springboard")

    /// Paired and allowed to notify. Each test calls it: a check that fails inside an async `setUp` hangs XCTest for good.
    private func start(remind: Int = 3600, lock: String = "yes") throws {
        vault = ""
        launch("-fresh", "1", "-pushes", host.base.absoluteString, "-remind", "\(remind)", "-lock", lock)
        try pair()
        allowNotifications()
        title("Nothing needs you")
        try until("the host knows where to push") { try host("state")["pushes"] as? Int == 1 }
    }

    private func allowNotifications() {
        let allow = phone.alerts.buttons["Allow"]  // asked once for each install
        if allow.waitForExistence(timeout: 5) { allow.tap() }
    }

    private static var ready = false

    /// iOS 27.3 never gives a token to an app that ran before its notification service was up, 40 seconds after a boot, as the unit
    /// tests do. Restarting SpringBoard clears that. Not in the class's `setUp`: a failure there skips every test and the run still passes.
    override func setUp() {
        super.setUp()
        nonisolated(unsafe) let test = self  // XCTest calls this on the main thread
        let ready = MainActor.assumeIsolated {
            if !Self.ready { Self.ready = test.restartSpringBoard() }
            return Self.ready
        }
        XCTAssertTrue(ready, "SpringBoard never came back")
    }

    /// A failed step doesn't end the test here, so a restart that recorded one isn't ready either, and the next `setUp` tries again.
    override func tearDown() {
        continueAfterFailure = true
        let failures = testRun?.totalFailureCount
        nonisolated(unsafe) let test = self
        let back = MainActor.assumeIsolated {
            Self.ready = false  // stays so if the restart ends early
            return test.restartSpringBoard()  // leaves Notification Center and the Lock Screen
        }
        let ready = back && testRun?.totalFailureCount == failures
        MainActor.assumeIsolated { Self.ready = ready }
        XCTAssertTrue(ready, "SpringBoard never came back")
        super.tearDown()
    }

    /// An app launched before it's back can freeze XCTest for good, and it counts as running well before then, so this waits for the Home
    /// Screen's icons. Not with `activate`: that fails the test after 30 seconds, which a busy Mac can take, and can't be retried.
    /// One look at the icons can time out too, after a minute or two, and that would end the test: here it only means looking again.
    private func restartSpringBoard() -> Bool {
        phone.terminate()
        guard phone.wait(for: .runningForeground, timeout: 120) else { return false }
        let stops = continueAfterFailure
        continueAfterFailure = true  // or a look that times out ends the test, expected or not
        defer { continueAfterFailure = stops }
        let mayFail = XCTExpectedFailure.Options()
        mayFail.isStrict = false
        let end = Date.now + 240
        var back = false
        while !back && Date.now < end {
            XCTExpectFailure("a busy SpringBoard", options: mayFail) { back = phone.icons.firstMatch.waitForExistence(timeout: 20) }
        }
        return back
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

    func testAPhoneThatLostItsPasscodeAnswersNothing() throws {
        try start(lock: "yes,none")
        lock()
        try host.ask("job")
        let n = notification("The nightly job failed twice")
        see(n, 30)
        open(n)
        phone.buttons["Retry it"].tap()
        see(notification("Your answer wasn't recorded"), 30)
        XCTAssertEqual(try host.answers, [])
    }

    /// iOS asks about notifications in an alert over everything, so the app asks for it only once it's open.
    func testNothingIsRegisteredBehindTheLock() throws {
        vault = ""
        try host("ask_first")
        launch("-fresh", "1", "-pushes", host.base.absoluteString)
        try pair()
        see(app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS 'Allow this phone on'")).firstMatch)
        app.terminate()
        try host("allow")
        relaunch(["-pushes", host.base.absoluteString, "-lock", "no,yes"])
        see(app.staticTexts["locked"])
        Thread.sleep(forTimeInterval: 4)
        XCTAssertFalse(phone.alerts.firstMatch.exists)
        XCTAssertEqual(try host("state")["pushes"] as? Int, 0, "the host was told where to push before anybody unlocked the app")
        app.buttons["unlock"].tap()
        allowNotifications()
        try until("the host knows where to push") { try host("state")["pushes"] as? Int == 1 }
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

    /// The app was asleep when both came, so the list it holds has neither.
    func testAnsweringOneLeavesTheOther() throws {
        try start()
        lock()
        try host.ask("long")
        let other = notification("The import finished")
        see(other, 30)
        try host.ask("job")
        let n = notification("The nightly job failed twice")
        see(n, 30)
        open(n)
        phone.buttons["Retry it"].tap()
        try until("the answer is on the host") { try host.answers == ["Retry it, phone"] }
        RunLoop.current.run(until: .now + 4)
        see(other)
    }

    func testAReminderComesBackAndOnlyForAnOpenQuestion() throws {
        try start(remind: 12)
        lock()
        let id = try host.ask("job")
        let n = notification("The nightly job failed twice")
        see(n, 30)
        for settled in [false, true] {
            open(n)
            phone.buttons["Remind me in an hour"].tap()
            XCTAssertTrue(n.waitForNonExistence(timeout: 8))
            if settled { try host("answer", ["id": id, "text": "Leave it"]) }
            XCTAssertEqual(n.waitForExistence(timeout: 25), !settled)
        }
    }

    func testAHostPairedAgainKnowsWhereToPush() throws {
        try start()
        try host("revoke")
        see(app.staticTexts["studio no longer knows this iPhone"])
        XCTAssertEqual(try host("state")["pushes"] as? Int, 0)
        try pair()
        try until("the host knows where to push again") { try host("state")["pushes"] as? Int == 1 }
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
