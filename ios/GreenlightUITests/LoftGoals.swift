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
        see(text("Holds up Make sign-in faster"))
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
        see(text("Make sign-in faster"))
        XCTAssertFalse(text("didn't load").exists)
    }

    func testOneTapShowsOneProjectOnBothFloors() throws {
        try host("board", ["name": "two"])
        try host("ask", ["name": "job", "workspace": "sign-in"])
        try host("ask", ["name": "goal"])
        launch()
        try pair()
        title("Two answers needed")
        shot("loft-projects")
        app.buttons["depot"].tap()
        title("One answer needed")
        see(app.buttons["One answer needed in other projects"])
        XCTAssertFalse(text("Make sign-in faster").exists)
        shot("loft-one-project")
        app.tabBars.buttons["Center"].tap()
        title("Center")
        see(app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'labels, '")).firstMatch)
        XCTAssertFalse(app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'sign-in, '")).firstMatch.exists)
        shot("center-one-project")
        app.buttons["All projects"].tap()
        see(app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'sign-in, '")).firstMatch)
        app.tabBars.buttons["Loft"].tap()
        title("Two answers needed")
    }

    func testAWorkspaceWithoutAGoalGetsOne() throws {
        try host("ask", ["name": "goal"])
        launch()
        try pair()
        title("One answer needed")
        XCTAssertFalse(text("answered on your Mac").exists)
        shot("goal-card")
        app.buttons["Set a goal…"].tap()
        let field = app.textViews["What should it get done?"].exists ? app.textViews["What should it get done?"] : app.textFields["What should it get done?"]
        see(app.buttons["send"])
        XCTAssertFalse(app.buttons["send"].isEnabled)
        field.tap()
        field.typeText("Print receipts on the new paper")
        shot("goal-typed")
        app.buttons["Hide keyboard"].tap()
        XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: 5))
        app.buttons["send"].tap()
        title("Nothing needs you")
        XCTAssertEqual(try host.answers, ["Print receipts on the new paper, phone"])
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
            see(text("Make sign-in faster"))
            shot("loft-goals-" + look)
            found += try audit("loft-goals", look, wide: true, known: readable())
            app.swipeUp()
            clearOfTheClock()
            shot("loft-goals-lower-" + look)
            found += try audit("loft-goals-lower", look, wide: true, known: readable())
        }
        XCTAssertEqual(found, [])
    }

    /// Scrolled words stop at the top edge of the floating tab bar on Loft, Center, Hosts and Terminal,
    /// while the last row of each page still scrolls fully clear of the bar.
    func testScrolledContentStopsAtTheTabBar() throws {
        try host("board", ["name": "two"])
        try host("ask", ["name": "job", "workspace": "sign-in"])
        try host("agent", ["asks": "long"])
        try host2("board", ["name": "busy"])
        try host2("ask", ["name": "long"])
        try host2("agent", ["asks": "long"])
        launch()
        try pair(host)
        try pair(host2)
        title("Two answers needed")
        app.buttons["Hosts"].tap()
        let away = app.switches["Away hours"]
        see(away)
        if away.value as? String == "0" { away.switches.firstMatch.tap() }  // tall enough to overflow at default text size
        see(app.staticTexts["From"])
        try until("away hours saved") { try self.host("away")["enabled"] as? Bool == true }
        for (look, args) in Self.looks.prefix(2) {
            relaunch(args)
            title("Two answers needed")
            see(text("Make sign-in faster"))
            let barTop = app.tabBars.firstMatch.frame.minY
            stopsAtTabBar("loft-" + look)
            for _ in 0..<4 { app.swipeUp() }
            let decided = app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Kept the old address book format'")).firstMatch
            see(decided)
            try until("loft-\(look): last row clears the tab bar") { decided.frame.maxY <= barTop + 1 }
            for _ in 0..<4 { app.swipeDown(velocity: .fast) }
            try until("loft-\(look): back at top") { self.app.buttons["Hosts"].isHittable }

            app.buttons["Hosts"].tap()
            see(app.staticTexts["studio"])
            stopsAtTabBar("hosts-" + look)
            for _ in 0..<3 { app.swipeUp() }
            let awayNote = text("Greenlight holds what can wait")
            see(awayNote)
            try until("hosts-\(look): last row clears the tab bar") { awayNote.frame.maxY <= barTop + 1 }
            app.navigationBars.buttons.firstMatch.tap()

            app.tabBars.buttons["Center"].tap()
            title("Center")
            if !text("Make sign-in faster").exists { app.buttons["List"].tap() }
            see(text("Make sign-in faster"))
            stopsAtTabBar("center-" + look)
            for _ in 0..<4 { app.swipeUp() }
            let foot = text("Connected over Tailscale")
            see(foot)
            try until("center-\(look): last row clears the tab bar") { foot.frame.maxY <= barTop + 1 }
            for _ in 0..<4 { app.swipeDown(velocity: .fast) }
            try until("center-\(look): back at top") { self.text("Make sign-in faster").isHittable }

            text("Make sign-in faster").tap()
            title("Make sign-in faster")
            see(text("Watch the terminal"))
            text("Watch the terminal").tap()
            let term = app.staticTexts["terminal"]
            see(term)
            XCTAssertTrue(term.label.contains("line 49"), "terminal-\(look): missing last line")
            try until("terminal-\(look): last line clears the tab bar") { term.frame.maxY <= barTop + 1 }
            stopsAtTabBar("terminal-" + look, down: true)
        }
    }

    /// Scrolls until no line is half under the status bar, where iOS blurs it: on, or back at the page's end. Never by less than 40 pt:
    /// a busy machine loses a short drag.
    private func clearOfTheClock() {
        let bar = XCUIApplication(bundleIdentifier: "com.apple.springboard").statusBars.firstMatch.frame.maxY
        var last: [CGRect] = [], end = false
        for _ in 0..<8 {
            let lines = app.staticTexts.allElementsBoundByIndex.map(\.frame)
            func clear(_ move: Double) -> Bool { !lines.contains { $0.minY + move < bar && $0.maxY + move > bar - 24 } }
            if clear(0) { return }
            end = end || lines == last
            last = lines
            guard let move = (40...300).flatMap({ end ? [Double($0)] : [-Double($0), Double($0)] }).first(where: clear) else { break }
            // a drag moves the page about 10 pt less than the finger
            let from = app.coordinate(withNormalizedOffset: .init(dx: 0.5, dy: 0.5))
            from.press(forDuration: 0.05, thenDragTo: from.withOffset(.init(dx: 0, dy: move + (move < 0 ? -12 : 12))), withVelocity: .slow, thenHoldForDuration: 0.2)
        }
        XCTFail("a line stays half under the clock: \(last)")
    }
}
