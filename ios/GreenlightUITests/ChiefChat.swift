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
        shot("chief-running")
        try host("go")
        see(app.buttons["Start it again"])
        XCTAssertFalse(app.buttons["Stop"].exists)
        see(text("2 steps"))
        shot("chief")
        app.buttons["Leave it"].tap()
        see(text("You: Leave it"))
        try until("Chief heard the choice") { try host.heard == 2 }
        app.buttons["Start over"].tap()
        app.buttons.matching(NSPredicate(format: "label == 'Start over'")).element(boundBy: 1).tap()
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
            shot("chief-approval-" + look)
            found += try audit("chief-approval", look, wide: true, known: readable())
        }
        XCTAssertEqual(found, [])
    }
}
