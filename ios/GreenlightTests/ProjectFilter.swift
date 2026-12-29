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

    @Test func aChoiceThatCantBeSavedLeavesTheOneBefore() throws {
        let known = Known(name: "test-" + UUID().uuidString), file = known.root.appending(path: "projects")
        defer { try? FileManager.default.removeItem(at: known.root) }
        try FileManager.default.createDirectory(at: file.appending(path: "in the way"), withIntermediateDirectories: true)  // nothing can be written over it
        known.saveSelectedProjects(["acme/a", "acme/b"], was: ["acme/a"])
        #expect(FileManager.default.fileExists(atPath: file.path))
        known.saveSelectedProjects(["acme/b"], was: ["acme/a", "acme/b"])
        #expect(!FileManager.default.fileExists(atPath: file.path), "a forgotten host's project can't come back after a restart")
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
}

private struct StubHostVault: HostVault {
    let hosts: [Host]
    init(_ hosts: [Host]) { self.hosts = hosts }
    func load() -> Result<[Host], Vault.LoadError> { .success(hosts) }
    func save(_: [Host]) -> Bool { true }
    func clear() -> Bool { true }
}
