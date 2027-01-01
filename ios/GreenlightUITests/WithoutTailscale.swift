import XCTest

/// What the app shows and keeps while no host can be reached.
@MainActor final class WithoutTailscale: PhoneTest {
    private func text(_ words: String) -> XCUIElement { app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS %@", words)).firstMatch }

    /// Paired, with one question on screen and goals under it, then cut off and opened again.
    private func cutOff() throws -> String {
        try host("board", ["name": "busy"])
        let id = try host.ask("job")
        launch()
        try pair()
        title("One answer needed")
        see(text("Remember who signed in"))
        app.tabBars.buttons["Center"].tap()
        see(text("receipts"))
        try host("stop")
        see(text("Can't reach studio"))
        relaunch(["-tailscale", "off"])
        title("Can't reach your host")
        return id
    }

    /// From an open workspace, which has no tab bar, to Chief.
    private func chief() {
        app.navigationBars.buttons.firstMatch.tap()
        see(app.tabBars.buttons["Chief"])
        app.tabBars.buttons["Chief"].tap()
    }

    private func hold() {
        app.buttons["Retry it"].tap()
        see(app.staticTexts["Not sent yet"])
        XCTAssertFalse(app.buttons["Retry it"].exists)
    }

    func testTheLastKnownStateIsDatedAndAnAnswerWaits() throws {
        _ = try cutOff()
        see(text("Tailscale is off on this iPhone"))
        see(text("Showing what it knew"))
        see(text("Your goals, "))
        XCTAssertFalse(text("Can't reach studio").exists, "one thing to put right, said once")
        shot("offline")
        hold()
        see(text("Your answer: Retry it. It sends when you're back"))
        shot("offline-held")
        app.tabBars.buttons["Center"].tap()
        see(text("Tailscale is off on this iPhone"))
        see(text("receipts"))
        shot("offline-center")

        relaunch(["-tailscale", "off"])  // it's still held after the app was closed
        see(app.staticTexts["Not sent yet"])
        XCTAssertEqual(try host.answers, [])
        try host("start")
        see(text("Answered: Retry it"))
        title("One goal ready for you")
        XCTAssertFalse(app.staticTexts["Not sent yet"].exists)
        XCTAssertEqual(try host.answers, ["Retry it, phone"])
    }

    func testAHeldAnswerIsNotSentToAChangedQuestion() throws {
        let id = try cutOff()
        hold()
        try host("change", ["id": id])
        try host("start")
        wait(note: "The question changed before your answer could be sent")
        see(app.staticTexts["The nightly job failed three times. Run it again?"])
        shot("held-changed")
        XCTAssertFalse(app.staticTexts["Not sent yet"].exists)
        XCTAssertEqual(try host.answers, [])
    }

    func testAHeldAnswerIsDroppedWhenAnotherCameFirst() throws {
        let id = try cutOff()
        hold()
        try host("answer", ["id": id, "text": "Leave it"])
        try host("start")
        see(text("is settled. Your answer arrived, or another came first."))
        XCTAssertFalse(app.staticTexts["Not sent yet"].exists)
        XCTAssertEqual(try host.answers, ["Leave it, mac"])
    }

    func testAnAnswerTakenBackIsNeverSent() throws {
        _ = try cutOff()
        hold()
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Take back your answer'")).firstMatch.tap()
        see(app.buttons["Retry it"])
        try host("start")
        title("One answer needed")
        RunLoop.current.run(until: .now + 3)
        XCTAssertEqual(try host.answers, [])
    }

    func testAWorkspaceAndChiefAreKeptToo() throws {
        try host("board", ["name": "busy"])
        try host("agent", ["asks": "picker"])
        launch()
        try pair()
        let hex = app.buttons.matching(NSPredicate(format: "label CONTAINS %@", "sign-in")).firstMatch
        app.tabBars.buttons["Center"].tap()
        see(hex)
        hex.tap()
        see(text("Where should sessions be kept?"))
        chief()
        let field = app.textViews.firstMatch.exists ? app.textViews.firstMatch : app.textFields.firstMatch
        see(field)
        field.tap()
        field.typeText("Where are we?")
        app.buttons["Send"].tap()
        see(app.buttons["Leave it"], 30)
        RunLoop.current.run(until: .now + 3)  // the finished reply is read once more

        XCUIDevice.shared.press(.home)
        RunLoop.current.run(until: .now + 61)
        try host("hold", ["path": "/v1/chief"])
        app.activate()  // the screen it left is an old one by now
        see(text("Checking now"), Self.showSecs)
        try host("hold", ["on": "no"])
        XCTAssertTrue(text("Checking now").waitForNonExistence(timeout: 20))

        app.terminate()
        RunLoop.current.run(until: .now + 61)  // long enough to say how old they are
        try host("hold", ["path": "/v1/center/"])
        relaunch([])
        app.tabBars.buttons["Center"].tap()
        see(hex)
        hex.tap()
        see(text("Checking now"), Self.showSecs)
        try host("hold", ["on": "no"])
        XCTAssertTrue(text("Checking now").waitForNonExistence(timeout: 20))
        XCTAssertFalse(text("Can't reach").exists)
        try host("delay", ["secs": "20", "path": "/v1/host"])  // the voice service: the conversation doesn't wait for it
        chief()
        see(text("Where are we?"), 8)
        XCTAssertTrue(text("Checking now").waitForNonExistence(timeout: 5), "it waits for the voice service")

        app.terminate()
        try host("late", ["path": "/v1/questions"])
        launch("-timeout", "60")
        app.tabBars.buttons["Center"].tap()
        see(hex)
        try until("the host has the questions request but hasn't answered") { try host.parked > 0 }
        XCTAssertFalse(text("Can't reach").exists)
        XCTAssertFalse(text("Connected over Tailscale").exists)
        try host("late", ["on": "no"])
        see(text("Connected over Tailscale"))

        // paired again with both open: they're stored anew, though the host has nothing new to say
        app.tabBars.buttons["Chief"].tap()
        see(text("Where are we?"))
        app.tabBars.buttons["Center"].tap()
        hex.tap()
        title("Remember who signed in")
        try pair { XCUIDevice.shared.system.open($0) }  // iOS hands the link to the app as it stands; `app.open` would start it again
        title("Remember who signed in")  // still open: the app wasn't started again
        RunLoop.current.run(until: .now + 3)
        chief()
        see(text("Where are we?"))
        RunLoop.current.run(until: .now + 3)

        try host("stop")
        relaunch(["-tailscale", "off"])
        title("Can't reach your host")
        app.tabBars.buttons["Chief"].tap()
        see(text("Where are we?"))
        see(text("Showing what it knew"))
        shot("offline-chief")
        app.tabBars.buttons["Center"].tap()
        see(hex)
        hex.tap()
        title("Remember who signed in")
        see(text("Showing what it knew"))
        XCTAssertFalse(text("Where should sessions be kept?").exists, "what its agent asks is read off its terminal")
        shot("offline-workspace")
    }

    func testOfflineReadsWell() throws {
        _ = try cutOff()
        var found: [String] = []
        for (look, args) in Self.looks {
            relaunch(args + ["-tailscale", "off"])
            title("Can't reach your host")
            if look == "dark" { hold() }
            see(app.staticTexts["Not sent yet"])
            shot("offline-" + look)
            found += try audit("offline", look, wide: true, known: readable())
        }
        XCTAssertEqual(found, [])
    }
}
