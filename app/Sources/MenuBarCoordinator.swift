import AppKit
import Foundation
import SwiftUI

/// Owns the macOS status-bar item (`NSStatusItem`), the transient Glance popover (`MenuBarPopover.swift`),
/// right-click compact menu, and periodic menubar badge/icon updates.
final class MenuBarCoordinator: NSObject, NSPopoverDelegate {
    weak var app: App?
    var item: NSStatusItem?
    let glance = Glance()
    private var untold = Set<String>()  // host|id cancelled here, pruned once a snapshot drops it
    private var untelling = Set<String>()  // host|id with a Cancel RPC in flight
    var glancePop: NSPopover?
    var glanceClosedOnIconAt = Date.distantPast
    var starKey = ""
    var lastGlanceScopes = [ProjectScope]()
    var lastDeskSig = ""

    /// Installs the menu bar status item (skipped under `--uitest`).
    func install() {
        guard !uitest else { return }
        let s = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        s.button?.imagePosition = .imageLeading
        s.button?.font = .monospacedDigitSystemFont(ofSize: NSFont.systemFontSize, weight: .regular)
        s.button?.target = self
        s.button?.action = #selector(click)
        s.button?.sendAction(on: [.leftMouseUp, .rightMouseUp])
        if let devName { s.button?.toolTip = "Dev copy of the \(devName) workspace" }
        item = s
    }

    /// Syncs the Glance popover appearance when the app appearance changes.
    func updateAppearance(_ appearance: NSAppearance?) {
        if let p = glancePop, p.isShown, p.appearance?.name != appearance?.name {
            p.appearance = appearance
        }
    }

    /// Updates the menu bar icon, length, and title only on change (any update pins a full-screen window's title bar).
    func updateStatusItem(chiefRunning: Bool, runStart: Date?, markState: MenuBarMarkState, badgeCount: Int) {
        let dock = badgeCount > 0 ? "\(badgeCount)" : nil  // the Dock says the same count
        if NSApp.dockTile.badgeLabel != dock { NSApp.dockTile.badgeLabel = dock }
        guard let b = item?.button else { return }
        let title = menuBarTitle(devName: devName, chiefElapsed: runStart.map { fmt(Date().timeIntervalSince($0)) }, bannerWaiting: badgeCount)
        let key = menuBarStatusKey(markState: markState, chiefRunning: chiefRunning, badgeCount: badgeCount)
        if key != starKey {
            starKey = key
            b.image = GreenlightMark.menuBarImage(working: markState.isWorking, needs: markState.needsYou, lost: markState == .lost)  // monochrome template always (§8.4, #650)
            item?.length = chiefRunning && devName == nil && badgeCount == 0 ? 64 : NSStatusItem.variableLength  // fixed while the timer ticks alone, or menubar icons jitter each second
        }
        if b.title != title { b.title = title }
        let line = glance.lost.isEmpty ? glance.desk.line : "I lost \(glanceNames(glance.lost.map(\.name)))"
        let tip = devName.map { "Dev copy of the \($0) workspace · \(line)" } ?? line
        if b.toolTip != tip { b.toolTip = tip }
    }

