import AppKit
import Carbon
import Foundation

// MARK: command palette unit tests

/// Deterministic offline unit tests for CommandPalette.swift (fuzzy ranking, scope filtering,
/// `>` actions mode, DWIM fallback, cross-floor item generation, panel geometry, and ⌘K preservation).
func runPaletteOfflineUnitTests(check: (String, Bool) -> Void) {
    // 1. Fuzzy matcher: contiguous runs & word starts beat scattered hits; non-matching returns nil.
    let exact = paletteFuzzy("login", "fix-login")
    let scattered = paletteFuzzy("login", "l_o_g_i_n_extra_chars")
    let miss = paletteFuzzy("zzz", "fix-login")
    check("palette fuzzy: contiguous word-start beats scattered match and rejects non-match",
          exact != nil && scattered != nil && exact!.score > scattered!.score
          && exact!.hits == [4, 5, 6, 7, 8] && miss == nil
          && paletteFuzzy("", "anything")?.hits.isEmpty == true)

    // 2. Cross-floor item builder: pucks, tabs, projects, hosts, forwarded ports, settings, actions & saved commands.
    let pucks: [[String: Any]] = [
        [
            "name": "acme/fix-login",
            "path": "/w/acme/fix-login",
            "repo": "acme/widgets",
            "branch": "fix-login",
            "state": "needs",
            "why": "CI failed on unit tests",
            "goal": "Fix OAuth redirect edge case",
            "host": "devbox",
            "agent": ["state": "waiting", "type": "claude"],
            "mr": [
                "ref": "!51",
                "title": "Fix OAuth login callback",
                "state": "opened",
                "pipeline": "failed",
                "web_url": "https://gitlab.example/acme/widgets/-/merge_requests/51",
                "by": ["name": "Ada Lovelace"],
                "labels": ["auth", "urgent"],
            ],
            "moves": [["kind": "ci", "jobs": ["test-auth"], "prompt": "Fix the failing auth test"]],
        ],
        [
            "name": "acme/refactor-api",
            "path": "/w/acme/refactor-api",
            "repo": "acme/widgets",
            "branch": "refactor-api",
            "state": "working",
            "goal": "Clean up handlers",
            "host": "local",
        ],
    ]
    let treesObj: [String: Any] = [
        "trees": [
            ["name": "acme/fix-login", "path": "/w/acme/fix-login", "project": "acme/widgets", "branch": "fix-login", "host": "devbox"],
            ["name": "scratch-tree", "path": "/w/scratch-tree", "project": "other/repo", "branch": "main", "host": "devbox"],
        ],
        "hostMetrics": [
            "devbox": ["level": "warn", "cpu": ["pct": 88.0], "mem": ["pct": 81.2], "disk": ["pct": 55.0]],
        ],
    ]
    let termSnap: [String: Any] = [
        "curWs": "/w/acme/fix-login",
        "tabs": [
            ["key": "1", "name": "auth tests", "ws": "/w/acme/fix-login", "wsName": "fix-login", "set": "1", "active": true, "bell": true, "agent": "claude", "shortcut": "⌘1", "used": 200, "lastLines": "FAIL TestOAuthRedirect"],
            ["key": "2", "name": "shell", "ws": "/w/acme/refactor-api", "wsName": "refactor-api", "set": "2", "active": false, "bell": false, "agent": "", "shortcut": "⌘2", "used": 100, "lastLines": "$ go test ./..."],
        ],
        "commands": [
            ["id": "cmd:0", "name": "Run auth suite", "run": "pytest tests/test_auth.py", "agent": false, "agentLabel": "Claude", "cfgFile": ".greenlight.json"],
        ],
        "actions": [
            ["id": "splitRight", "group": "This tab", "title": "Split right", "icon": "split-right", "shortcut": "⌘D", "desc": "Opens a shell beside the pane."],
            ["id": "clear", "group": "This tab", "title": "Clear", "icon": "clear", "shortcut": "⌘K", "desc": "Clears screen and scrollback."],
        ],
    ]
    let projects: [[String: Any]] = [
        ["id": "p1", "name": "Widgets", "repos": ["acme/widgets"], "dirs": []],
    ]
    let items = PaletteBuilder.buildItems(
        pucks: pucks,
        treesObj: treesObj,
        termSnap: termSnap,
        sshHosts: ["devbox", "gpu-box"],
        primaryHost: "devbox",
        localHostLabel: "Studio Mac",
        savedProjects: projects,
        forwardedPorts: ["devbox:3000"],
        currentFloor: "center",
        settingsMac: SettingsView.mac,
        settingsGl: SettingsView.gl
    )

    let hasNeeds = items.contains { $0.id == "ws:/w/acme/fix-login" && $0.group == "needs" && $0.ciPrompt == "Fix the failing auth test" && $0.mrRef == "!51" }
    let hasTab = items.contains { $0.id == "tab:1" && $0.kind == .tab && $0.previewText.contains("FAIL TestOAuthRedirect") && $0.shortcut == "⌘1" }
    let hasProject = items.contains { $0.id == "proj:p1" && $0.kind == .project } && items.contains { $0.id == "proj:__all__" }
    let hasHosts = items.contains { $0.id == "host:@local" && $0.title == "Studio Mac" && $0.target == .openHost(hostKey: "@local", newSet: false, split: false) }
        && items.contains { $0.id == "host:@devbox" && $0.statusLabel == "Warning" && $0.statusTone == .needs
            && $0.target == .openHost(hostKey: "", newSet: false, split: false)
            && $0.cmdEnterTarget == .openHost(hostKey: "", newSet: true, split: false) }
        && items.contains { $0.id == "host:@gpu-box" && $0.statusLabel == nil }
    let hasPort = items.contains { $0.id == "port:devbox:3000" && $0.kind == .port && $0.title == "localhost:3000" }
    let hasSetting = items.contains { $0.id == "setting:Appearance" && $0.kind == .setting }
    let hasSavedCmd = items.contains { $0.id == "savedCmd:cmd:0" && $0.group == "Commands" && $0.previewIsCode }
    let hasCrossFloor = items.contains { $0.id == "appAct:goCenter" } && items.contains { $0.id == "appAct:toggleChat" }
    check("palette builder: generates workspaces/MRs, tabs, projects, hosts (with metrics tone), ports, settings, saved commands, and cross-floor actions",
          hasNeeds && hasTab && hasProject && hasHosts && hasPort && hasSetting && hasSavedCmd && hasCrossFloor)

    let settingRows = items.filter { $0.kind == .setting }.map { item in
        "\(item.title)|\(item.subtitle)|\(item.shortcut)|" + item.facts.map { "\($0.label)=\($0.value)" }.joined(separator: ",")
    }
    let expectedRows = SettingsView.mac.map { "Settings: \($0.0)|This Mac|\($0.0 == "General" ? "⌘," : "")|Section=This Mac,Pane=\($0.0)" }
        + SettingsView.gl.map { "Settings: \($0.0)|Greenlight on devbox||Section=Greenlight on devbox,Pane=\($0.0)" }
    check("palette builder: each setting's title, subtitle, shortcut and facts, This Mac's first", settingRows == expectedRows)

    let panes = SettingsView.mac + SettingsView.gl
    func matchingPanes(_ query: String) -> [String] { SettingsView.matches(panes, query: query).map(\.0) }
    check("settings: the sidebar keeps the palette's pane order until a search and prefers names to keywords",
          matchingPanes("  \n") == panes.map(\.0) && matchingPanes("terminal").first == "Terminal"
          && matchingPanes("chat").first == "Chat & voice")
    check("settings: a search combines terms, ignores case and spacing, and reaches controls behind disclosures",
          matchingPanes("  SIZE   fOnt ") == ["Appearance"] && matchingPanes("theme terminal") == ["Appearance"]
          && matchingPanes("dashboard custom") == ["Appearance"] && matchingPanes("launch pipe") == ["General"]
          && matchingPanes("opens") == ["General"]
          && matchingPanes("AUTO-RUN repo") == ["Repositories"] && matchingPanes("no such setting").isEmpty)

    // 3. Ranking, field search (MR number / author), and top-hit promotion.
    let model = PaletteModel()
    model.reset(items: items, actionsMode: false, showPreview: true)
    let initialHasNoActions = !model.ranked.contains { $0.item.kind == .action || $0.item.kind == .setting }
    check("palette default All view hides actions/settings until typed or scoped", initialHasNoActions && !model.ranked.isEmpty)

    model.query = "51"
    check("palette field search matches MR number !51 and promotes top hit",
          model.topHit?.item.id == "ws:/w/acme/fix-login" && (model.topHit?.viaField?.contains("MR:") == true))

    model.query = "ada lovelace"
    check("palette field search matches MR author across words",
          model.topHit?.item.id == "ws:/w/acme/fix-login" && (model.topHit?.viaField?.contains("Author:") == true))

    model.query = "3000"
    check("palette search surfaces forwarded port localhost:3000",
          model.ranked.contains { $0.item.id == "port:devbox:3000" })

    // 4. Scope filtering & cycling.
    model.query = ""
    model.scope = .tab
    let onlyTabs = !model.ranked.isEmpty && model.ranked.allSatisfy { $0.item.kind == .tab }
    model.scope = .host
    let onlyHostsAndPorts = !model.ranked.isEmpty && model.ranked.allSatisfy { $0.item.kind == .host || $0.item.kind == .port }
    model.scope = .action
    let onlyActionsAndSettings = !model.ranked.isEmpty && model.ranked.allSatisfy { $0.item.kind == .action || $0.item.kind == .setting }
    model.scope = .all
    model.cycleScope()
    let cycledToTab = model.scope == .tab
    model.cycleScope(reverse: true)
    let cycledBack = model.scope == .all
    check("palette scope filtering & Tab/⇧Tab cycling isolate kinds accurately",
          onlyTabs && onlyHostsAndPorts && onlyActionsAndSettings && cycledToTab && cycledBack)

    // 5. `>` prefix triggers Actions mode and Backspace on empty exits back to Jump.
    model.reset(items: items, actionsMode: false)
    model.query = ">split"
    let enteredActions = model.actionsMode && model.query == "split"
        && model.ranked.allSatisfy { $0.item.kind == .action || $0.item.kind == .setting }
        && model.topHit?.item.id == "termAct:splitRight"
    model.query = ""
    let exitedActions = model.exitActionsModeIfEmpty() && !model.actionsMode
    check("palette `>` prefix enters actions mode and strips `>`, empty backspace returns to Jump",
          enteredActions && exitedActions)

    // 6. DWIM fallback when 0 matches in Jump mode (never in Actions mode).
    var executed: [PaletteActionTarget] = []
    var closedCount = 0
    model.onExecute = { executed.append($0) }
    model.onClose = { closedCount += 1 }
    model.reset(items: items, actionsMode: false)
    model.query = "park the red ones"
    let dwimReady = model.ranked.isEmpty && model.canRunDWIM
    model.executeSelected()
    let dwimRan = executed == [.dwim(text: "park the red ones")] && closedCount == 1
    model.reset(items: items, actionsMode: true)
    model.query = "zzzz-not-an-action"
    let noDwimInActions = model.ranked.isEmpty && !model.canRunDWIM
    check("palette DWIM fallback activates on 0 matches in Jump mode and never in Actions mode",
          dwimReady && dwimRan && noDwimInActions)

    // 7. Escape clears non-empty query first, then closes on second Escape.
    closedCount = 0
    model.reset(items: items, actionsMode: false)
    model.query = "fix"
    model.handleEscape()
    let escCleared = model.query.isEmpty && closedCount == 0
    model.handleEscape()
    let escClosed = closedCount == 1
    check("palette Escape clears query first and closes on empty query", escCleared && escClosed)

    // 8. ⌘K is NEVER captured by palette key handler; ⌘↵ / ⌥↵ dispatch secondary targets.
    executed.removeAll()
    model.reset(items: items, actionsMode: false)
    model.query = "fix-login"
    let cmdK = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: .command, timestamp: 0,
                                windowNumber: 0, context: nil, characters: "k", charactersIgnoringModifiers: "k",
                                isARepeat: false, keyCode: UInt16(kVK_ANSI_K))
    let cmdKIgnored = cmdK.map { !model.handleKey($0) } ?? false
    model.executeSelected(cmd: true, opt: false)
    model.reset(items: items, actionsMode: false)
    model.query = "fix-login"
    model.executeSelected(cmd: false, opt: true)
    check("palette never captures ⌘K, and ⌘↵ / ⌥↵ dispatch new-set and split-right targets",
          cmdKIgnored
          && executed == [
              .openWorkspace(path: "/w/acme/fix-login", newSet: true, split: false),
              .openWorkspace(path: "/w/acme/fix-login", newSet: false, split: true),
          ])

    do {  // an input method is composing (Japanese, Chinese…): ↵, ↑↓ and Esc pick and close its candidates, not the palette's rows
        let w = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 100, height: 40), styleMask: [.titled], backing: .buffered, defer: false)
        w.isReleasedWhenClosed = false
        let tv = NSTextView(frame: NSRect(x: 0, y: 0, width: 100, height: 40))
        w.contentView = tv; w.makeFirstResponder(tv)
        model.reset(items: items, actionsMode: false)
        let ret = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [], timestamp: 0, windowNumber: w.windowNumber,
                                   context: nil, characters: "\r", charactersIgnoringModifiers: "\r", isARepeat: false, keyCode: UInt16(kVK_Return))
        executed.removeAll()
        tv.setMarkedText("にほん", selectedRange: NSRange(location: 3, length: 0), replacementRange: NSRange(location: NSNotFound, length: 0))
        let composing = ret.map { $0.window === w && !model.handleKey($0) } ?? false, nothingRan = executed.isEmpty
        tv.unmarkText()
        let after = ret.map { model.handleKey($0) } ?? false
        w.close()
        check("palette leaves the keys to an input method while it composes", composing && nothingRan && after && executed.count == 1)
    }

    // 9. Panel geometry matches DESIGN.md §10.15 (880pt with preview, drops to 640pt when narrow, 20% from top).
    let wideHost = NSRect(x: 100, y: 100, width: 1200, height: 800)
    let screen = NSRect(x: 0, y: 0, width: 1440, height: 900)
    let wideGeom = paletteFrame(host: wideHost, screen: screen, height: 500)
    let narrowHost = NSRect(x: 100, y: 100, width: 680, height: 700)
    let narrowGeom = paletteFrame(host: narrowHost, screen: screen, height: 500)
    check("palette geometry: 880pt with preview on wide host, drops preview at 640pt on narrow host, positioned ~20% from top",
          wideGeom.withPreview && wideGeom.frame.width == 880 && abs(wideGeom.frame.maxY - (wideHost.maxY - wideHost.height * 0.20)) <= 1
          && !narrowGeom.withPreview && narrowGeom.frame.width == 640)

    // 10. Issue #603: Jump (⌘J) lists and matches only what is within the window's selected projects
    // (or everything when all projects are selected).
    let multiPucks: [[String: Any]] = [
        ["name": "auth-fix", "path": "/w/auth/auth-fix", "repo": "acme/auth", "branch": "auth-fix", "state": "needs", "host": "devbox"],
        ["name": "shared-name", "path": "/w/metrics/shared-name", "repo": "acme/metrics", "branch": "metrics-branch", "state": "needs", "host": "devbox",
         "mr": ["ref": "!99", "title": "Metrics dashboard", "by": ["name": "Grace Hopper"]]],
        ["name": "remote-only", "path": "/w/auth/remote-only", "repo": "acme/auth-extra", "branch": "remote-only", "state": "working", "host": "devbox"],
        ["name": "loose-puck", "path": "/w/loose/puck", "repo": "other/loose", "branch": "loose", "state": "working", "host": "devbox"],
    ]
    let multiTrees: [String: Any] = [
        "trees": [
            ["name": "auth-main", "path": "/w/auth/main", "project": "acme/auth", "branch": "main", "main": true, "host": "devbox",
             "cfg": ["hosts": ["devbox"]]],
            ["name": "shared-name", "path": "/w/auth/shared-name", "project": "acme/auth", "branch": "shared-name", "host": "devbox"],
            ["name": "metrics-tree", "path": "/w/metrics/tree", "project": "acme/metrics", "branch": "main", "main": true, "host": "gpu-box"],
            ["name": "auto-tree", "path": "/w/auto/main", "project": "acme/auto", "branch": "main", "main": true, "host": "devbox",
             "cfg": ["name": "Auto"]],
            ["name": "dir-tree", "path": "/w/notes/sub", "project": "", "branch": "", "host": "local", "_runHost": "local"],
            ["name": "loose-tree", "path": "/w/loose/tree", "project": "other/loose", "branch": "main", "host": "devbox"],
        ],
    ]
    let multiTabs: [String: Any] = [
        "curWs": "/w/metrics/shared-name",
        "curWsName": "shared-name",
        "tabs": [
            ["key": "t-auth", "name": "auth shell", "ws": "/w/auth/auth-fix", "wsName": "auth-fix", "used": 300],
            ["key": "t-dir", "name": "notes shell", "ws": "/w/notes/todo", "wsName": "todo", "used": 250],
            ["key": "t-metrics", "name": "metrics shell", "ws": "/w/metrics/shared-name", "wsName": "shared-name", "used": 200],
            ["key": "t-loose", "name": "loose shell", "ws": "/w/loose/tree", "wsName": "loose-tree", "used": 150],
            ["key": "t-host", "name": "devbox home", "ws": "", "wsName": "devbox", "used": 100],
        ],
        "commands": [
            ["id": "cmd:0", "name": "Metrics only cmd", "run": "make metrics", "agent": false, "cfgFile": ".greenlight.json"],
        ],
        "actions": [
            ["id": "splitRight", "group": "This tab", "title": "Split right", "desc": "Opens a shell beside the pane you're in, in shared-name."],
            ["id": "newTab", "group": "Basement", "title": "New tab", "desc": "A shell in shared-name."],
            ["id": "newWs", "group": "Basement", "title": "New workspace…", "desc": "A git worktree on a new branch."],
            ["id": "histBack", "group": "Go to", "title": "Back", "ws": "/w/metrics/shared-name", "repo": "acme/metrics",
             "desc": "Back to metrics shell in shared-name, the terminal you were on."],
            ["id": "histForward", "group": "Go to", "title": "Forward", "ws": "/w/auth/auth-fix", "repo": "acme/auth",
             "desc": "Forward to auth shell in auth-fix, the terminal you were on."],
        ],
    ]
    let cfgProjs: [[String: Any]] = [
        ["id": "pauth", "name": "Auth", "repos": ["acme/auth", "acme/auth-extra"], "dirs": ["/w/notes"]],
        ["id": "pmetrics", "name": "Metrics", "repos": ["acme/metrics"], "dirs": []],
    ]
    let builtProjList = buildProjectList(saved: cfgProjs, trees: (multiTrees["trees"] as? [[String: Any]]) ?? [], dark: true)
    func buildFor(_ only: [String]?, floor: String = "center", pucks: [[String: Any]] = multiPucks, trees: [String: Any] = multiTrees) -> [PaletteItem] {
        PaletteBuilder.buildItems(
            pucks: pucks,
            treesObj: trees,
            termSnap: multiTabs,
            sshHosts: ["devbox", "gpu-box"],
            primaryHost: "devbox",
            localHostLabel: "Studio Mac",
            savedProjects: builtProjList,
            forwardedPorts: [],
            currentFloor: floor,
            settingsMac: SettingsView.mac,
            settingsGl: SettingsView.gl,
            selectedProjects: only,
            configuredProjects: cfgProjs
        )
    }

    // All projects (nil): lists everything across all projects, including metrics saved command & gpu-box host
    let allScopeItems = buildFor(nil)
    let allIds = Set(allScopeItems.map(\.id))
    check("palette project scope: All projects lists workspaces, tabs, hosts and commands across every project",
          allIds.contains("ws:/w/auth/auth-fix") && allIds.contains("ws:/w/metrics/shared-name")
          && allIds.contains("ws:/w/loose/puck") && allIds.contains("ws:/w/auto/main")
          && allIds.contains("tab:t-auth") && allIds.contains("tab:t-metrics") && allIds.contains("tab:t-loose")
          && allIds.contains("host:@gpu-box") && allIds.contains("savedCmd:cmd:0")
          && allIds.contains("termAct:splitRight") && allIds.contains("termAct:histBack"))

    // Subset ["pauth"]: only Auth workspaces (incl. configured-only repo & dir & same-named tree not shadowed by metrics puck),
    // only Auth + dir + host tabs, no Metrics/Auto/No-Man's-Land items, no Metrics saved command or curWs-bound Center actions, honors cfg.hosts
    let authItems = buildFor(["pauth"])
    let authIds = Set(authItems.map(\.id))
    let authModel = PaletteModel()
    authModel.reset(items: authItems, actionsMode: false)
    authModel.query = "grace hopper"  // MR author from Metrics must not match
    let noMetricsAuthorMatch = authModel.ranked.isEmpty
    authModel.query = "metrics-branch"  // branch from Metrics must not match
    let noMetricsBranchMatch = authModel.ranked.isEmpty
    authModel.query = "metrics shell"  // histBack desc referencing Metrics must not match
    let noMetricsHistMatch = authModel.ranked.isEmpty
    let devboxHostFacts = authItems.first { $0.id == "host:@devbox" }?.facts ?? []
    let devboxWsFact = devboxHostFacts.first { $0.label == "Workspaces" }?.value
    // In Basement on an out-of-scope open tab, This tab actions stay usable while out-of-scope histBack and savedCmd stay hidden
    let authBasementIds = Set(buildFor(["pauth"], floor: "basement").map(\.id))
    // A pathless puck with no repo and an ambiguous name shared by trees in Auth and Metrics is not misattributed to either;
    // a pathless puck uniquely matching a dir-owned repo-less tree inherits that tree's path and belongs to Auth, not No Man's Land.
    let ambigPucks = multiPucks + [
        ["name": "shared-name", "path": "", "repo": "", "state": "working"],
        ["name": "dir-tree", "path": "", "repo": "", "state": "needs"],
    ]
    let ambigTrees: [String: Any] = ["trees": ((multiTrees["trees"] as? [[String: Any]]) ?? []) + [
        ["name": "shared-name", "path": "/w/metrics/shared-name", "project": "acme/metrics", "branch": "metrics-branch", "host": "devbox"],
    ]]
    let ambigAuthItems = buildFor(["pauth"], pucks: ambigPucks, trees: ambigTrees)
    let ambigAuthIds = Set(ambigAuthItems.map(\.id))
    let ambigMetricsIds = Set(buildFor(["pmetrics"], pucks: ambigPucks, trees: ambigTrees).map(\.id))
    let ambigNmlIds = Set(buildFor([""], pucks: ambigPucks, trees: ambigTrees).map(\.id))
    let dirPuckMergedInAuth = ambigAuthItems.contains { $0.id == "ws:dir-tree" && $0.group == "needs" }
    check("palette project scope: single project filters workspaces, tabs, curWs-bound actions, history, saved commands, host counts and cfg.hosts",
          authIds.contains("ws:/w/auth/auth-fix") && authIds.contains("ws:/w/auth/shared-name")
          && authIds.contains("ws:/w/auth/remote-only") && authIds.contains("ws:/w/notes/sub")
          && !authIds.contains("ws:/w/metrics/shared-name") && !authIds.contains("ws:/w/metrics/tree")
          && !authIds.contains("ws:/w/auto/main") && !authIds.contains("ws:/w/loose/puck") && !authIds.contains("ws:/w/loose/tree")
          && authIds.contains("tab:t-auth") && authIds.contains("tab:t-dir") && authIds.contains("tab:t-host")
          && !authIds.contains("tab:t-metrics") && !authIds.contains("tab:t-loose")
          && !authIds.contains("savedCmd:cmd:0")
          && !authIds.contains("termAct:splitRight") && !authIds.contains("termAct:newTab")
          && authIds.contains("termAct:newWs") && !authIds.contains("termAct:histBack") && authIds.contains("termAct:histForward")
          && authBasementIds.contains("termAct:splitRight") && !authBasementIds.contains("termAct:histBack") && !authBasementIds.contains("savedCmd:cmd:0")
          && !ambigAuthIds.contains("ws:shared-name") && !ambigMetricsIds.contains("ws:shared-name") && ambigNmlIds.contains("ws:shared-name")
          && dirPuckMergedInAuth && !ambigNmlIds.contains("ws:dir-tree")
          && authIds.contains("host:@local") && authIds.contains("host:@devbox") && !authIds.contains("host:@gpu-box")
          && authIds.contains("proj:__all__") && authIds.contains("proj:pmetrics")
          && devboxWsFact == "2"
          && noMetricsAuthorMatch && noMetricsBranchMatch && noMetricsHistMatch)

    // Basement or Pipe on an out-of-scope active tab (curWs in Metrics, window narrowed to Auth): typing that workspace's
    // name ranks no curWs-bound action whose description names it, though the actions stay listed and match by title
    for floor in ["basement", "pipe"] {
        let floorModel = PaletteModel()
        floorModel.reset(items: buildFor(["pauth"], floor: floor), actionsMode: false)
        floorModel.query = "in shared-name"
        let byDesc = floorModel.ranked.map(\.id).filter { $0.hasPrefix("termAct:") }
        floorModel.query = "split right"
        let byTitle = floorModel.ranked.first?.id
        floorModel.query = "beside the pane"  // the rest of a description still matches
        let byRestOfDesc = floorModel.ranked.first?.id
        check("palette project scope: \(floor) out-of-scope curWs name does not match its tab actions",
              byDesc.isEmpty && byTitle == "termAct:splitRight" && byRestOfDesc == "termAct:splitRight")
    }
    let allBasementModel = PaletteModel()
    allBasementModel.reset(items: buildFor(nil, floor: "basement"), actionsMode: false)
    allBasementModel.query = "in shared-name"
    check("palette project scope: All projects still matches tab actions by their description",
          allBasementModel.ranked.contains { $0.id == "termAct:splitRight" })

    // Multiple projects ["pauth", "pmetrics"]: includes both (plus Metrics saved command since curWs is in pmetrics), excludes Auto & No Man's Land
    let pairIds = Set(buildFor(["pauth", "pmetrics"]).map(\.id))
    check("palette project scope: multi-project subset includes selected projects and excludes unselected & No Man's Land",
          pairIds.contains("ws:/w/auth/auth-fix") && pairIds.contains("ws:/w/metrics/shared-name")
          && pairIds.contains("tab:t-auth") && pairIds.contains("tab:t-metrics")
          && pairIds.contains("savedCmd:cmd:0") && pairIds.contains("host:@gpu-box")
          && !pairIds.contains("ws:/w/auto/main") && !pairIds.contains("ws:/w/loose/puck") && !pairIds.contains("tab:t-loose"))

    // No Man's Land [""]: includes only unassigned workspaces/tabs, excludes Auth, Metrics and Auto
    let nmlIds = Set(buildFor([""]).map(\.id))
    check("palette project scope: No Man's Land lists only unassigned workspaces and tabs",
          nmlIds.contains("ws:/w/loose/puck") && nmlIds.contains("ws:/w/loose/tree") && nmlIds.contains("tab:t-loose")
          && !nmlIds.contains("ws:/w/auth/auth-fix") && !nmlIds.contains("ws:/w/auth/remote-only")
          && !nmlIds.contains("ws:/w/metrics/shared-name") && !nmlIds.contains("ws:/w/auto/main")
          && !nmlIds.contains("tab:t-auth") && !nmlIds.contains("tab:t-metrics"))

    // 11. Issue #125: Transcript search parsing, item building, jump/resume targets, ranking, and project scoping.
    let rawTranscriptJSON: [String: Any] = [
        "query": "pkce verifier",
        "pending": 12,
        "hits": [
            [
                "harness": "claude",
                "session_id": "11111111-1111-4111-8111-111111111111",
                "cwd": "/w/auth/auth-fix",
                "workspace": "auth-fix",
                "exists": true,
                "title": "",
                "role": "assistant",
                "snippet": "Updated the PKCE verifier and OAuth callback handler.",
                "excerpt": "Updated the PKCE verifier and OAuth callback handler to validate state.",
                "ts_ms": 1797500000000.0,
                "match_count": 3,
                "score": 8.5,
                "bin": "/usr/local/bin/claude",
                "home": "~",
            ],
            [
                "harness": "codex",
                "session_id": "22222222-2222-4222-8222-222222222222",
                "cwd": "/w/metrics/shared-name",
                "workspace": "shared-name",
                "exists": true,
                "title": "Metrics tuning",
                "role": "user",
                "snippet": "Check PKCE verifier latency in metrics.",
                "excerpt": "Check PKCE verifier latency in metrics.",
                "ts_ms": 1797490000000.0,
                "match_count": 1,
                "score": 6.2,
            ],
            [
                "harness": "agy",
                "session_id": "33333333-3333-4333-8333-333333333333",
                "cwd": "/tmp/standalone-folder",
                "workspace": "standalone-folder",
                "exists": true,
                "title": "Ad-hoc debug",
                "role": "user",
                "snippet": "Standalone PKCE verifier scratchpad.",
                "excerpt": "Standalone PKCE verifier scratchpad.",
                "ts_ms": 1797480000000.0,
                "match_count": 1,
                "score": 5.0,
            ],
            [
                "harness": "opencode",
                "session_id": "ses-gone-444",
                "cwd": "/tmp/deleted-folder",
                "workspace": "deleted-folder",
                "exists": false,
                "title": "",
                "role": "assistant",
                "snippet": "Deleted workspace PKCE note.",
                "excerpt": "Deleted workspace PKCE note.",
                "ts_ms": 1797470000000.0,
                "match_count": 1,
                "score": 4.0,
            ],
        ],
    ]
    let parsedTr = PaletteBuilder.parseTranscriptHits(rawTranscriptJSON, host: "devbox")
    check("palette transcripts: parses hits and pending count from backend JSON",
          parsedTr.hits.count == 4 && parsedTr.pending == 12
          && parsedTr.hits[0].harness == "claude" && parsedTr.hits[0].matchCount == 3
          && parsedTr.hits[0].bin == "/usr/local/bin/claude" && parsedTr.hits[0].home == "~")

    let trAllItems = PaletteBuilder.buildTranscriptItems(
        hits: parsedTr.hits,
        pucks: multiPucks,
        treesObj: multiTrees,
        primaryHost: "devbox",
        localHostLabel: "Studio Mac",
        selectedProjects: nil,
        savedProjects: builtProjList,
        configuredProjects: cfgProjs
    )
    let knownTr = trAllItems.first { $0.id == "tr:devbox:claude:11111111-1111-4111-8111-111111111111" }
    let standaloneTr = trAllItems.first { $0.id == "tr:devbox:agy:33333333-3333-4333-8333-333333333333" }
    let deletedTr = trAllItems.first { $0.id == "tr:devbox:opencode:ses-gone-444" }
    let expectedResume = PaletteActionTarget.resumeSession(
        path: "/w/auth/auth-fix", harness: "claude", sessionId: "11111111-1111-4111-8111-111111111111",
        bin: "/usr/local/bin/claude", home: "~", host: "devbox"
    )
    check("palette transcripts: live workspace jumps on ↵ and resumes on ⌘↵; standalone resumes on ↵; removed copies ID",
          trAllItems.count == 4
          && knownTr?.target == .openWorkspace(path: "/w/auth/auth-fix", newSet: false, split: false)
          && knownTr?.cmdEnterTarget == expectedResume
          && knownTr?.optEnterTarget == .openWorkspace(path: "/w/auth/auth-fix", newSet: false, split: true)
          && knownTr?.icon == "claude"
          && standaloneTr?.target == .resumeSession(path: "/tmp/standalone-folder", harness: "agy", sessionId: "33333333-3333-4333-8333-333333333333", bin: nil, home: nil, host: "devbox")
          && deletedTr?.target == .copyText(text: "ses-gone-444", label: "session ID"))

    // Project scope filters out transcripts from unselected projects
    let trAuthOnly = PaletteBuilder.buildTranscriptItems(
        hits: parsedTr.hits,
        pucks: multiPucks,
        treesObj: multiTrees,
        primaryHost: "devbox",
        localHostLabel: "Studio Mac",
        selectedProjects: ["pauth"],
        savedProjects: builtProjList,
        configuredProjects: cfgProjs
    )
    check("palette transcripts: window project scope hides out-of-scope transcripts",
          trAuthOnly.map(\.id) == ["tr:devbox:claude:11111111-1111-4111-8111-111111111111"])

    // Model integration: Transcripts scope triggers search, disables DWIM, promotes top hit on query, and merges in All scope
    let trModel = PaletteModel()
    var searchCalls: [(String, PaletteScope)] = []
    var trExecuted: [PaletteActionTarget] = []
    trModel.onTranscriptSearch = { q, sc in searchCalls.append((q, sc)) }
    trModel.onExecute = { trExecuted.append($0) }
    trModel.reset(items: items, actionsMode: false)
    trModel.query = "pkce verifier"
    let triggeredAllSearch = searchCalls.last?.0 == "pkce verifier" && searchCalls.last?.1 == .all
    trModel.transcriptItems = trAllItems
    let promotedInAll = trModel.topHit?.item.id == knownTr?.id && trModel.ranked.count == 4
    trModel.executeSelected(cmd: true, opt: false)
    let cmdEnterResumed = trExecuted == [expectedResume]

    // When a local workspace matches, it stays Top Hit and transcripts appear below it in All scope
    trModel.query = "fix-login"
    trModel.transcriptItems = trAllItems
    let localWinsTopHit = trModel.topHit?.item.id == "ws:/w/acme/fix-login"
        && trModel.ranked.contains { $0.item.kind == .transcript }

    // Hits that land late must not swap the row somebody already moved to
    trModel.query = "fix"
    trModel.selectedIndex = trModel.ranked.count - 1
    let chosenRow = trModel.selectedItem?.item.id
    let rowsBefore = trModel.ranked.count
    trModel.transcriptItems = trAllItems
    let lateFirst = trModel.selectedItem?.item.id == chosenRow
    trModel.query = "pkce verifier"
    trModel.transcriptItems = Array(trAllItems.suffix(2))
    trModel.selectedIndex = 1
    let chosenHit = trModel.selectedItem?.item.id
    trModel.transcriptItems = trAllItems  // the second host's, ranked above
    check("palette transcripts: late hits keep the row you moved to",
          rowsBefore > 1 && chosenRow != nil && lateFirst && chosenHit != nil && trModel.selectedItem?.item.id == chosenHit)
    check("palette transcripts: a window's own projects search deeper, since other projects' hits are dropped",
          PaletteBuilder.transcriptCommand(query: "", scoped: true, on: "local").contains("transcript_search.py recent --limit 100 ")
          && PaletteBuilder.transcriptCommand(query: "x", scoped: false, on: "local").contains("transcript_search.py search --stdin --limit 25 "))

    // Transcripts scope isolates transcript hits and never falls back to DWIM; query change clears stale hits & resets selection
    searchCalls.removeAll()
    trModel.scope = .transcript
    trModel.transcriptItems = trAllItems
    trModel.selectedIndex = 2
    trModel.query = "fresh-query"
    let staleClearedOnQueryChange = trModel.transcriptItems.isEmpty && trModel.ranked.isEmpty && trModel.selectedIndex == 0
    trModel.query = ""
    let recentTriggered = searchCalls.contains { $0.0 == "" && $0.1 == .transcript }
    trModel.transcriptItems = []
    trModel.query = "nonexistent-transcript-phrase"
    let noDwimInTranscriptScope = !trModel.canRunDWIM && trModel.ranked.isEmpty
    check("palette transcripts: model triggers async search, clears stale hits/selection on change, merges in All, isolates in Transcripts, and disables DWIM",
          triggeredAllSearch && promotedInAll && cmdEnterResumed && localWinsTopHit
          && staleClearedOnQueryChange && recentTriggered && noDwimInTranscriptScope)

    trModel.transcriptFailed = ["devbox"]
    let saysWhere = trModel.transcriptFailure == "Couldn't search transcripts on devbox."
    trModel.query = "another-phrase"
    check("palette transcripts: a host that couldn't be searched is named until the next search", saysWhere && trModel.transcriptFailure.isEmpty)

    // Two repositories can each have a workspace of the same name: both are listed
    let twins = PaletteBuilder.buildItems(
        pucks: [["name": "main", "path": "/w/a/main", "repo": "acme/a", "branch": "main", "state": "working", "host": "devbox"]],
        treesObj: ["trees": [["name": "main", "path": "/w/a/main", "project": "acme/a", "branch": "main", "host": "devbox"],
                             ["name": "main", "path": "/w/b/main", "project": "acme/b", "branch": "main", "host": "devbox"]]],
        termSnap: nil, sshHosts: [], primaryHost: "devbox", localHostLabel: "this Mac", savedProjects: [], forwardedPorts: [], currentFloor: "center",
        settingsMac: [], settingsGl: []
    ).filter { $0.kind == .ws }
    check("palette lists both of two workspaces that share a name", Set(twins.compactMap(\.wsPath)) == ["/w/a/main", "/w/b/main"])

    // Dual-host path collision + production `_runHost` matching:
    // - Production pucks carry a machine display name in `"host"` (e.g. "MacBook-Pro.local") and routing host in `"_runHost"`
    //   (omitted in single-host mode, falling back to primaryHost); trees carry `"_runHost"` and no `"host"`.
    // - A local transcript hit at /w/auth/auth-fix must NOT attach devbox's puck/Center page or route to devbox,
    //   a single-host local puck with `"host": "MacBook-Pro.local"` MUST match a local hit,
    //   non-native (`nativeHost: false`) rows are skipped, and duplicate (host, harness, sessionId) hits deduplicate cleanly.
    let prodPucks: [[String: Any]] = [
        ["name": "dev-auth", "path": "/w/auth/auth-fix", "repo": "acme/auth", "host": "devbox-01", "_runHost": "devbox"],
        ["name": "mac-only", "path": "/w/mac/local-ws", "repo": "acme/mac", "host": "MacBook-Pro.local", "_runHost": "local"],
        ["name": "foreign-shadow", "path": "/w/mac/local-ws", "repo": "acme/other", "host": "devbox-01", "_runHost": "local", "nativeHost": false],
    ]
    let prodTrees: [String: Any] = [
        "trees": [
            ["name": "dev-auth", "path": "/w/auth/auth-fix", "project": "acme/auth", "_runHost": "devbox"],
            ["name": "mac-only", "path": "/w/mac/local-ws", "project": "acme/mac", "_runHost": "local"],
        ],
    ]
    let collisionHits: [PaletteTranscriptHit] = [
        PaletteTranscriptHit(
            harness: "claude", sessionId: "same-sid-1", cwd: "/w/auth/auth-fix", workspace: "auth-fix",
            exists: true, title: "", role: "user", snippet: "local copy", excerpt: "local copy",
            tsMs: 1797500000000.0, matchCount: 1, score: 5.0, bin: nil, home: nil, host: "local"
        ),
        PaletteTranscriptHit(
            harness: "claude", sessionId: "same-sid-1", cwd: "/w/other/subdir", workspace: "subdir",
            exists: true, title: "", role: "user", snippet: "dup sid different cwd", excerpt: "dup sid",
            tsMs: 1797499000000.0, matchCount: 1, score: 4.0, bin: nil, home: nil, host: "local"
        ),
        PaletteTranscriptHit(
            harness: "claude", sessionId: "mac-sid-2", cwd: "/w/mac/local-ws", workspace: "local-ws",
            exists: true, title: "", role: "assistant", snippet: "on mac", excerpt: "on mac",
            tsMs: 1797498000000.0, matchCount: 1, score: 3.0, bin: nil, home: nil, host: "local"
        ),
    ]
    let collisionItems = PaletteBuilder.buildTranscriptItems(
        hits: collisionHits,
        pucks: prodPucks,
        treesObj: prodTrees,
        primaryHost: "devbox",
        localHostLabel: "Studio Mac",
        selectedProjects: nil,
        savedProjects: builtProjList,
        configuredProjects: cfgProjs
    )
    let localAuthItem = collisionItems.first { $0.id == "tr:local:claude:same-sid-1" }
    let localMacItem = collisionItems.first { $0.id == "tr:local:claude:mac-sid-2" }
    let collisionTargetIsLocalResume: Bool = {
        guard let first = localAuthItem, case let .resumeSession(_, _, _, _, _, h) = first.target else { return false }
        return h == "local"
    }()
    // Single-host local Mac puck (no `_runHost`, machine name in `"host"`) still matches local transcript hit
    let singleHostPucks: [[String: Any]] = [
        ["name": "mac-solo", "path": "/w/mac/solo", "repo": "acme/mac", "host": "MacBook-Pro.local"],
    ]
    let singleHostItems = PaletteBuilder.buildTranscriptItems(
        hits: [PaletteTranscriptHit(
            harness: "claude", sessionId: "solo-1", cwd: "/w/mac/solo", workspace: "solo",
            exists: true, title: "", role: "user", snippet: "solo hit", excerpt: "solo hit",
            tsMs: 1797498000000.0, matchCount: 1, score: 3.0, bin: nil, home: nil, host: "local"
        )],
        pucks: singleHostPucks,
        treesObj: nil,
        primaryHost: "local",
        localHostLabel: "MacBook Pro"
    )
    check("palette transcripts: production _runHost matching isolates dual-host collisions, matches single-host machine names, skips non-native, and deduplicates sessionIds",
          collisionItems.count == 2
          && localAuthItem?.centerName == nil
          && collisionTargetIsLocalResume
          && localMacItem?.centerName == "mac-only"
          && localMacItem?.target == .openWorkspace(path: "/w/mac/local-ws", newSet: false, split: false)
          && singleHostItems.first?.centerName == "mac-solo"
          && singleHostItems.first?.target == .openWorkspace(path: "/w/mac/solo", newSet: false, split: false))

    // 12. Dual-host _runHost attribution across Hosts counts, tree-only workspaces, and tabs:
    // mergeTreesPayload tags trees with `_runHost` (dash_rpc/trees.py never emits `host`); merged pucks carry
    // `_runHost` alongside a machine display name in `host`. Command Palette must read `_runHost` -> `host` -> primaryHost.
    let dualMergedTrees = mergeTreesPayload(
        ["trees": [
            ["name": "srv-only", "path": "/w/srv/only", "project": "acme/srv", "branch": "main"],
            ["name": "srv-puck-tree", "path": "/w/srv/puck", "project": "acme/srv", "branch": "feat"],
        ]],
        ["trees": [
            ["name": "mac-only-a", "path": "/w/mac/only-a", "project": "acme/mac", "branch": "local-a"],
            ["name": "mac-only-b", "path": "/w/mac/only-b", "project": "acme/mac", "branch": "local-b"],
            ["name": "mac-puck-tree", "path": "/w/mac/puck", "project": "acme/mac", "branch": "mac-feat"],
        ]],
        primaryHost: "devbox",
        secondaryHost: "local"
    )
    let dualPucks: [[String: Any]] = [
        ["name": "mac-puck", "path": "/w/mac/puck", "repo": "acme/mac", "branch": "mac-feat", "state": "working",
         "host": "MacBook-Pro.local", "_runHost": "local"],
        ["name": "srv-puck", "path": "/w/srv/puck", "repo": "acme/srv", "branch": "feat", "state": "working",
         "host": "devbox-01", "_runHost": "devbox"],
        ["name": "legacy-explicit", "path": "/w/gpu/legacy", "repo": "acme/gpu", "branch": "exp", "state": "working",
         "host": "gpu-box", "nativeHost": false],
    ]
    let dualTermSnap: [String: Any] = [
        "curWs": "/w/mac/only-a",
        "tabs": [
            ["key": "dt-mac-tree", "name": "mac tree shell", "ws": "/w/mac/only-a", "wsName": "mac-only-a", "used": 400],
            ["key": "dt-mac-puck", "name": "mac puck shell", "ws": "/w/mac/puck", "wsName": "mac-puck", "used": 350],
            ["key": "dt-mac-home", "name": "mac home", "ws": "@local", "wsName": "Studio Mac", "used": 300],
            ["key": "dt-srv-tree", "name": "srv tree shell", "ws": "/w/srv/only", "wsName": "srv-only", "used": 250],
            ["key": "dt-srv-home", "name": "srv home", "ws": "", "wsName": "devbox", "used": 200],
        ],
    ]
    let dualItems = PaletteBuilder.buildItems(
        pucks: dualPucks,
        treesObj: dualMergedTrees,
        termSnap: dualTermSnap,
        sshHosts: ["devbox", "gpu-box"],
        primaryHost: "devbox",
        localHostLabel: "Studio Mac",
        savedProjects: [],
        forwardedPorts: [],
        currentFloor: "center",
        settingsMac: [],
        settingsGl: []
    )
    func factVal(_ id: String, _ label: String) -> String? {
        dualItems.first { $0.id == id }?.facts.first { $0.label == label }?.value
    }
    func fieldVal(_ id: String, _ label: String) -> String? {
        dualItems.first { $0.id == id }?.searchFields.first { $0.label == label }?.value
    }
    check("palette dual-host: Hosts counts local vs primary workspaces and open tabs via _runHost",
          factVal("host:@local", "Workspaces") == "3"
          && factVal("host:@devbox", "Workspaces") == "2"
          && factVal("host:@gpu-box", "Workspaces") == "0"
          && factVal("host:@local", "Tabs") == "3 open"
          && factVal("host:@devbox", "Tabs") == "2 open"
          && factVal("host:@gpu-box", "Tabs") == "0 open")
    check("palette dual-host: tree-only and puck workspaces attribute Host via _runHost with explicit host fallback",
          factVal("ws:/w/mac/only-a", "Host") == "Studio Mac"
          && fieldVal("ws:/w/mac/only-a", "Host") == "Studio Mac"
          && factVal("ws:/w/mac/puck", "Host") == "Studio Mac"
          && factVal("ws:/w/srv/only", "Host") == "devbox"
          && factVal("ws:/w/srv/puck", "Host") == "devbox"
          && factVal("ws:/w/gpu/legacy", "Host") == "gpu-box")
    check("palette dual-host: tabs in local tree-only and puck workspaces attribute Host via _runHost",
          factVal("tab:dt-mac-tree", "Host") == "Studio Mac"
          && factVal("tab:dt-mac-puck", "Host") == "Studio Mac"
          && factVal("tab:dt-mac-home", "Host") == "Studio Mac"
          && factVal("tab:dt-srv-tree", "Host") == "devbox"
          && factVal("tab:dt-srv-home", "Host") == "devbox")

    // 13. Single-host Mac & unmerged remote server (no `_runHost`, raw machine hostname in puck `host`):
    // Open tabs in puck-backed workspaces must stay counted under the primary host rather than disappearing,
    // including when a single-host Mac's OS hostname also appears in ~/.ssh/config (`sshHosts`).
    let soloMacItems = PaletteBuilder.buildItems(
        pucks: [
            ["name": "mac-solo", "path": "/w/mac/solo", "repo": "acme/mac", "branch": "main", "state": "working",
             "host": "MacBook-Pro.local"],
            ["name": "mini-solo", "path": "/w/mac/mini-ws", "repo": "acme/mac", "branch": "dev", "state": "working",
             "host": "mini"],
        ],
        treesObj: ["trees": [
            ["name": "mac-solo", "path": "/w/mac/solo", "project": "acme/mac", "branch": "main"],
            ["name": "mini-solo", "path": "/w/mac/mini-ws", "project": "acme/mac", "branch": "dev"],
        ]],
        termSnap: ["tabs": [
            ["key": "sm-1", "name": "solo shell", "ws": "/w/mac/solo", "wsName": "mac-solo", "used": 300],
            ["key": "sm-2", "name": "mini shell", "ws": "/w/mac/mini-ws", "wsName": "mini-solo", "used": 250],
            ["key": "sm-home-empty", "name": "home", "ws": "", "wsName": "Studio Mac", "used": 200],
            ["key": "sm-home-tag", "name": "local tag", "ws": "@local", "wsName": "Studio Mac", "used": 150],
        ]],
        sshHosts: ["devbox", "mini"],
        primaryHost: "local",
        localHostLabel: "Studio Mac",
        savedProjects: [],
        forwardedPorts: [],
        currentFloor: "center",
        settingsMac: [],
        settingsGl: []
    )
    func factIn(_ items: [PaletteItem], _ id: String, _ label: String) -> String? {
        items.first { $0.id == id }?.facts.first { $0.label == label }?.value
    }
    check("palette single-host Mac: raw machine hostnames in puck host keep tabs counted on @local and display localHostLabel",
          factIn(soloMacItems, "host:@local", "Workspaces") == "2"
          && factIn(soloMacItems, "host:@local", "Tabs") == "4 open"
          && factIn(soloMacItems, "host:@mini", "Workspaces") == "0"
          && factIn(soloMacItems, "host:@mini", "Tabs") == "0 open"
          && factIn(soloMacItems, "ws:/w/mac/solo", "Host") == "Studio Mac"
          && factIn(soloMacItems, "ws:/w/mac/mini-ws", "Host") == "Studio Mac"
          && factIn(soloMacItems, "tab:sm-1", "Host") == "Studio Mac"
          && factIn(soloMacItems, "tab:sm-2", "Host") == "Studio Mac")

    let unmergedSrvItems = PaletteBuilder.buildItems(
        pucks: [
            ["name": "srv-solo", "path": "/w/srv/solo", "repo": "acme/srv", "branch": "main", "state": "working",
             "host": "devbox-01"],
        ],
        treesObj: ["trees": [
            ["name": "srv-solo", "path": "/w/srv/solo", "project": "acme/srv", "branch": "main"],
        ]],
        termSnap: ["tabs": [
            ["key": "ss-1", "name": "srv shell", "ws": "/w/srv/solo", "wsName": "srv-solo", "used": 300],
        ]],
        sshHosts: ["devbox", "devbox-01"],
        primaryHost: "devbox",
        localHostLabel: "Studio Mac",
        savedProjects: [],
        forwardedPorts: [],
        currentFloor: "center",
        settingsMac: [],
        settingsGl: []
    )
    check("palette unmerged server: OS hostname different from SSH alias stays counted on primary host even when it matches another sshHost",
          factIn(unmergedSrvItems, "host:@devbox", "Workspaces") == "1"
          && factIn(unmergedSrvItems, "host:@devbox", "Tabs") == "1 open"
          && factIn(unmergedSrvItems, "host:@devbox-01", "Workspaces") == "0"
          && factIn(unmergedSrvItems, "host:@devbox-01", "Tabs") == "0 open"
          && factIn(unmergedSrvItems, "ws:/w/srv/solo", "Host") == "devbox"
          && factIn(unmergedSrvItems, "tab:ss-1", "Host") == "devbox")

    // 14. Non-native (`nativeHost: false`) rows via real mergeSnapshots + mergeTreesPayload:
    // `_runHost` on a non-native row identifies the reporter, never the checkout's host.
    let nnSnap = mergeSnapshots(
        ["pucks": [
            ["name": "mac-via-srv", "path": "/w/mac/from-tree", "repo": "acme/mac", "branch": "feat", "state": "working",
             "host": "MacBook-Pro.local", "nativeHost": false],
            ["name": "foreign-gpu", "path": "/w/gpu/exp", "repo": "acme/gpu", "branch": "exp", "state": "working",
             "host": "gpu-box", "nativeHost": false],
        ], "trees": []],
        ["pucks": [], "trees": []],
        primaryHost: "devbox",
        secondaryHost: "local"
    )
    let nnTrees = mergeTreesPayload(
        ["trees": [
            ["name": "foreign-gpu", "path": "/w/gpu/exp", "project": "acme/gpu", "branch": "exp", "nativeHost": false],
            ["name": "hostless-foreign", "path": "/w/other/mystery", "project": "acme/other", "branch": "x", "nativeHost": false],
        ]],
        ["trees": [
            ["name": "mac-via-srv", "path": "/w/mac/from-tree", "project": "acme/mac", "branch": "feat"],
        ]],
        primaryHost: "devbox",
        secondaryHost: "local"
    )
    let nnItems = PaletteBuilder.buildItems(
        pucks: (nnSnap?["pucks"] as? [[String: Any]]) ?? [],
        treesObj: nnTrees,
        termSnap: ["tabs": [
            ["key": "nn-mac", "name": "mac tab", "ws": "/w/mac/from-tree", "wsName": "mac-via-srv", "used": 300],
            ["key": "nn-gpu", "name": "gpu tab", "ws": "/w/gpu/exp", "wsName": "foreign-gpu", "used": 250],
            ["key": "nn-mystery", "name": "mystery tab", "ws": "/w/other/mystery", "wsName": "hostless-foreign", "used": 200],
        ]],
        sshHosts: ["devbox", "gpu-box"],
        primaryHost: "devbox",
        localHostLabel: "Studio Mac",
        savedProjects: [],
        forwardedPorts: [],
        currentFloor: "center",
        settingsMac: [],
        settingsGl: []
    )
    check("palette non-native rows: ignore reporter _runHost in favor of native counterpart or explicit foreign host, and skip hostless non-native counts",
          nnItems.contains { $0.id == "ws:/w/other/mystery" }
          && nnItems.contains { $0.id == "tab:nn-mystery" }
          && factIn(nnItems, "ws:/w/mac/from-tree", "Host") == "Studio Mac"
          && factIn(nnItems, "tab:nn-mac", "Host") == "Studio Mac"
          && factIn(nnItems, "ws:/w/gpu/exp", "Host") == "gpu-box"
          && factIn(nnItems, "tab:nn-gpu", "Host") == "gpu-box"
          && factIn(nnItems, "ws:/w/other/mystery", "Host") == nil
          && factIn(nnItems, "tab:nn-mystery", "Host") == nil
          && factIn(nnItems, "host:@local", "Workspaces") == "1"
          && factIn(nnItems, "host:@local", "Tabs") == "1 open"
          && factIn(nnItems, "host:@gpu-box", "Workspaces") == "1"
          && factIn(nnItems, "host:@gpu-box", "Tabs") == "1 open"
          && factIn(nnItems, "host:@devbox", "Workspaces") == "0"
          && factIn(nnItems, "host:@devbox", "Tabs") == "0 open")

    // 15. Native precedence edge cases:
    // - Conflicting native `_runHost`: live native tree beats stale native puck (matches App.swift:rebuildWorkspaceHostIndex).
    // - Unmerged native counterpart (no `_runHost`) paired with a non-native row (either orientation): native `primaryHost` wins.
    let precItems = PaletteBuilder.buildItems(
        pucks: [
            ["name": "moved-ws", "path": "/w/shared/moved", "repo": "acme/x", "branch": "feat", "state": "working",
             "host": "devbox-01", "_runHost": "devbox"],
            ["name": "unmerged-tree-ws", "path": "/w/srv/unmerged-tree", "repo": "acme/srv", "branch": "a", "state": "working",
             "host": "devbox-01", "_runHost": "local", "nativeHost": false],
            ["name": "unmerged-puck-ws", "path": "/w/srv/unmerged-puck", "repo": "acme/srv", "branch": "b", "state": "working",
             "host": "devbox-01"],
        ],
        treesObj: ["trees": [
            ["name": "moved-ws", "path": "/w/shared/moved", "project": "acme/x", "branch": "feat", "_runHost": "local"],
            ["name": "unmerged-tree-ws", "path": "/w/srv/unmerged-tree", "project": "acme/srv", "branch": "a"],
            ["name": "unmerged-puck-ws", "path": "/w/srv/unmerged-puck", "project": "acme/srv", "branch": "b",
             "host": "gpu-box", "_runHost": "local", "nativeHost": false],
        ]],
        termSnap: ["tabs": [
            ["key": "pr-moved", "name": "moved tab", "ws": "/w/shared/moved", "wsName": "moved-ws", "used": 300],
            ["key": "pr-utree", "name": "utree tab", "ws": "/w/srv/unmerged-tree", "wsName": "unmerged-tree-ws", "used": 250],
            ["key": "pr-upuck", "name": "upuck tab", "ws": "/w/srv/unmerged-puck", "wsName": "unmerged-puck-ws", "used": 200],
        ]],
        sshHosts: ["devbox", "devbox-01", "gpu-box"],
        primaryHost: "devbox",
        localHostLabel: "Studio Mac",
        savedProjects: [],
        forwardedPorts: [],
        currentFloor: "center",
        settingsMac: [],
        settingsGl: []
    )
    check("palette native precedence: live native tree beats stale native puck, and unmerged native rows beat non-native counterparts in both orientations",
          factIn(precItems, "ws:/w/shared/moved", "Host") == "Studio Mac"
          && factIn(precItems, "tab:pr-moved", "Host") == "Studio Mac"
          && factIn(precItems, "ws:/w/srv/unmerged-tree", "Host") == "devbox"
          && factIn(precItems, "tab:pr-utree", "Host") == "devbox"
          && factIn(precItems, "ws:/w/srv/unmerged-puck", "Host") == "devbox"
          && factIn(precItems, "tab:pr-upuck", "Host") == "devbox"
          && factIn(precItems, "host:@local", "Workspaces") == "1"
          && factIn(precItems, "host:@local", "Tabs") == "1 open"
          && factIn(precItems, "host:@devbox", "Workspaces") == "2"
          && factIn(precItems, "host:@devbox", "Tabs") == "2 open"
          && factIn(precItems, "host:@devbox-01", "Workspaces") == "0"
          && factIn(precItems, "host:@devbox-01", "Tabs") == "0 open"
          && factIn(precItems, "host:@gpu-box", "Workspaces") == "0"
          && factIn(precItems, "host:@gpu-box", "Tabs") == "0 open")
}
