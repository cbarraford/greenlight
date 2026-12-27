import XCTest

/// Live Chat, with a stand-in for the voice service (tests/voice_standin.py) and no microphone or sound: the test says the words.
@MainActor final class LiveChat: PhoneTest {
    private func text(_ words: String) -> XCUIElement { app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS %@", words)).firstMatch }
    private var read: [String] { get throws { try host("state")["read"] as? [String] ?? [] } }

    private var sent: [String] { get throws { try host("state")["sent"] as? [String] ?? [] } }

    private func call() throws {
        launch(poll: 1, "-live-silent", "1")
        try pair()
        app.tabBars.buttons["Chief"].tap()
        title("Chief")
        app.buttons["Live Chat"].tap()
        title("Live Chat")
    }

    private func state(_ words: String) throws { try until("the call says \(words)") { app.staticTexts["call-state"].label.hasPrefix(words) } }

    func testSpokenWordsGetAnAnswerReadOutAndShownWithItsChoices() throws {
        try call()
        try state("Listening")
        shot("live-empty")
        try host("say", ["words": "Where are we, please wait?"])
        see(text("You: “Where are we, please wait?”"))
        try state("Chief is working on it")
        shot("live-thinking")
        try host("go")
        see(app.buttons["Start it again"])
        try until("it was read out") { try read.count == 1 }
        let aloud = try read[0]
        XCTAssertTrue(aloud.contains("Sign-in waits on you"), "without its marks: \(aloud)")
        XCTAssertTrue(aloud.hasSuffix("You could say: Start it again, or Leave it."), aloud)
        try state("Listening. Say an option")
        shot("live")
        app.buttons["Leave it"].tap()
        see(text("You: “Leave it”"))
        try until("Chief heard the choice") { try host.heard == 2 }
        app.buttons["End"].tap()
        title("Chief")
        see(text("You: Leave it"))
    }

    func testMuteTypeAndAnApproval() throws {
        try call()
        try state("Listening")
        app.buttons["Mute"].tap()
        try state("Muted.")
        try host("say", ["words": "Nobody should hear this"])
        app.buttons["Unmute"].tap()
        try state("Listening")
        app.buttons["Type"].tap()
        let field = app.textViews.firstMatch.exists ? app.textViews.firstMatch : app.textFields.firstMatch
        see(field)
        field.typeText("Please add a task")
        app.buttons["Send"].tap()
        app.buttons["Hide keyboard"].tap()
        see(app.buttons["Allow once"])
        shot("live-approval")
        app.buttons["Allow once"].tap()
        see(app.buttons["Yes"])
        XCTAssertEqual(try host.heard, 2, "the typed message and the approved command, and nothing said while muted")
    }

    func testWordsSaidWhileChiefWorksWaitTheirTurn() throws {
        try call()
        try state("Listening")
        try host("say", ["words": "Look at search, please wait"])
        try state("Chief is working on it")
        try until("Chief started") { try host.heard == 1 }
        try host("say", ["words": "And receipts"])
        see(text("Next: “And receipts”"))
        try host("go")
        try until("both reached Chief") { try host.heard == 2 }
        see(text("You: “And receipts”"))
        try state("Listening. Say an option")
        XCTAssertEqual(try read.count, 1, "only the last answer is read out")
    }

    func testStopEndsWhatChiefDoesAndIsNoMessage() throws {
        try call()
        try state("Listening")
        try host("say", ["words": "Look at search, please wait"])
        try state("Chief is working on it")
        try until("Chief started") { try host.heard == 1 }
        try host("say", ["words": "Never mind."])
        see(text("Stopped"))
        try state("Listening")
        try host("delay", ["secs": "2", "path": "/send"])
        try host("say", ["words": "Look at receipts, please wait"])  // still on its way when you say stop
        try state("Chief is working on it")
        try host("say", ["words": "Stop"])
        let both = ["Look at search, please wait", "Look at receipts, please wait"]
        try until("the host got the second") { try sent == both }
        see(text("You: “Look at receipts, please wait”"))
        see(text("Stopped"))
        try host("say", ["words": "Where are we?"])
        see(app.buttons["Leave it"])
        try until("the answer was read out") { try read.count == 1 }
        XCTAssertEqual(try sent, both + ["Where are we?"], "neither stop went to Chief as a message")
        try host("say", ["words": "Stop"])  // nothing is running, only its answer is being read
        try state("Listening")
        XCTAssertEqual(try sent.count, 3)
    }

    func testWhatYouTypeWhileChiefWorksWaitsToo() throws {
        try call()
        try state("Listening")
        try host("say", ["words": "Look at search, please wait"])
        try until("Chief started") { try host.heard == 1 }
        app.buttons["Type"].tap()
        let field = app.textViews.firstMatch.exists ? app.textViews.firstMatch : app.textFields.firstMatch
        see(field)
        field.typeText("And receipts")
        app.buttons["Send"].tap()
        see(text("Next: “And receipts”"))
        try state("Chief is working on it")
        XCTAssertEqual(try read, [], "no error is read out as the answer")
        try host("go")
        try until("both reached Chief") { try host.heard == 2 }
        see(text("You: “And receipts”"))
    }

    func testWordsThatDidNotArriveAreKeptWhenTheCallIsOver() throws {
        try call()
        try state("Listening")
        app.buttons["Type"].tap()
        var field: XCUIElement { app.textViews.firstMatch.exists ? app.textViews.firstMatch : app.textFields.firstMatch }
        see(field)
        field.typeText("Look at search")
        try host("delay", ["secs": "8", "path": "/send"])
        try host("cut")
        app.buttons["Send"].tap()
        try host("say", ["words": "And receipts"])
        see(text("Next: “And receipts”"))
        app.buttons["End"].tap()
        title("Chief")
        wait(note: "may not have arrived")
        let kept = field.value as? String ?? ""
        XCTAssertTrue(kept.contains("And receipts") && kept.contains("Look at search"), "what waited and what failed are both back: \(kept)")
    }

    func testACallThatDropsSaysWhy() throws {
        try call()
        try state("Listening")
        try host("hangup")
        title("Chief")
        wait(note: "GPT-Live")
        shot("live-dropped")
        try host("novoice")
        app.buttons["Live Chat"].tap()
        wait(note: "no credit left")
        title("Chief")
        try host("novoice", ["how": "down"])
        app.buttons["Live Chat"].tap()
        wait(note: "The host couldn't reach OpenAI")
        try host("novoice", ["how": "gone"])
        app.buttons["Live Chat"].tap()
        wait(note: "no longer set up")
        XCTAssertFalse(app.buttons["Live Chat"].exists)
    }

    func testLiveChatReadsWell() throws {
        try call()
        try state("Listening")
        try host("say", ["words": "Where are we?"])
        see(app.buttons["Leave it"])
        app.buttons["End"].tap()
        var found: [String] = []
        for (look, args) in Self.looks {
            relaunch(args + ["-live-silent", "1"])
            app.tabBars.buttons["Chief"].tap()
            see(app.buttons["Live Chat"])
            app.buttons["Live Chat"].tap()
            try state("Listening")
            shot("live-" + look)
            found += try audit("live", look, wide: true, known: readable())
        }
        XCTAssertEqual(found, [])
    }
}
