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
        // The host sees the choice before its answer finishes. The toolbar action stays disabled until then.
        let start = app.buttons["Start over"]
        try until("the conversation can be cleared") { start.isEnabled && start.isHittable }
        start.tap()
        see(text("Start over with Chief?"))
        // The confirmation can hide the toolbar from accessibility, leaving only one matching button.
        let buttons = app.buttons.matching(NSPredicate(format: "label == 'Start over'"))
        try until("the confirmation is ready") { buttons.allElementsBoundByIndex.contains { $0.isHittable } }
        try XCTUnwrap(buttons.allElementsBoundByIndex.last { $0.isHittable }).tap()
        see(text("Ask about your goals"))
    }

    /// The phone remembers the conversation as empty; meanwhile another one had a long talk.
    func testAConversationThatWasEmptyOpensAtItsEnd() throws {
        try chief()
        see(text("Ask about your goals"))
        app.terminate()
        try host("talked")
        relaunch([])
        app.tabBars.buttons["Chief"].tap()
        see(text("Reply 1 of 12."))
        try until("the conversation opens at its end", 10) { text("Reply 12 of 12.").isHittable }
        XCTAssertFalse(text("Reply 1 of 12.").isHittable, "all of it fits, so this shows nothing")
    }

    /// What's wrong and how old this is stay on screen, though a long conversation is scrolled to its end.
    func testALongConversationSaysThatItsHostIsAway() throws {
        try chief()
        see(text("Ask about your goals"))
        try host("talked")
        try until("the conversation opens at its end", 15) { text("Reply 12 of 12.").exists && text("Reply 12 of 12.").isHittable }
        try host("stop")
        func onScreen(_ look: String) throws {
            see(text("Can't reach studio"))
            try until("the reason and the age are on screen (\(look))", 10) { text("Can't reach studio").isHittable && text("Showing what it knew").isHittable }
            shot("chief-away-" + look)
        }
        try onScreen("now")
        XCTAssertTrue(app.buttons["Try again"].isHittable)
        var found: [String] = []
        for (look, args) in Self.looks {
            relaunch(args)
            app.tabBars.buttons["Chief"].tap()
            try onScreen(look)
            found += try audit("chief-away", look, wide: true, known: readable())
        }
        XCTAssertEqual(found, [])
        relaunch(["-UIPreferredContentSizeCategoryName", "UICTContentSizeCategoryAccessibilityXXXL"])
        app.tabBars.buttons["Chief"].tap()
        try onScreen("largest")
        XCTAssertTrue(text("Reply 12 of 12.").isHittable, "the notice leaves the conversation room")
        XCTAssertFalse(text("Check that Tailscale").exists)
        relaunch([])
        app.tabBars.buttons["Chief"].tap()
        try host("start")
        XCTAssertTrue(text("Can't reach studio").waitForNonExistence(timeout: 15))
        XCTAssertTrue(text("Reply 12 of 12.").isHittable)
        try host("revoke")
        see(app.buttons["Pair again…"])
        XCTAssertTrue(app.buttons["Pair again…"].isHittable)
        XCTAssertFalse(app.buttons["Start over"].exists)
        XCTAssertFalse(text("Reply 12 of 12.").exists, "it's a host this phone no longer has")
        try host("stop")  // now it can't say that any more
        see(text("Can't reach studio"))
        XCTAssertFalse(text("Reply 12 of 12.").exists, "it's forgotten, not only hidden")
    }

    /// The phone waits up to 40 seconds for more of a reply. A host that went away and came back meanwhile is asked afresh.
    func testAReplyGoesOnAsSoonAsItsHostIsBack() throws {
        try chief()
        try host("delay", ["secs": "60", "path": "/v1/chief/turns"])
        write("Look at this, please wait")
        try until("the phone waits for more of it") { try !host.delaying }
        try host("stop")
        see(text("Can't reach studio"))
        try host("start")
        try host("go")
        see(app.buttons["Yes"], 15)
        XCTAssertEqual(try host.heard, 1)
    }

    /// The conversation can't be read again after the reply ends, so only what the reply itself brought is there to keep.
    func testAFinishedReplyIsKeptAtOnce() throws {
        try chief()
        try host("delay", ["secs": "0.01", "path": "/v1/chief/turns"])
        write("Look at this, please wait")
        see(text("Looking at"))
        try until("the phone waits for more of it") { try !host.delaying }
        RunLoop.current.run(until: .now + 5)  // sending starts that wait again, after one more look
        try host("blind")
        try host("go")
        see(app.buttons["Yes"])
        try host("stop")
        relaunch([])
        app.tabBars.buttons["Chief"].tap()
        see(app.buttons["Yes"])
        XCTAssertFalse(app.buttons["Stop"].exists)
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
        XCTAssertTrue(text("this may not have arrived").waitForNonExistence(timeout: Self.showSecs))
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
        // Start with a finished reply so a streaming turn can't replace the unreadable file.
        try host("talked")
        let reply = text("Reply 12 of 12.")
        see(reply)
        try host("unreadable")
        see(text("This may be out of date"))
        see(reply)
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
        XCTAssertTrue(text("may not have arrived").waitForNonExistence(timeout: Self.showSecs))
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

    /// The look right after sending was let in before the host took the phone off, and its answer comes after.
    func testALateLookBringsNothingBackFromAHostThatLetGo() throws {
        try chief()
        see(text("Ask about your goals"))
        relaunch(["-timeout", "60"])
        app.tabBars.buttons["Chief"].tap()
        see(text("Ask about your goals"))
        try host("late")
        write("Is it green?")
        try until("the regular look and the one after sending both wait") { try host.parked == 2 }
        try host("revoke")
        see(app.buttons["Pair again…"])
        try host("late", ["on": "no"])
        try until("both are answered") { try host.parked == 0 }
        RunLoop.current.run(until: .now + 2)
        XCTAssertFalse(text("You: Is it green?").exists)
        XCTAssertFalse(app.buttons["Start over"].exists)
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

    /// Tap an open menu row by its settled frame: on iOS simulators XCTest can fail to compute a hit point for a context menu button.
    private func tapMenuRow(_ label: String) throws {
        let choice = app.buttons[label]
        var spot = CGRect.null
        try until("\(label) menu row is open and still", 10) {
            let last = spot
            let frame = choice.exists ? choice.frame : .null
            let valid = !frame.isEmpty
                && frame.origin.x.isFinite && frame.origin.y.isFinite
                && frame.width.isFinite && frame.height.isFinite
            spot = valid ? frame : .null
            return !spot.isEmpty && spot == last
        }
        app.coordinate(withNormalizedOffset: .zero).withOffset(CGVector(dx: spot.midX, dy: spot.midY)).tap()
    }

    private func turn(_ from: String, to: String) throws {
        app.buttons["Host: \(from)"].tap()
        try tapMenuRow(to)
        see(app.buttons["Host: \(to)"])
    }

    /// A refresh used to draw the open menu again, and could take the tap that chose a host. Refreshing ten times a second makes that likely.
    func testEveryChoiceOfHostTakesWhileThePageRefreshes() throws {
        try chief()
        try pair(host2)
        title("Nothing needs you")
        launch(poll: 0.1)
        app.tabBars.buttons["Chief"].tap()
        see(app.buttons["Host: studio"])
        for _ in 0..<5 {
            try turn("studio", to: "mini")
            try turn("mini", to: "studio")
        }
    }

    func testWhatYouWriteStaysWithItsHost() throws {
        try chief()
        try pair(host2)
        app.tabBars.buttons["Chief"].tap()
        func field() -> XCUIElement { app.textViews.firstMatch.exists ? app.textViews.firstMatch : app.textFields.firstMatch }
        see(app.buttons["Host: studio"])
        field().tap()
        field().typeText("Only for studio")
        try turn("studio", to: "mini")
        XCTAssertFalse((field().value as? String ?? "").contains("Only for studio"))
        try turn("mini", to: "studio")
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
        see(text("Your answer to “"))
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
        see(app.buttons["Allow once"])  // the host has it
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

    /// Add, switch and close Chief tabs; a pending answer stays in the tab it was asked in and lights up that tab's badge.
    func testTabsKeepPendingAnswersSeparateAndShowBadges() throws {
        try chief()
        see(app.buttons["chief-tab-main"])
        // Ask in Main and hold the reply while switching to a new tab
        write("Where are we? please wait")
        see(text("Looking at"))
        app.buttons["chief-tab-add"].tap()
        see(app.buttons["chief-tab-tab-1"])
        see(text("Ask about your goals"))

        // Chat independently in Tab 2 while Main is still working
        write("Hello from tab two")
        see(text("You: Hello from tab two"))

        // Release Main's reply while viewing Tab 2: Tab 2 stays clean and Main shows open-question indicator
        try host("go")
        try until("Main shows open question badge while Tab 2 is selected", 15) {
            app.buttons["chief-tab-main"].label.contains("has open question")
        }
        XCTAssertFalse(text("Start it again").exists, "Main's reply stayed in Main")
        shot("chief-tabs")

        // Switch back to Main to see its reply and options
        app.buttons["chief-tab-main"].tap()
        see(app.buttons["Start it again"])

        // Rearrange tabs via long-press context menu ("Move Left") and verify order updates and persists
        XCTAssertLessThan(app.buttons["chief-tab-main"].frame.minX, app.buttons["chief-tab-tab-1"].frame.minX)
        app.buttons["chief-tab-tab-1"].press(forDuration: 0.8)
        try tapMenuRow("Move Left")
        try until("Tab 2 moved left of Main", 10) {
            app.buttons["chief-tab-tab-1"].frame.minX < app.buttons["chief-tab-main"].frame.minX
        }

        // Fork Main via long-press context menu ("Fork Tab"): opens beside Main with Main's copied conversation history
        app.buttons["chief-tab-main"].press(forDuration: 1.0)
        try tapMenuRow("Fork Tab")
        see(app.buttons["chief-tab-tab-2"], 15)
        try until("Forked tab is selected and shows copied Main history", 15) {
            app.buttons["chief-tab-tab-2"].isSelected && text("Where are we? please wait").exists
        }
        // Close the fork before continuing
        app.buttons["chief-tab-close-tab-2"].tap()
        XCTAssertTrue(app.buttons["chief-tab-tab-2"].waitForNonExistence(timeout: 10))

        // A tab added on the host (e.g. from the Mac app or Chief) appears, can be renamed, reordered & selected by Chief, and closed
        try host("add_tab", ["title": "From Mac", "select": "yes"])
        see(app.buttons["chief-tab-tab-3"], 15)
        try until("iPhone follows Chief's tab selection", 15) {
            app.buttons["chief-tab-tab-3"].isSelected
        }
        try host("rename_tab", ["id": "tab-3", "title": "Chief Renamed"])
        try until("iPhone shows Chief's renamed tab title", 15) {
            app.buttons["chief-tab-tab-3"].label.contains("Chief Renamed")
        }
        try host("reorder_tabs", ["order": "tab-3,main,tab-1"])
        try until("iPhone reflects host tab reorder", 15) {
            app.buttons["chief-tab-tab-3"].frame.minX < app.buttons["chief-tab-main"].frame.minX
        }

        // Close Tab 3 (currently selected)
        app.buttons["chief-tab-close-tab-3"].tap()
        XCTAssertTrue(app.buttons["chief-tab-tab-3"].waitForNonExistence(timeout: 10))
    }
}