    /// Refreshes the Glance model from the latest pucks, usage, and open-window project scopes.
    func syncGlance(pucks rows: [[String: Any]]? = nil, usage: [[String: Any]]?? = nil, refreshPucks: Bool = true) {
        guard let app else { return }
        let scopes = app.openWindowScopes().map(\.scope)
        let scopesChanged = lastGlanceScopes != scopes
        let scoped = (refreshPucks || scopesChanged) ? appScopedPucks(rows ?? app.greenlight.pucks, scopes: scopes, trees: app.currentTrees) : nil
        lastGlanceScopes = scopes
        let asked = app.appScopedAskedWorkspaces
        glance.update(pucks: scoped, usage: usage, asked: asked)
        let desk = app.greenlight.currentDeskStatus(workingCount: glance.counts.working)
        if desk != glance.desk { glance.desk = desk }
        let links = app.greenlight.hostLinkState()
        if links.lost != glance.lost { glance.lost = links.lost }
        if links.connecting != glance.connecting { glance.connecting = links.connecting }
        if let rawAsked = app.dashStream.dashSnapObj?["asked"] as? [[String: Any]] {
            let rawTells = rawAsked.compactMap { AskedTell($0, host: host) }
            untold.formIntersection(Set(rawTells.map(askKey)))
            let tells = rawTells.filter { !untold.contains(askKey($0)) }
            if tells != glance.asked { glance.asked = tells }
            if tells.count <= 4 && glance.showAllAsked { glance.showAllAsked = false }
            if !glance.uncancelled.isEmpty {
                let liveIDs = Set(tells.map(\.id))
                let pruned = glance.uncancelled.filter { liveIDs.contains($0.key) }
                if pruned != glance.uncancelled { glance.uncancelled = pruned }
            }
        } else if app.dashStream.dashSnapObj != nil {
            untold.removeAll()
            if !glance.asked.isEmpty { glance.asked = [] }
            if glance.showAllAsked { glance.showAllAsked = false }
            if !glance.uncancelled.isEmpty { glance.uncancelled = [:] }
        }
        glance.heard = glanceHeard(hosts: Core.outboxHosts, primaryHost: host, serverFrameAt: app.dashStream.serverFrameAt, localFrameAt: app.dashStream.localFrameAt)
    }

    /// Re-syncs Glance if the set of open-window project scopes or desk status changed since the last sync.
    func syncGlanceIfScopesChanged() {
        guard let app else { return }
        let scopes = app.openWindowScopes().map(\.scope)
        let openApprovals = app.greenlight.pendingApprovalCount()
        let links = app.greenlight.hostLinkState()
        let deskSig = "\(app.greenlight.deskStateSig()):\(app.greenlight.questionsRev):\(app.greenlight.pucksRev):\(app.greenlight.approvalsRev):\(openApprovals):\(glance.counts.working):\(links.lost.map { "\($0.key)\($0.working)" }):\(links.connecting.map(\.key))"
        if lastGlanceScopes != scopes || lastDeskSig != deskSig {
            lastDeskSig = deskSig
            syncGlance(refreshPucks: lastGlanceScopes != scopes)
        }
    }

    /// The menu bar icon: the glance, the window or the compact menu, as Settings › General › Menu bar click says (menuClickTarget).
    @objc func click() {
        guard let app else { return }
        let e = NSApp.currentEvent, right = e?.type == .rightMouseUp || e?.modifierFlags.contains(.control) == true
        switch menuClickTarget(right: right, pref: app.greenlight.menuClick) {
        case .glance: toggleGlance()
        case .window: closeGlance(); app.toggle()
        case .menu: closeGlance(); compactMenu()
        }
    }

