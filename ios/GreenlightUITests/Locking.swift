import XCTest

@MainActor final class Locking: PhoneTest {
    func testNothingShowsUntilItsYou() throws {
        try host.ask("job")
        launch()
        try pair()
        title("One answer needed")
        var found: [String] = []
        for (look, args) in Self.looks {
            relaunch(args + ["-lock", "no"])
            see(app.staticTexts["locked"])
            XCTAssertFalse(app.staticTexts["title"].exists || app.buttons["Retry it"].exists, "what's under the cover can be read")
            shot("locked-" + look)
            found += try audit("locked", look)
        }
        app.buttons["unlock"].tap()  // still not you
        see(app.staticTexts["locked"])
        XCTAssertFalse(app.staticTexts["title"].exists)
        relaunch(["-lock", "none"])
        wait(note: "has no passcode")
        shot("locked-no-passcode")
        XCTAssertEqual(found, [])
    }

    func testItOpensForYouAndCoversWhatYouWereTyping() throws {
        try host.ask("job")
        launch()
        try pair()
        title("One answer needed")  // the pairing is saved: `pair` only taps, and a relaunch before that finds no host
        // Launch consumes `yes`; a quick return must stay open (not consume `no`); waiting past `-away` asks and consumes `no`, then Unlock consumes `yes`.
        relaunch(["-lock", "yes,no,yes", "-away", "10"])
        title("One answer needed")
        app.buttons["Hosts"].tap()
        see(app.buttons["Pair another host…"])
        app.buttons["Pair another host…"].tap()
        let address = app.textFields["Address"]
        let code = app.textFields["Code"]
        see(address)
        address.tap()
        app.typeText("https://draft.example.com")
        code.tap()
        app.typeText("ABCDE-FGHJK")

        XCUIDevice.shared.press(.home)
        app.activate()
        see(address)
        XCTAssertFalse(app.staticTexts["locked"].exists, "a quick return must not re-authenticate")
        XCTAssertEqual(address.value as? String, "https://draft.example.com")
        XCTAssertEqual(code.value as? String, "ABCDE-FGHJK")

        XCUIDevice.shared.press(.home)
        Thread.sleep(forTimeInterval: 12.0)
        app.activate()
        see(app.staticTexts["locked"])
        XCTAssertFalse(address.exists || app.buttons["pair"].exists, "the cover must hide a presented sheet and its fields")

        app.buttons["unlock"].tap()
        XCTAssertTrue(app.staticTexts["locked"].waitForNonExistence(timeout: 10))
        see(address)
        XCTAssertEqual(address.value as? String, "https://draft.example.com")
        XCTAssertEqual(code.value as? String, "ABCDE-FGHJK")
        app.buttons["Cancel"].tap()
        XCTAssertTrue(address.waitForNonExistence(timeout: 10))
    }
}
