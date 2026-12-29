import XCTest

/// The large Runway widget, added to the Home Screen from the gallery as a person adds it, and what a tap on it opens.
/// The widget runs outside the app and reads the pairing the app keeps, so this uses that one and not a test's own.
@MainActor final class RunwayOnHome: PhoneTest {
    private let phone = XCUIApplication(bundleIdentifier: "com.apple.springboard")

    func testTheLargeWidgetOpensAWorkspaceAndTheLoft() throws {
        vault = ""
        try host("board", ["name": "busy"])
        launch("-fresh", "1")
        let allow = phone.alerts.buttons["Allow"]
        try pair()
        if allow.waitForExistence(timeout: 5) { allow.tap() }  // asked once for each install
        title("One goal ready for you")

        XCUIDevice.shared.press(.home)
        removeWidgets()  // one that a stopped run left behind
        try addLargeRunway()
        let row = widget("Remember who signed in,")
        see(row, 60)
        XCTAssertTrue(widget("merged since").exists, "only the large size says what merged")
        snap("runway-home-large")

        row.tap()
        title("Remember who signed in")
        snap("runway-home-workspace")
        XCTAssertTrue(app.navigationBars["sign-in"].exists)

        XCUIDevice.shared.press(.home)
        let heading = widget("One change ready for you")
        see(heading)
        heading.tap()
        XCTAssertTrue(app.wait(for: .runningForeground, timeout: 15))
        let loft = app.tabBars.buttons["Loft"]
        see(loft)
        try until("the heading opens the Loft") { loft.isSelected }
        snap("runway-home-loft")

        XCUIDevice.shared.press(.home)
        removeWidgets()
    }

    private func widget(_ words: String) -> XCUIElement {
        phone.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS %@", words)).firstMatch
    }

    private func addLargeRunway() throws {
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
        for _ in 0..<8 where !lastPage() {  // Runway's large size is the last
            phone.coordinate(withNormalizedOffset: CGVector(dx: 0.8, dy: 0.55))
                .press(forDuration: 0.05, thenDragTo: phone.coordinate(withNormalizedOffset: CGVector(dx: 0.15, dy: 0.55)))
            RunLoop.current.run(until: .now + 1)
        }
        snap("runway-home-gallery")
        XCTAssertTrue(lastPage(), "never at the gallery's last page")
        add.tap()
        let done = phone.buttons["Done"]
        see(done)
        done.tap()
    }

    /// The gallery's dots say "Page 4 of 4". The Home Screen's own are still there behind it, higher up.
    private func lastPage() -> Bool {
        let dots = phone.pageIndicators.allElementsBoundByIndex.max { $0.frame.minY < $1.frame.minY }
        let n = (dots?.value as? String ?? "").split(separator: " ").compactMap { Int($0) }
        return n.count == 2 && n[0] == n[1]
    }

    private func removeWidgets() {
        for _ in 0..<4 {
            let w = widget("One change ready for you")
            guard w.waitForExistence(timeout: 3) else { return }
            w.press(forDuration: 1.5)
            press(phone.buttons["Remove Widget"])
            press(phone.alerts.buttons["Remove"])
            _ = w.goes(5)
        }
    }

    private func press(_ b: XCUIElement, line: UInt = #line) {
        XCTAssertTrue(b.comes(15), "\(b) never showed\n\(phone.debugDescription)", line: line)
        b.tap()
    }

    /// The whole screen: `shot` takes only the app's.
    private func snap(_ name: String) {
        let a = XCTAttachment(screenshot: XCUIScreen.main.screenshot())
        a.name = "shot-" + name
        a.lifetime = .keepAlways
        add(a)
    }
}
