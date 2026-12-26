import AppKit
import Foundation
import WebKit

// Only status may supersede another preview read. Navigation must leave mutations alone.
func cancelableTreeRead(_ op: String, previewAction: String?) -> Bool {
    op == "info" || op == "diff" || (op == "preview" && previewAction == "status")
}

extension App {
    /// Builds and dispatches the single `term.bootstrap(boot)` payload for a terminal window.
    /// Always includes live window metadata (`main`, `only`, `look`, `accent`, `font`, `localname`, `editor`, `hosts`)
    /// so cold loads, claimed standby WebViews, and subsequent reloads (WebContent crash recovery or dev reload) share one path.
    func bootTerm(wid: Int, web: WKWebView, only: [String]?) {
        termLoaded = true
        termFeedBatcher.clear(web: web)
        let look = termLook()
        let opens = pendingFloor.removeValue(forKey: wid) ?? (wid != 0 || !opensBasement ? "pipe" : "basement")
        var boot: [String: Any] = [
            "main": (wid == 0),
            "only": livePick(only, known: nil) ?? NSNull(),
            "look": look,
            "localname": greenlight.localShown,
            "editor": editorApp()?.name ?? "",
            "hosts": sshHosts(),
            "accent": accentSet.id,
            "theme": themeSet.id,
            "themeVars": customColorCSS(dark: isDark),
            "font": look["font"] ?? codeFont,
            "asked": askedWorkspaces.sorted(),
            "slide": greenlight.sidebarSlide,
            "opens": opens,  // New windows: the Pipe; an L1's Basement: as l1Down asked
        ]
        // the floor and the trees before the layout (issue 196): the sidebar is out before the first frame, and a one-project window
        // has its host and folder at restore, so its first shell doesn't wait on dash.py trees
        let projs = savedProjects
        if !projs.isEmpty { boot["projects"] = projs }
        // every ready marks its window loaded, a payload or not (none held then: holding needs a published one)
        let held = paneReplay.takeHeld(for: wid, open: Set(termWins.keys))
        if var obj = paneReplay.replay(lastTreesObj) {
            if !held.isEmpty { obj["pane_events"] = held }
            boot["workspaces"] = obj
        }
        // a Basement button's worktree before the layout: restore opens it (pendingWs) in place of a first shell
        if wid == 0 {
            wantFloor = nil
            if let p = wantWs { wantWs = nil; boot["ws"] = ["path": p, "resume": wantResume]; wantResume = [:] }
        }
        if let launch = pendingTermLaunch.removeValue(forKey: wid) {
            boot["launch"] = ["path": launch.path, "resume": launch.resume]
        }
        if let st = termStateOnDisk(wid) { boot["restore"] = st }
        web.terminalJS.bootstrap(boot)
        flushPalette(web)  // palette actions it missed
        // a page's first load: a fetch publishes every host's pane states to it (a live stream's unchanged frames don't, and the
        // boot's replay drops states over 5 s old)
        if lastTreesObj == nil || Date().timeIntervalSince(treesFreshAt) > 5 { pushTrees() }
    }