    /// The right-click menu: Voice's engine and shortcut, and Quit.
    func compactMenu() {
        guard let app else { return }
        let menu = NSMenu()
        let voice = NSMenu()
        for (i, (id, title)) in engines.enumerated() {
            let e = voice.addItem(withTitle: title, action: #selector(App.pickEngine(_:)), keyEquivalent: "")
            e.target = app
            e.tag = i
            e.state = app.greenlight.engine == id ? .on : .off
        }
        voice.addItem(.separator())
        voice.addItem(withTitle: "Shortcut: \(app.greenlight.shortcut)  —  Change…", action: #selector(App.setShortcut), keyEquivalent: "").target = app
        voice.addItem(withTitle: "Choose Whisper model…", action: #selector(App.pickModel), keyEquivalent: "").target = app
        voice.addItem(withTitle: "Set OpenAI key…", action: #selector(App.setKey), keyEquivalent: "").target = app
        menu.addItem(withTitle: "Voice", action: nil, keyEquivalent: "").submenu = voice
        menu.addItem(.separator())
        menu.addItem(withTitle: "Quit Greenlight", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        item?.menu = menu
        item?.button?.performClick(nil)
        item?.menu = nil
    }

    /// The glance (MenuBarPopover.swift): a transient popover under the icon; a click outside, Esc or the icon again closes it.
    func toggleGlance() {
        if let p = glancePop, p.isShown { p.performClose(nil); return }
        if shouldSuppressGlanceReopen(closedOnIconAt: glanceClosedOnIconAt) { glanceClosedOnIconAt = .distantPast; return }
        showGlance()
    }

    /// Opens the glance on one question (its notification was clicked). False without a menu bar icon to hang it from.
    func openGlance(on qid: UUID) -> Bool {
        glance.picked = qid
        if let p = glancePop, p.isShown { NSApp.activate(ignoringOtherApps: true); return true }
        if let app, UITestServer.clickOpensGlance { UITestServer.openGlance(app); return true }  // --uitest has no icon
        guard item?.button?.window?.screen != nil else { glance.picked = nil; return false }
        showGlance()
        return true
    }

    private func askKey(_ a: AskedTell) -> String { "\(hostNorm(a.host))|\(a.id)" }

    /// Cancel on something you asked about: its machine forgets it, and it stays listed until that machine says so.
    private func untell(_ a: AskedTell) {
        let key = askKey(a)
        guard !untelling.contains(key) else { return }
        untelling.insert(key)
        glance.uncancelled[a.id] = nil
        guard let d = try? JSONSerialization.data(withJSONObject: ["cancel": a.id]) else { untelling.remove(key); return }
        defaultExecutor.run("\(pyCmd(on: a.host))/dash.py tree tell /cancel", on: a.host, stdin: String(decoding: d, as: UTF8.self), onFinish: { [weak self] r in
            guard let self else { return }
            untelling.remove(key)
            let o = r.jsonObject()
            if o?["ok"] as? Bool == true {
                untold.insert(key)
                syncGlance(refreshPucks: false)
                app?.wantTrees(.action, only: treesSide(of: a.host))
            } else {
                glance.uncancelled[a.id] = o?["error"] as? String ?? "\(isLocalHost(a.host) ? app?.greenlight.localShown ?? a.host : a.host) didn’t answer"
            }
        })
    }

    private func showGlance() {
        guard let app, let b = item?.button else { return }
        syncGlance()
        app.emitCheckIn(app.checkIn.begin(via: "glance", state: glance.desk.state))
        let p = NSPopover()
        p.behavior = .transient  // closes on a click outside and on Esc
        p.animates = app.greenlight.rideTime > 0  // Animations off: it appears and goes at once
        p.appearance = appAppearance
        p.delegate = self
        let host = NSHostingController(rootView: GlanceView(c: app.greenlight, v: app.greenlight.voice, g: glance) { [weak self] a in self?.glanceDid(a) })
        host.sizingOptions = [.preferredContentSize]
        p.contentViewController = host
        glancePop = p
        NSApp.activate(ignoringOtherApps: true)  // the popover takes the keys (Esc, ⌘Q) only while Greenlight is active
        p.show(relativeTo: b.bounds, of: b, preferredEdge: .minY)
        p.contentViewController?.view.window?.makeKey()
    }

    func closeGlance() {
        glanceClosedOnIconAt = .distantPast
        if let p = glancePop, p.isShown { p.performClose(nil) }
    }

    func popoverWillClose(_ n: Notification) {
        guard (n.object as? NSPopover) === glancePop else { return }
        if let e = NSApp.currentEvent, (e.type == .leftMouseDown || e.type == .rightMouseDown),
           let b = item?.button, e.window === b.window {
            glanceClosedOnIconAt = Date()
        }
    }

    func popoverDidClose(_ n: Notification) {
        if (n.object as? NSPopover) === glancePop {
            glancePop = nil
            glance.picked = nil
            app?.emitCheckIn(app?.checkIn.end(via: "glance"))
        }
    }

    /// Sends an answer picked in the glance or on the question's notification, through the Chief of the window its workspace is open in.
    func answer(_ qid: UUID, _ option: String) {
        guard let app, let q = app.greenlight.waiting.first(where: { $0.id == qid }) else { return }
        let targetCore: Core? = {
            guard q.ping else { return nil }
            if case let .l1(id) = selectBannerTarget(ws: q.targetWorkspaces, pingHost: app.greenlight.askedOn(q), openWindows: app.openWindowScopes(),
                                                     keyTarget: app.keyBannerTarget(), pucks: app.greenlight.pucks, trees: app.currentTrees) {
                return app.centers[id]?.core
            }
            return nil
        }()
        app.greenlight.answer(q, option, replyTo: targetCore)
        syncGlance()
    }

    /// One tap in the glance: it closes, then this happens (Quiet, inline answers and Try again keep it open).
    func glanceDid(_ a: GlanceAction) {
        guard let app else { return }
        app.noteCheckInAction()
        if !a.keepsGlanceOpen { closeGlance() }
        switch a {
        case .quiet: app.greenlight.quiet.toggle(); syncGlance(refreshPucks: false)
        case .answer(let qid, let option):
            if let q = app.greenlight.waiting.first(where: { $0.id == qid }) { app.greenlight.recordPingOpen(q, via: "glance") }
            answer(qid, option)
        case .untell(let a): untell(a)
        case .retry: app.greenlight.retryLostHosts(); syncGlance(refreshPucks: false)
        case .filter(let k):
            app.greenlight.inboxOpen = false; app.greenlight.settingsOpen = false
            app.show(); app.web(showing: "hex").dashboardJS.glance(k)
        case .round:
            app.greenlight.inboxOpen = false; app.greenlight.settingsOpen = false
            app.show()
            if let pr = app.greenlight.pendingRound {
                let settled = app.greenlight.roundBannerSettled(slot: pr.slot, settled: pr.settled)
                app.web(showing: "hex").dashboardJS.round(["slot": pr.slot, "settled": settled])
            } else {
                app.web(showing: "hex").dashboardJS.queue(true)
            }
        case .center: app.pageFloor("greenlight", of: app.primaryCenter); app.goUp()  // as the other ways up: Center rings the tab's workspace; mid-ride it queues
        case .basement: app.followDown(); app.basement()
        case .voice:  // the glance's switch is the main chat's voice (a start there stops another window's: Voice.start)
            let v = app.greenlight.voice
            if !v.on && !v.starting { app.setChat(hidden: false); NSApp.activate(ignoringOtherApps: true) }
            v.toggle()
        case .inbox(let qid):
            app.greenlight.settingsOpen = false
            if let qid, app.greenlight.waiting.contains(where: { $0.id == qid }) {
                if !app.greenlight.scopedWaiting.contains(where: { $0.id == qid }) { app.greenlight.inboxShowAll = true }
                app.greenlight.inboxPick = qid
            } else {
                let ownIDs = Set(app.greenlight.scopedWaiting.map(\.id))
                if app.greenlight.appScopedWaiting.contains(where: { !ownIDs.contains($0.id) }) { app.greenlight.inboxShowAll = true }
            }
            app.greenlight.inboxOpen = true
            app.show()
        case .open(let name):
            if case let .l1(id) = selectBannerTarget(ws: [name], pingHost: nil, openWindows: app.openWindowScopes(), keyTarget: app.keyBannerTarget(), pucks: app.greenlight.pucks, trees: app.currentTrees),
               let l = app.centers[id], !l.isPrimary {
                if l.down { app.l1Up(l) } else { app.presentWindow(l.window) }
                l.core.openPage(name)
            } else {
                app.greenlight.openPage(name)
            }
        case .quit: NSApp.terminate(nil)
        }
    }
}
