import XCTest

@MainActor final class PairAndAnswer: PhoneTest {
    // ---- pairing

    func testPairWithALinkAndAnswerInOneTap() throws {
        try host.ask("job")
        launch()
        see(app.staticTexts["Pair your first host"])
        shot("welcome")
        try pair()
        title("One answer needed")
        shot("loft")
        app.buttons["Retry it"].tap()
        title("Nothing needs you")
        see(app.staticTexts["Answered: Retry it"])
        XCTAssertLessThan(app.staticTexts["title"].frame.minX, 20, "a page with little on it still fills the screen")
        shot("answered")
        XCTAssertEqual(try host.answers, ["Retry it, phone"])
        app.terminate()  // the pairing outlives the app
        launch()
        title("Nothing needs you")
    }

    func testPairByTypingAndAWrongCode() throws {
        launch()
        app.buttons["Pair a host…"].tap()
        let c = try host("code"), code = try XCTUnwrap(c["code"] as? String)
        app.textFields["Address"].tap()
        app.typeText("http://studio.example.com")
        app.textFields["Code"].tap()
        app.typeText("AAAAA-AAAAA")
        app.buttons["pair"].tap()
        see(app.descendants(matching: .any)["note"])
        XCTAssertTrue(app.descendants(matching: .any)["note"].label.contains("https://"))
        XCTAssertLessThan(app.descendants(matching: .any)["note"].frame.maxY, app.buttons["pair"].frame.minY, "the keyboard doesn't cover the reason")
        shot("pair-problem")
        retype("Address", c["url"] as? String ?? "")
        app.buttons["pair"].tap()
        wait(note: "wrong, used or older")
        retype("Code", code.prefix(5) + "-" + code.suffix(5).lowercased())
        app.buttons["pair"].tap()
        title("Nothing needs you")
        XCTAssertEqual(try host.phones, 1)
    }

    private func retype(_ field: String, _ text: String) {
        let f = app.textFields[field]
        f.tap()
        f.typeText(String(repeating: XCUIKeyboardKey.delete.rawValue, count: (f.value as? String ?? "").count) + text)
    }

    func testUnpairHereAndRevokeThere() throws {
        launch()
        try pair()
        title("Nothing needs you")
        app.buttons["Hosts"].tap()
        see(app.staticTexts["studio"])
        shot("hosts")
        app.buttons["Unpair studio"].tap()
        app.buttons["Unpair"].firstMatch.tap()
        see(app.buttons["Pair another host…"])
        XCTAssertTrue(app.staticTexts["studio"].waitForNonExistence(timeout: 10))
        XCTAssertEqual(try host.phones, 0)
        app.navigationBars.buttons.firstMatch.tap()

        try pair()
        try host.ask("job")
        title("One answer needed")
        try host("revoke")
        see(app.staticTexts["studio no longer knows this iPhone"])
        XCTAssertFalse(app.buttons["Retry it"].exists, "a revoked phone shows no question")
        shot("revoked")
    }

    // ---- answering

    func testDetailsChooseThenSend() throws {
        try host.ask("long")
        launch()
        try pair()
        title("One answer needed")
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Details for'")).firstMatch.tap()
        see(app.buttons["send"])
        XCTAssertFalse(app.buttons["send"].isEnabled)
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Throw it away'")).firstMatch.tap()
        shot("answer")
        app.buttons["send"].tap()
        title("Nothing needs you")
        XCTAssertEqual(try host.answers, ["Throw it away and start again, phone"])
    }

    func testAChangedQuestionTakesNoAnswer() throws {
        let id = try host.ask("job")
        launch(poll: 600)
        try pair()
        title("One answer needed")
        try host("change", ["id": id])
        app.buttons["Retry it"].tap()
        wait(note: "The question changed")
        see(app.staticTexts["The nightly job failed three times. Run it again?"])
        shot("changed")
        XCTAssertEqual(try host.answers, [])
        app.buttons["Retry it"].tap()
        title("Nothing needs you")
        XCTAssertEqual(try host.answers, ["Retry it, phone"])
    }

    func testAnAnswerWhoseReplyIsLostCountsOnce() throws {
        try host.ask("job")
        launch(poll: 600)
        try pair()
        title("One answer needed")
        try host("cut")
        app.buttons["Retry it"].tap()
        wait(note: "may not have arrived")
        XCTAssertEqual(try host.answers, ["Retry it, phone"])
        shot("unsent")
        app.buttons["Retry it"].tap()
        title("Nothing needs you")
        XCTAssertEqual(try host.answers, ["Retry it, phone"])
    }

    func testAnsweredOnTheMacFirst() throws {
        let id = try host.ask("job")
        launch()
        try pair()
        title("One answer needed")
        try host("answer", ["id": id, "text": "Leave it"])
        title("Nothing needs you")  // it clears by itself

        app.terminate()
        let late = try host.ask("job")
        launch(poll: 600)
        title("One answer needed")
        try host("answer", ["id": late, "text": "Leave it"])
        app.buttons["Retry it"].tap()  // and a tap that comes late changes nothing
        see(app.staticTexts["That was already settled."])
        XCTAssertEqual(try host.answers, ["Leave it, mac", "Leave it, mac"])
    }

    func testAMergeStaysOnTheMac() throws {
        try host.ask("merge")
        launch()
        try pair()
        title("One answer needed")
        XCTAssertFalse(app.buttons["Merge it"].exists)
        shot("held")
        try host.ask("part")  // one of its choices is the Mac's, so the card shows none and opens them all
        title("Two answers needed")
        XCTAssertFalse(app.buttons["Retry it"].exists)
        app.buttons["Answer The release notes are ready. What next?"].tap()
        see(app.buttons["send"])
        shot("held-part")
    }

    func testAHostThatIsDownKeepsWhatWasKnown() throws {
        try host.ask("job")
        launch()
        try pair()
        title("One answer needed")
        try host("stop")
        see(app.staticTexts["Can't reach studio"])
        XCTAssertTrue(app.buttons["Retry it"].exists)
        shot("host-down")
        app.buttons["Retry it"].tap()
        wait(note: "may not have arrived")
        XCTAssertEqual(try host.answers, [])
        try host("start")
        XCTAssertTrue(app.staticTexts["Can't reach studio"].waitForNonExistence(timeout: 15))
        app.buttons["Retry it"].tap()
        title("Nothing needs you")
    }

    // ---- looks

    /// Every screen in dark and light, at the default and an accessibility text size, with Apple's accessibility audit.
    func testEveryScreenReadsWell() throws {
        try host.ask("long")
        try host.ask("job")
        launch()
        try pair()
        title("Two answers needed")
        var found: [String] = []
        for (look, args) in Self.looks {
            relaunch(args)
            title("Two answers needed")
            shot("loft-" + look)
            found += try audit("loft", look)
            app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Details for'")).firstMatch.tap()
            see(app.buttons["send"])
            shot("answer-" + look)
            found += try audit("answer", look)
            app.navigationBars.buttons.firstMatch.tap()
            app.buttons["Hosts"].tap()
            see(app.staticTexts["studio"])
            shot("hosts-" + look)
            found += try audit("hosts", look)
            app.buttons["Pair another host…"].tap()
            see(app.staticTexts["Pair a host"])
            shot("pair-" + look)
            found += try audit("pair", look)
        }
        XCTAssertEqual(found, [])
    }
}