    func termMessage(_ b: [String: Any], from web: WKWebView?) {
        Diag.enter("term:" + (b["cmd"] as? String ?? "none")); defer { Diag.leave() }  // a hang's op: the token filter drops a bad cmd
        guard let wid = termId(web) else { return }  // a closed window's page, still flushing
        if let c = b["cmd"] as? String, b["boot"] == nil, !TerminalCommand.silentCommands.contains(c) {
            Diag.event("action", ["cmd": c, "page": "terminal"])  // the command, never its payload; keystrokes and resizes aren't actions
        }
        guard let command = TerminalCommand.decode(b) else { return }

        switch command {
        case .ready:
            for k in Set(Array(ptys.keys) + termBridge.paneIds(prefix: "\(wid):")) where k.hasPrefix("\(wid):") { stopPty(k); ptySession[k] = nil }  // a (re)loaded page starts with no tabs: detach, restore reattaches
            // A reattach draws tmux's current screen; the wheel and ⌘F reach the rest in tmux's history.
            // ponytail: sessions a crash orphaned before a save stay on the socket; reap ones not in the saved layout here if they pile up
            if let web {
                bootTerm(wid: wid, web: web, only: termOnly(wid))
            } else {
                termLoaded = true
            }

        case .painted:
            discardPreopen(wid: wid)  // any unclaimed cold pre-open for this window detaches cleanly once restored layout paints
            dashStream.syncWebVisibility()
        case .open(let tid, let session, let ws, let cols, let rows, let run, let from, let checkFresh):
            if !run.isEmpty { greenlight.active() }  // as a typed command ("in") counts
            openPane(wid: wid, tid: tid, session: session, ws: ws, cols: cols, rows: rows, run: run,
                     from: from, web: web, checkFresh: checkFresh)  // inheritCd and term_bridge.py check the name

        case .focusWs(let ws, let session):
            if !ws.isEmpty { greenlight.retractPaneBanners(ws: ws) }
            if let w = web?.window, w.isKeyWindow { noteFocus(w) }  // another tab or pane in the window you're in: Chief hears which
            if runsScripts(ws), let at = paneTarget(ws) { termBridge.warm(host: at.host, cwd: at.cwd, from: session ?? "") }

        case .in(let tid, let text, let reply):
            let id = "\(wid):\(tid)"
            if reply {
                if !termBridge.write(id: id, text: text) { ptys[id]?.write(text) }
                return  // protocol replies are neither user activity nor replayable input
            }
            let limit = termBridge.inputLimit(id: id)
            guard text.utf8.count <= limit else {
                return toastTerm(web, "Input exceeds the \(limit / 1024) KiB terminal limit. Paste in smaller parts.")
            }
            if var q = ptyPendingIn[id] {
                let used = q.reduce(0) { $0 + $1.utf8.count }
                guard used + text.utf8.count <= 2 * limit else {
                    return toastTerm(web, "Terminal still starting. Input was not sent. Try again at the prompt.")
                }
                q.append(text); ptyPendingIn[id] = q
            }
            if !termBridge.write(id: id, text: text) { ptys[id]?.write(text) }
            greenlight.active()
            if typedKeys(text) {
                greenlight.retractPaneBanners(wid: wid, pane: tid)
                if let cwd = ptyWs[id] { allCenters.forEach { $0.core.typed(in: cwd) } }  // answering an agent Chief pointed at
            }

        case .size(let tid, let cols, let rows):
            let id = "\(wid):\(tid)"
            ptySize[id] = (cols, rows)
            if !termBridge.resize(id: id, cols: cols, rows: rows) { ptys[id]?.resize(cols: cols, rows: rows) }
        case .close(let tid, let session, let ws, let raw):  // you closed it: the session goes too, but an agent's own (keep) only detaches, as quitting the app does
            let id = "\(wid):\(tid)"
            greenlight.retractPaneBanners(wid: wid, pane: tid)
            if let web { termFeedBatcher.clear(web: web, tid: tid) }
            let kill = App.closeEnds(raw, session: session) { self.heldElsewhere($0, except: { $0 == id }) }
            let wasBridged = termBridge.hasPane(id)
            stopPty(id, killSession: kill); ptySession[id] = nil
            if !wasBridged, kill, let session, let at = paneTarget(ws),
               !termBridge.killSession(host: at.host, session: session) {
                ssh("\(App.tmux) kill-session -t \(shellQuote("=" + session)) 2>/dev/null", on: at.host)
            }

        case .hide:  // its last tab closed: as its close button (upstairs it's out of sight already); a second Center's Basement goes up to it
            if wid == 0 { if !upstairs, !closeShare(termWindow) { hideLevel(termWindow) } } else if let l = basementOwner(wid) { l1Up(l) } else { closeTermWindow(wid) }

        case .title(let text, let colors, let list):
            floors[wid]?.project = text; floors[wid]?.colors = colors
            if let list { projList = list; projectsLoaded = true; syncL1(); syncDashPaths(); invalidateScopedSurfaces() }

        case .side(let open):
            floors[wid]?.at = open ? "basement" : "pipe"
            if wid == 0 { termSide = open; syncOrbs() }
            scheduleSessionSave()  // the green light shows only while the Basement's sidebar is open

        case .only(let only):  // the title's Show projects: this window's set, changed in place (its shells stay)
            setTermOnly(wid, only)  // this window's own (window 0's too: the main Center's pick is apart)

        case .window(let only):  // New window: all projects (only null) or some, by id ("" is No Man's Land)
            newTermWindow(only, from: web?.window)

        case .look(let text):  // Customize look: the page wrote the whole prompt; the answer goes back raw, the page checks every value
            desktopAnswer(text, chain: greenlight.helperChain(.look)) { [weak web] out in web?.terminalJS.looked(String(out.prefix(4000))) }

        case .band(let color):  // the tab strip's computed color, so the title band matches it
            if let c = parseCSSColor(color) { web?.window?.backgroundColor = c }

        case .trees:
            pushTrees()  // the sidebar's ↻: a fetch (its spinner stops on the list it publishes, which a poke's unchanged frame never does)

        case .rescan:
            rescan()  // the Basement footer's ↻, as Greenlight Center's

        case .bug:
            appReportBug()  // the Basement footer's Report a bug, as Greenlight Center's

        case .usageReset(let raw):
            runUsageReset(raw, from: web, forTerminal: true, fallbackHost: greenlight.chatHost)

        case .turn(let tid, let session, let ws):  // a Claude pane's spinner stayed gone: check screen via persistent term_bridge when ready, else dash.py turn
            guard runsScripts(ws), let at = paneTarget(ws) else { return }  // @host shells: no scripts there; @local: this Mac's own
            let id = "\(wid):\(tid)"
            let rpcKey = "turn:\(id)"
            let token = beginCancelableRPC(rpcKey)
            if termBridge.requestTurn(session: session, on: at.host, done: { [weak self, weak web] o in
                self?.finishCancelableRPC(rpcKey, token: token)
                guard self?.isCurrentRPC(rpcKey, token: token) ?? true else { return }
                web?.terminalJS.turn(o)
            }) { return }
            var out = ""
            let proc = ssh("\(pyCmd(on: at.host))/dash.py turn \(shellQuote(session))", on: at.host, onLine: { out += $0 }, onExit: { [weak self, weak web] code in
                self?.finishCancelableRPC(rpcKey, token: token)
                guard self?.isCurrentRPC(rpcKey, token: token) ?? true else { return }
                let o = out.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] } ?? ["session": session, "error": "exit \(code)"]
                web?.terminalJS.turn(o)
            })
            trackCancelableRPC(rpcKey, token: token, proc: proc)

