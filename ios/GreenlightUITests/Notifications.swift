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

    /// A restart that recorded a failure isn't ready either, whether or not that ended it early, and the next `setUp` tries again.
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
    /// Nor with `waitForExistence`: a look that times out inside XCTest ends the test, and one it was told to expect passes without its
    /// steps. A snapshot that times out only throws, so this can look again.
    private func restartSpringBoard() -> Bool {
        app.terminate()  // one on a call outlives SpringBoard, and the next launch can then fail to end it ("Host is down")
        phone.terminate()
        guard phone.wait(for: .runningForeground, timeout: 120) else { return false }
        let end = Date.now + 240
        while Date.now < end {
            if let screen = try? phone.snapshot(), Self.hasIcon(screen) { return true }
            Thread.sleep(forTimeInterval: 1)
        }
        return false
    }

    private static func hasIcon(_ e: any XCUIElementSnapshot) -> Bool {
        e.elementType == .icon || e.children.contains(where: hasIcon)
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

    func testChiefWaitingForYourOKOpensChief() throws {
        try start()
        app.tabBars.buttons["Chief"].tap()
        let field = app.textViews.firstMatch.exists ? app.textViews.firstMatch : app.textFields.firstMatch
        see(field)
        field.tap()
        field.typeText("Please add a task, please wait")
        app.buttons["Send"].tap()
        see(app.buttons["Stop"])
        app.tabBars.buttons["Loft"].tap()
        XCUIDevice.shared.press(.home)
        try host("go")
        let n = notification("Chief needs your OK")
        see(n, 30)
        attach("push-chief")
        n.tap()
        XCTAssertTrue(app.wait(for: .runningForeground, timeout: 15))
        title("Chief")
        see(app.buttons["Allow once"])
    }

    /// Another host's question, opened from its banner during a Live Chat call: asking Chief about it goes to that host's conversation.
    func testAnotherHostsQuestionKeepsWhatWaited() throws {
        try openAnotherHostsQuestion { XCUIDevice.shared.press(.home) }
    }

    /// The same from a banner over Control Center, which leaves the call on until the question opens.
    func testAnotherHostsQuestionOverControlCenterKeepsWhatWaited() throws {
        try openAnotherHostsQuestion(callGoesOn: true) {
            phone.coordinate(withNormalizedOffset: .init(dx: 0.93, dy: 0.001)).press(forDuration: 0.1, thenDragTo: phone.coordinate(withNormalizedOffset: .init(dx: 0.93, dy: 0.6)))
        }
    }

    private func openAnotherHostsQuestion(callGoesOn: Bool = false, leave: () -> Void) throws {
        vault = ""
        launch("-fresh", "1", "-live-silent", "1", "-pushes", host2.base.absoluteString)
        try pair(host)
        allowNotifications()
        app.launchArguments.removeAll { $0 == "-fresh" }  // the link starts the app again, which would forget the first host
        try pair(host2)
        try until("the other host knows where to push") { try host2("state")["pushes"] as? Int == 1 }
        app.tabBars.buttons["Chief"].tap()
        see(app.buttons["Live Chat"])
        app.buttons["Live Chat"].tap()
        try until("the call says Listening") { app.staticTexts["call-state"].label.hasPrefix("Listening") }
        try host("say", ["words": "Look at search, please wait"])
        try until("Chief started") { try host.heard == 1 }
        try host("say", ["words": "And receipts"])
        see(app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS 'Next: “And receipts”'")).firstMatch)
        leave()  // no banner shows over an app in use
        try host2.ask("job")
        let n = notification("The nightly job failed twice")
        see(n, 30)
        if callGoesOn { XCTAssertTrue(app.staticTexts["call-state"].exists, "the call is still on") }
        n.tap()
        see(app.buttons["Ask Chief about this…"])
        app.buttons["Ask Chief about this…"].tap()
        see(app.buttons["Host: mini"])
        app.buttons["Host: mini"].tap()
        app.buttons["studio"].tap()
        see(app.buttons["Host: studio"])
        let field = app.textViews.firstMatch.exists ? app.textViews.firstMatch : app.textFields.firstMatch
        XCTAssertEqual(field.value as? String, "And receipts", "what waited is back in that host's message field")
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

    /// The screen once it stops moving, or as it is after 10 looks: iOS slides a notification in, slowly on a busy Mac, and it counts as there from the start.
    private func attach(_ name: String) {
        var now = XCUIScreen.main.screenshot()
        for _ in 0..<10 {
            Thread.sleep(forTimeInterval: 1)
            let last = now.pngRepresentation
            now = XCUIScreen.main.screenshot()
            if now.pngRepresentation == last { break }
        }
        let a = XCTAttachment(screenshot: now)
        (a.name, a.lifetime) = ("shot-" + name, .keepAlways)
        add(a)
    }
}
