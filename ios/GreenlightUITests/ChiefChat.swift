import XCTest

/// Chief: this phone's own conversation. The host runs the real chat.py, with a stand-in for claude (tests/chief_standin.py).
@MainActor final class ChiefChat: PhoneTest {
    private func text(_ words: String) -> XCUIElement { app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS %@", words)).firstMatch }

    private func chief() throws {
        launch()
        try pair()
        app.tabBars.buttons["Chief"].tap()
        title("Chief")
    }

    private func write(_ words: String) {
        let field = app.textViews.firstMatch.exists ? app.textViews.firstMatch : app.textFields.firstMatch
        field.tap()
        field.typeText(words)
        app.buttons["Send"].tap()
    }

    func testAReplyStreamsInAndItsChoicesAreButtons() throws {
        try chief()
        see(text("Ask about your goals"))
        shot("chief-empty")
        write("Where are we? please wait")
        see(text("Looking at"))
        see(app.buttons["Stop"])
        XCTAssertFalse(app.buttons["Start over"].exists, "not while Chief is answering")
        shot("chief-running")
        try host("go")
        see(app.buttons["Start it again"])
        XCTAssertFalse(app.buttons["Stop"].exists)
        see(text("2 steps"))
        shot("chief")
        app.buttons["Leave it"].tap()
        see(text("You: Leave it"))
        try until("Chief heard the choice") { try host.heard == 2 }
        try until("Chief has finished") { app.buttons["Start over"].exists && app.buttons["Start over"].isEnabled }
        app.buttons["Start over"].tap()
        see(text("This conversation is forgotten"))
        let sure = app.buttons.matching(NSPredicate(format: "label == 'Start over'"))  // the one behind the question can't be tapped
        try until("the question has slid in") { sure.allElementsBoundByIndex.contains { $0.isHittable } }
        sure.allElementsBoundByIndex.first { $0.isHittable }?.tap()
        see(text("Ask about your goals"))
    }

    func testAllowAndDeny() throws {
        try chief()
        write("Please add a task")
        see(text("Chief needs your OK"))
        see(text("echo hello-from-run"))
        shot("chief-approval")
        app.buttons["Allow once"].tap()
        see(text("You allowed echo hello-from-run"))
        see(text("Looking at it."))
        XCTAssertEqual(try host.heard, 2)
        write("Now add a task again")
        see(app.buttons["Deny"])
        app.buttons["Deny"].tap()
        see(text("Denied"))
        XCTAssertFalse(app.buttons["Allow once"].exists)
        XCTAssertEqual(try host.heard, 3, "a no starts nothing")
    }

    func testARestartOfTheHostMidReplyLosesNothing() throws {
        try chief()
        write("Look at this, please wait")
        see(text("Looking at"))
        try host("stop")
        see(text("Can't reach studio"))
        shot("chief-down")
        try host("start")
        try host("go")
        see(app.buttons["Yes"], 30)
        XCTAssertEqual(try host.heard, 1)
    }

    func testAMessageWhoseReplyIsLostReachesChiefOnce() throws {
        try chief()
        try host("cut")
        write("Is it green?")
        see(text("this may not have arrived"))
        see(app.buttons["Yes"])
        app.buttons["Send"].tap()
        XCTAssertTrue(text("this may not have arrived").waitForNonExistence(timeout: 15))
        XCTAssertEqual(try host.heard, 1)
    }

    func testAMessageThatMayNotHaveArrivedCanBeSentAgain() throws {
        try chief()
        try host("unsure", ["text": "Is it green?"])
        see(text("it may not have arrived"))
        shot("chief-unsure")
        app.buttons["Send again"].tap()
        see(app.buttons["Yes"])
        XCTAssertEqual(try host.heard, 1)
    }

    func testNothingIsSentWhileADecisionIsOnItsWay() throws {
        try chief()
        write("Please add a task")
        see(app.buttons["Allow once"])
        let field = app.textViews.firstMatch.exists ? app.textViews.firstMatch : app.textFields.firstMatch
        field.tap()
        field.typeText("And then?")
        XCTAssertTrue(app.buttons["Send"].isEnabled)
        try host("delay", ["secs": "6", "path": "/decide"])
        app.buttons["Allow once"].tap()
        let off = XCTNSPredicateExpectation(predicate: NSPredicate(format: "isEnabled == false"), object: app.buttons["Send"])
        XCTAssertEqual(XCTWaiter.wait(for: [off], timeout: 5), .completed)
        see(text("You allowed echo hello-from-run"))
        try until("Chief heard it") { try host.heard == 2 }
        XCTAssertEqual(field.value as? String, "And then?")
    }

    func testAConversationThatCantBeReadAnyMoreSaysSo() throws {
        try chief()
        write("Hello")
        see(text("Looking at it."))
        try host("unreadable")
        see(text("This may be out of date"))
        see(text("Looking at it."))
        try host("unreadable", ["on": "no"])
        let gone = XCTNSPredicateExpectation(predicate: NSPredicate(format: "exists == false"), object: text("Something went wrong on the host"))
        XCTAssertEqual(XCTWaiter.wait(for: [gone], timeout: 20), .completed)
    }

    func testAnApprovalWhoseReplyIsLostRunsOnce() throws {
        try chief()
        write("Please add a task")
        see(app.buttons["Allow once"])
        try host("cut", ["times": "twice"])  // the look right after it fails as well
        app.buttons["Allow once"].tap()
        see(text("You allowed echo hello-from-run"))
        see(text("Looking at it."))
        XCTAssertFalse(app.buttons["Allow once"].exists)
        XCTAssertTrue(text("may not have arrived").waitForNonExistence(timeout: 15))
        XCTAssertEqual(try host.heard, 2)
    }

    func testAnApprovalThatCameToNothingIsAskedAgain() throws {
        try chief()
        write("Please add a task")
        see(app.buttons["Allow once"])
        try host("limit")
        app.buttons["Allow once"].tap()
        see(text("That approval expired"))
        see(app.buttons["Allow once"])
        shot("chief-approval-again")
        XCTAssertEqual(try host.heard, 1)
    }

    func testPairingAgainPicksUpTheConversation() throws {
        try chief()
        write("Is it green?")
        see(app.buttons["Yes"])
        try host("revoke")
        see(text("no longer knows this iPhone"))
        try pair()
        app.tabBars.buttons["Chief"].tap()  // a pairing link opens the Loft
        see(text("You: Is it green?"))
        write("And now?")
        see(text("You: And now?"))
        try until("Chief heard it") { try host.heard == 2 }
    }

    func testAnswerIsHeldWhenItsQuestionChanges() throws {
        let id = try host.ask("job")
        launch()
        try pair()
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Details for'")).firstMatch.tap()
        let field = app.textViews.firstMatch.exists ? app.textViews.firstMatch : app.textFields.firstMatch
        see(field)
        field.tap()
        field.typeText("Only the lint job")
        see(app.buttons["Send your answer"])
        try host("change", ["id": id])
        let keep = app.buttons["My words still fit"]
        see(keep)
        shot("answer-changed")
        keep.tap()
        XCTAssertEqual(try host.answers, [], "saying it still fits sends nothing")
        app.buttons["Send your answer"].tap()
        title("Nothing needs you")
        XCTAssertEqual(try host.answers, ["Only the lint job, phone"])
    }

    func testTheHostMenuTakesATapWhileTheAppRefreshes() throws {
        launch(poll: 0)  // without a pause: an open menu that's redrawn each time can't be tapped
        try pair()
        try pair(host2)
        app.tabBars.buttons["Chief"].tap()
        for (from, to) in [("studio", "mini"), ("mini", "studio")] {
            app.buttons["Host: \(from)"].tap()
            app.buttons[to].tap()
            see(app.buttons["Host: \(to)"])
        }
    }

    func testWhatYouWriteStaysWithItsHost() throws {
        try chief()
        try pair(host2)
        app.tabBars.buttons["Chief"].tap()
        func field() -> XCUIElement { app.textViews.firstMatch.exists ? app.textViews.firstMatch : app.textFields.firstMatch }
        func turn(_ from: String, to: String) { app.buttons["Host: \(from)"].tap(); app.buttons[to].tap(); see(app.buttons["Host: \(to)"]) }
        see(app.buttons["Host: studio"])
        field().tap()
        field().typeText("Only for studio")
        turn("studio", to: "mini")
        XCTAssertFalse((field().value as? String ?? "").contains("Only for studio"))
        turn("mini", to: "studio")
        XCTAssertTrue((field().value as? String ?? "").contains("Only for studio"))
    }

    func testAnAnswerInYourOwnWordsGoesToChief() throws {
        try host.ask("job")
        launch()
        try pair()
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Details for'")).firstMatch.tap()
        let field = app.textViews.firstMatch.exists ? app.textViews.firstMatch : app.textFields.firstMatch
        see(field)
        field.tap()
        field.typeText("Only the lint job")
        app.buttons["Send your answer"].tap()
        title("Nothing needs you")
        XCTAssertEqual(try host.answers, ["Only the lint job, phone"])
        app.tabBars.buttons["Chief"].tap()
        see(text("The nightly job failed twice"))
        see(text("You: Only the lint job"))
        shot("chief-answer")
    }

    func testTheKeyboardGoesAwayAndYourWordsStay() throws {
        try chief()
        let field = app.textViews.firstMatch.exists ? app.textViews.firstMatch : app.textFields.firstMatch
        field.tap()
        field.typeText("Not sent yet")
        shot("chief-typing")
        app.buttons["Hide keyboard"].tap()
        XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: 5))
        XCTAssertFalse(app.buttons["Hide keyboard"].exists)
        XCTAssertEqual(field.value as? String, "Not sent yet")
        field.tap()
        see(app.buttons["Hide keyboard"])
        text("Ask about your goals").tap()
        XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: 5), "a tap on the conversation left the keyboard up")
        field.tap()
        see(app.buttons["Hide keyboard"])
        app.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.42)).tap()  // nothing there
        XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: 5), "a tap on empty space left the keyboard up")
    }

    func testLiveChatSaysWhatItNeeds() throws {
        try host("nokey")
        try chief()
        app.buttons["Live Chat"].tap()
        see(app.alerts["Live Chat needs a voice key"])
        shot("chief-no-key")
        app.alerts.buttons["OK"].tap()
        see(app.buttons["Live Chat"])
    }

    func testAskChiefAboutAQuestion() throws {
        try host.ask("job")
        launch()
        try pair()
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Details for'")).firstMatch.tap()
        app.buttons["Ask Chief about this…"].tap()
        title("Chief")
        let field = app.textViews.firstMatch.exists ? app.textViews.firstMatch : app.textFields.firstMatch
        XCTAssertTrue((field.value as? String ?? "").contains("The nightly job failed twice"))
    }

    func testChiefReadsWell() throws {
        try chief()
        write("Where are we?")
        see(app.buttons["Leave it"])
        var found: [String] = []
        for (look, args) in Self.looks {
            relaunch(args)
            app.tabBars.buttons["Chief"].tap()
            see(app.buttons["Leave it"])
            shot("chief-" + look)
            found += try audit("chief", look, wide: true, known: readable())
        }
        app.buttons["Leave it"].tap()
        see(app.buttons["Yes"])
        write("Please add a task")
        for (look, args) in Self.looks {
            relaunch(args)
            app.tabBars.buttons["Chief"].tap()
            see(app.buttons["Allow once"])
            try until("the conversation opens at its end", 10) { app.buttons["Allow once"].isHittable }
            shot("chief-approval-" + look)
            found += try audit("chief-approval", look, wide: true, known: readable())
        }
        XCTAssertEqual(found, [])
    }
}