        case .history(let tid, let session, let ws):  // ⌘F History: capture newest 2 MB of unwrapped tmux scrollback for unified search
            guard let at = paneTarget(ws) else { return }
            let id = "\(wid):\(tid)"
            historyProcs.removeValue(forKey: id)?.terminate()
            var out = ""
            historyProcs[id] = ssh("\(App.tmux) capture-pane -p -J -S -10000 -t \(shellQuote("=" + session + ":")) 2>/dev/null | tail -c 2000000", on: at.host,
                onLine: { if out.utf8.count < 2_100_000 { out += String($0.suffix(500_000)) + "\n" } },
                onExit: { [weak self, weak web] _ in
                    self?.historyProcs.removeValue(forKey: id)
                    web?.terminalJS.history(tid: tid, text: out)
                })

        case .suggest(let name):  // the sidebar card's next-step button: dash.py suggest (cached per state), answered with term.suggest
            suggest(name)

        case .tree(let op, let path, let text, let force):  // the sidebar's workspace menu: dash.py tree info|rm|goal|cfg|merge|new|diff|feedback|hold <path>, answered with term.tree(json)
            let body = op == "preview" || op == "new" ? (text.data(using: .utf8)).flatMap {
                try? JSONSerialization.jsonObject(with: $0) as? [String: Any]
            } : nil
            let isReadOnly = cancelableTreeRead(op, previewAction: body?["action"] as? String)
            let rpcKey = "term-tree:\(wid):\(op):\(path)"
            let token = isReadOnly ? beginCancelableRPC(rpcKey) : 0
            let h = workspaceHost(path: path, fallback: greenlight.chatHost)
            let proc = defaultExecutor.run("\(pyCmd(on: h))/dash.py tree \(op) \(shellQuote(path))\(force ? " --force" : "")", on: h, stdin: text,
                onFinish: { [weak self, weak web] result in
                if isReadOnly {
                    self?.finishCancelableRPC(rpcKey, token: token)
                    guard self?.isCurrentRPC(rpcKey, token: token) ?? true else { return }
                }
                let out = result.stdout
                var fallback: [String: Any] = ["op": op, "path": path, "error": noAnswer(host: h, result: result)]
                if let request = body?["request"] as? Int { fallback["request"] = request }
                if op == "new", let name = body?["name"] as? String { fallback["name"] = name }  // which New workspace this is about
                let js = safeJSONPayload(out, fallback: fallback)
                web?.terminalJS.tree(js)
                if !isReadOnly && op != "preview" { self?.wantTrees(.action, only: treesSide(of: h)) }
                if let what = actedVerb[op], let c = self?.greenlight { c.acted(op == "new" ? c.made(out) ?? c.wsName(path: path) : c.wsName(path: path), what, result.exitCode, out) }
            })
            if isReadOnly { trackCancelableRPC(rpcKey, token: token, proc: proc) }

