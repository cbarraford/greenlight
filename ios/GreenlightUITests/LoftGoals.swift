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
