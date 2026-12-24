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
        see(text("Make sign-in faster"))
        app.tabBars.buttons["Center"].tap()
        see(text("receipts"))
        try host("stop")
        see(text("Can't reach studio"))
        relaunch(["-tailscale", "off"])
        title("Can't reach your host")
        return id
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
