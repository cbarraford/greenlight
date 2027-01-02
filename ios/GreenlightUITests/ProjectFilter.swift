import XCTest

/// Project filter across Loft, Runway and Center: multi-host list, multi-select, persistence, hidden questions, older hosts, and readability.
@MainActor final class ProjectFilterUITests: PhoneTest {
    private func text(_ words: String) -> XCUIElement {
        app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS %@", words)).firstMatch
    }

    private func openPicker() {
        let btn = app.buttons["project-filter"]
        see(btn)
        btn.tap()
        see(app.buttons["project-option-all"])
    }

    private func tick(_ project: String) {
        let row = app.buttons.matching(NSPredicate(format: "identifier == 'project-option' AND label CONTAINS %@", project)).firstMatch
        see(row)
        row.tap()
    }

    func testProjectFilterAcrossHostsViewsAndRelaunch() throws {
        try host("board", ["name": "projects"])
        try host("ask", ["name": "job", "id": "a1-1", "workspace": "shop-cart", "repo": "acme/shop", "question": "Retry the shop checkout check?"])
        try host("ask", ["name": "job", "id": "a2-1", "workspace": "bill-tax", "repo": "acme/billing", "question": "Retry the billing tax job?"])
        try host2("board", ["name": "projects_b"])
        try host2("ask", ["name": "job", "id": "b1-1", "workspace": "docs-guide", "repo": "acme/docs", "question": "Publish the docs migration guide?"])

        launch()
        try pair()
        try pair(host2)
        title("Three answers needed")
        see(text("Retry the shop checkout check?"))
        see(text("Publish the docs migration guide?"))

        // Open picker on Loft and see projects across both paired hosts.
        openPicker()
        see(app.buttons.matching(NSPredicate(format: "identifier == 'project-option' AND label CONTAINS 'acme/billing'")).firstMatch)
        see(app.buttons.matching(NSPredicate(format: "identifier == 'project-option' AND label CONTAINS 'acme/docs'")).firstMatch)
        see(app.buttons.matching(NSPredicate(format: "identifier == 'project-option' AND label CONTAINS 'acme/shop'")).firstMatch)
        shot("project-picker")
        tick("acme/shop")
        app.buttons["Done"].tap()

        // Loft filters to acme/shop and warns about the 2 hidden questions; Loft tab badge stays unfiltered (3).
        title("One answer needed")
        see(text("2 questions hidden"))
        see(text("Retry the shop checkout check?"))
        see(text("Speed up shop checkout"))
        XCTAssertFalse(text("Retry the billing tax job?").exists)
        XCTAssertFalse(text("Fix billing tax rounding").exists)
        XCTAssertFalse(text("Write API migration guide").exists)
        XCTAssertEqual(app.tabBars.buttons["Loft"].value as? String, "3 items")

        // Runway shares the same remembered choice and hidden-questions notice.
        app.tabBars.buttons["Runway"].tap()
        title("One answer needed")
        see(text("2 questions hidden"))
        see(text("Speed up shop checkout"))
        XCTAssertFalse(text("Fix billing tax rounding").exists)
        XCTAssertFalse(text("Write API migration guide").exists)

        // Center shares the same remembered choice and hidden-questions notice.
        app.tabBars.buttons["Center"].tap()
        title("Center")
        see(text("2 questions hidden"))
        see(app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'shop-cart, '")).firstMatch)
        XCTAssertFalse(app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'bill-tax, '")).firstMatch.exists)
        XCTAssertFalse(app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'docs-guide, '")).firstMatch.exists)

        // Chief stays unfiltered (no project picker or hidden-questions notice).
        app.tabBars.buttons["Chief"].tap()
        title("Chief")
        XCTAssertFalse(app.buttons["project-filter"].exists)
        XCTAssertFalse(text("questions hidden").exists)

        // Tick a second project from Center -> "2 projects", 1 question hidden.
        app.tabBars.buttons["Center"].tap()
        openPicker()
        tick("acme/billing")
        app.buttons["Done"].tap()
        see(text("2 projects"))
        see(text("1 question hidden"))
        see(app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'shop-cart, '")).firstMatch)
        see(app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'bill-tax, '")).firstMatch)
        XCTAssertFalse(app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'docs-guide, '")).firstMatch.exists)

        // Selection persists across relaunch.
        relaunch([])
        title("Two answers needed")
        see(text("2 projects"))
        see(text("1 question hidden"))

        // Tapping "Show all" on the hidden-questions notice returns to All projects.
        app.buttons["hidden-questions-show-all"].tap()
        title("Three answers needed")
        see(text("All projects"))
        XCTAssertFalse(text("question hidden").exists)
        see(text("Publish the docs migration guide?"))
    }

    func testOlderHostItemsWithNoProjectStayVisibleWhileFiltered() throws {
        try host("board", ["name": "projects"])
        try host("ask", ["name": "job", "id": "a1-1", "workspace": "bill-tax", "repo": "acme/billing", "question": "Retry the billing tax job?"])
        try host2("board", ["name": "projects_old"])
        try host2("ask", ["name": "job", "id": "b1-1", "question": "Host-wide outage needs attention?"])

        launch()
        try pair()
        try pair(host2)
        title("Two answers needed")

        openPicker()
        tick("acme/shop")
        app.buttons["Done"].tap()

        // Billing question is hidden, while host-wide / older-host items with no project stay visible across all three tabs.
        title("One answer needed")
        see(text("1 question hidden"))
        see(text("Host-wide outage needs attention?"))
        see(text("Legacy host fix"))
        XCTAssertFalse(text("Retry the billing tax job?").exists)

        app.tabBars.buttons["Runway"].tap()
        see(text("Legacy host fix"))
        XCTAssertFalse(text("Fix billing tax rounding").exists)

        app.tabBars.buttons["Center"].tap()
        see(app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'legacy-fix, '")).firstMatch)
        XCTAssertFalse(app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'bill-tax, '")).firstMatch.exists)
    }

    func testLaterSkipsHiddenQuestionsAndUnpairingTheLastHostOffersPairing() throws {
        try host("board", ["name": "projects"])
        try host("ask", ["name": "job", "id": "a1-1", "mins": "30", "workspace": "shop-cart", "repo": "acme/shop", "question": "First shop question?"])
        try host("ask", ["name": "job", "id": "a2-1", "mins": "20", "workspace": "bill-tax", "repo": "acme/billing", "question": "Billing question?"])
        try host("ask", ["name": "job", "id": "a3-1", "mins": "10", "workspace": "shop-cart", "repo": "acme/shop", "question": "Second shop question?"])
        launch()
        try pair()
        title("Three answers needed")
        openPicker()
        tick("acme/shop")
        app.buttons["Done"].tap()
        title("Two answers needed")

        app.buttons["Details for First shop question?"].tap()
        see(app.staticTexts["1 of 2"])
        app.buttons["Later"].tap()
        see(app.staticTexts["2 of 2"])
        see(text("Second shop question?"))
        app.buttons["Later"].tap()
        title("Two answers needed")

        app.buttons["Hosts"].tap()
        app.buttons["Unpair studio"].tap()
        app.buttons["Unpair"].firstMatch.tap()
        see(app.buttons["Pair a host…"])
        app.navigationBars.buttons.firstMatch.tap()
        app.tabBars.buttons["Center"].tap()
        see(text("No host paired"))
        XCTAssertFalse(text("No workspaces in").exists)
    }

    func testTheListStaysOpenAndAnEmptyProjectSaysSo() throws {
        try host("board", ["name": "projects_b"])  // one project
        let id = try host("ask", ["name": "job", "id": "a1-1", "repo": "acme/empty", "question": "Is anyone here?"])["id"] as? String
        launch()
        try pair()
        title("One answer needed")
        openPicker()
        tick("acme/empty")
        app.buttons["Done"].tap()

        // Nothing but its question is in the project, so Center says so, and one tap shows everything again.
        app.tabBars.buttons["Center"].tap()
        see(text("No workspaces in acme/empty"))
        shot("filter-empty")
        app.buttons["project-filter-clear"].tap()
        see(app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'docs-guide, '")).firstMatch)

        // Once the question is answered, unticking its project leaves one project: the open list must not close by itself.
        openPicker()
        tick("acme/empty")
        app.buttons["Done"].tap()
        try host("answer", ["id": try XCTUnwrap(id), "text": "Retry it"])
        app.tabBars.buttons["Loft"].tap()
        title("Nothing needs you in acme/empty")
        openPicker()
        tick("acme/empty")
        XCTAssertFalse(app.buttons["Done"].waitForNonExistence(timeout: 3))
        see(app.buttons["project-option-all"])
        app.buttons["Done"].tap()
        XCTAssertTrue(app.buttons["project-filter"].waitForNonExistence(timeout: 10), "one project needs no filter")
        title("Nothing needs you")
    }

    func testProjectFilterReadsWellInAllLooks() throws {
        try host("board", ["name": "projects"])
        try host("ask", ["name": "job", "id": "a1-1", "workspace": "bill-tax", "repo": "acme/billing", "question": "Retry the billing tax job?"])
        launch()
        try pair()
        title("One answer needed")
        openPicker()
        tick("acme/shop")
        app.buttons["Done"].tap()
        see(text("1 question hidden"))

        var found: [String] = []
        for (look, args) in Self.looks {
            relaunch(args)
            title("Nothing needs you in acme/shop")
            see(text("1 question hidden"))
            shot("filter-loft-" + look)
            found += try audit("filter-loft", look, wide: true, known: readable())

            app.tabBars.buttons["Runway"].tap()
            see(text("1 question hidden"))
            shot("filter-runway-" + look)
            found += try audit("filter-runway", look, wide: true, known: readable())

            app.tabBars.buttons["Center"].tap()
            see(text("1 question hidden"))
            shot("filter-center-" + look)
            found += try audit("filter-center", look, wide: true, known: readable())

            openPicker()
            shot("filter-picker-" + look)
            found += try audit("filter-picker", look, wide: true)
            app.buttons["Done"].tap()
        }
        XCTAssertEqual(found, [])
    }

    func testDesktopMultiRepoProjectFiltersAcrossMemberReposAndUnassignedRepo() throws {
        try host("projects", ["data": #"[{"id":"p1","name":"Commerce","repos":["shop","billing"],"dirs":[]}]"#])
        try host("board", ["name": "projects"])
        try host("ask", ["name": "job", "id": "a1-1", "workspace": "shop-cart", "repo": "acme/shop", "question": "Retry the shop checkout check?"])
        try host("ask", ["name": "job", "id": "a2-1", "workspace": "bill-tax", "repo": "acme/billing", "question": "Retry the billing tax job?"])
        try host2("board", ["name": "projects_b"])
        try host2("ask", ["name": "job", "id": "b1-1", "workspace": "docs-guide", "repo": "acme/docs", "question": "Publish the docs migration guide?"])

        launch()
        try pair()
        try pair(host2)
        title("Three answers needed")

        // Picker shows the desktop Project "Commerce" (not individual acme/shop & acme/billing) plus unassigned acme/docs.
        openPicker()
        see(app.buttons.matching(NSPredicate(format: "identifier == 'project-option' AND label CONTAINS 'Commerce'")).firstMatch)
        see(app.buttons.matching(NSPredicate(format: "identifier == 'project-option' AND label CONTAINS 'acme/docs'")).firstMatch)
        XCTAssertFalse(app.buttons.matching(NSPredicate(format: "identifier == 'project-option' AND label CONTAINS 'acme/shop'")).firstMatch.exists)
        XCTAssertFalse(app.buttons.matching(NSPredicate(format: "identifier == 'project-option' AND label CONTAINS 'acme/billing'")).firstMatch.exists)
        tick("Commerce")
        app.buttons["Done"].tap()

        // Loft shows BOTH member repos (shop + billing), hides unassigned docs, warns about 1 hidden question, and keeps Loft badge unfiltered (3).
        title("Two answers needed")
        see(text("1 question hidden"))
        see(text("Retry the shop checkout check?"))
        see(text("Retry the billing tax job?"))
        see(text("Speed up shop checkout"))
        see(text("Fix billing tax rounding"))
        XCTAssertFalse(text("Publish the docs migration guide?").exists)
        XCTAssertFalse(text("Write API migration guide").exists)
        XCTAssertEqual(app.tabBars.buttons["Loft"].value as? String, "3 items")

        // Runway shows BOTH member repos and hides docs.
        app.tabBars.buttons["Runway"].tap()
        title("Two answers needed")
        see(text("Speed up shop checkout"))
        see(text("Fix billing tax rounding"))
        XCTAssertFalse(text("Write API migration guide").exists)

        // Center shows BOTH member repos and hides docs.
        app.tabBars.buttons["Center"].tap()
        title("Center")
        see(app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'shop-cart, '")).firstMatch)
        see(app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'bill-tax, '")).firstMatch)
        XCTAssertFalse(app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'docs-guide, '")).firstMatch.exists)
    }

    func testProjectNameMatchingAnotherProjectsRepoAndLegacyRawSelection() throws {
        try host("projects", ["data": #"[{"id":"p1","name":"Commerce","repos":["Shop","billing"],"dirs":[]},{"id":"p2","name":"shop","repos":["pos","inventory"],"dirs":[]}]"#])
        try host("ask", ["name": "job", "id": "a1-1", "workspace": "shop-cart", "repo": "Shop", "question": "Retry the shop checkout check?"])
        try host("ask", ["name": "job", "id": "a2-1", "workspace": "bill-tax", "repo": "acme/billing", "question": "Retry the billing tax job?"])
        try host("ask", ["name": "job", "id": "a3-1", "workspace": "pos-term", "repo": "pos", "question": "Approve POS terminal rollout?"])
        try host("ask", ["name": "job", "id": "a4-1", "workspace": "inv-sync", "repo": "inventory", "question": "Sync inventory stock counts?"])

        launch()
        try pair()
        title("Four answers needed")

        // Fresh selection of "shop" (differing case from Commerce's "Shop" repo) shows only pos + inventory, never Commerce's Shop.
        openPicker()
        see(app.buttons.matching(NSPredicate(format: "identifier == 'project-option' AND label CONTAINS 'Commerce'")).firstMatch)
        see(app.buttons.matching(NSPredicate(format: "identifier == 'project-option' AND label CONTAINS 'shop'")).firstMatch)
        tick("shop")
        app.buttons["Done"].tap()

        title("Two answers needed")
        see(text("2 questions hidden"))
        see(text("Approve POS terminal rollout?"))
        see(text("Sync inventory stock counts?"))
        XCTAssertFalse(text("Retry the shop checkout check?").exists)
        XCTAssertFalse(text("Retry the billing tax job?").exists)

        // Pre-upgrade legacy raw selection ("acme/billing") still matches until unticked, then switching to "shop" stays scoped to shop.
        relaunch(["-legacy-projects", "acme/billing"])
        title("One answer needed")
        see(text("3 questions hidden"))
        see(text("Retry the billing tax job?"))
        XCTAssertFalse(text("Retry the shop checkout check?").exists)
        XCTAssertFalse(text("Approve POS terminal rollout?").exists)

        openPicker()
        tick("acme/billing")
        tick("shop")
        app.buttons["Done"].tap()

        title("Two answers needed")
        see(text("Approve POS terminal rollout?"))
        see(text("Sync inventory stock counts?"))
        XCTAssertFalse(text("Retry the shop checkout check?").exists)
        XCTAssertFalse(text("Retry the billing tax job?").exists)
    }
}
