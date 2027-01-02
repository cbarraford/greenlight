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

    private static let moved = "Its agent asks something else than when you started typing"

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

    func testAnswerAnAgentThenTellItSomething() throws {
        try center()
        hex("sign-in").tap()
        title("Remember who signed in")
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
        see(text(Self.moved))
        see(text("Where should carts be kept?"))
        XCTAssertFalse(app.buttons["Send"].isEnabled, "the words were begun for the first question, though a choice was what told us")
        XCTAssertEqual(try host.typed, [])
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
        let fits = app.buttons["My words still fit"]  // the choice answered what they were begun for
        XCTAssertTrue(fits.waitForExistence(timeout: 20), "the words are still there")
        fits.tap()
        XCTAssertTrue(send.isEnabled)
    }

    func testAChoiceTheHostFailedOnDoesntSayItArrived() throws {
        try center()
        hex("sign-in").tap()
        see(text("Where should sessions be kept?"))
        try host("fail_tell", ["asks": "changed"])
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Memory'")).firstMatch.tap()
        see(text("Something went wrong on that host"))
        see(text("Where should carts be kept?"))
        XCTAssertFalse(text("your answer probably arrived").exists)
        XCTAssertEqual(try host.typed, [])
        loftAndBack()
        see(text("Where should carts be kept?"))
        XCTAssertFalse(text("Something went wrong on that host").exists, "it's about a question that's gone")
    }

    func testAChoiceThatFailedStillSaysSoWhenYouComeBack() throws {
        try center()
        hex("sign-in").tap()
        see(text("Where should sessions be kept?"))
        try host("fail_tell", ["asks": "picker"])
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Memory'")).firstMatch.tap()
        see(text("Something went wrong on that host"))
        loftAndBack()
        see(text("Where should sessions be kept?"))
        see(text("Something went wrong on that host"))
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

    func testAChoiceWhoseReplyAndPostSendRefreshFailStillPromotesOnNextPoll() throws {
        try center()
        hex("sign-in").tap()
        see(text("Where should sessions be kept?"))
        try host("cut", ["times": "fail_center"])  // drops /tell reply and fails the very next GET /v1/center/ (send()'s refresh) so the next poll must promote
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

    func testWordsForAnAgentThatAsksSomethingElseWaitForYou() throws {
        try center()
        hex("sign-in").tap()
        see(text("Where should sessions be kept?"))
        let field = app.textViews.firstMatch.exists ? app.textViews.firstMatch : app.textFields.firstMatch
        field.tap()
        field.typeText("In the database")
        try host("agent", ["asks": "changed"])
        see(text(Self.moved))
        XCTAssertFalse(app.buttons["Send"].isEnabled)
        shot("workspace-moved")
        app.buttons["My words still fit"].tap()
        app.buttons["Send"].tap()
        see(text("Sent to its agent"))
        XCTAssertEqual(try host.typed, ["\u{1B}", "In the database"])  // Escape closes the choices first, as on the Mac
    }

    func testAMessageWhoseReplyIsLostIsTypedOnce() throws {
        try center("")
        hex("sign-in").tap()
        title("Remember who signed in")
        see(app.buttons["Send"])
        try host("cut")
        write("Add a test for it")
        see(text("this may not have arrived"))
        app.buttons["Send"].tap()
        see(text("Sent to its agent"))
        XCTAssertEqual(try host.typed, ["Add a test for it"])
    }

    /// The tabs are only on the first screens, so going to Loft and back closes this one.
    func testAMessageOutlivesItsScreen() throws {
        try center("")
        hex("sign-in").tap()
        see(app.buttons["Send"])
        type("Add a test for it")
        loftAndBack()
        XCTAssertTrue(app.buttons["Send"].isEnabled, "the words are still there")
        try host("cut")
        app.buttons["Send"].tap()
        see(text("this may not have arrived"))
        loftAndBack()
        app.buttons["Send"].tap()
        see(text("Sent to its agent"))
        XCTAssertEqual(try host.typed, ["Add a test for it"])
    }

    private func loftAndBack() {
        app.navigationBars.buttons.firstMatch.tap()
        app.tabBars.buttons["Loft"].tap()
        app.tabBars.buttons["Center"].tap()
        hex("sign-in").tap()
        see(app.buttons["Send"])
    }

    func testWordsBegunBeforeLeavingAnswerTheirOwnQuestion() throws {
        try center()
        hex("sign-in").tap()
        see(text("Where should sessions be kept?"))
        type("Keep it in memory")
        loftAndBack()
        app.buttons["Send"].tap()
        see(text("Sent to its agent"))
        XCTAssertEqual(try host.typed.last, "Keep it in memory")
    }

    /// Its refusal lands while another screen is up. Coming back must say so, or the next Send would answer a question you haven't read.
    func testAMessageRefusedWhileYouWereAwaySaysSo() throws {
        try center()
        hex("sign-in").tap()
        see(text("Where should sessions be kept?"))
        type("Keep it in memory")
        try host("delay", ["secs": "6", "path": "/tell"])
        app.buttons["Send"].tap()
        try host("agent", ["asks": "changed"])
        loftAndBack()
        wait(note: Self.moved)
        XCTAssertEqual(try host.typed, [])
    }

    /// The page that sent it is gone, and the one now on screen still shows the old question.
    func testARefusalThatLandsOnAReopenedPageDoesntAnswerTheNextQuestion() throws {
        try center()
        relaunch(["-timeout", "60"])  // slow CI runners can take > 10 s across loftAndBack() while /tell is held
        app.tabBars.buttons["Center"].tap()
        see(hex("sign-in"))
        hex("sign-in").tap()
        see(text("Where should sessions be kept?"))
        type("Keep it in memory")
        try host("hold", ["path": "/tell", "once": "yes"])
        app.buttons["Send"].tap()
        try until("the message is on its way") { try host.holding > 0 }
        loftAndBack()
        see(text("Where should sessions be kept?"))
        try host("agent", ["asks": "changed"])
        try host("hold", ["on": "no"])
        wait(note: Self.moved)
        XCTAssertFalse(app.buttons["Send"].isEnabled)
        XCTAssertEqual(try host.typed, [])
    }

    /// `-timeout` counts: `testALateReplyLeavesWhatWasBegunAfterPairingAgain` proves nothing without it.
    func testAReplyLaterThanTheUsualLimitIsWaitedForWhenTold() throws {
        try center()
        relaunch(["-timeout", "60"])
        app.tabBars.buttons["Center"].tap()
        see(hex("sign-in"))
        hex("sign-in").tap()
        see(text("Where should sessions be kept?"))
        type("Keep it in memory")
        try host("delay", ["secs": "13", "path": "/tell"])
        app.buttons["Send"].tap()
        see(text("Sent to its agent"), 30)
        XCTAssertFalse(text("may not have arrived").exists)
    }

    /// The reply to a message sent before this iPhone was paired again is about nothing on screen now.
    func testALateReplyLeavesWhatWasBegunAfterPairingAgain() throws {
        try center()
        relaunch(["-timeout", "60"])  // pairing again takes a test longer than the 10 s a reply may
        app.tabBars.buttons["Center"].tap()
        see(hex("sign-in"))
        hex("sign-in").tap()
        see(text("Where should sessions be kept?"))
        type("Keep it in memory")
        try host("delay", ["secs": "45", "path": "/tell"])
        app.buttons["Send"].tap()
        let sent = Date.now
        app.navigationBars.buttons.firstMatch.tap()
        app.tabBars.buttons["Loft"].tap()
        try pairByHand()
        app.tabBars.buttons["Center"].tap()
        see(hex("sign-in"))  // the board loads by itself after pairing
        hex("sign-in").tap()
        see(app.buttons["Send"])
        XCTAssertLessThan(Date.now.timeIntervalSince(sent), 45, "too slow to prove anything")
        XCTAssertFalse(app.descendants(matching: .any)["note"].waitForExistence(timeout: max(1, 49 - Date.now.timeIntervalSince(sent))), "the old reply's words are in the new line")
        write("Ask the shop first")
        see(text("Sent to its agent"))
        XCTAssertEqual(try host.typed, ["\u{1B}", "Ask the shop first"])  // Escape closes the menu first; nothing of the old message
    }

    func testWordsBegunBeforeLeavingDontAnswerTheNextQuestion() throws {
        try center()
        hex("sign-in").tap()
        see(text("Where should sessions be kept?"))
        type("Keep it in memory")
        try host("agent", ["asks": "changed"])
        loftAndBack()
        see(text("Where should carts be kept?"))
        see(text(Self.moved))
        XCTAssertFalse(app.buttons["Send"].isEnabled)
        XCTAssertEqual(try host.typed, [])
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
        hex("sign-in").tap()
        see(text("Where should sessions be kept?"))
        type("Keep it in memory")
        try host("agent", ["asks": "changed"])
        see(text("Where should carts be kept?"))
        see(text(Self.moved))
        XCTAssertFalse(app.buttons["Send"].isEnabled)
        XCTAssertEqual(try host.typed, [])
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
        title("Remember who signed in")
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
        see(app.staticTexts["Workspaces"])
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Print receipts on the new paper'")).firstMatch.tap()
        see(text("Its agent stopped. Greenlight starts it again."))
        title("Print receipts on the new paper")
        try host("stop")
        see(text("Can't reach studio"))
        shot("workspace-down")
        XCTAssertFalse(app.tabBars.buttons["Center"].exists, "a pushed screen has the bottom to itself")
        app.navigationBars.buttons.firstMatch.tap()
        see(app.staticTexts["Workspaces"])
        XCTAssertFalse(app.tabBars.buttons["Center"].exists)
        app.navigationBars.buttons.firstMatch.tap()
        see(app.tabBars.buttons["Center"])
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
        var found: [String] = [], line: CGFloat = 0  // the message field at the usual text size
        for (look, args) in Self.looks {
            relaunch(args)
            app.tabBars.buttons["Center"].tap()
            see(hexOrRow("sign-in"))
            shot("center-" + look)
            found += try audit("center", look, wide: true, known: readable())
            hexOrRow("sign-in").tap()
            title("Remember who signed in")
            see(text("Where should sessions be kept?"))
            shot("workspace-" + look)
            let typed = app.descendants(matching: .any)["words"], field = typed.frame, own = Set(typed.descendants(matching: .any).allElementsBoundByIndex.map(\.label))
            if look == "dark" { line = field.height }
            if look == "large" { XCTAssertGreaterThan(field.height, line * 1.7, "one line would be 58 points and two are 94: the prompt wraps rather than being cut off") }
            var covered: Set<String> = []  // words the message field hides, wholly or in part: XCTest may still call them hittable, so they're judged by place too, then measured in the open
            let fine = readable()
            found += try audit("workspace", look, wide: true) { i in
                guard i.auditType == .contrast, let e = i.element, e.elementType == .staticText, !own.contains(e.label), !e.isHittable || e.frame.maxY > field.minY else { return fine(i) }
                covered.insert(e.label)
                return true
            }
            app.swipeUp()
            shot("workspace-lower-" + look)
            let open = app.screenshot().image
            for words in covered.sorted() {
                let e = app.staticTexts[words], place = e.frame
                XCTAssertTrue(e.isHittable, "\(words) is still hidden after the scroll")
                XCTAssertLessThanOrEqual(place.maxY, field.minY, "\(words) is still under the message field")
                XCTAssertGreaterThanOrEqual(contrast(open, place), 4.5, "workspace-lower-\(look): \(words) is hard to read")
            }
            text("Watch the terminal").tap()
            see(app.navigationBars["Terminal, view only"])  // the question is on both pages
            see(text("Where should sessions be kept?"))
            shot("terminal-" + look)
            found += try audit("terminal", look, wide: true, known: readable())
        }
        XCTAssertEqual(found, [])
    }

    /// Big words turn the board into the list, whose rows start with the goal.
    private func hexOrRow(_ name: String) -> XCUIElement {
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@ OR label BEGINSWITH 'Remember who signed in'", name + ", ")).firstMatch
    }
}
