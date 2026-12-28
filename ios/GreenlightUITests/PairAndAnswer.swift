import XCTest

@MainActor final class PairAndAnswer: PhoneTest {
    // ---- pairing

    func testPairWithALinkAndAnswerInOneTap() throws {
        try host.ask("job")
        launch()
        see(app.staticTexts["Pair your first host"])
        shot("welcome")
        try pair()
        title("One answer needed")
        shot("loft")
        app.buttons["Retry it"].tap()
        title("Nothing needs you")
        see(app.staticTexts["Answered: Retry it"])
        XCTAssertLessThan(app.staticTexts["title"].frame.minX, 20, "a page with little on it still fills the screen")
        shot("answered")
        XCTAssertEqual(try host.answers, ["Retry it, phone"])
        app.terminate()  // the pairing outlives the app
        launch()
        title("Nothing needs you")
    }

    func testPairByTypingAndAWrongCode() throws {
        launch()
        see(app.buttons["Pair a host…"])
        app.buttons["Pair a host…"].tap()
        let c = try host("code"), code = try XCTUnwrap(c["code"] as? String)
        fill("Address", "http://studio.example.com")
        fill("Code", "AAAAA-AAAAA")
        app.buttons["pair"].tap()
        let note = app.descendants(matching: .any)["note"]
        see(note)
        XCTAssertTrue(note.label.contains("https://"))
        XCTAssertLessThan(note.frame.maxY, app.buttons["pair"].frame.minY, "the keyboard doesn't cover the reason")
        shot("pair-problem")
        fill("Address", try XCTUnwrap(c["url"] as? String))
        XCTAssertTrue(note.waitForNonExistence(timeout: 5), "a reason goes once what it was about is edited")
        app.buttons["pair"].tap()
        wait(note: "wrong, used or older")
        fill("Code", code.prefix(5) + "-" + code.suffix(5).lowercased())
        XCTAssertTrue(note.waitForNonExistence(timeout: 5), "editing the code clears the reason too")
        app.buttons["pair"].tap()
        title("Nothing needs you")
        XCTAssertEqual(try host.phones, 1)
    }

