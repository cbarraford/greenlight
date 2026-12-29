import XCTest

/// The Loft under its questions: goals, what shipped and what Chief decided.
@MainActor final class LoftGoals: PhoneTest {
    private func text(_ words: String) -> XCUIElement { app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS %@", words)).firstMatch }

    func testGoalsWhatShippedAndWhatChiefDecided() throws {
        try host("board", ["name": "busy"])
        try host("ask", ["name": "job", "workspace": "sign-in"])
        launch()
        try pair()
        title("One answer needed")
        see(text("Holds up Remember who signed in"))
        see(text("You chose this 8 of 9 times"))
        see(text("Chief is driving 4 of 5 goals"))
        XCTAssertFalse(text("Tidy the release notes").exists)
        app.swipeUp()
        app.buttons["1 quiet goal"].tap()
        see(text("Tidy the release notes"))
        app.swipeUp()
        see(text("Explain refunds in the help pages, Today"))
        let decided = app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Kept the old address book format'")).firstMatch
        decided.tap()
        see(app.buttons.matching(NSPredicate(format: "label CONTAINS 'Two other apps still read it'")).firstMatch)
        shot("loft-below")

        app.swipeDown(velocity: .fast)
        app.swipeDown(velocity: .fast)
        app.buttons["Retry it"].tap()
        title("One goal ready for you")
        XCTAssertEqual(try host.answers, ["Retry it, phone"])
    }

    func testAGoalOpensItsQuestionsAndWorkspaces() throws {
        try host("board", ["name": "busy"])
        try host("ask", ["name": "job", "workspace": "sign-in"])
        launch()
        try pair()
        title("One answer needed")
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Remember who signed in'")).firstMatch.tap()
        title("Remember who signed in")
        see(text("0 of 2 parts done"))
        see(app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Remember who signed in'")).firstMatch)
        see(text("Load the sign-in form at once"))
        XCTAssertFalse(text("Print receipts on the new paper").exists)
        shot("goal")
        app.buttons["Retry it"].tap()
        see(app.staticTexts["Answered: Retry it"])
        XCTAssertEqual(try host.answers, ["Retry it, phone"])
        try host("board", ["name": "quiet"])
        see(text("This goal isn't on your Loft any more"))
        app.buttons["Back to Loft"].tap()
        title("Nothing needs you")
    }

    func testAGoalStaysOpenWhenItsPROpens() throws {
        try host("board", ["name": "busy"])
        launch()
        try pair()
        let goal = app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Print receipts'")).firstMatch
        see(goal)
        for _ in 0..<6 where !goal.isHittable { app.swipeUp(velocity: .slow) }
        goal.tap()
        title("Print receipts on the new paper")
        see(text("Its agent stopped unexpectedly"))
        try host("board", ["name": "opened"])
        see(text("Being reviewed"))
        title("Print receipts on the new paper")
        XCTAssertFalse(text("isn't on your Loft").exists)
    }

    func testAGoalThatNeedsYouWithNoQuestionIsInTheHeading() throws {
        try host("board", ["name": "asking"])
        launch()
        try pair()
        title("One goal needs you")
        shot("loft-needs")
    }

    func testAHostThatIsSlowKeepsNoGoalsBack() throws {
        try host("board", ["name": "busy"])
        launch()
        try pair()
        try pair(host2)
        app.terminate()
        try host2("delay", ["secs": "9", "path": "/v1/loft"])
        launch()
        see(text("Remember who signed in"), 7)
    }

    func testNothingToDoAndNothingYet() throws {
        launch()
        try pair()
        title("Nothing needs you")
        see(text("No goals yet"))
        shot("loft-empty")
        try host("board", ["name": "quiet"])
        see(app.buttons["1 quiet goal"])
        title("Nothing needs you")
        shot("loft-clear")
    }

    func testGoalsThatDoNotLoadHideNoQuestion() throws {
        try host("board", ["name": "broken"])
        try host.ask("job")
        launch()
        try pair()
        title("One answer needed")
        see(text("The goals on studio didn't load"))
        shot("loft-broken")
        try host("board", ["name": "busy"])
        see(text("Remember who signed in"))
        XCTAssertFalse(text("didn't load").exists)
    }

    func testNoAllClearWhileTheGoalsDoNotLoad() throws {
        try host("board", ["name": "broken"])
        launch()
        try pair()
        title("No questions that it knows of")
        see(text("The goals on studio didn't load"))
        try pair(host2)  // it has none, which says nothing about studio's
        title("No questions that it knows of")
        XCTAssertFalse(text("No goals yet").exists)
        shot("loft-unknown")
        try host("board", ["name": "quiet"])
        title("Nothing needs you")
    }

    func testTheLoftReadsWell() throws {
        try host("board", ["name": "busy"])
        try host("ask", ["name": "job", "workspace": "sign-in"])
        launch()
        try pair()
        title("One answer needed")
        var found: [String] = []
        for (look, args) in Self.looks {
            relaunch(args)
            title("One answer needed")
            see(text("Remember who signed in"))
            shot("loft-goals-" + look)
            found += try audit("loft-goals", look, wide: true, known: readable())
            app.swipeUp()
            clearOfTheClock()
            shot("loft-goals-lower-" + look)
            found += try audit("loft-goals-lower", look, wide: true, known: readable())
            app.swipeDown(velocity: .fast)
            app.swipeDown(velocity: .fast)
            let goal = app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Remember who signed in'")).firstMatch
            for _ in 0..<6 where !goal.isHittable { app.swipeUp(velocity: .slow) }
            goal.tap()
            see(text("Load the sign-in form at once"))
            shot("goal-" + look)
            found += try audit("goal", look, wide: true, known: readable())
        }
        XCTAssertEqual(found, [])
    }

    /// Scrolls on until no line is half under the status bar, where iOS blurs it.
    private func clearOfTheClock() {
        let bar = XCUIApplication(bundleIdentifier: "com.apple.springboard").statusBars.firstMatch.frame.maxY
        for _ in 0..<12 {
            guard app.staticTexts.allElementsBoundByIndex.map(\.frame).contains(where: { $0.minY < bar && $0.maxY > bar - 24 }) else { return }
            let from = app.coordinate(withNormalizedOffset: .init(dx: 0.5, dy: 0.6))
            from.press(forDuration: 0.05, thenDragTo: from.withOffset(.init(dx: 0, dy: -24)), withVelocity: .slow, thenHoldForDuration: 0.2)
        }
    }
}
