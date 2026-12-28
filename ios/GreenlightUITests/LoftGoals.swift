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

    /// Scrolled words stop at the top edge of the floating tab bar on Loft, Center, Terminal (dark, light and large)
    /// and Hosts (dark and light at large text, where it overflows), while the last row of each page still scrolls clear of the bar.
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
        if away.value as? String == "0" { away.switches.firstMatch.tap() }
        see(app.staticTexts["From"])
        try until("away hours saved") { try self.host("away")["enabled"] as? Bool == true }

        // Loft, Center (List) and Terminal overflow in all three looks; Hosts overflows at accessibility text sizes (dark and light).
        for (look, args) in Self.looks {
            relaunch(args)
            title("Two answers needed")
            see(text("Make sign-in faster"))
            let barTop = app.tabBars.firstMatch.frame.minY
            stopsAtTabBar("loft-" + look)
            for _ in 0..<5 { app.swipeUp() }
            let decidedQuery = app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Kept the old address book format'"))
            try until("loft-\(look): both decisions loaded and bottommost clears the tab bar") {
                let rows = decidedQuery.allElementsBoundByIndex
                guard rows.count == 2, let last = rows.max(by: { $0.frame.maxY < $1.frame.maxY }) else { return false }
                return last.frame.maxY <= barTop + 1
            }
            for _ in 0..<5 { app.swipeDown(velocity: .fast) }
            try until("loft-\(look): back at top") { self.app.buttons["Hosts"].isHittable }

            if look == "large" {
                try verifyHostsStopsAtTabBar("hosts-" + look)
            }

            app.tabBars.buttons["Center"].tap()
            title("Center")
            if look != "large" {
                see(app.buttons["List"])
                app.buttons["List"].tap()
            }
            see(text("Answer its agent"))  // List rows show each workspace's next action; hexes don't
            stopsAtTabBar("center-" + look)
            for _ in 0..<6 { app.swipeUp() }
            let updated = text("Updated ")  // bottommost line even when the footer stacks at large text
            see(updated)
            try until("center-\(look): last row clears the tab bar") { updated.frame.maxY <= barTop + 1 }
            for _ in 0..<6 { app.swipeDown(velocity: .fast) }
            try until("center-\(look): back at top") { self.text("Make sign-in faster").isHittable }

            text("Make sign-in faster").tap()
            title("Make sign-in faster")
            for _ in 0..<3 where !text("Watch the terminal").isHittable { app.swipeUp() }
            see(text("Watch the terminal"))
            text("Watch the terminal").tap()
            let term = app.staticTexts["terminal"]
            see(term)
            XCTAssertTrue(term.label.contains("line 100"), "terminal-\(look): missing last line")
            try until("terminal-\(look): last line clears the tab bar") { term.frame.maxY <= barTop + 1 }
            stopsAtTabBar("terminal-" + look, down: true)
        }

        // Also check Hosts in light appearance at accessibility text size, where it overflows past the tab bar.
        relaunch(["-look", "light", "-UIPreferredContentSizeCategoryName", "UICTContentSizeCategoryAccessibilityL"])
        title("Two answers needed")
        try verifyHostsStopsAtTabBar("hosts-light-large")
    }

    private func verifyHostsStopsAtTabBar(_ name: String) throws {
        let barTop = app.tabBars.firstMatch.frame.minY
        app.buttons["Hosts"].tap()
        see(app.staticTexts["studio"])
        see(app.staticTexts["From"])  // wait for Away hours to load so the full page is laid out
        stopsAtTabBar(name)
        for _ in 0..<4 { app.swipeUp() }
        let awayNote = text("Greenlight holds what can wait")
        see(awayNote)
        try until("\(name): last row clears the tab bar") { awayNote.frame.maxY <= barTop + 1 }
        app.navigationBars.buttons.firstMatch.tap()
    }

    private func field() -> XCUIElement {
        app.textViews.firstMatch.exists ? app.textViews.firstMatch : app.textFields.firstMatch
    }

    private func focusField() -> XCUIElement {
        let input = field()
        see(input)
        if !app.buttons["Hide keyboard"].exists { input.tap() }
        if !app.buttons["Hide keyboard"].waitForExistence(timeout: 3) {
            input.tap()
            see(app.buttons["Hide keyboard"])
        }
        see(app.keyboards.firstMatch)
        return input
    }

    private func verifyKeyboardHides(_ page: String, send: XCUIElement, barTop: CGFloat) throws {
        let restingMaxY = send.frame.maxY
        _ = focusField()
        try until("\(page): Send clears the keyboard") { send.frame.maxY <= self.app.keyboards.firstMatch.frame.minY + 1 }
        app.buttons["Hide keyboard"].tap()
        XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: 5), "\(page): keyboard stayed up")
        XCTAssertFalse(app.buttons["Hide keyboard"].exists, "\(page): Hide keyboard button stayed visible")
        try until("\(page): Composer returned to its resting position") {
            abs(send.frame.maxY - restingMaxY) <= 2 && send.frame.maxY <= barTop + 1
        }
    }

    /// Answer, Workspace and Chief keep their bottom inset controls clear of the tab bar, handle keyboard
    /// presentation/dismissal, and never let scrolled content show behind or beside the tab bar.
    func testBottomInsetPagesStopAtTheTabBar() throws {
        try host("board", ["name": "busy"])
        try host("ask", ["name": "long"])
        try host("agent", ["asks": "picker"])
        launch()
        try pair()
        title("One answer needed")

        // Seed seven Chief turns (four long replies + three follow-ups) so Chief overflows by well over two drags in every look.
        app.tabBars.buttons["Chief"].tap()
        title("Chief")
        func sayToChief(_ words: String) {
            let input = focusField()
            input.typeText(words)
            app.buttons["Send"].tap()
        }
        sayToChief("Where are we?")
        see(app.buttons["Leave it"])
        for _ in 0..<3 {
            app.buttons["Leave it"].tap()
            see(app.buttons["Yes"])
            sayToChief("Where are we?")
            see(app.buttons["Leave it"])
        }

        for (look, args) in Self.looks {
            relaunch(args)
            title("One answer needed")
            let barTop = app.tabBars.firstMatch.frame.minY

            // Answer: send button stays above tab bar; at large text, scrolling keeps tab bar region unchanged and reaches the bottom button.
            app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Details for'")).firstMatch.tap()
            let send = app.buttons["send"]
            see(send)
            XCTAssertLessThanOrEqual(send.frame.maxY, barTop + 1, "answer-\(look): Send sat behind the tab bar")
            if look == "large" {
                stopsAtTabBar("answer-" + look)
                for _ in 0..<4 { app.swipeUp() }
                let lastRow = app.buttons["Ask Chief about this…"]
                see(lastRow)
                try until("answer-\(look): last row clears Send") { lastRow.isHittable && lastRow.frame.maxY <= send.frame.minY + 1 }
            }
            app.navigationBars.buttons.firstMatch.tap()

            // Workspace: composer stays above tab bar, keyboard opens and hides cleanly, and large-text scrolling stops at the bar.
            app.tabBars.buttons["Center"].tap()
            title("Center")
            let signIn = app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'sign-in, ' OR label BEGINSWITH 'Make sign-in faster'")).firstMatch
            see(signIn)
            signIn.tap()
            title("Make sign-in faster")
            let wsSend = app.buttons["Send"]
            see(wsSend)
            XCTAssertLessThanOrEqual(wsSend.frame.maxY, barTop + 1, "workspace-\(look): Composer sat behind the tab bar")
            if look == "dark" {
                try verifyKeyboardHides("workspace", send: wsSend, barTop: barTop)
            }
            if look == "large" {
                stopsAtTabBar("workspace-" + look)
                for _ in 0..<4 { app.swipeUp() }
                let watch = text("Watch the terminal")
                see(watch)
                try until("workspace-\(look): last row clears Composer") { watch.isHittable && watch.frame.maxY <= wsSend.frame.minY + 1 }
            }

            // Chief: composer stays above tab bar, keyboard opens and hides cleanly, and scrolling leaves tab bar region unchanged.
            app.tabBars.buttons["Chief"].tap()
            title("Chief")
            let chiefSend = app.buttons["Send"]
            see(chiefSend)
            see(app.buttons["Leave it"])
            XCTAssertLessThanOrEqual(chiefSend.frame.maxY, barTop + 1, "chief-\(look): Composer sat behind the tab bar")
            if look == "dark" {
                try verifyKeyboardHides("chief", send: chiefSend, barTop: barTop)
            }
            try until("chief-\(look): last choice clears Composer") { self.app.buttons["Leave it"].isHittable && self.app.buttons["Leave it"].frame.maxY <= chiefSend.frame.minY + 1 }
            stopsAtTabBar("chief-" + look, down: true)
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
