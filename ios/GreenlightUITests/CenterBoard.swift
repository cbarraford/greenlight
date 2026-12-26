import XCTest

/// The Center: the board across workspaces, one workspace's page, a word to its agent, and its terminal.
@MainActor final class CenterBoard: PhoneTest {
    private func text(_ words: String) -> XCUIElement { app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS %@", words)).firstMatch }
    private func hex(_ name: String) -> XCUIElement { app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", name + ", ")).firstMatch }

    private func center(_ asks: String = "picker") throws {
        try host("board", ["name": "busy"])
        try host("agent", ["asks": asks])
        launch()
        try pair()
        app.tabBars.buttons["Center"].tap()
        title("Center")
        see(hex("sign-in"))
    }

    private func type(_ words: String) {
        let field = app.textViews.firstMatch.exists ? app.textViews.firstMatch : app.textFields.firstMatch
        field.tap()
        field.typeText(words)
    }

    private func write(_ words: String) {
        type(words)
        app.buttons["Send"].tap()
    }

    func testTheBoardAndTheList() throws {
        try center()
        XCTAssertTrue(hex("sign-in").label.contains("Needs you"))
        XCTAssertLessThan(hex("sign-in").frame.minY, hex("search").frame.minY + 1, "the most urgent comes first")
        see(text("1 needs you"))
        see(text("1 stopped"))
        shot("center")
        app.buttons["List"].tap()
        see(text("Answer its agent"))
        shot("center-list")
        app.buttons["Board"].tap()
        see(hex("receipts"))
    }

    func testALongPressOffersWhatToDo() throws {
        try host("ask", ["name": "job", "workspace": "sign-in"])
        try center()
        hex("sign-in").press(forDuration: 1.2)
        see(app.buttons["Answer its question…"])
        for b in ["Open", "See its terminal", "Ask Chief about this…"] { XCTAssertTrue(app.buttons[b].exists, b) }
        shot("center-menu")
        app.buttons["Answer its question…"].tap()
        see(app.buttons["send"])
        app.navigationBars.buttons.firstMatch.tap()
        see(hex("sign-in"))
        hex("sign-in").press(forDuration: 1.2)
        app.buttons["Ask Chief about this…"].tap()
        title("Chief")
        XCTAssertTrue(app.textViews.firstMatch.exists || app.textFields.firstMatch.exists)
    }

    func testAnswerAnAgentThenTellItSomething() throws {
        try center()
        hex("sign-in").tap()
        title("Make sign-in faster")
        see(text("Where should sessions be kept?"))
        shot("workspace")
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Memory'")).firstMatch.tap()
        see(text("Answered: Memory"))
        XCTAssertEqual(try host.typed, ["2"])
        XCTAssertTrue(text("Where should sessions be kept?").waitForNonExistence(timeout: 15))
        write("Add a test for it")
        see(text("Sent to its agent"))
        XCTAssertEqual(try host.typed, ["2", "Add a test for it"])
        write("/clear")
        see(text("Commands are typed on your Mac"))
        XCTAssertEqual(try host.typed.count, 2)
        shot("workspace-held")
    }

    func testAChangedQuestionTakesNoAnswer() throws {
        try center()
        hex("sign-in").tap()
        see(text("Where should sessions be kept?"))
        app.terminate()
        launch(poll: 600)
        app.tabBars.buttons["Center"].tap()
        hex("sign-in").tap()
        see(text("Where should sessions be kept?"))
        type("Keep it in memory")
        try host("agent", ["asks": "changed"])
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Memory'")).firstMatch.tap()
        see(text("Its question changed since you saw it"))
        see(text("Where should carts be kept?"))
        see(text("Its agent asks something else than when you started typing"))  // words begun for the first question, though a choice was what told us
        XCTAssertFalse(app.buttons["Send"].isEnabled)
        XCTAssertEqual(try host.typed, [])
    }

    func testWordsForAnAgentThatAsksSomethingElseWaitForYou() throws {
        try center()
        hex("sign-in").tap()
        see(text("Where should sessions be kept?"))
        let field = app.textViews.firstMatch.exists ? app.textViews.firstMatch : app.textFields.firstMatch
        field.tap()
        field.typeText("In the database")
        try host("agent", ["asks": "changed"])
        see(text("Its agent asks something else than when you started typing"))
        XCTAssertFalse(app.buttons["Send"].isEnabled)
        shot("workspace-moved")
        app.buttons["My words still fit"].tap()
        app.buttons["Send"].tap()
        see(text("Sent to its agent"))
        XCTAssertEqual(try host.typed, ["\u{1B}", "In the database"])  // Escape closes the choices first, as on the Mac
    }

    func testSendWaitsForAChoiceOnItsWay() throws {
        try center()
        hex("sign-in").tap()
        see(text("Where should sessions be kept?"))
        type("Keep it in memory")
        XCTAssertTrue(app.buttons["Send"].isEnabled)
        try host("delay", ["secs": "6", "path": "/tell"])
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Memory'")).firstMatch.tap()
        let send = app.buttons["Send"]
        let off = XCTNSPredicateExpectation(predicate: NSPredicate(format: "isEnabled == false"), object: send)
        XCTAssertEqual(XCTWaiter.wait(for: [off], timeout: 5), .completed)
        see(text("Answered: Memory"))
        see(text("Its agent no longer asks what it did when you started typing"))
        app.buttons["My words still fit"].tap()
        let on = XCTNSPredicateExpectation(predicate: NSPredicate(format: "isEnabled == true"), object: send)
        XCTAssertEqual(XCTWaiter.wait(for: [on], timeout: 20), .completed, "the words are still there to send")
    }

    func testAChoiceTheHostFailedOnDoesntSayItArrived() throws {
        try center()
        hex("sign-in").tap()
        see(text("Where should sessions be kept?"))
        try host("fail", ["asks": "changed"])
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Memory'")).firstMatch.tap()
        see(text("Something went wrong on that host"))
        see(text("Where should carts be kept?"))
        XCTAssertFalse(text("your answer probably arrived").exists)
        XCTAssertEqual(try host.typed, [])
    }

    func testAChoiceWhoseReplyIsLostSaysItProbablyArrived() throws {
        try center()
        hex("sign-in").tap()
        see(text("Where should sessions be kept?"))
        try host("cut")
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Memory'")).firstMatch.tap()
        see(text("your answer probably arrived"))
        XCTAssertEqual(try host.typed, ["2"])
    }

    func testAWorkspacesOpenQuestionIsOneTapAway() throws {
        try center("")
        try host("ask", ["name": "job", "workspace": "sign-in"])
        hex("sign-in").tap()
        see(text("Next: answer one question"))
        app.buttons["Answer…"].tap()
        see(text("The nightly job failed twice"))
    }

    func testAMessageWhoseReplyIsLostIsTypedOnce() throws {
        try center("")
        hex("sign-in").tap()
        title("Make sign-in faster")
        see(app.buttons["Send"])
        try host("cut")
        write("Add a test for it")
        see(text("this may not have arrived"))
        app.buttons["Send"].tap()
        see(text("Sent to its agent"))
        XCTAssertEqual(try host.typed, ["Add a test for it"])
    }

    /// The first try answered it, so by the second it asks nothing: still the same message, typed once.
    func testAnAnswerWhoseReplyIsLostIsTypedOnce() throws {
        try center()
        hex("sign-in").tap()
        see(text("Where should sessions be kept?"))
        try host("cut")
        write("Keep it in memory")
        see(text("this may not have arrived"))
        XCTAssertTrue(text("Where should sessions be kept?").waitForNonExistence(timeout: 15))
        app.buttons["Send"].tap()
        see(text("Sent to its agent"))
        XCTAssertEqual(try host.typed.filter { $0 == "Keep it in memory" }.count, 1)
    }

    func testWordsBegunForOneQuestionDontAnswerTheNext() throws {
        try center()
        app.terminate()
        launch(poll: 600)  // the phone hasn't heard of the new question when you send
        app.tabBars.buttons["Center"].tap()
        hex("sign-in").tap()
        see(text("Where should sessions be kept?"))
        type("Keep it in memory")
        try host("agent", ["asks": "changed"])
        app.buttons["Send"].tap()
        see(text("Its question changed since you saw it"))
        see(text("Where should carts be kept?"))
        XCTAssertEqual(try host.typed, [])
        XCTAssertFalse(app.buttons["Send"].isEnabled)
        app.buttons["My words still fit"].tap()  // now they've been read against it
        app.buttons["Send"].tap()
        see(text("Sent to its agent"))
        XCTAssertEqual(try host.typed.last, "Keep it in memory")
    }

    func testAPermissionThatOutlivesTheQuestionStaysOnTheMac() throws {
        try center("permission")
        hex("sign-in").tap()
        see(text("npm test"))
        let always = app.buttons.matching(NSPredicate(format: "label CONTAINS %@", "don't ask again")).firstMatch
        see(always)
        XCTAssertFalse(always.isEnabled)
        shot("workspace-permission")
        app.buttons.matching(NSPredicate(format: "label == 'Yes'")).firstMatch.tap()
        see(text("Answered: Yes"))
        XCTAssertEqual(try host.typed, ["1"])
    }

    func testTheTerminalIsOnlyToRead() throws {
        try center("")
        hex("sign-in").tap()
        see(text("Watch the terminal"))
        text("Watch the terminal").tap()
        see(text("214 passed"))
        XCTAssertEqual(app.textFields.count + app.textViews.count, 0)
        shot("terminal")
        app.navigationBars.buttons.firstMatch.tap()
        title("Make sign-in faster")
        app.navigationBars.buttons.firstMatch.tap()
        hex("import").tap()
        see(text("No agent is open here"))
        XCTAssertFalse(app.buttons["Send"].exists)
        shot("workspace-no-agent")
    }

    func testAGoalOpensItsWorkspaceAndADownHostSaysSo() throws {
        try host("board", ["name": "busy"])
        launch()
        try pair()
        text("Print receipts on the new paper").tap()
        title("Print receipts on the new paper")
        try host("stop")
        see(text("Can't reach studio"))
        shot("workspace-down")
        app.tabBars.buttons["Center"].tap()
        see(text("Can't reach studio"))
        see(hex("receipts"))
        shot("center-down")
    }

    func testNoWorkspacesYet() throws {
        launch()
        try pair()
        app.tabBars.buttons["Center"].tap()
        see(text("No workspaces yet"))
        shot("center-empty")
        try host("board", ["name": "broken"])
        see(text("The board on studio didn't load"))
        shot("center-broken")
    }

    func testABoardThatNeverLoadedSaysNothingAboutAgents() throws {
        try host("board", ["name": "broken"])
        launch()
        try pair()
        app.tabBars.buttons["Center"].tap()
        see(text("The board on studio didn't load"))
        XCTAssertFalse(text("No agent is working").exists)
        shot("center-never")
    }

    func testTheCenterReadsWell() throws {
        try center()
        var found: [String] = []
        for (look, args) in Self.looks {
            relaunch(args)
            app.tabBars.buttons["Center"].tap()
            see(hexOrRow("sign-in"))
            shot("center-" + look)
            found += try audit("center", look, wide: true, known: readable())
            hexOrRow("sign-in").tap()
            title("Make sign-in faster")
            see(text("Where should sessions be kept?"))
            shot("workspace-" + look)
            found += try audit("workspace", look, wide: true, known: readable())
            app.swipeUp()
            shot("workspace-lower-" + look)
            text("Watch the terminal").tap()
            see(text("Where should sessions be kept?"))
            shot("terminal-" + look)
            found += try audit("terminal", look, wide: true, known: readable())
        }
        XCTAssertEqual(found, [])
    }

    /// Big words turn the board into the list, whose rows start with the goal.
    private func hexOrRow(_ name: String) -> XCUIElement {
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@ OR label BEGINSWITH 'Make sign-in faster'", name + ", ")).firstMatch
    }
}
