import XCTest

/// A widget added to the Home Screen from the gallery as a person adds it, and what a tap on it opens.
/// The widget runs outside the app and reads the pairing the app keeps, so this uses that one and not a test's own.
@MainActor class WidgetOnHome: PhoneTest {
    private let phone = XCUIApplication(bundleIdentifier: "com.apple.springboard")

    /// The gallery's pages, in the order of `GreenlightWidgets` and of each one's sizes.
    enum Page: Int, CaseIterable { case answersSmall = 1, answersMedium, runwayMedium, runwayLarge, centerSmall, centerLarge }

    /// Also after a failure: a widget or an open gallery left behind would be in the next test's way.
    override func tearDown() {
        continueAfterFailure = true
        nonisolated(unsafe) let me = self  // XCTest calls this on the main thread; an async one that fails a check hangs it
        MainActor.assumeIsolated { me.removeWidgets() }
        super.tearDown()
    }

    /// Pairs the app with a host that has this board, and answers what iOS asks.
    func ready(_ board: String) throws {
        vault = ""
        try host("board", ["name": board])
        launch("-fresh", "1")
        let allow = phone.alerts.buttons["Allow"]
        try pair()
        if allow.waitForExistence(timeout: 5) { allow.tap() }  // asked once for each install
    }

    func widget(_ words: String) -> XCUIElement {
        phone.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS %@", words)).firstMatch
    }

    func addWidget(_ page: Page) throws {
        phone.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.75)).press(forDuration: 2)  // an empty part of the Home Screen
        press(phone.buttons["Edit"])
        press(phone.buttons["Add Widget"])
        let search = phone.searchFields.firstMatch
        see(search)
        search.tap()
        search.typeText("Greenlight")
        // The search field and the app's icon behind the gallery say Greenlight too: the result is the one just under the field
        let named = phone.descendants(matching: .any).matching(NSPredicate(format: "label == 'Greenlight'"))
        let edge = search.frame.maxY
        var result: XCUIElement?
        try until("the gallery finds Greenlight") {
            result = named.allElementsBoundByIndex.first { $0.frame.minY >= edge && $0.frame.minY < edge + 150 && $0.isHittable }
            return result != nil
        }
        result?.tap()
        let add = phone.buttons.matching(NSPredicate(format: "label CONTAINS 'Add Widget'")).firstMatch
        see(add)
        for _ in 0..<8 where galleryPage()?.at != page.rawValue {
            phone.coordinate(withNormalizedOffset: CGVector(dx: 0.8, dy: 0.55))
                .press(forDuration: 0.05, thenDragTo: phone.coordinate(withNormalizedOffset: CGVector(dx: 0.15, dy: 0.55)))
            RunLoop.current.run(until: .now + 1)
        }
        snap("gallery-\(page)")
        let at = galleryPage()
        XCTAssertEqual(at?.at, page.rawValue, "never at \(page) in the gallery")
        XCTAssertEqual(at?.of, Page.allCases.count, "a widget or a size came or went: Page is out of date")
        add.tap()
        XCTAssertTrue(add.goes(Self.showSecs), "the widget gallery stayed open")
        press(phone.buttons["Done"])
    }

    /// The gallery's dots say "Page 4 of 6". The Home Screen's own are still there behind it, higher up.
    private func galleryPage() -> (at: Int, of: Int)? {
        let dots = phone.pageIndicators.allElementsBoundByIndex.max { $0.frame.minY < $1.frame.minY }
        let n = (dots?.value as? String ?? "").split(separator: " ").compactMap { Int($0) }
        return n.count == 2 ? (n[0], n[1]) : nil
    }

    /// A widget of the app's, whatever it says: it has the app's name, as its icon has, and is wider.
    var installed: XCUIElement? {
        phone.icons.matching(NSPredicate(format: "label == 'Greenlight'")).allElementsBoundByIndex.first { $0.frame.width > 120 }
    }

    func removeWidgets() {
        XCUIDevice.shared.press(.home)  // closes the gallery too
        RunLoop.current.run(until: .now + 1)
        for _ in 0..<4 {
            guard var w = installed else { return }
            for _ in 0..<3 where w.frame.minX >= phone.frame.width {  // Home, pressed on the Home Screen, turns to its first page
                phone.swipeLeft()
                RunLoop.current.run(until: .now + 1)
                w = installed ?? w
            }
            w.press(forDuration: 1.5)
            press(phone.buttons["Remove Widget"])
            press(phone.alerts.buttons["Remove"])
            RunLoop.current.run(until: .now + 1)
        }
        XCTAssertNil(installed, "the widget is still on the Home Screen")
    }

    /// Stays in the app for longer than iOS was seen to hold back a widget request that follows another closely. Such requests ran 5.5 and 6.4 s
    /// after the one before them with the app on screen. Seven others didn't run in the minute after the app had left.
    func stayForRedraws() {
        RunLoop.current.run(until: .now + 10)
    }

    func press(_ b: XCUIElement, line: UInt = #line) {
        XCTAssertTrue(b.comes(15), "\(b) never showed\n\(phone.debugDescription)", line: line)
        b.tap()
    }

    /// The whole screen: `shot` takes only the app's.
    func snap(_ name: String) {
        let a = XCTAttachment(screenshot: XCUIScreen.main.screenshot())
        a.name = "shot-" + name
        a.lifetime = .keepAlways
        add(a)
    }
}

