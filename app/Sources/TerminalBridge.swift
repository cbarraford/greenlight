import AppKit
import Foundation
import WebKit

private let terminalNotifyKinds: Set<String> = ["agent-finished", "agent-waiting", "auto-merge", "auto-run-done", "auto-run-stuck", "terminal", "auto-run"]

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
        web.callJS("window.term && term.bootstrap", [boot])
        flushPalette(web)  // palette actions it missed
        // a page's first load: a fetch publishes every host's pane states to it (a live stream's unchanged frames don't, and the
        // boot's replay drops states over 5 s old)
        if lastTreesObj == nil || Date().timeIntervalSince(treesFreshAt) > 5 { pushTrees() }
    }

    func termMessage(_ b: [String: Any], from web: WKWebView?) {
        Diag.enter("term:" + (b["cmd"] as? String ?? "none")); defer { Diag.leave() }  // a hang's op: the token filter drops a bad cmd
        guard let wid = termId(web) else { return }  // a closed window's page, still flushing
        let tid = b["id"] as? Int ?? 0, id = "\(wid):\(tid)", cols = b["cols"] as? Int ?? 80, rows = b["rows"] as? Int ?? 24
        // ids that reach a shell command: a tmux session name, a worktree path 
        let session = (b["session"] as? String).flatMap { isValidSessionName($0) ? $0 : nil }
        if let c = b["cmd"] as? String, b["boot"] == nil, !["in", "size", "badge", "band", "title", "notify", "ready", "painted", "error", "canvasReset", "localName", "trees", "turn", "focusWs"].contains(c) {
            Diag.event("action", ["cmd": c, "page": "terminal"])  // the command, never its payload; keystrokes and resizes aren't actions
        }
        switch b["cmd"] as? String {
        case "ready":
            for k in Set(Array(ptys.keys) + termBridge.paneIds(prefix: "\(wid):")) where k.hasPrefix("\(wid):") { stopPty(k); ptySession[k] = nil }  // a (re)loaded page starts with no tabs: detach, restore reattaches
            // ponytail: a reattach shows tmux's current screen only (older scrollback stays in tmux), and sessions a crash
            // orphaned before a save stay on the socket; reap ones not in the saved layout here if they pile up
            if let web {
                bootTerm(wid: wid, web: web, only: termOnly(wid))
            } else {
                termLoaded = true
            }
        case "painted":
            discardPreopen(wid: wid)  // any unclaimed cold pre-open for this window detaches cleanly once restored layout paints
        case "open":
            guard let session else { return }
            let run = b["run"] as? String ?? ""; if !run.isEmpty { greenlight.active() }  // as a typed command ("in") counts
            openPane(wid: wid, tid: tid, session: session, ws: b["ws"] as? String ?? "", cols: cols, rows: rows, run: run,
                     from: b["from"] as? String ?? "", web: web, checkFresh: b["checkFresh"] as? Bool == true)  // inheritCd and term_bridge.py check the name
        case "focusWs":
            let ws = b["ws"] as? String ?? ""
            if !ws.isEmpty { greenlight.retractPaneBanners(ws: ws) }
            if runsScripts(ws), let at = paneTarget(ws) { termBridge.warm(host: at.host, cwd: at.cwd, from: session ?? "") }
        case "in":
            let d = b["d"] as? String ?? ""
            if b["reply"] as? Bool == true {
                if !termBridge.write(id: id, text: d) { ptys[id]?.write(d) }
                return  // protocol replies are neither user activity nor replayable input
            }
            let limit = termBridge.inputLimit(id: id)
            guard d.utf8.count <= limit else {
                return toastTerm(web, "Input exceeds the \(limit / 1024) KiB terminal limit. Paste in smaller parts.")
            }
            if var q = ptyPendingIn[id] {
                let used = q.reduce(0) { $0 + $1.utf8.count }
                guard used + d.utf8.count <= 2 * limit else {
                    return toastTerm(web, "Terminal still starting. Input was not sent. Try again at the prompt.")
                }
                q.append(d); ptyPendingIn[id] = q
            }
            if !termBridge.write(id: id, text: d) { ptys[id]?.write(d) }
            greenlight.active()
            if typedKeys(d) {
                greenlight.retractPaneBanners(wid: wid, pane: tid, ws: ptyWs[id])
                if let cwd = ptyWs[id] { ([greenlight] + l1s.values.map(\.c)).forEach { $0.typed(in: cwd) } }  // answering an agent Chief pointed at
            }
        case "size":
            ptySize[id] = (cols, rows)
            if !termBridge.resize(id: id, cols: cols, rows: rows) { ptys[id]?.resize(cols: cols, rows: rows) }
        case "close":  // you closed it: the session goes too, but an agent's own (keep) only detaches, as quitting the app does
            greenlight.retractPaneBanners(wid: wid, pane: tid, ws: b["ws"] as? String)
            if let web { termFeedBatcher.clear(web: web, tid: tid) }
            let kill = App.closeEnds(b, session: session) { self.heldElsewhere($0, except: { $0 == id }) }
            let wasBridged = termBridge.hasPane(id)
            stopPty(id, killSession: kill); ptySession[id] = nil
            if !wasBridged, kill, let session, let at = paneTarget(b["ws"] as? String ?? ""),
               !termBridge.killSession(host: at.host, session: session) {
                ssh("\(App.tmux) kill-session -t \(shellQuote("=" + session)) 2>/dev/null", on: at.host)
            }
        case "hide":  // its last tab closed: as its close button (upstairs it's out of sight already); a second Center's Basement goes up to it
            if wid == 0 { if !upstairs, !closeShare(termWindow) { hideLevel(termWindow) } } else if let l = basementOwner(wid) { l1Up(l) } else { closeTermWindow(wid) }
        case "title": floors[wid]?.project = String((b["text"] as? String ?? "").prefix(80)); floors[wid]?.colors = b["colors"] as? [String] ?? []
            if let l = b["list"] as? [[String: Any]] { projList = l; projectsLoaded = true; syncL1(); syncDashPaths(); invalidateScopedSurfaces() }
        case "side": floors[wid]?.at = b["open"] as? Bool ?? false ? "basement" : "pipe"; if wid == 0 { termSide = b["open"] as? Bool ?? false; syncOrbs() }; scheduleSessionSave()  // the green light shows only while the Basement's sidebar is open
        case "only":  // the title's Show projects: this window's set, changed in place (its shells stay)
            let only = b["only"] as? [String]
            if b["only"] != nil, !(b["only"] is NSNull), only == nil || only!.count > 100 { return }
            setTermOnly(wid, only)  // this window's own (window 0's too: the main Center's pick is apart)
        case "window":  // New window: all projects (only null) or some, by id ("" is No Man's Land)
            let only = b["only"] as? [String]
            if b["only"] != nil, !(b["only"] is NSNull), only == nil { return }
            newTermWindow(only, from: web?.window)
        case "look":  // Customize look: the page wrote the whole prompt; the answer goes back raw, the page checks every value
            guard let text = b["text"] as? String, text.count <= 8000 else { return }
            desktopAnswer(text, chain: greenlight.helperChain(.look)) { [weak web] out in web?.callJS("term.looked", [String(out.prefix(4000))]) }
        case "band":  // the tab strip's computed color, so the title band matches it
            if let color = parseCSSColor(b["color"] as? String ?? "") { web?.window?.backgroundColor = color }
        case "trees": pushTrees()  // the sidebar's ↻: a fetch (its spinner stops on the list it publishes, which a poke's unchanged frame never does)
        case "rescan": rescan()  // the Basement footer's ↻, as Greenlight Center's
        case "usageReset": runUsageReset(b, from: web, forTerminal: true, fallbackHost: greenlight.chatHost)
        case "turn":  // a Claude pane's spinner stayed gone: check screen via persistent term_bridge when ready, else dash.py turn
            guard let session, let ws = b["ws"] as? String, runsScripts(ws), let at = paneTarget(ws) else { return }  // @host shells: no scripts there; @local: this Mac's own
            let rpcKey = "turn:\(id)"
            let token = beginCancelableRPC(rpcKey)
            if termBridge.requestTurn(session: session, on: at.host, done: { [weak self, weak web] o in
                self?.finishCancelableRPC(rpcKey, token: token)
                guard self?.isCurrentRPC(rpcKey, token: token) ?? true else { return }
                web?.callJS("window.term && term.turn", [o])
            }) { return }
            var out = ""
            let proc = ssh("\(pyCmd(on: at.host))/dash.py turn \(shellQuote(session))", on: at.host, onLine: { out += $0 }, onExit: { [weak self, weak web] code in
                self?.finishCancelableRPC(rpcKey, token: token)
                guard self?.isCurrentRPC(rpcKey, token: token) ?? true else { return }
                let o = out.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] } ?? ["session": session, "error": "exit \(code)"]
                web?.callJS("window.term && term.turn", [o])
            })
            trackCancelableRPC(rpcKey, token: token, proc: proc)
        case "history":  // ⌘F History: capture newest 2 MB of unwrapped tmux scrollback for unified search
            guard let session, let at = paneTarget(b["ws"] as? String ?? "") else { return }
            historyProcs.removeValue(forKey: id)?.terminate()
            var out = ""
            historyProcs[id] = ssh("\(App.tmux) capture-pane -p -J -S -10000 -t \(shellQuote("=" + session + ":")) 2>/dev/null | tail -c 2000000", on: at.host,
                onLine: { if out.utf8.count < 2_100_000 { out += String($0.suffix(500_000)) + "\n" } },
                onExit: { [weak self, weak web] _ in
                    self?.historyProcs.removeValue(forKey: id)
                    web?.callJS("window.term && term.history", [tid, out])
                })
        case "suggest":  // the sidebar card's next-step button: dash.py suggest (cached per state), answered with term.suggest
            if let name = b["name"] as? String, isValidWorkspaceName(name) { suggest(name) }
        case "tree":  // the sidebar's workspace menu: dash.py tree info|rm|goal|cfg|merge|new|diff|feedback|hold <path>, answered with term.tree(json)
            guard let op = b["op"] as? String, sidebarOps.contains(op), (b["text"] as? String)?.count ?? 0 <= 20000, let path = b["path"] as? String,
                  isValidPosixPath(path) else { return }
            let preview = op == "preview" ? ((b["text"] as? String)?.data(using: .utf8)).flatMap {
                try? JSONSerialization.jsonObject(with: $0) as? [String: Any]
            } : nil
            let isReadOnly = cancelableTreeRead(op, previewAction: preview?["action"] as? String)
            let rpcKey = "term-tree:\(wid):\(op):\(path)"
            let token = isReadOnly ? beginCancelableRPC(rpcKey) : 0
            var out = ""
            let h = workspaceHost(path: path, fallback: greenlight.chatHost)
            let proc = ssh("\(pyCmd(on: h))/dash.py tree \(op) \(shellQuote(path))\(b["force"] as? Bool == true ? " --force" : "")", on: h, stdin: b["text"] as? String ?? "",
                onLine: { out += $0 }, onExit: { [weak self, weak web] code in
                if isReadOnly {
                    self?.finishCancelableRPC(rpcKey, token: token)
                    guard self?.isCurrentRPC(rpcKey, token: token) ?? true else { return }
                }
                var fallback: [String: Any] = ["op": op, "path": path, "error": noAnswer(h, code)]
                if let request = preview?["request"] as? Int { fallback["request"] = request }
                let js = safeJSONPayload(out, fallback: fallback)
                web?.callJSRawJSON("window.term && term.tree", js)
                if !isReadOnly && op != "preview" { self?.wantTrees(.action, only: treesSide(of: h)) }
                if let what = actedVerb[op], let c = self?.greenlight { c.acted(op == "new" ? c.made(out) ?? c.wsName(path: path) : c.wsName(path: path), what, code, out) }
            })
            if isReadOnly { trackCancelableRPC(rpcKey, token: token, proc: proc) }
        case "palette":
            openPalette(actionsMode: (b["mode"] as? String) == "actions", from: web?.window)
        case "dwim":  // ⌘J's palette, typed with nothing to jump to: a board command (dwim.py), else a question for Chief in the chat
            guard let t = b["text"] as? String else { return }
            runPaletteDWIM(t, from: web)
        case "dwimUndo": greenlight.undoToast((b["id"] as? String).flatMap(UUID.init(uuidString:)))
        case "url":  // a link in a terminal: web links only, the output isn't ours to trust
            if let u = URL(string: b["url"] as? String ?? ""), ["http", "https"].contains(u.scheme?.lowercased() ?? "") { NSWorkspace.shared.open(u) }
        case "openFile":  // OSC 8 file:// hyperlink or file:line reference: open in Zed/Cursor/VS Code on that host
            guard let at = paneTarget(b["ws"] as? String ?? "") else { return }
            guard let (bid, app, _) = editorApp() else { return toastTerm(web, "No Zed, Cursor or VS Code installed") }
            var rawPath = (b["path"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            if rawPath.lowercased().hasPrefix("file://") {
                guard let u = URL(string: rawPath) ?? rawPath.addingPercentEncoding(withAllowedCharacters: .urlFragmentAllowed).flatMap(URL.init(string:)),
                      u.scheme?.lowercased() == "file", (u.host ?? "").isEmpty || u.host?.lowercased() == "localhost" else {
                    return toastTerm(web, "Couldn't open \(rawPath.prefix(200))")
                }
                rawPath = u.path
            }
            let liveCwd = (b["cwd"] as? String).flatMap { normalizePosixPath($0) } ?? ""
            let baseCwd = !liveCwd.isEmpty ? liveCwd : at.cwd
            let localHome = isLocalHost(at.host) ? NSHomeDirectory() : nil
            let intOpt: (Any?) -> Int? = { ($0 as? Int) ?? ($0 as? NSNumber).flatMap { CFGetTypeID($0) == CFBooleanGetTypeID() ? nil : Int(exactly: $0) } }
            guard let norm = normalizePosixPath(rawPath, cwd: baseCwd, localHome: localHome),
                  let target = editorOpenFile(bid: bid, host: at.host, path: norm, line: intOpt(b["line"]), col: intOpt(b["col"])) else {
                return toastTerm(web, "Couldn't open \(rawPath.prefix(200))")
            }
            launchEditorTarget(target, app: app)
        case "settings":  // the hover card's "Edit <repo>'s prompt…"
            if let r = b["repo"] as? String, isValidRepoName(r) {
                let k = b["kind"] as? String ?? "", kind = RulesStore.kinds.contains { $0.0 == k } ? "/" + k : ""
                greenlight.settingsTab = "Repositories"; greenlight.settingsRepo = r + kind; appSettings()
            } else { if b["tab"] as? String == "Projects" { greenlight.settingsTab = "Projects" }; appSettings() }  // Jump › Settings; Edit projects… (Settings › Projects)
        case "up": goUp(from: web)  // Jump › Greenlight Center
        case "localName":  // the sidebar's Rename on this Mac
            let n = String((b["name"] as? String ?? "").trimmingCharacters(in: .whitespaces).prefix(60)); greenlight.localName = n == localDefault ? "" : n
        case "notify":  // auto-run's jobs, and an agent that finished or wants you (the page sends one per change, any window)
            if let t = b["title"] as? String, let body = b["body"] as? String {
                let wsRaw = String((b["ws"] as? String ?? "").prefix(300))
                let pane: [String: Any]? = (b["pane"] as? Int).map { ["wid": wid, "windowNumber": web?.window?.windowNumber ?? -1, "pane": $0, "session": String((b["session"] as? String ?? "").prefix(100)), "ws": wsRaw] }
                let rawKind = (b["kind"] as? String) ?? ""
                let pingKind = terminalNotifyKinds.contains(rawKind) ? rawKind : (pane != nil ? "terminal" : "auto-run")
                let wsHost = wsRaw.isEmpty ? nil : (paneTarget(wsRaw)?.host ?? workspaceHost(path: wsRaw, fallback: greenlight.chatHost))
                greenlight.notify(title: String(t.prefix(200)), body: String(body.prefix(500)), subtitle: nil, reply: false, pane: pane, pingKind: pingKind,
                                  workspaces: wsRaw.isEmpty ? nil : [wsRaw], pingHost: wsHost)
            }
        case "copy":
            if let s = b["text"] as? String { NSPasteboard.general.clearContents(); NSPasteboard.general.setString(s, forType: .string) }
        case "save":
            if let st = b["state"], JSONSerialization.isValidJSONObject(st) {
                saveTermState(wid: wid, state: st)
            }
        case "name":
            let tab = b["tab"] as? Int ?? 0, auto = b["auto"] as? Bool ?? false
            let reply: (String) -> Void = { [weak web] n in web?.callJS("window.term && term.named", [tab, n]) }
            if auto && !greenlight.termAutoName { return reply("") }  // still answer: the page counts auto runs in flight
            aiTabName(b["text"] as? String ?? "", done: reply)
        case "badge":  // agents waiting on you, per window: the Dock icon shows the sum
            termBadges[wid] = max(0, b["n"] as? Int ?? 0)
            let n = termBadges.values.reduce(0, +); NSApp.dockTile.badgeLabel = n > 0 ? "\(n)" : nil
        case "file":  // a dropped or pasted file: written where the pane's shell runs (uid-private 0700 dir, 0600 file), its path goes back to be pasted
            guard let at = paneTarget(b["ws"] as? String ?? ""), let data = b["data"] as? String, data.count <= 14_000_000 else { return }
            let fname = droppedFileName(b["name"] as? String ?? "")
            DispatchQueue.global(qos: .userInitiated).async { [weak web] in
                guard TermBridgePool.isBase64(data) else { return }
                DispatchQueue.main.async {
                    var writtenPath = ""
                    ssh("umask 077; d=\"${XDG_RUNTIME_DIR:-/tmp}/greenlight-$(id -u)\"; [ ! -L \"$d\" ] && mkdir -p \"$d\" && chmod 700 \"$d\" && [ -O \"$d\" ] && p=\"$d/\"\(shellQuote(fname)) && base64 -d > \"$p\" && printf '%s\\n' \"$p\"",
                        on: at.host, stdin: data, onLine: { writtenPath = $0 }, onExit: { [weak web] code in
                        web?.callJS("window.term && term.filed", [tid, code == 0 && !writtenPath.isEmpty ? writtenPath : ""])
                    })
                }
            }
        case "port":  // a dev-server port chip: localhost here, else through an ssh tunnel to the pane's host first; its state goes back to every window
            guard let port = b["port"] as? Int, (1024...65535).contains(port), let at = paneTarget(b["ws"] as? String ?? ""),
                  let u = URL(string: "http://localhost:\(port)") else { return }
            if at.host.isEmpty || at.host == "local" { NSWorkspace.shared.open(u); return }
            let key = "\(at.host):\(port)"
            if tunnels[key]?.isRunning == true { NSWorkspace.shared.open(u); return tunnelState(key, "open") }
            let p = Process(); p.executableURL = URL(fileURLWithPath: sshBin)
            p.arguments = ["-N", "-o", "BatchMode=yes", "-o", "ControlPath=none", "-o", "ExitOnForwardFailure=yes", "-L", "\(port):localhost:\(port)"] + devSsh(at.host) + ["--", at.host]
            p.standardError = FileHandle.nullDevice
            // ControlPath=none: through a ControlMaster the forward lands on the shared master and this ssh exits at once, so it would outlive the app
            p.terminationHandler = { [weak self] q in DispatchQueue.main.async { if self?.tunnels[key] === q { self?.tunnels[key] = nil; self?.tunnelState(key, q.terminationStatus == 0 ? "closed" : "failed") } } }  // ssh exiting on its own (port taken, host down, dropped): failed; Cancel removes it first
            guard (try? p.run()) != nil else { return tunnelState(key, "failed") }
            tunnels[key] = p; tunnelState(key, "opening")
            // ponytail: 1.5s for ssh to bind; a local port already in use makes ssh exit (ExitOnForwardFailure), which reads as failed
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { [weak self] in
                guard self?.tunnels[key] === p else { return }
                if p.isRunning { NSWorkspace.shared.open(u); self?.tunnelState(key, "open") } else { self?.tunnelState(key, "failed") }
            }
        case "untunnel":  // Cancel / Close on a port row: ends that tunnel
            guard let port = b["port"] as? Int, let at = paneTarget(b["ws"] as? String ?? "") else { return }
            let key = "\(at.host):\(port)"
            if let p = tunnels.removeValue(forKey: key) { p.terminate() }
            tunnelState(key, "closed")
        case "edit":  // Open in editor: Zed, Cursor or VS Code, whichever is installed first; over ssh for a remote host
            guard let at = paneTarget(b["ws"] as? String ?? ""), !at.cwd.isEmpty else { return }
            guard let (bid, app, _) = editorApp() else { return toastTerm(web, "No Zed, Cursor or VS Code installed") }
            if let target = editorOpen(bid: bid, host: at.host, cwd: at.cwd) { launchEditorTarget(target, app: app) }
            else { toastTerm(web, "Couldn't open \(at.cwd) on \(at.host)") }
        case "canvasReset":
            guard let reason = b["reason"] as? String, ["scale", "restored"].contains(reason),
                  let scale = b["scale"] as? NSNumber else { return }
            Diag.event("canvas_reset", ["page": "terminal", "reason": reason, "scale": scale])
        case "error":
            NSLog("greenlight terminal error: %@", b["text"] as? String ?? "")
            Diag.event("js_error", ["page": "terminal", "name": b["name"] ?? NSNull(), "line": b["line"] ?? NSNull(), "col": b["col"] ?? NSNull()])
        default: break
        }
    }
}