        case .palette(let actionsMode):
            openPalette(actionsMode: actionsMode, from: web?.window)

        case .dwim(let text):  // ⌘J's palette, typed with nothing to jump to: a board command (dwim.py), else a question for Chief in the chat
            runPaletteDWIM(text, from: web)

        case .dwimUndo(let id):
            greenlight.undoToast(id)

        case .url(let urlString, let ws):  // a link in a terminal: web links only, the output isn't ours to trust. `ws`: the pane's ("": a shell on the main host), absent for a PR's
            guard let u = URL(string: urlString), ["http", "https"].contains(u.scheme?.lowercased() ?? "") else { return }
            if let ws, let own = loopbackLink(u) { openPort(own.port, ws: ws, url: own.url, link: true, from: web) } else { NSWorkspace.shared.open(u) }

        case .openFile(let ws, let initialPath, let cwd, let line, let col):  // OSC 8 file:// hyperlink or file:line reference: open in Zed/Cursor/VS Code on that host
            guard let at = paneTarget(ws) else { return }
            guard let (bid, app, _) = editorApp() else { return toastTerm(web, "No Zed, Cursor or VS Code installed") }
            var rawPath = initialPath
            if rawPath.lowercased().hasPrefix("file://") {
                guard let u = URL(string: rawPath) ?? rawPath.addingPercentEncoding(withAllowedCharacters: .urlFragmentAllowed).flatMap(URL.init(string:)),
                      u.scheme?.lowercased() == "file", (u.host ?? "").isEmpty || u.host?.lowercased() == "localhost" else {
                    return toastTerm(web, "Couldn't open \(rawPath.prefix(200))")
                }
                rawPath = u.path
            }
            let liveCwd = cwd.flatMap { normalizePosixPath($0) } ?? ""
            let baseCwd = !liveCwd.isEmpty ? liveCwd : at.cwd
            let localHome = isLocalHost(at.host) ? NSHomeDirectory() : nil
            guard let norm = normalizePosixPath(rawPath, cwd: baseCwd, localHome: localHome),
                  let target = editorOpenFile(bid: bid, host: at.host, path: norm, line: line, col: col) else {
                return toastTerm(web, "Couldn't open \(rawPath.prefix(200))")
            }
            launchEditorTarget(target, app: app)

        case .settings(let repo, let kindRaw, let tab):  // the hover card's "Edit <repo>'s prompt…"
            if let r = repo {
                let kind = RulesStore.kinds.contains { $0.0 == kindRaw } ? "/" + kindRaw : ""
                greenlight.settingsTab = "Repositories"; greenlight.settingsRepo = r + kind; appSettings()
            } else {
                if tab == "Projects" { greenlight.settingsTab = "Projects" }
                if tab == "Add repository" { greenlight.settingsTab = "Repositories"; greenlight.settingsRepo = "+" }  // New workspace… with no repository yet
                appSettings()  // Jump › Settings; Edit projects… (Settings › Projects)
            }

        case .up:
            pageFloor("greenlight", of: basementOwner(termId(web)) ?? primaryCenter)
            goUp(from: web)  // Jump › Greenlight Center

        case .localName(let name):  // the sidebar's Rename on this Mac
            greenlight.localName = name == localDefault ? "" : name

        case .notify(let title, let body, let wsRaw, let paneId, let session, let rawKind):  // auto-run's jobs, and an agent that finished or wants you (the page sends one per change, any window)
            let pane: [String: Any]? = paneId.map { ["wid": wid, "windowNumber": web?.window?.windowNumber ?? -1, "pane": $0, "session": session, "ws": wsRaw] }
            let pingKind = TelemetryGen.terminalNotifyKinds.contains(rawKind) ? rawKind : (pane != nil ? "terminal" : "auto-run")
            let wsHost = wsRaw.isEmpty ? nil : (paneTarget(wsRaw)?.host ?? workspaceHost(path: wsRaw, fallback: greenlight.chatHost))
            greenlight.notify(title: title, body: body, subtitle: nil, reply: false, pane: pane, pingKind: pingKind,
                              workspaces: wsRaw.isEmpty ? nil : [wsRaw], pingHost: wsHost)

