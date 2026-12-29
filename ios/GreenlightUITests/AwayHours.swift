import XCTest

@MainActor final class AwayHours: PhoneTest {
    func testTheHostAndThePhoneKeepTheSameHours() throws {
        try host("away", ["start": "1200"])  // 8 PM, as the Mac app would set it
        launch()
        try pair()
        title("Nothing needs you")
        app.buttons["Hosts"].tap()
        let on = app.switches["Away hours"]
        see(on)
        if on.value as? String == "0" { on.switches.firstMatch.tap() }
        see(app.staticTexts["From"])
        shot("away")
        XCTAssertEqual(app.datePickers.count, 2)
        XCTAssertTrue(app.datePickers.firstMatch.debugDescription.contains("8:00"), "VoiceOver hears no time: \(app.datePickers.firstMatch.debugDescription)")
        try until("the host has them on, still from 8 PM") { let h = try host("away"); return h["enabled"] as? Bool == true && h["start"] as? Int == 1200 }
        on.switches.firstMatch.tap()
        try until("and off again") { try host("away")["enabled"] as? Bool == false }
        on.switches.firstMatch.tap()
        try until("and back on") { try host("away")["enabled"] as? Bool == true }
        on.switches.firstMatch.tap()  // off and on again, faster than a save takes
        on.switches.firstMatch.tap()
        on.switches.firstMatch.tap()
        try until("off, the last of three quick taps") { try host("away")["enabled"] as? Bool == false }
        on.switches.firstMatch.tap()
        try until("and on") { try host("away")["enabled"] as? Bool == true }
        on.switches.firstMatch.tap()  // and gone from the screen before the save starts
        app.navigationBars.buttons.firstMatch.tap()
        try until("off, though the screen was left at once") { try host("away")["enabled"] as? Bool == false }
        app.buttons["Hosts"].tap()
        see(on)
        on.switches.firstMatch.tap()
        try until("and on once more") { try host("away")["enabled"] as? Bool == true }
        try host("stop")
        on.switches.firstMatch.tap()
        wait(note: "isn't saved")
        try host("start")
        try until("off: the edit goes out once the host is back") { try host("away")["enabled"] as? Bool == false }
        XCTAssertTrue(app.staticTexts.matching(NSPredicate(format: "label CONTAINS %@", "isn't saved")).firstMatch.waitForNonExistence(timeout: 10))
        on.switches.firstMatch.tap()
        see(app.staticTexts["From"])
        // the time inside Apple's own picker has no element of its own; the lines above check it's read out
        XCTAssertEqual(try audit("away", "dark") { $0.auditType == .elementDetection && $0.element == nil }, [])  // last: Apple's audit leaves the time pickers deformed and the switch deaf
    }

    /// The hours save once a picker has been still for a while. Here that's a minute, so only leaving can have saved them.
    func testLeavingSavesAnEditStillWaiting() throws {
        try host("away", ["start": "1200"])
        launch(poll: 1, "-settle", "60000")
        try pair()
        title("Nothing needs you")
        app.buttons["Hosts"].tap()
        let on = app.switches["Away hours"]
        see(on)
        let was = try host("away")["enabled"] as? Bool
        on.switches.firstMatch.tap()
        app.navigationBars.buttons.firstMatch.tap()
        title("Nothing needs you")
        try until("the host has the edit") { try host("away")["enabled"] as? Bool == !(was ?? false) }
    }
}
