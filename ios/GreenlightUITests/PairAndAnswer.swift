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
        title("Pair your host again")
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

    func testTwoQuestionsOneAfterTheOther() throws {
        try host.ask("job", mins: 20)
        try host.ask("long", mins: 5)
        launch()
        try pair()
        title("Two answers needed")
        app.buttons["Details for The nightly job failed twice. Run it again?"].tap()
        see(app.staticTexts["1 of 2"])
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Retry it'")).firstMatch.tap()
        shot("answer-first")
        app.buttons["Later"].tap()
        see(app.staticTexts["2 of 2"])
        XCTAssertFalse(app.buttons["send"].isEnabled, "the next question starts with nothing chosen")
        app.buttons["Later"].tap()
        title("Two answers needed")
        XCTAssertEqual(try host.answers, [])
    }

    func testWordsForAQuestionThatChangedWaitForYou() throws {
        let id = try host.ask("job")
        launch()
        try pair()
        title("One answer needed")
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Details for'")).firstMatch.tap()
        see(app.buttons["send"])
        XCTAssertFalse(app.buttons["Later"].exists, "there's no other question")
        let field = app.descendants(matching: .any).matching(NSPredicate(format: "label == 'Or answer in your own words' AND elementType IN {49, 52}")).firstMatch
        field.tap()
        field.typeText("Only the lint job")
        XCTAssertTrue(app.buttons["send"].isEnabled)
        try host("change", ["id": id])
        wait(note: "The question changed after you started typing")
        XCTAssertFalse(app.buttons["send"].isEnabled)
        shot("answer-moved")
        app.buttons["My words still fit"].tap()
        app.buttons["send"].tap()
        title("Nothing needs you")
        XCTAssertEqual(try host.answers, ["Only the lint job, phone"])
    }

    /// Whether your words still fit is asked only while they're what would be sent, and at the biggest text size it scrolls with the question.
    func testAPickedAnswerDoesntWaitForYourWords() throws {
        let id = try host.ask("job")
        launch()
        try pair()
        title("One answer needed")
        relaunch(["-UIPreferredContentSizeCategoryName", "UICTContentSizeCategoryAccessibilityXXXL"])
        title("One answer needed")
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Details for'")).firstMatch.tap()
        see(app.buttons["send"])
        let field = app.descendants(matching: .any).matching(NSPredicate(format: "label == 'Or answer in your own words' AND elementType IN {49, 52}")).firstMatch
        for _ in 0..<8 { if field.isHittable { break }; app.swipeUp(velocity: .slow) }
        field.tap()
        field.typeText("Only the lint job")
        try host("change", ["id": id])
        wait(note: "The question changed after you started typing")
        XCTAssertFalse(app.buttons["send"].isEnabled)
        let fits = app.buttons["My words still fit"], why = app.descendants(matching: .any)["note"].firstMatch, send = app.buttons["send"], bar = app.navigationBars.firstMatch
        XCTAssertTrue(app.keyboards.firstMatch.exists, "the keyboard leaves the least room; turn off the simulator's hardware keyboard")
        try until("all of the note in sight, since Send went off", 10) {  // Send's own background starts 16 above it
            fits.isHittable && why.frame.minY >= bar.frame.maxY && fits.frame.maxY <= send.frame.minY - 15 && send.frame.maxY <= app.keyboards.firstMatch.frame.minY
        }
        shot("answer-moved-largest")
        fits.coordinate(withNormalizedOffset: .init(dx: 0.5, dy: 0.5)).press(forDuration: 0.05, thenDragTo: app.coordinate(withNormalizedOffset: .init(dx: 0.5, dy: 0.95)))  // into the keyboard, which goes with it
        XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: 5), "the keyboard stayed, and it moves Send")
        func places() throws -> [CGFloat] {  // once nothing moves
            var last: [CGFloat] = [], now: [CGFloat] = []
            try until("the page still", 10) { (last, now) = (now, [why, fits, send].map(\.frame.minY)); return last == now }
            return now
        }
        let was = try places()
        app.swipeUp(velocity: .slow)
        let moved = zip(try places(), was).map { $0 - $1 }
        XCTAssertTrue(moved[0] < -20 && abs(moved[0] - moved[1]) < 1 && abs(moved[2]) < 1, "the words and their button scroll while Send stays: \(moved)")
        let pick = app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Retry it'")).firstMatch
        for _ in 0..<8 { if pick.isHittable { break }; app.swipeDown(velocity: .slow) }
        pick.tap()
        XCTAssertTrue(fits.waitForNonExistence(timeout: 5), "your words aren't what would be sent")
        XCTAssertFalse(why.exists)
        XCTAssertTrue(app.buttons["send"].isEnabled)
        app.buttons["send"].tap()
        title("Nothing needs you")
        XCTAssertEqual(try host.answers, ["Retry it, phone"])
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
        see(app.staticTexts["Not sent yet"])
        XCTAssertEqual(try host.answers, ["Retry it, phone"])
        shot("unsent")
        app.terminate()
        launch()  // it finds the question closed, by this very answer
        see(app.staticTexts.matching(NSPredicate(format: "label CONTAINS 'is settled. Your answer arrived'")).firstMatch)
        title("Nothing needs you")
        XCTAssertFalse(app.staticTexts["Not sent yet"].exists)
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
        see(app.staticTexts["Not sent yet"])
        XCTAssertEqual(try host.answers, [])
        try host("start")  // and it goes by itself
        title("Nothing needs you")
        XCTAssertEqual(try host.answers, ["Retry it, phone"])
    }

    func testMultiHostOrderingCollisionAndIndependentFailure() throws {
        // Same question ID on both hosts with different ages: mini is older (30m) than studio (5m)
        try host.ask("job", mins: 5, id: "abc-1")
        try host2.ask("long", mins: 30, id: "abc-1")
        launch()
        try pair(host)
        title("One answer needed")
        try pair(host2)
        title("Two answers needed")

        // Multi-host attribution shows host names and oldest-first ordering puts mini's question above studio's
        let miniAbout = app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS ', on mini'")).firstMatch
        let studioAbout = app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS ', on studio'")).firstMatch
        see(miniAbout)
        see(studioAbout)
        XCTAssertLessThan(miniAbout.frame.minY, studioAbout.frame.minY, "older question on mini appears first")

        // Answering studio routes only to studio and leaves mini's colliding-ID question intact
        app.buttons["Retry it"].tap()
        title("One answer needed")
        XCTAssertEqual(try host.answers, ["Retry it, phone"])
        XCTAssertEqual(try host2.answers, [])

        // Stopping studio shows studio's trouble while keeping mini healthy and answerable
        try host("stop")
        see(app.staticTexts["Can't reach studio"])
        app.buttons["Hosts"].tap()
        see(app.staticTexts["studio"])
        see(app.staticTexts["mini"])

        // Unpairing unreachable studio shows untold warning and leaves mini paired across relaunch
        app.buttons["Unpair studio"].tap()
        app.buttons["Unpair"].firstMatch.tap()
        wait(note: "couldn't be told")
        XCTAssertTrue(app.staticTexts["studio"].waitForNonExistence(timeout: 10))
        XCTAssertTrue(app.staticTexts["mini"].exists)
        app.terminate()
        launch()
        title("One answer needed")
    }

    func testRepairRevokesOldTokenAndAnswerScreenLiveUpdatesAndDelaySafety() throws {
        let q1 = try host.ask("job", mins: 20)
        try host.ask("long", mins: 5)
        launch()
        try pair()
        title("Two answers needed")

        // Re-pairing the same host revokes the prior device token (phones stays 1)
        try pair()
        title("Two answers needed")
        XCTAssertEqual(try host.phones, 1)

        // Pair Cancel is disabled while a delayed pair request is in flight
        try host("delay", ["secs": "2.0", "path": "/v1/pair"])
        let c = try host("code")
        var link = URLComponents(string: "greenlight://pair")!
        link.queryItems = [.init(name: "url", value: c["url"] as? String), .init(name: "code", value: c["code"] as? String)]
        app.open(link.url!)
        see(app.staticTexts["Pair a host"])
        app.buttons["pair"].tap()
        let cancel = app.buttons["Cancel"]
        XCTAssertTrue(cancel.exists)
        XCTAssertFalse(cancel.isEnabled, "Cancel must be disabled while pairing is in flight")
        XCTAssertTrue(app.staticTexts["Pair a host"].waitForNonExistence(timeout: 15))
        XCTAssertEqual(try host.phones, 1)

        // Answer screen live updates: changing question clears selection; settling on Mac shows gone view
        app.buttons["Details for The nightly job failed twice. Run it again?"].tap()
        see(app.buttons["send"])
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Retry it'")).firstMatch.tap()
        XCTAssertTrue(app.buttons["send"].isEnabled)
        try host("change", ["id": q1])
        see(app.staticTexts["The nightly job failed three times. Run it again?"])
        XCTAssertFalse(app.buttons["send"].isEnabled, "changing the question clears the selection")

        try host("answer", ["id": q1, "text": "Leave it"])
        see(app.staticTexts["This one is settled"])
        app.buttons["Back to Loft"].tap()
        title("One answer needed")

        // Delayed send + navigating back to Hosts must NOT pop Hosts when the answer completes
        try host("delay", ["secs": "2.0", "path": "/answer"])
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Details for'")).firstMatch.tap()
        see(app.buttons["send"])
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Throw it away'")).firstMatch.tap()
        app.buttons["send"].tap()
        app.navigationBars.buttons.firstMatch.tap()
        see(app.buttons["Hosts"])
        app.buttons["Hosts"].tap()
        see(app.staticTexts["studio"])
        // Wait past the 2s delayed answer completion and verify we are still on Hosts
        Thread.sleep(forTimeInterval: 3.0)
        XCTAssertTrue(app.staticTexts["Hosts"].exists, "completing a prior Answer must not pop an unrelated screen")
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
            found += try auditScrolled("loft", look)
            app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Details for'")).firstMatch.tap()
            see(app.buttons["send"])
            shot("answer-" + look)
            found += try auditScrolled("answer", look)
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