@MainActor final class RunwayOnHome: WidgetOnHome {
    func testTheLargeWidgetOpensAWorkspaceAndTheLoft() throws {
        try ready("busy")
        title("One goal ready for you")

        removeWidgets()  // one that a killed run left behind
        try addWidget(.runwayLarge)
        let row = widget("Remember who signed in,")
        see(row, 60)
        XCTAssertNotNil(installed, "removeWidgets wouldn't find it")
        XCTAssertTrue(widget("merged since").exists, "only the large size says what merged")
        snap("runway-home-large")

        row.tap()
        title("Remember who signed in")
        XCTAssertTrue(app.navigationBars["sign-in"].exists)
        snap("runway-home-workspace")

        XCUIDevice.shared.press(.home)
        press(widget("Search finds words with typos"))  // with the first still open: it has to give way
        title("Search finds words with typos in them, in every language the shop sells in")
        XCTAssertTrue(app.navigationBars["search"].exists)
        snap("runway-home-second")

        XCUIDevice.shared.press(.home)
        press(widget("One change ready for you"))
        XCTAssertTrue(app.wait(for: .runningForeground, timeout: 15))
        let loft = app.tabBars.buttons["Loft"]
        see(loft)
        try until("the heading opens the Loft") { loft.isSelected }
        snap("runway-home-loft")
    }
}

@MainActor final class CenterOnHome: WidgetOnHome {
    func testTheLargeWidgetOpensEachWorkspaceAndTheCenter() throws {
        try ready("busy")
        title("One goal ready for you")
        removeWidgets()
        try addWidget(.centerLarge)
        let first = widget("sign-in, Needs you")
        see(first, 60)
        XCTAssertTrue(widget("receipts, Crashed").exists)
        let was = XCUIDevice.shared.appearance
        defer { XCUIDevice.shared.appearance = was }
        for look in [XCUIDevice.Appearance.dark, .light] {
            XCUIDevice.shared.appearance = look
            RunLoop.current.run(until: .now + 2)
            snap("center-home-large-\(look == .dark ? "dark" : "light")")
        }

        first.tap()
        title("Remember who signed in")
        XCTAssertTrue(app.navigationBars["sign-in"].exists)

        XCUIDevice.shared.press(.home)
        press(widget("search, Working"))  // with the first still open: it has to give way
        title("Search finds words with typos in them, in every language the shop sells in")
        XCTAssertTrue(app.navigationBars["search"].exists)
        snap("center-home-second")

        XCUIDevice.shared.press(.home)
        press(widget("1 needs you, 1 crashed"))  // the counts belong to no workspace
        title("Center")
        XCTAssertTrue(app.wait(for: .runningForeground, timeout: 15))
        stayForRedraws()  // the app was opened three times in a few seconds

        try host("board", ["name": "crowded"])
        see(app.buttons.matching(NSPredicate(format: "label CONTAINS 'extra-12'")).firstMatch)
        stayForRedraws()
        XCUIDevice.shared.press(.home)
        see(widget("Showing 14 of 19"), 60)
        snap("center-home-large-crowded")

        try host("board", ["name": ""])
        press(widget("Showing 14 of 19"))
        title("Center")
        XCTAssertTrue(app.buttons.matching(NSPredicate(format: "label CONTAINS 'extra-12'")).firstMatch.goes(15))
        stayForRedraws()
        XCUIDevice.shared.press(.home)
        see(widget("Nothing going on"), 60)
        snap("center-home-large-empty")
    }

    func testTheSmallWidgetOpensTheCenterAndSaysWhenAHostIsAwayOrGone() throws {
        try ready("crowded")
        title("One goal ready for you")
        removeWidgets()
        try addWidget(.centerSmall)
        let hexes = widget("Showing 8 of 19")
        see(hexes, 60)
        XCTAssertNotNil(installed, "removeWidgets wouldn't find it")
        XCTAssertFalse(widget("As of ").exists, "its host answers")
        snap("center-home-small")
        hexes.tap()
        title("Center")
        stayForRedraws()

        // Each time the app hears first: that changes what it knows of its hosts, which is when it asks iOS for new widgets
        let away = app.staticTexts.matching(NSPredicate(format: "label CONTAINS %@", "Can't reach studio")).firstMatch
        try host("stop")
        see(away, 30)
        stayForRedraws()
        XCUIDevice.shared.press(.home)
        see(widget("As of "), 60)
        XCTAssertTrue(widget("Showing 8 of 19").exists, "it keeps the last board it had")
        snap("center-home-small-away")

        try host("start")
        press(widget("Showing 8 of 19"))
        title("Center")
        XCTAssertTrue(away.goes(30), "never back")
        try host("revoke")
        see(app.buttons["Pair again…"], 30)
        stayForRedraws()
        XCUIDevice.shared.press(.home)
        see(widget("Pair a host"), 60)
        XCTAssertFalse(widget("Showing").exists, "a host that took this phone off still shows its workspaces")
        snap("center-home-small-revoked")
    }
}
