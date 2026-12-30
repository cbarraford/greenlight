import XCTest

/// The Runway tab (view only): what needs you on top, Chief's five-stage tracks, and Merged with proof, hide/show, and search.
@MainActor final class RunwayTab: PhoneTest {
    private func text(_ words: String) -> XCUIElement {
        app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS %@", words)).firstMatch
    }

    private func openRunway() {
        see(app.tabBars.buttons["Runway"])
        app.tabBars.buttons["Runway"].tap()
    }

    func testRunwayShowsQuestionsTracksAndMergedWithProof() throws {
        try host("board", ["name": "runway"])
        try host("ask", ["name": "job", "workspace": "sign-in"])
        launch()
        try pair()
        title("One answer needed")
        openRunway()

        title("One answer needed")
        see(text("The nightly job failed twice"))
        see(text("On the way"))

        // Tracks appear in earliest-stage-first order: Build (#50) before Review (#41) before Check (#35, moved) before Merge (#19).
        let build = app.descendants(matching: .any).matching(NSPredicate(format: "identifier == 'runway-track' AND label CONTAINS '#50'")).firstMatch
        let sentBack = app.descendants(matching: .any).matching(NSPredicate(format: "identifier == 'runway-track' AND label CONTAINS 'Sent back to Review'")).firstMatch
        let moved = app.descendants(matching: .any).matching(NSPredicate(format: "identifier == 'runway-track' AND label CONTAINS '#35' AND label CONTAINS 'moved since'")).firstMatch
        let parked = app.descendants(matching: .any).matching(NSPredicate(format: "identifier == 'runway-track' AND label CONTAINS 'Parked'")).firstMatch
        let ready = app.descendants(matching: .any).matching(NSPredicate(format: "identifier == 'runway-track' AND label CONTAINS '#19'")).firstMatch
        see(build)
        see(sentBack)
        see(moved)
        see(parked)
        see(ready)
        XCTAssertLessThan(build.frame.minY, sentBack.frame.minY)
        XCTAssertLessThan(sentBack.frame.minY, ready.frame.minY)

        // Merged section shows recorded proof summaries and expands per-quality details on tap.
        let webhooks = app.buttons.matching(NSPredicate(format: "identifier == 'runway-merged' AND label CONTAINS 'Ship payment webhooks'")).firstMatch
        for _ in 0..<6 where !webhooks.isHittable { app.swipeUp(velocity: .slow) }
        see(webhooks)
        see(text("Security not checked, 1 partly"))
        see(text("All checked"))
        webhooks.tap()
        see(text("Security: not checked"))
        see(text("Speed: partly checked"))
        shot("runway-merged-open")
        webhooks.tap()
        XCTAssertTrue(text("Security: not checked").goes(5))

        // Answering the question at the top settles it and updates the heading.
        app.swipeDown(velocity: .fast)
        app.swipeDown(velocity: .fast)
        let retry = app.buttons["Retry it"]
        see(retry)
        retry.tap()
        title("One change ready for you")
        XCTAssertEqual(try host.answers, ["Retry it, phone"])
    }

    func testMergedCanBeHiddenPersistsAndStillFoundBySearch() throws {
        try host("board", ["name": "runway"])
        launch()
        try pair()
        title("One goal ready for you")
        openRunway()
        title("One change ready for you")

        // Hide Merged and confirm rows fold to the heading and count.
        let hide = app.buttons["Hide merged changes"]
        for _ in 0..<6 where !hide.isHittable { app.swipeUp(velocity: .slow) }
        see(hide)
        hide.tap()
        see(app.buttons["Show merged changes"])
        XCTAssertFalse(app.buttons.matching(NSPredicate(format: "identifier == 'runway-merged' AND label CONTAINS 'Ship payment webhooks'")).firstMatch.exists)

        // Hidden preference persists across relaunch.
        relaunch([])
        title("One goal ready for you")
        openRunway()
        title("One change ready for you")
        let show = app.buttons["Show merged changes"]
        for _ in 0..<6 where !show.isHittable { app.swipeUp(velocity: .slow) }
        see(show)
        XCTAssertFalse(app.buttons.matching(NSPredicate(format: "identifier == 'runway-merged' AND label CONTAINS 'Ship payment webhooks'")).firstMatch.exists)

        // Searching finds hidden merged changes by proof summary without changing the heading.
        app.swipeDown(velocity: .fast)
        app.swipeDown(velocity: .fast)
        fill("runway-search", "Security not checked")
        title("One change ready for you")
        see(app.staticTexts["1 match"])
        see(text("Ship payment webhooks"))

        // An unmatched query shows the empty search state and Clear search restores the view.
        fill("runway-search", "zzzz-none")
        see(text("Nothing on Runway matches"))
        app.buttons["runway-clear-empty"].tap()
        see(text("Fix flaky retry queue"))
        for _ in 0..<6 where !show.isHittable { app.swipeUp(velocity: .slow) }
        see(show)
        show.tap()
        see(text("Ship payment webhooks"))
    }

