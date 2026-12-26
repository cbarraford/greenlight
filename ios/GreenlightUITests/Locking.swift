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
        relaunch(["-lock", "yes"])
        title("One answer needed")
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Details for'")).firstMatch.tap()
        see(app.buttons["send"])
        XCUIDevice.shared.press(.home)
        app.activate()
        see(app.buttons["send"])
        app.buttons["send"].tap()  // the cover is gone, not just clear
    }
}