    func testANewPhoneWaitsUntilTheHostAllowsIt() throws {
        try host.ask("job")
        try host("ask_first")
        launch()
        try pair()
        see(app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS 'Allow this phone on'")).firstMatch)
        XCTAssertFalse(app.buttons["Retry it"].exists, "a phone nobody allowed shows no question")
        shot("waiting")
        try host("allow")
        title("One answer needed")
        see(app.buttons["Retry it"])
    }

    func testUnpairHereAndRevokeThere() throws {
        launch()
        try pair()
        title("Nothing needs you")
        app.buttons["Hosts"].tap()
        see(app.staticTexts["studio"])
        shot("hosts")
        app.buttons["Unpair studio"].tap()
        app.buttons["Unpair"].firstMatch.tap()
        XCTAssertTrue(app.staticTexts["studio"].waitForNonExistence(timeout: 10))
        see(app.buttons["Pair a host…"])  // not "another": none is left
        XCTAssertEqual(try host.phones, 0)
        app.navigationBars.buttons.firstMatch.tap()

        try pair()
        try host.ask("job")
        title("One answer needed")
        try host("revoke")
        see(app.staticTexts["studio no longer knows this iPhone"])
        XCTAssertFalse(app.buttons["Retry it"].exists, "a revoked phone shows no question")
        shot("revoked")
    }

    // ---- answering

    func testDetailsChooseThenSend() throws {
        try host.ask("long")
        launch()
        try pair()
        title("One answer needed")
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Details for'")).firstMatch.tap()
        see(app.buttons["send"])
        XCTAssertFalse(app.buttons["send"].isEnabled)
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Throw it away'")).firstMatch.tap()
        shot("answer")
        app.buttons["send"].tap()
        title("Nothing needs you")
        XCTAssertEqual(try host.answers, ["Throw it away and start again, phone"])
    }

    func testAChangedQuestionTakesNoAnswer() throws {
        let id = try host.ask("job")
        launch(poll: 600)
        try pair()
        title("One answer needed")
        try host("change", ["id": id])
        app.buttons["Retry it"].tap()
        wait(note: "The question changed")
        see(app.staticTexts["The nightly job failed three times. Run it again?"])
        shot("changed")
        XCTAssertEqual(try host.answers, [])
        app.buttons["Retry it"].tap()
        title("Nothing needs you")
        XCTAssertEqual(try host.answers, ["Retry it, phone"])
    }

    func testAnAnswerWhoseReplyIsLostCountsOnce() throws {
        try host.ask("job")
        launch(poll: 600)
        try pair()
        title("One answer needed")
        try host("cut")
        app.buttons["Retry it"].tap()
        wait(note: "may not have arrived")
        XCTAssertEqual(try host.answers, ["Retry it, phone"])
        shot("unsent")
        app.buttons["Retry it"].tap()
        title("Nothing needs you")
        XCTAssertEqual(try host.answers, ["Retry it, phone"])
    }

    func testAnsweredOnTheMacFirst() throws {
        let id = try host.ask("job")
        launch()
        try pair()
        title("One answer needed")
        try host("answer", ["id": id, "text": "Leave it"])
        title("Nothing needs you")  // it clears by itself

        app.terminate()
        let late = try host.ask("job")
        launch(poll: 600)
        title("One answer needed")
        try host("answer", ["id": late, "text": "Leave it"])
        app.buttons["Retry it"].tap()  // and a tap that comes late changes nothing
        see(app.staticTexts["That was already settled."])
        XCTAssertEqual(try host.answers, ["Leave it, mac", "Leave it, mac"])
    }

    func testAMergeStaysOnTheMac() throws {
        try host.ask("merge")
        launch()
        try pair()
        title("One answer needed")
        XCTAssertFalse(app.buttons["Merge it"].exists)
        shot("held")
        try host.ask("part")  // one of its choices is the Mac's, so the card shows none and opens them all
        title("Two answers needed")
        XCTAssertFalse(app.buttons["Retry it"].exists)
        app.buttons["Answer The release notes are ready. What next?"].tap()
        see(app.buttons["send"])
        shot("held-part")
    }

    func testAHostThatIsDownKeepsWhatWasKnown() throws {
        try host.ask("job")
        launch()
        try pair()
        title("One answer needed")
        try host("stop")
        see(app.staticTexts["Can't reach studio"])
        XCTAssertTrue(app.buttons["Retry it"].exists)
        shot("host-down")
        app.buttons["Retry it"].tap()
        wait(note: "may not have arrived")
        XCTAssertEqual(try host.answers, [])
        try host("start")
        XCTAssertTrue(app.staticTexts["Can't reach studio"].waitForNonExistence(timeout: 15))
        app.buttons["Retry it"].tap()
        title("Nothing needs you")
    }

    func testMultiHostOrderingCollisionAndIndependentFailure() throws {
        // Same question ID on both hosts with different ages: mini is older (30m) than studio (5m)
        try host.ask("job", mins: 5, id: "abc-1")
        try host2.ask("long", mins: 30, id: "abc-1")
        launch()
        try pair(host)
        title("One answer needed")
        try pair(host2)
        title("Two answers needed")

        // Multi-host attribution shows host names and oldest-first ordering puts mini's question above studio's
        let miniAbout = app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS ', on mini'")).firstMatch
        let studioAbout = app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS ', on studio'")).firstMatch
        see(miniAbout)
        see(studioAbout)
        XCTAssertLessThan(miniAbout.frame.minY, studioAbout.frame.minY, "older question on mini appears first")

        // Answering studio routes only to studio and leaves mini's colliding-ID question intact
        app.buttons["Retry it"].tap()
        title("One answer needed")
        XCTAssertEqual(try host.answers, ["Retry it, phone"])
        XCTAssertEqual(try host2.answers, [])

        // Stopping studio shows studio's trouble while keeping mini healthy and answerable
        try host("stop")
        see(app.staticTexts["Can't reach studio"])
        app.buttons["Hosts"].tap()
        see(app.staticTexts["studio"])
        see(app.staticTexts["mini"])

        // Unpairing unreachable studio shows untold warning, Dismiss clears it, and mini stays paired across relaunch
        app.buttons["Unpair studio"].tap()
        app.buttons["Unpair"].firstMatch.tap()
        wait(note: "couldn't be told")
        XCTAssertTrue(app.staticTexts["studio"].waitForNonExistence(timeout: 10))
        app.buttons["Dismiss notice for studio"].tap()
        XCTAssertTrue(app.descendants(matching: .any).matching(NSPredicate(format: "identifier == 'note' AND label CONTAINS 'couldn\\'t be told'")).firstMatch.waitForNonExistence(timeout: 10))
        XCTAssertTrue(app.staticTexts["mini"].exists)
        app.terminate()
        launch()
        title("One answer needed")
    }

    func testRepairRevokesOldTokenAndAnswerScreenLiveUpdatesAndDelaySafety() throws {
        let q1 = try host.ask("job", mins: 20)
        try host.ask("long", mins: 5)
        launch()
        try pair()
        title("Two answers needed")

        // Re-pairing the same host revokes the prior device token (phones stays 1)
        try pair()
        XCTAssertTrue(app.staticTexts["Pair a host"].waitForNonExistence(timeout: 15))  // it closes once the old pairing is off the host
        title("Two answers needed")
        XCTAssertEqual(try host.phones, 1)

        // Pair Cancel is disabled while a delayed pair request is in flight
        try host("delay", ["secs": "2.0", "path": "/v1/pair"])
        try openPairLink()
        app.buttons["pair"].tap()
        let cancel = app.buttons["Cancel"]
        XCTAssertTrue(cancel.exists)
        XCTAssertFalse(cancel.isEnabled, "Cancel must be disabled while pairing is in flight")
        XCTAssertTrue(app.staticTexts["Pair a host"].waitForNonExistence(timeout: 15))
        XCTAssertEqual(try host.phones, 1)

        // Answer screen live updates: changing question clears selection; settling on Mac shows gone view
        app.buttons["Details for The nightly job failed twice. Run it again?"].tap()
        see(app.buttons["send"])
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Retry it'")).firstMatch.tap()
        XCTAssertTrue(app.buttons["send"].isEnabled)
        try host("change", ["id": q1])
        see(app.staticTexts["The nightly job failed three times. Run it again?"])
        XCTAssertFalse(app.buttons["send"].isEnabled, "changing the question clears the selection")

        try host("answer", ["id": q1, "text": "Leave it"])
        see(app.staticTexts["This one is settled"])
        app.buttons["Back to Loft"].tap()
        title("One answer needed")

        // Delayed send + navigating back to Hosts must NOT pop Hosts when the answer completes
        try host("delay", ["secs": "2.0", "path": "/answer"])
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Details for'")).firstMatch.tap()
        see(app.buttons["send"])
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Throw it away'")).firstMatch.tap()
        app.buttons["send"].tap()
        app.navigationBars.buttons.firstMatch.tap()
        see(app.buttons["Hosts"])
        app.buttons["Hosts"].tap()
        see(app.staticTexts["studio"])
        // Wait past the 2s delayed answer completion, verify Hosts stayed up AND the answer reached the host
        Thread.sleep(forTimeInterval: 3.0)
        XCTAssertTrue(app.staticTexts["Hosts"].exists, "completing a prior Answer must not pop an unrelated screen")
        XCTAssertEqual(try host.answers, ["Leave it, mac", "Throw it away and start again, phone"])
    }

    func testCorruptVaultResetAndStaleAnswerRecoveryAndRevokedAnswerView() throws {
        // Corrupt Keychain item shows recovery screen with confirmed reset, then allows pairing
        let q1 = try host.ask("job")
        launch(poll: 600, "-corrupt", "1")
        see(app.staticTexts["Couldn't read saved hosts"])
        app.buttons["Reset saved pairings…"].tap()
        app.buttons["Reset"].firstMatch.tap()
        see(app.staticTexts["Pair your first host"])
        // Drop the one-shot -corrupt seed so relaunch/openURL doesn't re-corrupt the test Keychain item
        app.terminate()
        launch(poll: 600)
        see(app.staticTexts["Pair your first host"])
        try pair()
        title("One answer needed")

        // Stale .changed with failed refresh shows Try again button and disables Send until refreshed
        app.buttons["Details for The nightly job failed twice. Run it again?"].tap()
        see(app.buttons["send"])
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Retry it'")).firstMatch.tap()
        try host("change", ["id": q1])
        try host("fail", ["path": "/v1/questions"])
        app.buttons["send"].tap()
        wait(note: "Couldn't load the updated question yet")
        XCTAssertFalse(app.buttons["send"].isEnabled, "stale question must disable Send")
        see(app.buttons["Try again"])
        app.buttons["Try again"].tap()
        see(app.staticTexts["The nightly job failed three times. Run it again?"])
        wait(note: "This is what it asks now")

        // Revoking the phone while viewing Answer switches to the unpaired view cleanly
        try host("revoke")
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Retry it'")).firstMatch.tap()
        app.buttons["send"].tap()
        see(app.staticTexts["This host no longer knows this iPhone"])
        app.buttons["Back to Loft"].tap()
        see(app.staticTexts["studio no longer knows this iPhone"])
    }

    // ---- looks

    /// `readsWell`, which `underBars` asks about words that changed place: only a picture that shows them clear excuses them.
    func testWordsThatChangedPlaceAreExcusedOnlyWhenAPictureProvesThem() {
        let below = CGRect(x: 20, y: 950, width: 200, height: 24), open = CGRect(x: 20, y: 240, width: 200, height: 24)
        let between = CGRect(x: 0, y: 100, width: 390, height: 660), edge = CGRect(x: 20, y: 745, width: 200, height: 24)  // edge: its lower part is under the tab bar
        func screen(_ ink: UIColor, at frame: CGRect) -> UIImage {
            UIGraphicsImageRenderer(size: CGSize(width: 390, height: 844)).image { c in
                UIColor.white.setFill()
                c.fill(CGRect(x: 0, y: 0, width: 390, height: 844))
                ink.setFill()
                c.fill(CGRect(x: frame.minX, y: frame.minY, width: 60, height: frame.height))
            }
        }
        // `pale` is opaque: `fill` copies a see-through ink's alpha into the picture instead of mixing it with the white, and `contrast` reads that as black
        let pale = UIColor.lightGray, clear = screen(.black, at: open), faint = screen(pale, at: open), empty = screen(.white, at: open)
        // Below the screen before the audit, in the open now: with a still or missing anchor (`moved` false) too, the picture decides
        for moved in [false, true] {
            XCTAssertFalse(readsWell(was: below, in: empty, now: open, in: faint, hittable: true, open: between, moved: moved), "faint words in view are the audit's to report, moved: \(moved)")
            XCTAssertTrue(readsWell(was: below, in: empty, now: open, in: clear, hittable: true, open: between, moved: moved), "clear words in view read well, moved: \(moved)")
            XCTAssertFalse(readsWell(was: below, in: empty, now: below, in: empty, hittable: false, open: between, moved: moved), "words in neither picture prove nothing, moved: \(moved)")
            XCTAssertFalse(readsWell(was: open, in: faint, now: below, in: empty, hittable: false, open: between, moved: moved), "faint before, moved: \(moved)")
            XCTAssertFalse(readsWell(was: open, in: faint, now: open, in: clear, hittable: true, open: between, moved: moved), "faint before and clear now, moved: \(moved)")
            XCTAssertFalse(readsWell(was: open, in: clear, now: open, in: faint, hittable: true, open: between, moved: moved), "clear before and faint now, moved: \(moved)")
        }
        // Scrolled out of view by the audit: the picture from before stands in, if the page is known to have moved
        XCTAssertTrue(readsWell(was: open, in: clear, now: below, in: empty, hittable: false, open: between, moved: true))
        // In plain sight, wholly or mostly, but something stops a tap: still measured
        for now in [open, edge] {
            let nowFaint = screen(pale, at: now)
            XCTAssertFalse(readsWell(was: open, in: clear, now: now, in: nowFaint, hittable: false, open: between, moved: true), "faint words in sight at \(now.minY)")
            XCTAssertTrue(readsWell(was: open, in: clear, now: now, in: screen(.black, at: now), hittable: false, open: between, moved: true))
        }
        XCTAssertFalse(readsWell(was: open, in: clear, now: below, in: empty, hittable: false, open: between, moved: false), "another element's frame can't stand in")
    }

    /// Every screen in dark and light, at the default and an accessibility text size, with Apple's accessibility audit.
    func testEveryScreenReadsWell() throws {
        try host.ask("long")
        try host.ask("job")
        launch()
        try pair()
        title("Two answers needed")
        var found: [String] = []
        for (look, args) in Self.looks {
            relaunch(args)
            title("Two answers needed")
            shot("loft-" + look)
            let nav = app.navigationBars.firstMatch
            let top = nav.exists && nav.frame.maxY > 0 ? nav.frame.maxY : app.staticTexts["title"].frame.minY
            var covered: Set<String> = []
            found += try audit("loft", look, known: underTheBar { covered.insert($0.label) })
            let bar = app.tabBars.firstMatch.frame
            let clear: (String) -> Bool = { label in
                let matches = self.app.descendants(matching: .any).matching(NSPredicate(format: "label == %@", label)).allElementsBoundByIndex
                return matches.contains { $0.isHittable && $0.frame.minY >= top && !$0.frame.intersects(bar) }
                    && !matches.contains { $0.frame.intersects(bar) }
            }
            if covered.isEmpty {
                app.swipeUp()  // what the tab bar covered
            } else {
                for _ in 0..<4 where !covered.allSatisfy(clear) { app.swipeUp(velocity: .slow) }
                let lowerShot = app.screenshot().image
                for label in covered.sorted() {
                    XCTAssertTrue(clear(label), "loft-\(look): covered element [\(label)] never cleared the bars after scrolling")
                    let open = try XCTUnwrap(
                        self.app.descendants(matching: .any).matching(NSPredicate(format: "label == %@", label)).allElementsBoundByIndex
                            .first { $0.isHittable && $0.frame.minY >= top && !$0.frame.intersects(bar) },
                        "loft-lower-\(look): covered element [\(label)] disappeared after clearing the bars"
                    )
                    XCTAssertGreaterThanOrEqual(contrast(lowerShot, open.frame), 4.5, "loft-lower-\(look): covered element [\(label)] is hard to read")
                }
            }
            shot("loft-lower-" + look)
            found += try audit("loft-lower", look, known: try underBars(top: top))
            app.swipeDown(velocity: .fast)
            app.swipeDown(velocity: .fast)
            for tab in ["Center", "Loft"] {  // it shows on both floors
                app.tabBars.buttons[tab].tap()
                title(tab == "Loft" ? "Two answers needed" : tab)
                let count = badge()
                XCTAssertTrue(count.amber > 200 && count.red == 0, "Loft's count is amber, not the system's red: \(count)")
            }
            app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Details for'")).firstMatch.tap()
            see(app.buttons["send"])
            shot("answer-" + look)
            XCTAssertFalse(app.tabBars.buttons["Center"].exists, "the answer's own button has the bottom to itself")
            found += try audit("answer", look)
            app.navigationBars.buttons.firstMatch.tap()
            app.buttons["Hosts"].tap()
            see(app.staticTexts["studio"])
            shot("hosts-" + look)
            found += try audit("hosts", look)
            app.buttons["Pair another host…"].tap()
            see(app.staticTexts["Pair a host"])
            shot("pair-" + look)
            found += try audit("pair", look)
        }
        XCTAssertEqual(found, [])
    }
}
