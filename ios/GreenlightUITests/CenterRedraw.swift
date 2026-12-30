import XCTest

/// The Center widget hears of a change on the board while the app is open, and doesn't depend on what the app gets done on its way to the background.
@MainActor final class CenterRedraw: WidgetOnHome {
    func testTheWidgetHasTheNewBoardWhenTheAppNeverReachesTheBackground() throws {
        try ready("busy")
        title("One goal ready for you")
        removeWidgets()
        try addWidget(.centerLarge)
        let counts = widget("1 needs you, 1 crashed, 1 your move")  // the sample iOS shows first has nothing for "your move"
        see(counts, 60)
        counts.tap()
        title("Center")
        RunLoop.current.run(until: .now + 5)  // opening the app asks for new widgets too: that one is to draw the old board

        try host("board", ["name": "crowded"])
        see(app.buttons.matching(NSPredicate(format: "label CONTAINS 'extra-12'")).firstMatch)
        RunLoop.current.run(until: .now + 1)
        app.terminate()  // stopped at once, as iOS may do to an app that has just left the screen
        see(widget("Showing 14 of 19"), 60)
    }
}