    func testRunwayEmptyBrokenAndOfflineStates() throws {
        launch()
        try pair()
        title("Nothing needs you")
        openRunway()
        title("Nothing needs you")
        see(text("Nothing on Runway yet"))
        shot("runway-empty")

        try host("board", ["name": "broken"])
        title("No questions that it knows of")
        see(text("Runway on studio didn't load"))

        try host("board", ["name": "runway"])
        title("One change ready for you")
        see(text("Fix flaky retry queue"))

        // Offline shows cached tracks and merged changes with age.
        try host("stop")
        relaunch([])
        title("Can't reach your host")
        openRunway()
        title("Can't reach your host")
        see(text("Showing what it knew"))
        see(text("Fix flaky retry queue"))
    }

    func testRunwayReadsWell() throws {
        try host("board", ["name": "runway"])
        try host("ask", ["name": "job", "workspace": "sign-in"])
        launch()
        try pair()
        title("One answer needed")

        var found: [String] = []
        for (look, args) in Self.looks {
            relaunch(args)
            title("One answer needed")
            openRunway()
            title("One answer needed")
            see(text("Fix flaky retry queue"))
            shot("runway-" + look)
            found += try audit("runway", look, wide: true, known: readable())
            app.swipeUp()
            app.swipeUp()
            clearOfTheClock()
            shot("runway-lower-" + look)
            found += try audit("runway-lower", look, wide: true, known: readable())
        }
        XCTAssertEqual(found, [])
    }

    func testMergedPaginationExpandsCollapsesAndResetsOnQueryChange() throws {
        try host("board", ["name": "runway_many"])
        launch()
        try pair()
        title("Nothing needs you")
        openRunway()
        title("Nothing needs you")

        // Normal view caps at 10 merged rows with "Show 45 more" / "Show fewer".
        see(text("Batch merge item 55"))
        let showMore = app.buttons["Show 45 more"]
        for _ in 0..<8 where !showMore.isHittable { app.swipeUp(velocity: .slow) }
        see(showMore)
        XCTAssertFalse(text("Batch merge item 01").exists)
        showMore.tap()
        see(text("Batch merge item 40"))
        for _ in 0..<25 where !app.buttons["Show fewer"].isHittable { app.swipeUp(velocity: .fast) }
        see(app.buttons["Show fewer"])
        app.buttons["Show fewer"].tap()
        see(showMore)

        // Search caps at 50 merged matches with "Show all 55 matches" and resets when the query changes.
        for _ in 0..<6 where !app.textFields["runway-search"].isHittable { app.swipeDown(velocity: .fast) }
        fill("runway-search", "Batch merge")
        app.textFields["runway-search"].typeText("\n")
        see(app.staticTexts["55 matches"])
        let showAllMatches = app.buttons["Show all 55 matches"]
        for _ in 0..<25 where !showAllMatches.isHittable { app.swipeUp(velocity: .fast) }
        see(showAllMatches)
        showAllMatches.tap()
        see(app.buttons["Show fewer matches"])

        // Changing the query resets expanded search pagination back to the 50-row cap.
        for _ in 0..<25 where !app.textFields["runway-search"].isHittable { app.swipeDown(velocity: .fast) }
        fill("runway-search", "Batch")
        app.textFields["runway-search"].typeText("\n")
        see(app.staticTexts["55 matches"])
        for _ in 0..<25 where !showAllMatches.isHittable { app.swipeUp(velocity: .fast) }
        see(showAllMatches)
    }

    func testGoalsFailureShowsNoticeOnRunwayWhileTracksLoad() throws {
        try host("board", ["name": "runway"])
        try host("fail", ["path": "/v1/loft"])
        launch(poll: 600)
        try pair()
        title("No questions that it knows of")
        openRunway()
        see(text("The goals on studio didn't load"))
        see(text("Fix flaky retry queue"))
    }
}