        case .copy(let text):
            NSPasteboard.general.clearContents()
            NSPasteboard.general.setString(text, forType: .string)

        case .save(let state):
            saveTermState(wid: wid, state: state)

        case .name(let tab, let auto, let text):
            let reply: (String) -> Void = { [weak web] n in web?.terminalJS.named(tab: tab, name: n) }
            if auto && !greenlight.termAutoName { return reply("") }  // still answer: the page counts auto runs in flight
            aiTabName(text, done: reply)

        case .badge(let count):  // agents waiting on you, per window: the Dock icon shows the sum
            termBadges[wid] = count
            let n = termBadges.values.reduce(0, +); NSApp.dockTile.badgeLabel = n > 0 ? "\(n)" : nil

        case .file(let tid, let ws, let name, let data):  // a dropped or pasted file: written where the pane's shell runs (uid-private 0700 dir, 0600 file), its path goes back to be pasted
            let failed: () -> Void = { [weak web] in web?.terminalJS.filed(tid: tid, path: "") }  // the page says so
            guard let at = paneTarget(ws) else { return failed() }
            let fname = droppedFileName(name)
            DispatchQueue.global(qos: .userInitiated).async { [weak web] in
                guard data.isEmpty || TermBridgePool.isBase64(data) else { return DispatchQueue.main.async { failed() } }  // "": an empty file
                DispatchQueue.main.async {
                    var writtenPath = ""
                    ssh("umask 077; d=\"${XDG_RUNTIME_DIR:-/tmp}/greenlight-$(id -u)\"; [ ! -L \"$d\" ] && mkdir -p \"$d\" && chmod 700 \"$d\" && [ -O \"$d\" ] && p=\"$d/\"\(shellQuote(fname)) && base64 -d > \"$p\" && printf '%s\\n' \"$p\"",
                        on: at.host, stdin: data, onLine: { writtenPath = $0 }, onExit: { [weak web] code in
                        web?.terminalJS.filed(tid: tid, path: code == 0 && !writtenPath.isEmpty ? writtenPath : "")
                    })
                }
            }

        case .port(let port, let ws):  // a dev-server port chip
            guard let u = URL(string: "http://localhost:\(port)") else { return }
            openPort(port, ws: ws, url: u, link: false, from: web)

        case .untunnel(let port, let ws):  // Cancel / Close on a port row: ends that tunnel
            guard let at = paneTarget(ws) else { return }
            let key = "\(at.host):\(port)"
            if let p = tunnels.removeValue(forKey: key) { p.terminate() }
            tunnelState(key, "closed")

        case .edit(let ws):  // Open in editor: Zed, Cursor or VS Code, whichever is installed first; over ssh for a remote host
            guard let at = paneTarget(ws), !at.cwd.isEmpty else { return }
            guard let (bid, app, _) = editorApp() else { return toastTerm(web, "No Zed, Cursor or VS Code installed") }
            if let target = editorOpen(bid: bid, host: at.host, cwd: at.cwd) { launchEditorTarget(target, app: app) }
            else { toastTerm(web, "Couldn't open \(at.cwd) on \(at.host)") }

        case .canvasReset(let reason, let scale):
            Diag.event("canvas_reset", ["page": "terminal", "reason": reason, "scale": scale])

