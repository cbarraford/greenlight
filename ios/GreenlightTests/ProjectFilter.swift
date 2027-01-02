import Foundation
import Testing
@testable import Greenlight

/// Unit tests for the shared project filter across Loft, Runway and Center.
@Suite struct ProjectFilterTests {
    private func host(_ name: String, _ device: String) -> Host {
        Host(url: URL(string: "https://\(name).example.ts.net")!, name: name, token: "t-\(device)", device: device)
    }

    private func decode<T: Decodable>(_ type: T.Type, _ json: String) throws -> T {
        try JSONDecoder().decode(type, from: Data(json.utf8))
    }

    @MainActor private func makeStore(_ hosts: [Host], known: Known) -> Store {
        Store(vault: StubHostVault(hosts), known: known, every: .seconds(600))
    }

    @Test func questionAndPageItemsDecodeProjectAndOlderHostOmissions() throws {
        let single = try decode(Question.self, #"{"id":"q1","seen":"s1","question":"Ship?","asked":10,"options":[],"project":"acme/shop"}"#)
        #expect(single.allProjects == ["acme/shop"])

        let multi = try decode(Question.self, #"{"id":"q2","seen":"s2","question":"Both?","asked":11,"options":[],"project":null,"projects":["acme/shop","acme/billing","acme/shop"]}"#)
        #expect(multi.allProjects == ["acme/shop", "acme/billing"])

        let older = try decode(Question.self, #"{"id":"q3","seen":"s3","question":"Old?","asked":12,"options":[]}"#)
        #expect(older.allProjects.isEmpty)

        let loft = try decode(LoftPage.self, #"""
        {"goals":[
            {"id":"g1","title":"New goal","project":"acme/shop","kind":"track","say":"Building","progress":{"done":1,"of":2,"unit":"steps"},"driven":1,"moved":10,"asks":[],
             "parts":[{"id":"p1","title":"Part 1","project":"acme/shop","kind":"track","say":"Building"}]},
            {"id":"g2","title":"Old goal","kind":"quiet","say":"Idle","progress":{"done":0,"of":1,"unit":"steps"},"driven":0,"moved":5,"asks":[]}
        ],"shipped":[
            {"id":"s1","title":"Shipped new","project":"acme/billing","at":20},
            {"id":"s2","title":"Shipped old","at":10}
        ],"decided":[
            {"what":"Chose A","why":"","goal":"New goal","workspace":"w1","project":"acme/shop","at":30},
            {"what":"Chose B","why":"","goal":"Old goal","workspace":"w2","at":25}
        ],"confidence":"auto"}
        """#)
        #expect(loft.goals[0].allProjects == ["acme/shop"] && loft.goals[1].allProjects.isEmpty)
        #expect(loft.shipped[0].project == "acme/billing" && loft.shipped[1].project == nil)
        #expect(loft.decided[0].project == "acme/shop" && loft.decided[1].project == nil)

        let runway = try decode(RunwayPage.self, #"""
        {"stages":["Build","Review","Check","Try it out","Merge"],"tracks":[
            {"id":"t1","project":"acme/shop","workspace":"w1","pr":1,"ref":"#1","title":"New track","kind":"track","say":"Going","waiting":false,"stage":"Build","pos":0.1,"back":false,"at":10,"since":5,"asked_at":0,"moves":[]},
            {"id":"t2","workspace":"w2","pr":2,"ref":"#2","title":"Old track","kind":"track","say":"Going","waiting":false,"stage":"Build","pos":0.1,"back":false,"at":10,"since":5,"asked_at":0,"moves":[]}
        ],"merged":[
            {"id":"m1","project":"acme/docs","pr":3,"ref":"#3","title":"New merge","at":100,"checked":1,"part":0,"of":1,"summary":"All checked"},
            {"id":"m2","pr":4,"ref":"#4","title":"Old merge","at":90,"checked":0,"part":0,"of":1,"summary":"No proof recorded"}
        ]}
        """#)
        #expect(runway.tracks[0].project == "acme/shop" && runway.tracks[1].project == nil)
        #expect(runway.merged[0].project == "acme/docs" && runway.merged[1].project == nil)
    }

    @Test @MainActor func filterCoversLoftRunwayCenterAcrossHostsAndPersists() throws {
        let h1 = host("studio", "d1"), h2 = host("mini", "d2")
        let known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }

        let qShop = try decode(Question.self, #"{"id":"q-shop","seen":"s1","question":"Shop q?","asked":10,"options":[],"project":"acme/shop"}"#)
        let qBill = try decode(Question.self, #"{"id":"q-bill","seen":"s2","question":"Bill q?","asked":20,"options":[],"project":"acme/billing"}"#)
        let qBoth = try decode(Question.self, #"{"id":"q-both","seen":"s3","question":"Both q?","asked":30,"options":[],"projects":["acme/billing","acme/docs"]}"#)
        let qWide = try decode(Question.self, #"{"id":"q-wide","seen":"s4","question":"Host-wide outage?","asked":40,"options":[]}"#)
        known.keep([qShop, qBill, qWide], "questions", h1)
        known.keep([qBoth], "questions", h2)

        let loft1 = try decode(LoftPage.self, #"""
        {"goals":[
            {"id":"g-shop","title":"Shop goal","project":"acme/shop","kind":"track","say":"Building","progress":{"done":1,"of":2,"unit":"steps"},"driven":1,"moved":20,"asks":["q-shop"]},
            {"id":"g-bill","title":"Bill goal","project":"acme/billing","kind":"move","say":"Ready","progress":{"done":1,"of":2,"unit":"steps"},"driven":1,"moved":10,"asks":["q-bill"]}
        ],"shipped":[
            {"id":"s-shop","title":"Shop shipped","project":"acme/shop","at":100},
            {"id":"s-bill","title":"Bill shipped","project":"acme/billing","at":90}
        ],"decided":[
            {"what":"Kept shop","why":"","goal":"Shop goal","workspace":"w1","project":"acme/shop","at":200},
            {"what":"Kept bill","why":"","goal":"Bill goal","workspace":"w2","project":"acme/billing","at":150}
        ],"confidence":"auto"}
        """#)
        let loft2 = try decode(LoftPage.self, #"""
        {"goals":[
            {"id":"g-docs","title":"Docs goal","project":"acme/docs","kind":"track","say":"Writing","progress":{"done":1,"of":2,"unit":"steps"},"driven":1,"moved":15,"asks":[]},
            {"id":"g-old","title":"Legacy goal","kind":"quiet","say":"Idle","progress":{"done":0,"of":1,"unit":"steps"},"driven":0,"moved":5,"asks":[]}
        ],"shipped":[],"decided":[],"confidence":"auto"}
        """#)
        known.keep(loft1, "loft", h1)
        known.keep(loft2, "loft", h2)

        let rwy1 = try decode(RunwayPage.self, #"""
        {"stages":["Build","Review","Check","Try it out","Merge"],"tracks":[
            {"id":"t-shop","project":"acme/shop","workspace":"w1","pr":1,"ref":"#1","title":"Shop track","kind":"track","say":"Going","waiting":false,"stage":"Build","pos":0.1,"back":false,"at":10,"since":5,"asked_at":0,"moves":[]},
            {"id":"t-bill","project":"acme/billing","workspace":"w2","pr":2,"ref":"#2","title":"Bill track","kind":"move","say":"Ready","waiting":false,"stage":"Merge","pos":0.9,"back":false,"at":10,"since":5,"asked_at":0,"moves":[]}
        ],"merged":[
            {"id":"m-shop","project":"acme/shop","pr":10,"ref":"#10","title":"Shop merge","at":100,"checked":1,"part":0,"of":1,"summary":"All checked"},
            {"id":"m-bill","project":"acme/billing","pr":11,"ref":"#11","title":"Bill merge","at":90,"checked":1,"part":0,"of":1,"summary":"All checked"}
        ]}
        """#)
        let rwy2 = try decode(RunwayPage.self, #"""
        {"stages":["Build","Review","Check","Try it out","Merge"],"tracks":[
            {"id":"t-old","workspace":"w3","pr":3,"ref":"#3","title":"Legacy track","kind":"track","say":"Going","waiting":false,"stage":"Review","pos":0.3,"back":false,"at":10,"since":5,"asked_at":0,"moves":[]}
        ],"merged":[]}
        """#)
        known.keep(rwy1, "runway", h1)
        known.keep(rwy2, "runway", h2)

        let board1 = try decode(BoardPage.self, #"""
        {"workspaces":[
            {"id":"w1","name":"shop-ws","title":"Shop ws","project":"acme/shop","ref":"#1","url":"","state":"working","agent":"working","next":""},
            {"id":"w2","name":"bill-ws","title":"Bill ws","project":"acme/billing","ref":"#2","url":"","state":"needs","agent":"waiting","next":""}
        ]}
        """#)
        let board2 = try decode(BoardPage.self, #"""
        {"workspaces":[
            {"id":"w3","name":"docs-ws","title":"Docs ws","project":"acme/docs","ref":"#3","url":"","state":"quiet","agent":"none","next":""},
            {"id":"w4","name":"legacy-ws","title":"Legacy ws","project":"","ref":"","url":"","state":"quiet","agent":"none","next":""}
        ]}
        """#)
        known.keep(board1, "board", h1)
        known.keep(board2, "board", h2)

        let store = makeStore([h1, h2], known: known)
        #expect(store.availableProjects == ["acme/billing", "acme/docs", "acme/shop"])
        #expect(store.showProjectPicker && !store.isProjectFiltered && store.projectFilterLabel == "All projects")
        #expect(store.hiddenAskedCount == 0 && store.asked.count == 4)

        // Pick one project: Loft, Runway and Center all filter, legacy/host-wide items stay visible, hidden questions counted, store.asked stays unfiltered.
        store.toggleProject("acme/shop")
        #expect(store.isProjectFiltered && store.projectFilterLabel == "acme/shop")
        #expect(store.asked.count == 4, "notifications, badge and widgets read unfiltered asked")
        #expect(store.filteredAsked.map(\.q.id) == ["q-shop", "q-wide"])
        #expect(store.hiddenAskedCount == 2)
        #expect(store.askedCount(in: "acme/billing") == 2 && store.askedCount(in: "acme/docs") == 1 && store.askedCount(in: "acme/shop") == 1)
        #expect(store.filteredGoals.map(\.id) == ["g-shop", "g-old"])
        #expect(store.filteredShipped.map(\.id) == ["s-shop"])
        #expect(store.filteredDecided.map(\.what.what) == ["Kept shop"])
        #expect(store.filteredRunwayTracks.map(\.track.id) == ["t-shop", "t-old"])
        #expect(store.filteredRunwayMerged.map(\.id) == ["m-shop"])
        #expect(store.filteredSpots.map(\.space.id) == ["w1", "w4"])
        #expect(Loft.title(store) == "Two answers needed")

        // Tick a second project: multi-select includes both and multi-project qBoth becomes visible.
        store.toggleProject("acme/docs")
        #expect(store.projectFilterLabel == "2 projects")
        #expect(store.filteredAsked.map(\.q.id) == ["q-shop", "q-both", "q-wide"])
        #expect(store.hiddenAskedCount == 1)
        #expect(store.filteredGoals.map(\.id) == ["g-shop", "g-docs", "g-old"])
        #expect(store.filteredSpots.map(\.space.id) == ["w1", "w3", "w4"])

        // Choice persists across Store reload.
        let reloaded = makeStore([h1, h2], known: known)
        #expect(reloaded.selectedProjects == ["acme/docs", "acme/shop"])
        #expect(reloaded.hiddenAskedCount == 1)

        // Unticking both returns to All projects and clears the saved file.
        reloaded.toggleProject("acme/shop")
        reloaded.toggleProject("acme/docs")
        #expect(!reloaded.isProjectFiltered && reloaded.hiddenAskedCount == 0)
        #expect(known.selectedProjects.isEmpty)

        // A remembered project with no current items stays in pickerProjects so it can always be unticked.
        reloaded.toggleProject("acme/archived")
        #expect(reloaded.pickerProjects.contains("acme/archived") && reloaded.showProjectPicker)
        reloaded.clearProjectFilter()
        #expect(!reloaded.isProjectFiltered)
    }

    @Test @MainActor func multiHostMergeKeepsProjectWhenOneHostIsOlder() throws {
        let newer = host("new-host", "dn"), older = host("old-host", "do")
        let known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }

        let loftNew = try decode(LoftPage.self, #"""
        {"goals":[{"id":"shop #1","title":"Shared","project":"acme/shop","kind":"track","say":"Going","progress":{"done":1,"of":2,"unit":"steps"},"driven":1,"moved":20,"asks":[],
                   "parts":[{"id":"shop #1","title":"Shared","project":"acme/shop","kind":"track","say":"Going","workspace":"ws-new"}]}],
         "shipped":[{"id":"shop #9","title":"Shipped","project":"acme/shop","at":100}],
         "decided":[{"what":"Kept format","why":"Safe","goal":"Shared","workspace":"w1","project":"acme/shop","at":50}],
         "confidence":"auto"}
        """#)
        let loftOld = try decode(LoftPage.self, #"""
        {"goals":[{"id":"shop #1","title":"Shared","kind":"needs","say":"Waiting","progress":{"done":1,"of":2,"unit":"steps"},"driven":1,"moved":25,"asks":[],
                   "parts":[{"id":"shop #1","title":"Shared","kind":"needs","say":"Waiting","workspace":"ws-old"}]}],
         "shipped":[{"id":"shop #9","title":"Shipped","at":120}],
         "decided":[{"what":"Kept format","why":"Safe","goal":"Shared","workspace":"w1","at":50}],
         "confidence":"auto"}
        """#)
        known.keep(loftOld, "loft", older)
        known.keep(loftNew, "loft", newer)

        let rwyNew = try decode(RunwayPage.self, #"""
        {"stages":["Build","Review","Check","Try it out","Merge"],
         "tracks":[{"id":"shop #1","project":"acme/shop","workspace":"w1","pr":1,"ref":"#1","title":"Shared","kind":"track","say":"Going","waiting":false,"stage":"Check","pos":0.5,"back":false,"at":20,"since":10,"asked_at":0,"moves":[]}],
         "merged":[{"id":"shop #9","project":"acme/shop","pr":9,"ref":"#9","title":"Shipped","at":100,"checked":1,"part":0,"of":1,"summary":"All checked"}]}
        """#)
        let rwyOld = try decode(RunwayPage.self, #"""
        {"stages":["Build","Review","Check","Try it out","Merge"],
         "tracks":[{"id":"shop #1","workspace":"w1","pr":1,"ref":"#1","title":"Shared","kind":"needs","say":"Waiting","waiting":false,"stage":"Check","pos":0.5,"back":false,"at":25,"since":10,"asked_at":20,"moves":[]}],
         "merged":[{"id":"shop #9","pr":9,"ref":"#9","title":"Shipped","at":120,"checked":0,"part":0,"of":1,"summary":"No proof recorded"}]}
        """#)
        known.keep(rwyOld, "runway", older)
        known.keep(rwyNew, "runway", newer)

        let store = makeStore([older, newer], known: known)
        #expect(store.goals.count == 1 && store.goals[0].project == "acme/shop" && store.goals[0].kind == .needs)
        let part = try #require(store.parts("shop #1").first)
        #expect(part.project == "acme/shop")
        #expect(store.place(part, of: "shop #1") == Place(host: older.id, id: "ws-old"), "its row still opens the workspace on the older host")
        #expect(store.shipped.count == 1 && store.shipped[0].project == "acme/shop")
        #expect(store.decided.count == 1 && store.decided[0].what.project == "acme/shop", "older host copy deduplicates without losing project")
        #expect(store.runwayTracks.count == 1 && store.runwayTracks[0].track.project == "acme/shop")
        #expect(store.runwayMerged.count == 1 && store.runwayMerged[0].project == "acme/shop")
    }

    private func questions(_ projects: [String?]) throws -> [Question] {
        try projects.enumerated().map { i, p in
            try decode(Question.self, #"{"id":"q\#(i)","seen":"s","question":"Q\#(i)?","asked":\#(i),"options":[]\#(p.map { #","project":"\#($0)""# } ?? "")}"#)
        }
    }

    @Test @MainActor func laterStaysInTheQueueItStartedIn() throws {
        let h = host("studio", "d1"), known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }
        known.keep(try questions(["acme/a", "acme/b", "acme/c", "acme/b"]), "questions", h)
        let store = makeStore([h], known: known), ids = store.asked.map(\.id)
        store.toggleProject("acme/b")

        let shown = store.queue(for: ids[1])
        #expect(shown.asked.map(\.id) == [ids[1], ids[3]] && !shown.every, "a hidden question is never next")
        let hidden = store.queue(for: ids[0])  // from a notification
        #expect(hidden.asked.map(\.id) == ids && hidden.every)
        let next = store.queue(for: ids[1], everyProject: hidden.every)  // the next one is shown too, and the queue goes on
        #expect(next.asked.map(\.id) == ids && next.every)
    }

    @Test @MainActor func projectNoteSaysTheMostPressingThing() throws {
        let h = host("studio", "d1"), known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }
        known.keep(try questions(["acme/one", "acme/two", "acme/two"]), "questions", h)
        func goal(_ id: String, _ project: String) -> String {
            #"{"id":"\#(id)","title":"G","project":"\#(project)","kind":"track","say":"Going","progress":{"done":0,"of":1,"unit":"steps"},"driven":1,"moved":1,"asks":[]}"#
        }
        known.keep(try decode(LoftPage.self, #"{"goals":[\#([goal("g1", "acme/two"), goal("g2", "acme/goal"), goal("g3", "acme/goals"), goal("g4", "acme/goals")].joined(separator: ","))],"shipped":[],"decided":[],"confidence":"auto"}"#), "loft", h)
        func space(_ id: String, _ project: String) -> String {
            #"{"id":"\#(id)","name":"\#(id)","title":"W","project":"\#(project)","ref":"","url":"","state":"quiet","agent":"none","next":""}"#
        }
        known.keep(try decode(BoardPage.self, #"{"workspaces":[\#([space("w1", "acme/goal"), space("w2", "acme/space"), space("w3", "acme/spaces"), space("w4", "acme/spaces")].joined(separator: ","))]}"#), "board", h)
        let store = makeStore([h], known: known)
        let notes = ["one", "two", "goal", "goals", "space", "spaces", "gone"].map { store.projectNote(for: "acme/" + $0) }
        #expect(notes.map(\.text) == ["1 answer needed", "2 answers needed", "1 goal", "2 goals", "1 workspace", "2 workspaces", "No active items"])
        #expect(notes.map(\.urgent) == [true, true, false, false, false, false, false])
    }

    @Test @MainActor func searchFindsAProjectByName() throws {
        let h = host("studio", "d1"), known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }
        known.keep(try questions(["acme/billing"]), "questions", h)
        known.keep(try decode(RunwayPage.self, #"""
        {"stages":["Build"],"tracks":[{"id":"t1","project":"acme/billing","workspace":"w","pr":1,"ref":"#1","title":"Track","kind":"track","say":"Going","waiting":false,"stage":"Build","pos":0.1,"back":false,"at":10,"since":5,"asked_at":0,"moves":[]}],
         "merged":[{"id":"m1","project":"acme/billing","pr":2,"ref":"#2","title":"Merge","at":100,"checked":1,"part":0,"of":1,"summary":"All checked"}]}
        """#), "runway", h)
        let store = makeStore([h], known: known)
        let asked = try #require(store.asked.first), track = try #require(store.runwayTracks.first), merged = try #require(store.runwayMerged.first)
        for (query, found) in [("acme/billing", true), ("acme/shop", false)] {
            #expect(Runway.matchesQuestion(asked, headline: "", query: query) == found)
            #expect(Runway.matchesTrack(track, since: 0, query: query) == found)
            #expect(Runway.matchesMerged(merged, query: query) == found)
        }
    }

    @Test @MainActor func anEmptyPageSpeaksOnlyForTheProjectsShown() throws {
        let h = host("studio", "d1"), slow = host("mini", "d2"), known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }
        known.keep(try questions(["acme/b"]), "questions", h)
        known.keep(LoftPage(goals: [], shipped: [], decided: [], confidence: "auto"), "loft", h)
        known.keep(try decode(RunwayPage.self, #"{"stages":["Build"],"tracks":[],"merged":[]}"#), "runway", h)
        let store = makeStore([h], known: known)
        store.toggleProject("acme/a")
        #expect(Loft.title(store) == "Nothing needs you in acme/a" && Runway.title(store) == "Nothing needs you in acme/a")

        // Goals of another project from one host don't end the wait for the other host's.
        known.keep(try decode(LoftPage.self, #"{"goals":[{"id":"g","title":"G","project":"acme/b","kind":"track","say":"Going","progress":{"done":0,"of":1,"unit":"steps"},"driven":1,"moved":1,"asks":[]}],"shipped":[],"decided":[],"confidence":"auto"}"#), "loft", h)
        let two = makeStore([h, slow], known: known)
        #expect(two.selectedProjects == ["acme/a"] && two.loadingGoals)
        two.clearProjectFilter()
        #expect(!two.loadingGoals)
    }

    @Test func aChoiceThatCantBeSavedLeavesTheOneBefore() {
        let known = Known(name: "test-" + UUID().uuidString), full = { (_: Data, _: URL) throws in throw CocoaError(.fileWriteOutOfSpace) }
        defer { try? FileManager.default.removeItem(at: known.root) }
        known.saveSelectedProjects(["acme/a"])
        known.saveSelectedProjects(["acme/a", "acme/b"], write: full)
        known.saveSelectedProjects(["acme/a"], write: full)
        #expect(known.selectedProjects == ["acme/a"], "one more ticked and unticked again, and neither saved")
        known.saveSelectedProjects(["acme/b"], write: full)
        #expect(known.selectedProjects.isEmpty, "a forgotten host's project can't come back after a restart")

        // Structured v2 ProjectSelection follows the same write-failure recovery rules.
        known.saveProjectSelection(.init(selected: ["Commerce"], legacy: []))
        known.saveProjectSelection(.init(selected: ["Commerce", "Shop"], legacy: []), write: full)
        #expect(known.loadProjectSelection() == .init(selected: ["Commerce"], legacy: []))
        known.saveProjectSelection(.init(selected: ["Shop"], legacy: []), write: full)
        #expect(known.loadProjectSelection() == .init(selected: [], legacy: []))
    }

    /// Project names are what a host said, so they go with it. What another host also has stays chosen.
    @Test @MainActor func unpairingForgetsItsProjects() async throws {
        let srv = try LocalHTTP { _ in .json(200, #"{"ok":true}"#) }
        defer { srv.stop() }
        let other = try LocalHTTP { _ in .json(200, #"{"ok":true}"#) }
        defer { other.stop() }
        let leaving = Host(url: srv.url, name: "studio", token: "t", device: "d1"), staying = Host(url: other.url, name: "mini", token: "t", device: "d2")
        let known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }
        known.keep(try questions(["acme/secret", "acme/shared"]), "questions", leaving)
        known.keep(try questions(["acme/shared"]), "questions", staying)
        let store = makeStore([leaving, staying], known: known)
        store.toggleProject("acme/secret")
        store.toggleProject("acme/shared")
        store.toggleProject("acme/idle")  // nothing in it now, on any host
        await store.unpair(leaving)
        #expect(store.selectedProjects == ["acme/shared", "acme/idle"] && known.selectedProjects == ["acme/idle", "acme/shared"])
        await store.unpair(staying)
        #expect(!store.isProjectFiltered && known.selectedProjects.isEmpty, "no host is left to have named it")
    }

    /// A revoked host is asked again and again. Only what it named goes, once.
    @Test @MainActor func aRevokedHostDropsOnlyItsOwnProjects() async throws {
        let srv = try LocalHTTP { _ in .json(401, #"{"error":"unpaired"}"#) }
        defer { srv.stop() }
        let revoked = Host(url: srv.url, name: "studio", token: "t", device: "d1"), staying = host("mini", "d2")
        let known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }
        known.keep(try questions(["acme/secret"]), "questions", revoked)
        known.keep(try questions(["acme/shared"]), "questions", staying)
        let store = makeStore([revoked, staying], known: known)
        for p in ["acme/secret", "acme/shared", "acme/idle"] { store.toggleProject(p) }
        for _ in 0..<2 {
            await store.refreshQuestions(revoked)
            #expect(store.hosts[0].trouble == .unpaired && store.selectedProjects == ["acme/shared", "acme/idle"])
        }
    }

    @Test @MainActor func decisionsMadeAtOnceKeepTheirOrder() throws {
        let h = host("studio", "d1"), known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }
        let rows = [("b", "x"), ("a", "z"), ("c", "x"), ("a", "y")].map { #"{"what":"Kept it","why":"\#($0.1)","goal":"\#($0.0)","workspace":"w","at":5}"# }
        known.keep(try decode(LoftPage.self, #"{"goals":[],"shipped":[],"decided":[\#(rows.joined(separator: ","))],"confidence":"auto"}"#), "loft", h)
        #expect(makeStore([h], known: known).decided.map { $0.what.goal + $0.what.why } == ["cx", "bx", "az", "ay"])
    }

    @Test @MainActor func desktopMultiRepoProjectsGroupMemberReposAcrossHostsAndKeepUnassignedRepos() throws {
        let newer = host("studio", "d1"), older = host("mini", "d2")
        let known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }

        let qShop = try decode(Question.self, #"{"id":"q-shop","seen":"s1","question":"Shop q?","asked":10,"options":[],"project":"acme/shop"}"#)
        let qBill = try decode(Question.self, #"{"id":"q-bill","seen":"s2","question":"Bill q?","asked":20,"options":[],"project":"acme/billing"}"#)
        let qBothCommerce = try decode(Question.self, #"{"id":"q-both","seen":"s3","question":"Both Commerce?","asked":25,"options":[],"projects":["acme/shop","acme/billing"]}"#)
        let qSand = try decode(Question.self, #"{"id":"q-sand","seen":"s4","question":"Sandbox q?","asked":30,"options":[],"project":"acme/sandbox"}"#)
        let qWide = try decode(Question.self, #"{"id":"q-wide","seen":"s5","question":"Host-wide outage?","asked":40,"options":[]}"#)
        known.keep([qShop, qBothCommerce, qSand], "questions", newer)
        known.keep([qBill, qWide], "questions", older)

        // Host 1 (newer) exposes desktop Project "Commerce" with bare repo names ["shop", "billing"] plus "Infra".
        // Host 2 (older) omits `projects`, has a member repo ("acme/billing"), an unassigned repo ("acme/legacy"), and a projectless item.
        let loftNew = try decode(LoftPage.self, #"""
        {"goals":[
            {"id":"g-shop","title":"Shop goal","project":"acme/shop","kind":"track","say":"Building","progress":{"done":1,"of":2,"unit":"steps"},"driven":1,"moved":20,"asks":["q-shop"]},
            {"id":"g-sand","title":"Sandbox goal","project":"acme/sandbox","kind":"quiet","say":"Idle","progress":{"done":0,"of":1,"unit":"steps"},"driven":0,"moved":10,"asks":[]}
        ],"shipped":[
            {"id":"s-shop","title":"Shop shipped","project":"acme/shop","at":100},
            {"id":"s-sand","title":"Sandbox shipped","project":"acme/sandbox","at":80}
        ],"decided":[
            {"what":"Kept shop","why":"","goal":"Shop goal","workspace":"w1","project":"acme/shop","at":200}
        ],"confidence":"auto",
         "projects":[{"id":"p1","name":"Commerce","repos":["shop","billing"]},{"id":"p2","name":"Infra","repos":["deploy"]}]}
        """#)
        let loftOld = try decode(LoftPage.self, #"""
        {"goals":[
            {"id":"g-bill","title":"Billing goal","project":"acme/billing","kind":"move","say":"Ready","progress":{"done":1,"of":2,"unit":"steps"},"driven":1,"moved":15,"asks":["q-bill"]},
            {"id":"g-old","title":"Old host goal","kind":"quiet","say":"Idle","progress":{"done":0,"of":1,"unit":"steps"},"driven":0,"moved":5,"asks":[]}
        ],"shipped":[
            {"id":"s-bill","title":"Billing shipped","project":"acme/billing","at":90}
        ],"decided":[
            {"what":"Kept billing","why":"","goal":"Billing goal","workspace":"w2","project":"acme/billing","at":150}
        ],"confidence":"auto"}
        """#)
        known.keep(loftNew, "loft", newer)
        known.keep(loftOld, "loft", older)

        let rwyNew = try decode(RunwayPage.self, #"""
        {"stages":["Build","Review","Check","Try it out","Merge"],"tracks":[
            {"id":"t-shop","project":"acme/shop","workspace":"w1","pr":12,"ref":"#12","title":"Shop track","kind":"track","say":"Going","waiting":false,"stage":"Build","pos":0.1,"back":false,"at":10,"since":5,"asked_at":0,"moves":[]},
            {"id":"t-sand","project":"acme/sandbox","workspace":"w3","pr":3,"ref":"#3","title":"Sandbox track","kind":"track","say":"Going","waiting":false,"stage":"Check","pos":0.5,"back":false,"at":10,"since":5,"asked_at":0,"moves":[]}
        ],"merged":[
            {"id":"m-shop","project":"acme/shop","pr":10,"ref":"#10","title":"Shop merge","at":100,"checked":1,"part":0,"of":1,"summary":"All checked"}
        ],"projects":[{"id":"p1","name":"Commerce","repos":["shop","billing"]},{"id":"p2","name":"Infra","repos":["deploy"]}]}
        """#)
        let rwyOld = try decode(RunwayPage.self, #"""
        {"stages":["Build","Review","Check","Try it out","Merge"],"tracks":[
            {"id":"t-bill","project":"acme/billing","workspace":"w2","pr":12,"ref":"#12","title":"Billing track","kind":"move","say":"Ready","waiting":false,"stage":"Merge","pos":0.9,"back":false,"at":10,"since":5,"asked_at":0,"moves":[]},
            {"id":"t-old","workspace":"w4","pr":4,"ref":"#4","title":"Old track","kind":"track","say":"Going","waiting":false,"stage":"Review","pos":0.3,"back":false,"at":10,"since":5,"asked_at":0,"moves":[]}
        ],"merged":[
            {"id":"m-bill","project":"acme/billing","pr":11,"ref":"#11","title":"Billing merge","at":90,"checked":1,"part":0,"of":1,"summary":"All checked"}
        ]}
        """#)
        known.keep(rwyNew, "runway", newer)
        known.keep(rwyOld, "runway", older)

        // Two member repos in the same desktop Project share PR #12: neither may collide in Store.spots.
        let boardNew = try decode(BoardPage.self, #"""
        {"workspaces":[
            {"id":"w1","name":"shop-ws","title":"Shop ws","project":"acme/shop","ref":"#12","url":"","state":"working","agent":"working","next":""},
            {"id":"w3","name":"sand-ws","title":"Sand ws","project":"acme/sandbox","ref":"#3","url":"","state":"quiet","agent":"none","next":""}
        ],"projects":[{"id":"p1","name":"Commerce","repos":["shop","billing"]},{"id":"p2","name":"Infra","repos":["deploy"]}]}
        """#)
        let boardOld = try decode(BoardPage.self, #"""
        {"workspaces":[
            {"id":"w2","name":"bill-ws","title":"Bill ws","project":"acme/billing","ref":"#12","url":"","state":"needs","agent":"waiting","next":""},
            {"id":"w4","name":"legacy-ws","title":"Legacy ws","project":"acme/legacy","ref":"#4","url":"","state":"quiet","agent":"none","next":""},
            {"id":"w5","name":"noproj-ws","title":"NoProj ws","project":"","ref":"","url":"","state":"quiet","agent":"none","next":""}
        ]}
        """#)
        known.keep(boardNew, "board", newer)
        known.keep(boardOld, "board", older)

        let store = makeStore([newer, older], known: known)
        // Picker lists desktop Projects ("Commerce", "Infra") plus unassigned repos ("acme/legacy", "acme/sandbox"), NOT individual "acme/shop" / "acme/billing".
        #expect(store.availableProjects == ["acme/legacy", "acme/sandbox", "Commerce", "Infra"])
        #expect(store.askedCount(in: "Commerce") == 3, "counts shop, billing, and the multi-repo Commerce question once each")
        let commerceNote = store.projectNote(for: "Commerce"), infraNote = store.projectNote(for: "Infra")
        #expect(commerceNote.text == "3 answers needed" && commerceNote.urgent)
        #expect(infraNote.text == "No active items" && !infraNote.urgent)

        // Select desktop Project "Commerce": filters across BOTH member repos on both newer & older hosts; projectless stays visible; asked stays unfiltered.
        store.toggleProject("Commerce")
        #expect(store.asked.count == 5, "widgets, notifications and Loft tab badge stay unfiltered")
        #expect(store.filteredAsked.map(\.q.id) == ["q-shop", "q-bill", "q-both", "q-wide"])
        #expect(store.hiddenAskedCount == 1)
        #expect(store.filteredGoals.map(\.id) == ["g-bill", "g-shop", "g-old"])
        #expect(store.filteredShipped.map(\.id) == ["s-shop", "s-bill"])
        #expect(store.filteredDecided.map(\.what.what) == ["Kept shop", "Kept billing"])
        #expect(store.filteredRunwayTracks.map(\.track.id) == ["t-shop", "t-old", "t-bill"])
        #expect(store.filteredRunwayMerged.map(\.id) == ["m-shop", "m-bill"])
        #expect(store.filteredSpots.map(\.space.id) == ["w2", "w1", "w5"], "both member repos with PR #12 show without colliding, plus projectless")

        // Select unassigned repo independently: hides Commerce member repos.
        store.clearProjectFilter()
        store.toggleProject("acme/sandbox")
        #expect(store.filteredAsked.map(\.q.id) == ["q-sand", "q-wide"])
        #expect(store.filteredSpots.map(\.space.id) == ["w5", "w3"])

        // Runway search matches by BOTH desktop Project name ("Commerce") and raw repo name ("acme/billing").
        let billAsked = try #require(store.asked.first { $0.q.id == "q-bill" })
        let billTrack = try #require(store.runwayTracks.first { $0.track.id == "t-bill" })
        let billMerged = try #require(store.runwayMerged.first { $0.id == "m-bill" })
        for query in ["Commerce", "acme/billing"] {
            #expect(Runway.matchesQuestion(billAsked, headline: "", query: query, projects: store.projectSearchTerms(for: billAsked.q.allProjects)))
            #expect(Runway.matchesTrack(billTrack, since: 0, query: query, projects: store.projectSearchTerms(for: [billTrack.track.project])))
            #expect(Runway.matchesMerged(billMerged, query: query, projects: store.projectSearchTerms(for: [billMerged.project])))
        }
    }

    @Test @MainActor func desktopProjectsSupportPreUpgradeSelectionCaseInsensitiveMergeAndUnpair() async throws {
        let srv1 = try LocalHTTP { _ in .json(200, #"{"ok":true}"#) }
        defer { srv1.stop() }
        let srv2 = try LocalHTTP { _ in .json(200, #"{"ok":true}"#) }
        defer { srv2.stop() }
        let h1 = Host(url: srv1.url, name: "studio", token: "t", device: "d1")
        let h2 = Host(url: srv2.url, name: "mini", token: "t", device: "d2")
        let known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }

        // Pre-upgrade saved repo selection in Known.
        known.saveSelectedProjects(["acme/shop"])
        known.keep([ProjectGroup(id: "p1", name: "Commerce", repos: ["shop"])], "qprojects", h1)
        known.keep([ProjectGroup(id: "p2", name: "commerce", repos: ["billing"])], "qprojects", h2)
        known.keep(try questions(["acme/shop"]), "questions", h1)
        known.keep(try questions(["acme/billing"]), "questions", h2)

        let store = makeStore([h1, h2], known: known)
        #expect(store.availableProjects == ["Commerce"], "case-insensitive Project names merge across hosts")
        #expect(store.filteredAsked.map(\.q.project) == ["acme/shop"], "pre-upgrade saved repo selection still matches until unticked")
        #expect(store.pickerProjects == ["acme/shop", "Commerce"])

        // Switch to desktop Project "Commerce" and unpair h1: h2 still names "commerce" so "Commerce" stays selected and still filters h2's items.
        store.clearProjectFilter()
        store.toggleProject("Commerce")
        await store.unpair(h1)
        #expect(store.selectedProjects == ["Commerce"])
        #expect(store.filteredAsked.map(\.q.project) == ["acme/billing"], "case-insensitive selection continues matching surviving host's items")
        #expect(store.pickerProjects == ["commerce"], "picker deduplicates case-insensitively")
        // Unpairing the last host clears the filter.
        await store.unpair(h2)
        #expect(!store.isProjectFiltered && known.selectedProjects.isEmpty)
    }

    @Test @MainActor func hostProvenanceAndFreshQuestionProjectsOutrankStaleCaches() async throws {
        // Host A has cached shop -> Commerce; Host B has live shop -> Retail. Host B's own items resolve to Retail even when Host A is first.
        let hA = Host(url: URL(string: "http://127.0.0.1:9")!, name: "offline-mac", token: "t", device: "d1")
        let srvB = try LocalHTTP { req in
            if req.path == "/v1/questions" {
                return .json(200, #"""
                {"questions":[{"id":"q-b","seen":"s1","question":"Retail q?","asked":10,"options":[],"project":"acme/shop"}],
                 "projects":[{"id":"p2","name":"Retail","repos":["shop"]}]}
                """#)
            }
            return .json(500, #"{"error":"board down"}"#)
        }
        defer { srvB.stop() }
        let hB = Host(url: srvB.url, name: "live-box", token: "t", device: "d2")
        let known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }

        known.keep([ProjectGroup(id: "p1", name: "Commerce", repos: ["shop"])], "qprojects", hA)
        known.keep(try questions(["acme/shop"]), "questions", hA)
        // Seed Host B with an older cached board page naming Commerce.
        let oldBoard = try decode(BoardPage.self, #"{"workspaces":[],"projects":[{"id":"p1","name":"Commerce","repos":["shop"]}]}"#)
        known.keep(oldBoard, "board", hB)

        let store = makeStore([hA, hB], known: known)
        // Refresh Host B's questions (succeeds with newer Retail) while board fails; Host A fails (offline).
        await store.refreshQuestions()
        store.toggleProject("Retail")
        #expect(store.filteredAsked.map(\.q.id) == ["q-b"], "fresher /v1/questions on live host outranks stale board cache and offline host")
    }

    @Test @MainActor func deletingLastDesktopProjectClearsStaleBoardCache() async throws {
        final class Flag: @unchecked Sendable { var empty = false }
        let flag = Flag()
        let srv = try LocalHTTP { req in
            if req.path == "/v1/questions" {
                let groups = flag.empty ? "[]" : #"[{"id":"p1","name":"Commerce","repos":["shop"]}]"#
                return .json(200, #"{"questions":[{"id":"q1","seen":"s1","question":"Shop?","asked":10,"options":[],"project":"acme/shop"}],"projects":\#(groups)}"#)
            }
            return .json(500, #"{"error":"board down"}"#)
        }
        defer { srv.stop() }
        let h = Host(url: srv.url, name: "box", token: "t", device: "d1")
        let known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }
        let oldBoard = try decode(BoardPage.self, #"{"workspaces":[],"projects":[{"id":"p1","name":"Commerce","repos":["shop"]}]}"#)
        known.keep(oldBoard, "board", h)

        let store = makeStore([h], known: known)
        await store.refreshQuestions()
        #expect(store.availableProjects == ["Commerce"])
        flag.empty = true
        await store.refreshQuestions()
        #expect(store.availableProjects == ["acme/shop"], "explicit empty projects: [] clears deleted desktop Project")
    }

    @Test @MainActor func questionEndpointProjectsHydrateBeforeBoardPagesArrive() async throws {
        let srv = try LocalHTTP { req in
            if req.path == "/v1/questions" {
                return .json(200, #"""
                {"questions":[
                    {"id":"q1","seen":"s1","question":"Shop q?","asked":10,"options":[],"project":"acme/shop"},
                    {"id":"q2","seen":"s2","question":"Bill q?","asked":20,"options":[],"project":"acme/billing"},
                    {"id":"q3","seen":"s3","question":"Docs q?","asked":30,"options":[],"project":"acme/docs"}
                ],"projects":[{"id":"p1","name":"Commerce","repos":["shop","billing"]}]}
                """#)
            }
            return .json(404, #"{"error":"not_found"}"#)
        }
        defer { srv.stop() }
        let h = Host(url: srv.url, name: "studio", token: "t", device: "d1")
        let known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }

        let store = makeStore([h], known: known)
        await store.refreshQuestions(h)
        #expect(store.availableProjects == ["acme/docs", "Commerce"])
        store.toggleProject("Commerce")
        #expect(store.filteredAsked.map(\.q.id) == ["q1", "q2"] && store.hiddenAskedCount == 1)

        // Cached questionProjects survive Store reload even before any board page is fetched.
        let reloaded = makeStore([h], known: known)
        #expect(reloaded.availableProjects == ["acme/docs", "Commerce"])
        #expect(reloaded.filteredAsked.map(\.q.id) == ["q1", "q2"])
    }

    @Test @MainActor func unchangedQuestionsPollPreservesEnrichedBoardGroups() async throws {
        final class Mode: @unchecked Sendable { var poll = 0; var renamed = false }
        let mode = Mode()
        let srv = try LocalHTTP(loft: { _ in
            .json(200, #"""
            {"goals":[{"id":"g1","title":"Checkout","project":"acme/shop","kind":"track","say":"Going","progress":{"done":0,"of":1,"unit":"steps"},"driven":1,"moved":10,"asks":[]}],
             "shipped":[],"decided":[],"confidence":"auto",
             "projects":[
               {"id":"p1","name":"Commerce","repos":["shop-local","acme/shop"]},
               {"id":"pchecked","name":"CheckedIn","repos":["acme/extra"]}
             ]}
            """#)
        }) { req in
            if req.path == "/v1/questions" {
                mode.poll += 1
                if !mode.renamed && mode.poll >= 2 {
                    return LocalHTTP.Resp(status: 304, headers: [("ETag", "\"v1\"")], body: Data())
                }
                let name = mode.renamed ? "Storefront" : "Commerce"
                let tag = mode.renamed ? "\"v2\"" : "\"v1\""
                return .json(200, #"""
                {"questions":[{"id":"q1","seen":"s1","question":"Shop?","asked":10,"options":[],"project":"acme/shop"}],
                 "projects":[{"id":"p1","name":"\#(name)","repos":["shop-local"]}]}
                """#, headers: [("ETag", tag)])
            }
            return .json(404, #"{"error":"not_found"}"#)
        }
        defer { srv.stop() }
        let h = Host(url: srv.url, name: "box", token: "t", device: "d1")
        let known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }

        let store = makeStore([h], known: known)
        await store.refresh()
        #expect(store.availableProjects == ["CheckedIn", "Commerce"])

        // Subsequent 304 poll on /v1/questions must not drop snapshot-enriched forge alias or CheckedIn.
        await store.refreshQuestions()
        #expect(store.availableProjects == ["CheckedIn", "Commerce"])
        store.toggleProject("Commerce")
        #expect(store.filteredAsked.map(\.q.id) == ["q1"])

        // When /v1/questions actually changes (rename p1 -> Storefront), the new name applies while preserving board-enriched acme/shop.
        mode.renamed = true
        await store.refreshQuestions()
        #expect(store.availableProjects == ["Storefront"])
        store.clearProjectFilter()
        store.toggleProject("Storefront")
        #expect(store.filteredAsked.map(\.q.id) == ["q1"])
    }

    @Test @MainActor func explicitEmptyProjectsDoesNotInheritOfflineHostMappings() async throws {
        let hOff = Host(url: URL(string: "http://127.0.0.1:9")!, name: "offline-mac", token: "t", device: "d1")
        let srv = try LocalHTTP { req in
            if req.path == "/v1/questions" {
                return .json(200, #"{"questions":[{"id":"q-live","seen":"s1","question":"Shop?","asked":10,"options":[],"project":"acme/shop"}],"projects":[]}"#)
            }
            return .json(404, #"{"error":"not_found"}"#)
        }
        defer { srv.stop() }
        let hLive = Host(url: srv.url, name: "live-box", token: "t", device: "d2")
        let known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }

        known.keep([ProjectGroup(id: "p1", name: "Commerce", repos: ["shop"])], "qprojects", hOff)
        known.keep(try questions(["acme/other"]), "questions", hOff)

        let store = makeStore([hOff, hLive], known: known)
        await store.refreshQuestions()
        #expect(store.availableProjects.contains("acme/shop"), "live host with projects: [] keeps its repo unassigned")
        store.toggleProject("Commerce")
        #expect(store.filteredAsked.isEmpty, "offline host's Commerce mapping must not claim live host's acme/shop")
    }

    @Test @MainActor func multiHostProvenanceAppliesToGoalsShippedDecidedAndRunwayMerged() throws {
        let hA = host("box-a", "da"), hB = host("box-b", "db")
        let known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }

        known.keep(try decode(LoftPage.self, #"""
        {"goals":[{"id":"g-a","title":"A goal","project":"acme/shop","kind":"track","say":"Going","progress":{"done":0,"of":1,"unit":"steps"},"driven":1,"moved":10,"asks":[]}],
         "shipped":[{"id":"s-a","title":"A ship","project":"acme/shop","at":10}],
         "decided":[{"what":"A dec","why":"w","goal":"g-a","workspace":"w1","project":"acme/shop","at":10}],
         "confidence":"auto","projects":[{"id":"p1","name":"Commerce","repos":["shop"]}]}
        """#), "loft", hA)
        known.keep(try decode(LoftPage.self, #"""
        {"goals":[{"id":"g-b","title":"B goal","project":"acme/shop","kind":"track","say":"Going","progress":{"done":0,"of":1,"unit":"steps"},"driven":1,"moved":20,"asks":[]}],
         "shipped":[{"id":"s-b","title":"B ship","project":"acme/shop","at":20}],
         "decided":[{"what":"B dec","why":"w","goal":"g-b","workspace":"w2","project":"acme/shop","at":20}],
         "confidence":"auto","projects":[{"id":"p2","name":"Retail","repos":["shop"]}]}
        """#), "loft", hB)
        known.keep(try decode(RunwayPage.self, #"""
        {"stages":["Build"],"tracks":[],"merged":[{"id":"m-a","project":"acme/shop","pr":1,"ref":"#1","title":"A merge","at":10,"checked":1,"part":0,"of":1,"summary":"ok"}],
         "projects":[{"id":"p1","name":"Commerce","repos":["shop"]}]}
        """#), "runway", hA)
        known.keep(try decode(RunwayPage.self, #"""
        {"stages":["Build"],"tracks":[],"merged":[{"id":"m-b","project":"acme/shop","pr":2,"ref":"#2","title":"B merge","at":20,"checked":1,"part":0,"of":1,"summary":"ok"}],
         "projects":[{"id":"p2","name":"Retail","repos":["shop"]}]}
        """#), "runway", hB)

        let store = makeStore([hA, hB], known: known)
        #expect(store.availableProjects == ["Commerce", "Retail"])
        #expect(store.projectNote(for: "Retail").text == "1 goal")

        store.toggleProject("Retail")
        #expect(store.filteredGoals.map(\.id) == ["g-b"])
        #expect(store.filteredShipped.map(\.id) == ["s-b"])
        #expect(store.filteredDecided.map(\.what.what) == ["B dec"])
        #expect(store.filteredRunwayMerged.map(\.id) == ["m-b"])

        let resolver = store.makeProjectResolver()
        let copies = store.runwayMergedCopies
        let mergedB = try #require(store.runwayMerged.first { $0.id == "m-b" })
        #expect(Runway.matchesMerged(mergedB, query: "retail", projects: resolver.searchTerms(for: copies[mergedB.id] ?? [])))
    }

    @Test @MainActor func duplicateDecidedAndMergedAcrossHostsRetainPerCopyProvenance() throws {
        let hA = host("box-a", "da"), hB = host("box-b", "db")
        let known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }

        known.keep(try decode(LoftPage.self, #"""
        {"goals":[],"shipped":[{"id":"s-same","title":"Same ship","project":"acme/shop","at":10}],
         "decided":[{"what":"Ship it","why":"green","goal":"g1","workspace":"w1","project":"acme/shop","at":10}],
         "confidence":"auto","projects":[{"id":"p1","name":"Commerce","repos":["shop"]}]}
        """#), "loft", hA)
        known.keep(try decode(LoftPage.self, #"""
        {"goals":[],"shipped":[{"id":"s-same","title":"Same ship","project":"acme/shop-b","at":20}],
         "decided":[{"what":"Ship it","why":"green","goal":"g1","workspace":"w1","project":"acme/shop","at":10}],
         "confidence":"auto","projects":[{"id":"p2","name":"Retail","repos":["shop","shop-b"]}]}
        """#), "loft", hB)
        known.keep(try decode(RunwayPage.self, #"""
        {"stages":["Build"],"tracks":[],"merged":[{"id":"m-same","project":"acme/shop","pr":7,"ref":"#7","title":"Same merge","at":10,"checked":1,"part":0,"of":1,"summary":"ok"}],
         "projects":[{"id":"p1","name":"Commerce","repos":["shop"]}]}
        """#), "runway", hA)
        known.keep(try decode(RunwayPage.self, #"""
        {"stages":["Build"],"tracks":[],"merged":[{"id":"m-same","project":"acme/shop-b","pr":7,"ref":"#7","title":"Same merge","at":20,"checked":1,"part":0,"of":1,"summary":"ok"}],
         "projects":[{"id":"p2","name":"Retail","repos":["shop","shop-b"]}]}
        """#), "runway", hB)

        let store = makeStore([hA, hB], known: known)
        #expect(store.decided.count == 1)
        #expect(store.shipped.count == 1)
        #expect(store.runwayMerged.count == 1)

        store.toggleProject("Retail")
        #expect(store.filteredDecided.count == 1, "duplicate decision reported by box-b matches Retail")
        #expect(store.filteredDecided.first?.host == hB.id, "filtered decision routes Change… to the matching host")
        #expect(store.filteredShipped.count == 1)
        #expect(store.filteredRunwayMerged.count == 1)

        store.clearProjectFilter()
        store.toggleProject("Commerce")
        #expect(store.filteredDecided.count == 1, "duplicate decision reported by box-a matches Commerce")
        #expect(store.filteredDecided.first?.host == hA.id, "filtered decision routes Change… to box-a for Commerce")
        #expect(store.filteredShipped.count == 1, "older copy on box-a retains its own project for Commerce")
        #expect(store.filteredRunwayMerged.count == 1, "older merge copy on box-a retains its own project for Commerce")

        let resolver = store.makeProjectResolver()
        let merged = try #require(store.runwayMerged.first)
        let terms = resolver.searchTerms(for: store.runwayMergedCopies[merged.id] ?? [])
        #expect(Runway.matchesMerged(merged, query: "commerce", projects: terms))
        #expect(Runway.matchesMerged(merged, query: "retail", projects: terms))
    }

    @Test @MainActor func unchangedProjectHTTP200PreservesEnrichedBoardAcrossRelaunch() async throws {
        final class Mode: @unchecked Sendable { var qSeq = 0 }
        let mode = Mode()
        let srv = try LocalHTTP(loft: { _ in
            .json(200, #"""
            {"goals":[],"shipped":[],"decided":[],"confidence":"auto",
             "projects":[
               {"id":"p1","name":"Commerce","repos":["shop-local","acme/shop"]},
               {"id":"pchecked","name":"CheckedIn","repos":["acme/extra"]}
             ]}
            """#)
        }) { req in
            if req.path == "/v1/questions" {
                mode.qSeq += 1
                return .json(200, #"""
                {"questions":[{"id":"q\#(mode.qSeq)","seen":"s\#(mode.qSeq)","question":"Shop?","asked":\#(10 + mode.qSeq),"options":[],"project":"acme/shop"}],
                 "projects":[{"id":"p1","name":"Commerce","repos":["shop-local"]}]}
                """#, headers: [("ETag", "\"v\(mode.qSeq)\"")])
            }
            return .json(404, #"{"error":"not_found"}"#)
        }
        defer { srv.stop() }
        let h = Host(url: srv.url, name: "box", token: "t", device: "d1")
        let known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }

        let store = makeStore([h], known: known)
        await store.refresh()
        // New question arrives (HTTP 200) with unchanged projects: must not bump qprojects cache mtime.
        await store.refreshQuestions()
        #expect(store.availableProjects == ["CheckedIn", "Commerce"])

        // Cold relaunch from disk cache must still pick the enriched board over unchanged qprojects.
        let reloaded = makeStore([h], known: known)
        #expect(reloaded.availableProjects == ["CheckedIn", "Commerce"])
        reloaded.toggleProject("Commerce")
        #expect(reloaded.filteredAsked.map(\.q.id) == ["q2"])
    }

    @Test @MainActor func repoRemovalAndReassignmentDoNotResurrectFromStaleBoard() async throws {
        final class Mode: @unchecked Sendable { var stage = 0 }
        let mode = Mode()
        let srv = try LocalHTTP(loft: { _ in
            .json(200, #"""
            {"goals":[],"shipped":[],"decided":[],"confidence":"auto",
             "projects":[
               {"id":"p1","name":"Commerce","repos":["shop","acme/shop","docs","acme/docs"]},
               {"id":"p2","name":"Retail","repos":["pos"]}
             ]}
            """#)
        }) { req in
            if req.path == "/v1/questions" {
                let projectsJSON: String
                switch mode.stage {
                case 0:
                    projectsJSON = #"[{"id":"p1","name":"Commerce","repos":["shop","docs"]},{"id":"p2","name":"Retail","repos":["pos"]}]"#
                case 1:
                    // docs removed from Commerce while board cache still has docs
                    projectsJSON = #"[{"id":"p1","name":"Commerce","repos":["shop"]},{"id":"p2","name":"Retail","repos":["pos"]}]"#
                default:
                    // docs reassigned to Retail and Commerce renamed to Storefront before board refreshes
                    projectsJSON = #"[{"id":"p1","name":"Storefront","repos":["shop"]},{"id":"p2","name":"Retail","repos":["pos","docs"]}]"#
                }
                return .json(200, #"""
                {"questions":[
                  {"id":"q-shop","seen":"s1","question":"Shop?","asked":10,"options":[],"project":"acme/shop"},
                  {"id":"q-docs","seen":"s2","question":"Docs?","asked":11,"options":[],"project":"acme/docs"}
                ],"projects":\#(projectsJSON)}
                """#)
            }
            return .json(404, #"{"error":"not_found"}"#)
        }
        defer { srv.stop() }
        let h = Host(url: srv.url, name: "box", token: "t", device: "d1")
        let known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }

        let store = makeStore([h], known: known)
        await store.refresh()
        store.toggleProject("Commerce")
        #expect(store.filteredAsked.map(\.q.id).sorted() == ["q-docs", "q-shop"])

        // Stage 1: remove docs from Commerce -> acme/docs must not be resurrected from stale board (live or after cold relaunch)
        mode.stage = 1
        await store.refreshQuestions()
        #expect(store.filteredAsked.map(\.q.id) == ["q-shop"])
        #expect(store.availableProjects.contains("acme/docs"))

        let reloadedAfterRemove = makeStore([h], known: known)
        #expect(reloadedAfterRemove.selectedProjects == ["Commerce"])
        #expect(reloadedAfterRemove.filteredAsked.map(\.q.id) == ["q-shop"])
        #expect(reloadedAfterRemove.availableProjects.contains("acme/docs"))

        // Stage 2: move docs to Retail + rename Commerce -> Storefront -> Retail owns acme/docs, Storefront owns acme/shop (live + cold relaunch)
        mode.stage = 2
        await store.refreshQuestions()
        store.clearProjectFilter()
        store.toggleProject("Retail")
        #expect(store.filteredAsked.map(\.q.id) == ["q-docs"])
        store.clearProjectFilter()
        store.toggleProject("Storefront")
        #expect(store.filteredAsked.map(\.q.id) == ["q-shop"])

        let reloadedAfterReassign = makeStore([h], known: known)
        reloadedAfterReassign.clearProjectFilter()
        reloadedAfterReassign.toggleProject("Retail")
        #expect(reloadedAfterReassign.filteredAsked.map(\.q.id) == ["q-docs"])
        reloadedAfterReassign.clearProjectFilter()
        reloadedAfterReassign.toggleProject("Storefront")
        #expect(reloadedAfterReassign.filteredAsked.map(\.q.id) == ["q-shop"])
    }

    @Test @MainActor func unrelatedProjectEditPreservesDirectoryOnlyAndBareEnrichedProjects() async throws {
        final class Mode: @unchecked Sendable { var stage = 0 }
        let mode = Mode()
        let srv = try LocalHTTP(loft: { _ in
            .json(200, #"""
            {"goals":[],"shipped":[],"decided":[],"confidence":"auto",
             "projects":[
               {"id":"p-dir","name":"DirOnly","repos":["acme/web","web"]},
               {"id":"p-mix","name":"Commerce","repos":["shop","acme/shop","shop-ade"]},
               {"id":"p-other","name":"Other","repos":["misc"]}
             ]}
            """#)
        }) { req in
            if req.path == "/v1/questions" {
                let otherName = mode.stage == 0 ? "Other" : "OtherRenamed"
                return .json(200, #"""
                {"questions":[
                  {"id":"q-web","seen":"s1","question":"Web?","asked":10,"options":[],"project":"acme/web"},
                  {"id":"q-ade","seen":"s2","question":"ADE?","asked":11,"options":[],"project":"shop-ade"}
                ],"projects":[
                  {"id":"p-dir","name":"DirOnly","repos":[]},
                  {"id":"p-mix","name":"Commerce","repos":["shop"]},
                  {"id":"p-other","name":"\#(otherName)","repos":["misc"]}
                ]}
                """#)
            }
            return .json(404, #"{"error":"not_found"}"#)
        }
        defer { srv.stop() }
        let h = Host(url: srv.url, name: "box", token: "t", device: "d1")
        let known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }

        let store = makeStore([h], known: known)
        await store.refresh()
        mode.stage = 1
        await store.refreshQuestions()

        store.toggleProject("DirOnly")
        #expect(store.filteredAsked.map(\.q.id) == ["q-web"])
        store.clearProjectFilter()
        store.toggleProject("Commerce")
        #expect(store.filteredAsked.map(\.q.id) == ["q-ade"])

        let reloaded = makeStore([h], known: known)
        reloaded.clearProjectFilter()
        reloaded.toggleProject("DirOnly")
        #expect(reloaded.filteredAsked.map(\.q.id) == ["q-web"])
        reloaded.clearProjectFilter()
        reloaded.toggleProject("Commerce")
        #expect(reloaded.filteredAsked.map(\.q.id) == ["q-ade"])
    }

    @Test @MainActor func projectNameMatchingAnotherProjectsRepoNeverCrossesProjectBoundaries() throws {
        let h = host("studio", "d1")
        let known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }

        // Commerce owns Shop (differing case) & billing; shop owns pos & inventory.
        let groups = [
            ProjectGroup(id: "p1", name: "Commerce", repos: ["Shop", "billing"]),
            ProjectGroup(id: "p2", name: "shop", repos: ["pos", "inventory"]),
        ]
        known.keep(groups, "qprojects", h)
        let qShop = try decode(Question.self, #"{"id":"q-shop","seen":"s1","question":"Shop q?","asked":10,"options":[],"project":"Shop"}"#)
        let qBill = try decode(Question.self, #"{"id":"q-bill","seen":"s2","question":"Bill q?","asked":11,"options":[],"project":"acme/billing"}"#)
        let qPos = try decode(Question.self, #"{"id":"q-pos","seen":"s3","question":"Pos q?","asked":12,"options":[],"project":"pos"}"#)
        let qInv = try decode(Question.self, #"{"id":"q-inv","seen":"s4","question":"Inv q?","asked":13,"options":[],"project":"inventory"}"#)
        let qDocs = try decode(Question.self, #"{"id":"q-docs","seen":"s5","question":"Docs q?","asked":14,"options":[],"project":"docs"}"#)
        known.keep([qShop, qBill, qPos, qInv, qDocs], "questions", h)
        known.keep(try decode(LoftPage.self, #"""
        {"goals":[
            {"id":"g-shop","title":"Shop goal","project":"shop","kind":"track","say":"Going","progress":{"done":0,"of":1,"unit":"steps"},"driven":1,"moved":10,"asks":[]},
            {"id":"g-pos","title":"Pos goal","project":"pos","kind":"track","say":"Going","progress":{"done":0,"of":1,"unit":"steps"},"driven":1,"moved":9,"asks":[]}
        ],"shipped":[],"decided":[],"confidence":"auto",
         "projects":[{"id":"p1","name":"Commerce","repos":["Shop","billing"]},{"id":"p2","name":"shop","repos":["pos","inventory"]}]}
        """#), "loft", h)
        known.keep(try decode(BoardPage.self, #"""
        {"workspaces":[
            {"id":"w-shop","name":"shop-ws","title":"Shop ws","project":"Shop","ref":"","url":"","state":"quiet","agent":"none","next":""},
            {"id":"w-pos","name":"pos-ws","title":"Pos ws","project":"pos","ref":"","url":"","state":"quiet","agent":"none","next":""}
        ],"projects":[{"id":"p1","name":"Commerce","repos":["Shop","billing"]},{"id":"p2","name":"shop","repos":["pos","inventory"]}]}
        """#), "board", h)

        let store = makeStore([h], known: known)
        #expect(store.availableProjects == ["Commerce", "docs", "shop"])
        #expect(store.askedCount(in: "Commerce") == 2)
        #expect(store.askedCount(in: "shop") == 2, "shop must not count Commerce's Shop repo")
        #expect(store.projectNote(for: "shop").text == "2 answers needed")

        // Fresh selection of "shop" (differing case from Commerce's "Shop" repo) shows only pos + inventory.
        store.toggleProject("shop")
        #expect(store.filteredAsked.map(\.q.id) == ["q-pos", "q-inv"])
        #expect(store.filteredGoals.map(\.id) == ["g-pos"])
        #expect(store.filteredSpots.map(\.space.id) == ["w-pos"])
        #expect(!store.matchesProject("Shop") && !store.matchesProject("shop"))
        #expect(store.matchesProject("pos"))

        // Persisted current selection stays non-legacy across relaunch even if the "shop" project is later deleted.
        known.keep([ProjectGroup(id: "p1", name: "Commerce", repos: ["Shop", "billing"])], "qprojects", h)
        known.keep(try decode(LoftPage.self, #"{"goals":[],"shipped":[],"decided":[],"confidence":"auto","projects":[{"id":"p1","name":"Commerce","repos":["Shop","billing"]}]}"#), "loft", h)
        known.keep(try decode(BoardPage.self, #"{"workspaces":[],"projects":[{"id":"p1","name":"Commerce","repos":["Shop","billing"]}]}"#), "board", h)
        let afterDelete = makeStore([h], known: known)
        #expect(afterDelete.selectedProjects == ["shop"])
        #expect(afterDelete.filteredAsked.isEmpty, "a deleted current selection must never fall back to matching Commerce's raw Shop repo")

        // Pre-upgrade legacy raw selection ["shop"] with both Commerce and shop present does not cross into Commerce.
        known.keep(groups, "qprojects", h)
        known.saveSelectedProjects(["shop"])
        let legacyCollision = makeStore([h], known: known)
        #expect(legacyCollision.filteredAsked.map(\.q.id) == ["q-pos", "q-inv"])

        // Pre-upgrade legacy raw selection ["acme/billing"] (not a project name) still matches until unticked.
        known.saveSelectedProjects(["acme/billing"])
        let legacyRaw = makeStore([h], known: known)
        #expect(legacyRaw.filteredAsked.map(\.q.id) == ["q-bill"])
        #expect(legacyRaw.askedCount(in: "acme/billing") == 1)
        legacyRaw.toggleProject("acme/billing")
        #expect(!legacyRaw.isProjectFiltered && legacyRaw.legacyRawProjects.isEmpty)
    }
}

private struct StubHostVault: HostVault {
    let hosts: [Host]
    init(_ hosts: [Host]) { self.hosts = hosts }
    func load() -> Result<[Host], Vault.LoadError> { .success(hosts) }
    func save(_: [Host]) -> Bool { true }
    func clear() -> Bool { true }
}
