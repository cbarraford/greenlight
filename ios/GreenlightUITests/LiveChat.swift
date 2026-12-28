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

    func testTypeOpensTheKeyboardEveryTime() throws {
        try call()
        try state("Listening")
        for n in 1...8 {
            app.buttons["Type"].tap()
            let ready = app.descendants(matching: .any).matching(NSPredicate(format: "label == 'Ask Chief' AND hasKeyboardFocus == true")).firstMatch
            XCTAssertTrue(ready.waitForExistence(timeout: 5), "time \(n)")
            app.buttons["Hide keyboard"].tap()
            see(app.buttons["Type"])
        }
    }

    /// The first message fails while the second waits: the second is still sent, and its answer read out, on the voice that closes its calls.
    func testAnOlderMessagesFailureLeavesTheNextItsAnswer() throws {
        try host("gemini")
        try call()
        try state("Listening")
        try host("delay", ["secs": "4", "path": "/send"])
        try host("fail_tell")
        try host("say", ["words": "Look at search"])
        try state("Chief is working on it")
        try host("say", ["words": "Where are we?"])
        see(text("Next: “Where are we?”"))
        try until("both were read out") { try read.count == 2 }
        let aloud = try read
        XCTAssertTrue(aloud[0].contains("Something went wrong") && aloud[1].contains("Sign-in waits on you"), "\(aloud)")
        XCTAssertEqual(try sent, ["Where are we?"])
    }

    func testStopLeavesWhatYouAskAfterIt() throws {
        try call()
        try state("Listening")
        try host("delay", ["secs": "4", "path": "/send"])
        try host("fail_tell")
        try host("say", ["words": "Look at search"])
        try state("Chief is working on it")
        try host("say", ["words": "Stop"])
        try state("Listening")
        try host("say", ["words": "Where are we, please wait?"])
        see(text("Next: “Where are we, please wait?”"))
        try until("Chief started on it") { try host.heard == 1 }
        RunLoop.current.run(until: .now + 3)  // the stop, were it still to come
        XCTAssertFalse(text("Stopped").exists)
        try host("go")
        see(app.buttons["Leave it"])
    }

    /// The same while the phone can't see which message is the last: the host knows.
    func testStopLeavesWhatYouAskAfterItWhenTheConversationCantBeRead() throws {
        try call()
        try state("Listening")
        try host("delay", ["secs": "6", "path": "/send"])
        try host("fail_tell")
        try host("say", ["words": "Look at search"])
        try state("Chief is working on it")
        try host("say", ["words": "Stop"])
        try state("Listening")
        try host("say", ["words": "Where are we, please wait?"])
        see(text("Next: “Where are we, please wait?”"))
        try host("blind")
        try until("Chief started on it") { try host.heard == 1 }
        RunLoop.current.run(until: .now + 4)  // the stop comes
        try host("blind", ["on": "no"])
        try state("Chief is working on it")
        XCTAssertFalse(text("Stopped").exists)
        try host("go")
        see(app.buttons["Leave it"])
    }

    /// A slow stop comes through between the host's refusal of the next message and the look at the conversation after it.
    /// The words join what was typed meanwhile.
    func testAStopThatComesThroughLateLosesNoWords() throws {
        try call()
        try state("Listening")
        app.buttons["Type"].tap()
        var field: XCUIElement { app.textViews.firstMatch.exists ? app.textViews.firstMatch : app.textFields.firstMatch }
        see(field)
        try host("say", ["words": "Look at search, please wait"])
        try until("Chief started") { try host.heard == 1 }
        try host("delay", ["secs": "6", "path": "/stop"])
        try host("say", ["words": "Stop"])
        try state("Listening")
        try host("refuse")
        try host("go")
        try host("say", ["words": "And receipts"])
        field.typeText("For later")
        try until("the refusal is read out") { try read.last?.contains("couldn't be started") == true }
        app.buttons["End"].tap()
        title("Chief")
        let kept = field.value as? String ?? ""
        XCTAssertTrue(kept.contains("And receipts") && kept.contains("For later"), "the refused words and the typed ones: \(kept)")
    }

    func testWordsNobodyAskedLeaveTheAnswerAndItsButtons() throws {
        try call()
        try state("Listening")
        try host("say", ["words": "Please add a task"])
        see(app.buttons["Allow once"])
        try host("overhear", ["words": "Pass me the salt"])
        see(text("You: “Pass me the salt”"))
        see(text("I need your OK."))
        shot("live-overheard")
        app.buttons["Allow once"].tap()
        see(app.buttons["Yes"])
        XCTAssertEqual(try host.heard, 2)
    }

    /// The host took it and its word was lost: sent again it's the same message, whose answer is already there.
    func testAMessageSentAgainStillGetsItsAnswerReadOut() throws {
        try call()
        try state("Listening")
        app.buttons["Type"].tap()
        var field: XCUIElement { app.textViews.firstMatch.exists ? app.textViews.firstMatch : app.textFields.firstMatch }
        see(field)
        try host("cut")
        try host("say", ["words": "Where are we?"])
        see(app.buttons["Leave it"])
        try until("what went wrong and the answer were read out") { try read.count == 2 }
        XCTAssertEqual(field.value as? String, "Where are we?", "the words are kept")
        app.buttons["Send"].tap()
        try until("the answer is read out again") { try read.count == 3 }
        try state("Listening")
        XCTAssertEqual(try sent, ["Where are we?"], "Chief got it once")
    }

    /// Another host's question, opened from its banner during a call: asking Chief about it goes to that host's conversation.
    func testAnotherHostsQuestionKeepsWhatWaited() throws {
        try openAnotherHostsQuestion { _ in XCUIDevice.shared.press(.home) }
    }

    /// The same from a banner over Control Center, which leaves the call on until the question opens.
    func testAnotherHostsQuestionOverControlCenterKeepsWhatWaited() throws {
        try openAnotherHostsQuestion(callGoesOn: true) { phone in
            phone.coordinate(withNormalizedOffset: .init(dx: 0.93, dy: 0.001)).press(forDuration: 0.1, thenDragTo: phone.coordinate(withNormalizedOffset: .init(dx: 0.93, dy: 0.6)))
        }
    }

    /// The same host paired again from a link opened over the call: its conversation starts anew while the call is on.
    func testPairingAgainDuringACallKeepsWhatWaited() throws {
        try call()
        try state("Listening")
        try host("say", ["words": "Look at search, please wait"])
        try until("Chief started") { try host.heard == 1 }
        try host("say", ["words": "And receipts"])
        see(text("Next: “And receipts”"))
        try pair { XCUIDevice.shared.system.open($0) }
        title("Chief")
        let field = app.textViews.firstMatch.exists ? app.textViews.firstMatch : app.textFields.firstMatch
        XCTAssertEqual(field.value as? String, "And receipts", "what waited is in the message field")
    }

    private func openAnotherHostsQuestion(callGoesOn: Bool = false, leave: (XCUIApplication) -> Void) throws {
        let phone = XCUIApplication(bundleIdentifier: "com.apple.springboard")
        defer { phone.terminate() }  // leaves whatever covers the app
        vault = ""
        launch("-fresh", "1", "-live-silent", "1", "-pushes", host2.base.absoluteString)
        try pair(host)
        let allow = phone.alerts.buttons["Allow"]  // asked once for each install
        if allow.waitForExistence(timeout: 5) { allow.tap() }
        app.launchArguments.removeAll { $0 == "-fresh" }  // the link starts the app again, which would forget the first host
        try pair(host2)
        try until("the other host knows where to push") { try host2("state")["pushes"] as? Int == 1 }
        app.tabBars.buttons["Chief"].tap()
        see(app.buttons["Live Chat"])
        app.buttons["Live Chat"].tap()
        try state("Listening")
        try host("say", ["words": "Look at search, please wait"])
        try until("Chief started") { try host.heard == 1 }
        try host("say", ["words": "And receipts"])
        see(text("Next: “And receipts”"))
        leave(phone)  // no banner shows over an app in use
        try host2.ask("job")
        let n = phone.descendants(matching: .any).matching(NSPredicate(format: "identifier BEGINSWITH 'NotificationShortLookView' AND label CONTAINS 'The nightly job failed twice'")).firstMatch
        see(n, 30)
        if callGoesOn { XCTAssertTrue(app.staticTexts["call-state"].exists, "the call is still on") }
        n.tap()
        see(app.buttons["Ask Chief about this…"])
        app.buttons["Ask Chief about this…"].tap()
        see(app.buttons["Host: mini"])
        app.buttons["Host: mini"].tap()
        app.buttons["studio"].tap()
        see(app.buttons["Host: studio"])
        let field = app.textViews.firstMatch.exists ? app.textViews.firstMatch : app.textFields.firstMatch
        XCTAssertEqual(field.value as? String, "And receipts", "what waited is back in that host's message field")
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

    func testLiveChatIsOfferedOnceItsHostIsBack() throws {
        launch()
        try pair()
        title("Nothing needs you")
        try host("stop")
        app.tabBars.buttons["Chief"].tap()
        title("Chief")
        XCTAssertFalse(app.buttons["Live Chat"].waitForExistence(timeout: 3))
        try host("start")
        see(app.buttons["Live Chat"])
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
            let contrast = readable()
            // the audit sometimes reads the needles as letters ("I I / /"); the large size has the same words and no needles
            found += try audit("live", look, wide: true) { contrast($0) || look != "large" && $0.auditType == .elementDetection && $0.element == nil }
        }
        XCTAssertEqual(found, [])
    }
}