        case .error(let text, let name, let line, let col):
            NSLog("greenlight terminal error: %@", text)
            Diag.event("js_error", ["page": "terminal", "name": name, "line": line, "col": col])
        }
    }
    /// Opens `url`, a page served on `port` where the pane runs: here when that's this Mac, else through an ssh tunnel to its host first.
    /// The tunnel's state goes back to every window. `link`: clicked in a terminal, so there's no port row to show it: toasts say it.
    func openPort(_ port: Int, ws: String, url u: URL, link: Bool, from web: WKWebView?) {
        guard let at = paneTarget(ws) else { if link { NSWorkspace.shared.open(u) }; return }
        if at.host.isEmpty || isLocalHost(at.host) { NSWorkspace.shared.open(u); return }
        let key = "\(at.host):\(port)"
        if tunnels[key]?.isRunning == true {  // still opening: it opens the page itself once it's up
            if localPortAccepts(port) { NSWorkspace.shared.open(u); tunnelState(key, "open") }
            return
        }
        if localPortAccepts(port) {  // something here has the port: ssh couldn't take it, and the wait below would take that for the tunnel
            if link { NSWorkspace.shared.open(u) } else { tunnelState(key, "failed") }  // a link: most likely the user's own forward
            return
        }
        let failed: () -> Void = { [weak self, weak web] in
            self?.tunnelState(key, "failed")
            if link { self?.toastTerm(web, "Couldn't open port \(port) on \(at.host)") }
        }
        let p = Process(); p.executableURL = URL(fileURLWithPath: sshBin)
        p.arguments = ["-N", "-o", "BatchMode=yes", "-o", "ControlPath=none", "-o", "ExitOnForwardFailure=yes",
                       "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3", "-L", "\(port):localhost:\(port)"] + devSsh(at.host) + ["--", at.host]
        p.standardError = FileHandle.nullDevice
        // ControlPath=none: through a ControlMaster the forward lands on the shared master and this ssh exits at once, so it would outlive the app
        p.terminationHandler = { [weak self] q in DispatchQueue.main.async {  // ssh exit
            guard self?.tunnels[key] === q else { return }
            self?.tunnels[key] = nil
            if q.terminationStatus == 0 { self?.tunnelState(key, "closed") } else { failed() }
        } }
        guard (try? p.run()) != nil else { return failed() }
        tunnels[key] = p; tunnelState(key, "opening")
        if link { toastTerm(web, "Opening port \(port) on \(at.host)…") }
        waitForPort(port, while: { p.isRunning }) { [weak self] up in
            guard self?.tunnels[key] === p else { return }
            if up { NSWorkspace.shared.open(u); self?.tunnelState(key, "open") } else { p.terminate() }  // its terminationHandler says "failed"
        }
    }
}

/// The port and address to open for a link to the machine it was printed on (`http://localhost:5173/x`, `0.0.0.0`, `[::1]`); nil for any other,
/// and below 1024, which this Mac won't let ssh listen on.
func loopbackLink(_ u: URL) -> (port: Int, url: URL)? {
    guard let port = u.port, (1024...65535).contains(port), var c = URLComponents(url: u, resolvingAgainstBaseURL: false) else { return nil }
    switch (u.host ?? "").lowercased().trimmingCharacters(in: CharacterSet(charactersIn: "[]")) {
    case "localhost", "127.0.0.1", "::1": return (port, u)
    case "0.0.0.0", "::": c.host = "localhost"; return c.url.map { (port, $0) }  // "every address": a server's way to say it, not one to open
    default: return nil
    }
}

/// Something on this Mac answers on 127.0.0.1:`port`, within 50 ms.
func localPortAccepts(_ port: Int) -> Bool {
    guard let p = UInt16(exactly: port) else { return false }
    let fd = socket(AF_INET, SOCK_STREAM, 0)
    guard fd >= 0 else { return false }
    defer { close(fd) }
    var a = sockaddr_in()
    a.sin_len = UInt8(MemoryLayout<sockaddr_in>.size); a.sin_family = sa_family_t(AF_INET)
    a.sin_port = p.bigEndian; a.sin_addr.s_addr = inet_addr("127.0.0.1")
    _ = fcntl(fd, F_SETFL, O_NONBLOCK)  // a port bound but not listening (or with a full queue) drops the call without a word: a plain connect would hold the app for over a minute
    if withUnsafePointer(to: &a, { $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size)) } }) == 0 { return true }
    guard errno == EINPROGRESS else { return false }
    var w = pollfd(fd: fd, events: Int16(POLLOUT), revents: 0), err: Int32 = 0, len = socklen_t(MemoryLayout<Int32>.size)
    return poll(&w, 1, 50) == 1 && getsockopt(fd, SOL_SOCKET, SO_ERROR, &err, &len) == 0 && err == 0
}

/// Calls `done(true)` once `port` answers here, `done(false)` when `alive` stops or the tries run out (15 s). On the main queue.
func waitForPort(_ port: Int, tries: Int = 75, every: TimeInterval = 0.2, while alive: @escaping () -> Bool, done: @escaping (Bool) -> Void) {
    guard alive(), tries > 0 else { return done(false) }
    if localPortAccepts(port) { return done(true) }
    DispatchQueue.main.asyncAfter(deadline: .now() + every) { waitForPort(port, tries: tries - 1, every: every, while: alive, done: done) }
}
