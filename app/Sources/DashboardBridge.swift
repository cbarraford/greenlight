import AppKit
import Foundation
import WebKit

extension App {
    func trustedOrigin(_ web: WKWebView?, for name: String) -> Bool {
        guard let u = web?.url else { return false }
        if u.scheme == "file" { return true }
        if name == "mc" {
            let s = greenlight.fluidURL.trimmingCharacters(in: .whitespaces)
            if let cfg = URL(string: s), ["http", "https"].contains(cfg.scheme?.lowercased() ?? "") {
                return u.scheme?.lowercased() == cfg.scheme?.lowercased() && u.host?.lowercased() == cfg.host?.lowercased() && u.port == cfg.port
            }
        }
        return false
    }

    func userContentController(_ uc: WKUserContentController, didReceive m: WKScriptMessage) {
        guard m.frameInfo.isMainFrame, trustedOrigin(m.webView, for: m.name) else { return }
        if m.name == "term" {
            if let b = m.body as? [String: Any], let cmd = b["cmd"] as? String, let w = m.webView {
                if w === standbyTermWeb {
                    if cmd == "ready" { standbyTermReady = true }
                    else if cmd == "error" {
                        NSLog("greenlight standby terminal error: %@", b["text"] as? String ?? "")
                        Diag.event("js_error", ["page": "terminal", "name": b["name"] ?? NSNull(), "line": b["line"] ?? NSNull(), "col": b["col"] ?? NSNull()])
                        discardStandbyTermWeb()
                    }
                    return
                }
                if cmd == "ready" { paintedWebs.remove(ObjectIdentifier(w)) }  // a (re)loaded page: nothing of it drawn yet
                if cmd == "painted" { painted(w) }
            }
            if let b = m.body as? [String: Any] { termMessage(b, from: m.webView) }
            return
        }
        guard let b = m.body as? [String: Any], let cmd = b["cmd"] as? String, let from = m.webView else { return }
        Diag.enter("dash:" + cmd); defer { Diag.leave() }
        let l = l1(from)  // a second Greenlight Center window: its own projects and chat
        if cmd == "ready", let l { l.pushedRepos = ""; l.pushedChat = ""; l.pushedDecisions = ""; l.pushedDecisionsSig = ""; l.c.attached = [] }
        if cmd == "ready" {
            painted(from)
            from.callJSRawJSON("window.mc && mc.mode", modeJSON(for: from))
            if let st = dashStateFor(web: from) {
                from.callJS("window.mc && mc.restoreState", [st])
            }
            let id = ObjectIdentifier(from)
            if canShowDash(for: from) {
                waitingDash.remove(id); readyDash.insert(id)
                pushPaths(to: from)
                if let js = dashSnapJSON { from.callJSRawJSON("window.mc && mc.update", js) }
                else if let snap = dashSnapObj { from.callJS("window.mc && mc.update", [snap]) }
            } else {
                readyDash.remove(id); waitingDash.insert(id)
                if treesProc == nil { pushTrees() }
            }
            pushBuilds(); pushPicks(from)
            if from === web(showing: "hex") { greenlight.attached = [] }  // a reloaded hive starts with an empty dock
            pushedMono = ""; pushedBell = ""; pushedDecisions = ""; pushedChat = ""; pushedOrb = ""  // tick sends the code font, the bell and the orb's room
        }
        if cmd == "error" {
            NSLog("greenlight page error: %@", String(describing: b["m"] ?? ""))
            Diag.event("js_error", ["page": "dashboard", "name": b["name"] ?? NSNull(), "line": b["line"] ?? NSNull(), "col": b["col"] ?? NSNull()])
        } else if cmd != "ready" && cmd != "context" && cmd != "pingOpen" && cmd != "roundDone" && cmd != "saveState" { Diag.event("action", ["cmd": cmd]) }  // the command, never its payload
        if cmd == "saveState" {
            if let st = b["state"] as? [String: Any] { saveDashState(for: from, state: st) }
            return
        }
        if ["run", "merge", "undraft", "signoff", "ask", "answer", "answerPing", "approve", "deny", "park", "basement", "connectSession", "editPrompt", "steward", "fullsend", "chiefTask", "askChief", "resetAttempts", "tree", "goal", "usageReset"].contains(cmd) { greenlight.active(); noteCheckInAction() }
        if cmd == "detach", let v = b["view"] as? String { detach(v) }
        if cmd == "unpick" {  // a click on a lit hex clears them in every window (on its chat's)
            if let gone = b["gone"] as? [String] {  // a refresh dropped these: every window already let go of them, so just forget them, or a reload lights them again
                if let l { l.picked.removeAll(where: gone.contains) } else { picked.removeAll(where: gone.contains) }
            } else if let l { l.c.light([], false) } else { pick([]) }
        }
        if cmd == "project" {  // L1's Open projects (or Clear filters: null)
            let only = b["only"] as? [String]
            if b["only"] != nil, !(b["only"] is NSNull), only == nil || only!.count > 100 { return }
            setPick(only, in: l)  // this window's alone (nil: the main one's, never its Basement's)
        }
        if cmd == "window" {  // L1's Open projects, New window: another Greenlight Center, with its own Chief
            let only = b["only"] as? [String]
            if b["only"] != nil, !(b["only"] is NSNull), only == nil || only!.count > 100 { return }
            newL1(only, from: from.window)
        }
        if cmd == "pickNew" { l1Pick(here: false, in: l, on: from) }  // ⌘⇧N on L1 (a detached view: there)
        if cmd == "editProjects" { greenlight.settingsTab = "Projects"; appSettings() }  // L1's Edit projects…: Settings › Projects
        // A click in one window that belongs to a view in another: forward it there and bring that window up.
        if cmd == "openPage", let name = b["name"] as? String, isValidWorkspaceName(name) {
            fluid.callJS("window.mc && mc.openPage", [name, b["target"] as? [String: Any] ?? [:]]); show()  // the hive lives in the main window
        }
        // A workspace's Basement button: down to B1, on that worktree.
        if cmd == "basement", let path = b["path"] as? String, isValidPosixPath(path) {
            var resume = resumeOf(b["resume"])
            resume["_runHost"] = snapHostByPath[path]  // native snapshot route, never the cached startup fallback
            toWorkspace(path, resume: resume, from: l?.w ?? (from === fluid ? window : nil))
        }
        // Agents view Connect button: a new Terminal window in the workspace with the session-resume command typed and submitted.
        if cmd == "connectSession", let path = b["path"] as? String, isValidPosixPath(path) {
            let r = resumeOf(b["resume"])
            if let h = r["harness"], let sid = r["sessionId"] {
                var clean = ["harness": h, "sessionId": sid]
                if let bin = r["bin"] { clean["bin"] = bin }
                if let home = r["home"] { clean["home"] = home }
                clean["_runHost"] = snapHostByPath[path]
                openSessionWindow(path: path, resume: clean, only: l.map(\.only) ?? mainOnly, from: from.window)
            }
        }
        if cmd == "settings" { appSettings() }  // the top bar's gear: its own window, to the front
        if cmd == "palette" { openPalette(actionsMode: (b["mode"] as? String) == "actions", from: from.window) }
        if cmd == "inbox" { greenlight.settingsOpen = false; if l != nil { show(); greenlight.inboxOpen = true } else { greenlight.inboxOpen.toggle() } }  // one inbox, the main window's
        if cmd == "pingOpen", let id = b["id"] as? String, let qid = UUID(uuidString: id) {
            let via = (b["via"] as? String).flatMap { Core.pingOpenViaTokens.contains($0) ? $0 : nil } ?? "queue"
            greenlight.recordPingOpen(id: qid, via: via)
        }
        if cmd == "roundDone" {
            let n = max(0, (b["n"] as? NSNumber)?.intValue ?? 0)
            let settled = max(0, (b["settled"] as? NSNumber)?.intValue ?? 0)
            let answered = max(0, (b["answered"] as? NSNumber)?.intValue ?? 0)
            let secs = max(0.0, (b["secs"] as? NSNumber)?.doubleValue ?? 0.0)
            let slot = String((b["slot"] as? String ?? "").prefix(40))
            greenlight.recordRound(slot: slot, n: n, settled: settled, answered: answered, secs: secs)
            invalidateScopedSurfaces(); tick()
        }
        // An answer from a lifted workspace's page or Decision Queue: answers that window's chat question or greenlight's outbox ping.
        if cmd == "answerPing", let id = b["id"] as? String, let text = b["text"] as? String,
           !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            if let l, let q = l.c.openQuestions.first(where: { $0.id.uuidString == id }) {
                l.c.recordPingOpen(q, via: "board")
                b["dismiss"] as? Bool == true ? l.c.answer(q, "(dismissed)", send: false) : l.c.answer(q, text)
            } else if let q = greenlight.openQuestions.first(where: { $0.id.uuidString == id }) {
                greenlight.recordPingOpen(q, via: "board")
                b["dismiss"] as? Bool == true ? greenlight.answer(q, "(dismissed)", send: false) : greenlight.answer(q, text, replyTo: l?.c)
            } else {  // closed or answered elsewhere first: the queue hears it now, not after its give-up timer (not counted as answered)
                broadcastJS("window.mc && mc.answerState", [["id": id, "ws": [String](), "state": "stale", "why": "already closed"]])
            }
            invalidateScopedSurfaces(); tick()  // re-push even when it was already answered elsewhere, so the page drops its "Sending…"
        }
        if cmd == "toggleChat" { toggleChat(in: l) }  // the window's own chat
        if cmd == "queue" { lastQueue = Date(); greenlight.inboxOpen = false }  // the page opened its own queue on ⌘⇧U or the bell: close the native inbox and dedupe the menu key
        // The Decision Queue's Approve & run / Deny of a Chief call (this window's Chief; the page arms Bash first)
        if cmd == "approve" || cmd == "deny", let id = b["id"] as? String, UUID(uuidString: id) != nil {
            (l?.c ?? greenlight).decideApproval(id, approve: cmd == "approve", always: b["always"] as? Bool == true); invalidateScopedSurfaces(); tick()
        }
        if cmd == "context", let items = b["items"] as? [[String: Any]] {
            let c = l?.c ?? greenlight
            let was = Dictionary(c.attached.map { ($0.id, $0.sent) }, uniquingKeysWith: { a, _ in a })
            c.attached = items.compactMap { i in
                guard let k = i["key"] as? String, let l = i["label"] as? String, let t = i["text"] as? String else { return nil }
                return Attached(id: k, label: l, color: hexColor(i["color"] as? String ?? ""), mrs: i["mrs"] as? Int ?? 1, text: String(t.prefix(20000)), sent: was[k] ?? false)
            }
        }
        if cmd == "rescan" { rescan() }
        if cmd == "usageReset" { runUsageReset(b, from: from, forTerminal: false, fallbackHost: l?.c.chatHost ?? greenlight.chatHost) }
        // Names go into a shell command: allow only what workspace names use (dash.py checks again).
        let isWsName = isValidWorkspaceName
        let badNameErr = "Unsupported characters in workspace name."
        let chief = l?.c ?? greenlight  // this window's Chief hears what its buttons did (Core.acted)
        let winHost = chief.chatHost
        let pageHost = (b["host"] as? String).flatMap { $0 == host || $0 == "local" ? $0 : nil }
        if cmd == "page", let w = from.window { noteFocus(w) }  // a workspace opened while you're in that window
        if cmd == "page", let name = b["name"] as? String {
            let req = b["req"] as? Int
            guard isWsName(name) else {
                var err: [String: Any] = ["name": name, "error": badNameErr]
                if let req { err["req"] = req }
                from.callJS("window.mc && mc.page", [err])
                return
            }
            let fresh = b["fresh"] as? Bool == true ? " --fresh" : ""
            let quick = b["quick"] as? Bool == true ? " --quick" : ""  // facts now, the cached layout marked stale; the page asks again for a new one
            var out = ""
            let h = pageHost ?? workspaceHost(name: name, fallback: winHost)
            let fbs = fallbackCLIArgs(greenlight.activeDesignFallbacks, explicit: greenlight.designFallbacks != nil)
            let slotKey = "\(ObjectIdentifier(from).hashValue):page"
            let token = beginCancelableRPC(slotKey)
            let proc = ssh("\(pyCmd(on: h))/dash.py page \(shellQuote(name))\(fresh)\(quick) --model \(shellQuote(greenlight.designModel)) --effort \(shellQuote(greenlight.designEffort))\(fbs)", on: h, onLine: { out += $0 }, onExit: { [weak self, weak from] code in
                guard let self, self.isCurrentRPC(slotKey, token: token) else { return }
                self.finishCancelableRPC(slotKey, token: token)
                var payload: [String: Any]
                if out.hasPrefix("{"), let d = out.data(using: .utf8),
                   let obj = try? JSONSerialization.jsonObject(with: d) as? [String: Any],
                   JSONSerialization.isValidJSONObject(obj) {
                    payload = obj
                } else {
                    payload = ["name": name, "error": "couldn't load this page from \(hostDisplayName(h)) (exit \(code))"]
                }
                if let req { payload["req"] = req }
                from?.callJS("window.mc && mc.page", [payload])
            })
            trackCancelableRPC(slotKey, token: token, proc: proc)
        }
        // The agent card's All output: a page of the workspace's agent conversation (newest, or the one before a cursor), polled while it's open.
        if cmd == "transcript", let name = b["name"] as? String {
            let before = b["before"] as? String ?? ""
            let badBefore = !before.isEmpty && !isValidTranscriptCursor(before)
            guard isWsName(name), !badBefore else {
                let err: [String: Any] = ["name": name, "before": before.isEmpty ? NSNull() : before, "error": badNameErr]
                from.callJS("window.mc && mc.transcript", [err])
                return
            }
            var out = ""
            let h = workspaceHost(name: name, fallback: winHost)
            let slotKey = "\(ObjectIdentifier(from).hashValue):transcript:\(before.isEmpty ? "new" : "older:\(name):\(before)")"
            let token = beginCancelableRPC(slotKey)
            let proc = ssh("\(pyCmd(on: h))/dash.py transcript \(shellQuote(name))\(before.isEmpty ? "" : " --before \(shellQuote(before))")", on: h, onLine: { out += $0 }, onExit: { [weak self, weak from] code in
                guard let self, self.isCurrentRPC(slotKey, token: token) else { return }
                self.finishCancelableRPC(slotKey, token: token)
                let js = safeJSONPayload(out, fallback: ["name": name, "before": before.isEmpty ? NSNull() : before, "error": noAnswer(h, code)])
                from?.callJSRawJSON("window.mc && mc.transcript", js)
            })
            trackCancelableRPC(slotKey, token: token, proc: proc)
        }
        // All output's extras: the sessions' tokens and cost, the files touched (logextras); a redacted copy of the log to share (logshare).
        if cmd == "logextras" || cmd == "logshare", let name = b["name"] as? String {
            let text = String((b["text"] as? String ?? "").prefix(4 << 20))
            let fn = cmd == "logextras" ? "window.mc && mc.logextras" : "window.mc && mc.logshared"
            guard isWsName(name) else { from.callJS(fn, [["name": name, "error": badNameErr]]); return }
            var out = ""
            let h = workspaceHost(name: name, fallback: winHost), req = max(0, min(b["req"] as? Int ?? 0, 1_000_000_000))  // a share's answer names its ask
            ssh("\(pyCmd(on: h))/dash.py \(cmd) \(shellQuote(name)) --req \(req)", on: h, stdin: text, onLine: { out += $0 }, onExit: { code in
                let js = safeJSONPayload(out, fallback: ["name": name, "req": req, "error": noAnswer(h, code)])
                from.callJSRawJSON(fn, js)
            })
        }
        // The Stats sheet: diag.py bench over 7 or 30 days on the window's host, repo names resolved there (dash.py stats).
        if cmd == "stats" {
            let window = (b["window"] as? String) == "30d" ? "30d" : "7d"  // an allowlist: nothing the page sends reaches the shell
            var out = ""
            let slotKey = "\(ObjectIdentifier(from).hashValue):stats"
            let token = beginCancelableRPC(slotKey)
            let proc = ssh("\(pyCmd(on: winHost))/dash.py stats --since \(window)", on: winHost, onLine: { out += $0 }, onExit: { [weak self, weak from] code in
                guard let self, self.isCurrentRPC(slotKey, token: token) else { return }
                self.finishCancelableRPC(slotKey, token: token)
                let js = safeJSONPayload(out, fallback: ["window": window, "error": noAnswer(winHost, code)])
                from?.callJSRawJSON("window.mc && mc.stats", js)
            })
            trackCancelableRPC(slotKey, token: token, proc: proc)
        }
        // Share log…'s Copy and Save as file…: text the page already redacted (logshare).
        if cmd == "copyText", let text = b["text"] as? String {
            NSPasteboard.general.clearContents(); NSPasteboard.general.setString(String(text.prefix(4 << 20)), forType: .string)
        }
        if cmd == "saveText", let text = b["text"] as? String {
            let s = NSSavePanel()
            let n = (b["filename"] as? String ?? "").replacingOccurrences(of: #"[^\w.-]"#, with: "-", options: .regularExpression)
            s.nameFieldStringValue = n.isEmpty ? "agent-log.txt" : String(n.prefix(80))
            guard s.runModal() == .OK, let u = s.url else { return }
            do { try String(text.prefix(4 << 20)).write(to: u, atomically: true, encoding: .utf8); from.callJS("window.mc && mc.saved", [["ok": true]]) }
            catch { from.callJS("window.mc && mc.saved", [["ok": false, "error": error.localizedDescription]]) }
        }
        // A waiting agent's question (ask) and your reply to it (answer), from the Answer button or the page.
        if cmd == "ask" || cmd == "answer", let name = b["name"] as? String {
            let text = b["text"] as? String ?? ""
            if cmd == "answer" && text.isEmpty { return }
            // the Full send card's: Greenlight writes its question (never the agent's last words); its reply, error or not, goes back
            // to that card alone (mc.fsWrote), with the card's own seq so an older write's late reply never settles a newer one
            let write = cmd == "ask" && b["write"] as? Bool == true, seq = b["seq"] as? Int ?? 0
            let reply = write ? "window.mc && mc.fsWrote" : cmd == "ask" ? "window.mc && mc.asked" : "window.mc && mc.answered"
            guard isWsName(name) else {
                from.callJS(reply, [["name": name, "error": badNameErr, "seq": seq]])
                return
            }
            let h = workspaceHost(name: name, fallback: winHost), pyH = pyCmd(on: h)
            let chat = b["chat"] as? Bool == true  // "Chat about this": talk the question over, don't answer it
            let pick = b["pick"] as? Bool == true  // a menu option's key: refused once the menu is gone
            let batch = b["batch"] as? Bool == true  // every question of a picker at once: text is {"answers": [...]}
            let suggest = b["suggest"] as? Bool == true  // the second ask for an end-of-turn message: its reply suggestions (a model call)
            let designFbs = fallbackCLIArgs(greenlight.activeDesignFallbacks, explicit: greenlight.designFallbacks != nil)
            let remote = cmd == "answer" ? "\(pyH)/dash.py answer \(shellQuote(name))\(chat ? " --chat" : "")\(pick ? " --pick" : "")\(batch ? " --batch" : "")"
                : "\(pyH)/dash.py ask \(shellQuote(name))\(suggest ? " --suggest" : "")\(write ? " --write" : "") --model \(shellQuote(greenlight.designModel)) --effort \(shellQuote(greenlight.designEffort))\(designFbs)"
            var out = ""
            if cmd == "answer" { greenlight.log(.greenlight, name, .action, "\(chat ? "chatting with" : "answering") its agent: \(batch ? "\(text.count) characters of answers" : text)") }
            ssh(remote, on: h, stdin: text, onLine: { out += $0 }, onExit: { code in
                if cmd == "answer" { chief.acted(name, "answer its agent", code, out) }
                let fb: [String: Any] = ["name": name, "error": noAnswer(h, code)]
                if write {
                    var r = (out.hasPrefix("{") ? (try? JSONSerialization.jsonObject(with: Data(out.utf8))) as? [String: Any] : nil) ?? fb
                    r["seq"] = seq
                    return from.callJS(reply, [r])
                }
                from.callJSRawJSON(reply, safeJSONPayload(out, fallback: fb))
            })
        }
        // The hover card's Next step: greenlight's next-step prompt for a workspace, and running a prompt there as a new agent.
        if cmd == "park", let name = b["name"] as? String, let on = b["on"] as? Bool {
            guard isWsName(name) else { from.callJS("window.mc && mc.parked", [["name": name, "error": badNameErr]]); return }
            var out = ""
            let h = workspaceHost(name: name, fallback: winHost)
            greenlight.log(.greenlight, name, .action, on ? "parking" : "unparking")
            ssh("\(pyCmd(on: h))/dash.py park \(shellQuote(name)) \(on ? "on" : "off")", on: h, onLine: { out += $0 }, onExit: { code in
                chief.acted(name, on ? "park" : "unpark", code, out)
                let js = safeJSONPayload(out, fallback: ["name": name, "error": noAnswer(h, code)])
                from.callJSRawJSON("window.mc && mc.parked", js)
            })
        }
        // g on Center's focused workspace: its goal, through dash.py tree goal (as the Basement sidebar's Edit goal), answered with mc.goaled
        if cmd == "goal", let path = b["path"] as? String, isValidPosixPath(path),
           let goal = b["text"] as? String, goal.count <= 2000 {
            var out = ""
            let h = workspaceHost(path: path, fallback: winHost), who = chief.wsName(path: path)
            chief.log(.greenlight, who, .action, "setting the goal")
            ssh("\(pyCmd(on: h))/dash.py tree goal \(shellQuote(path))", on: h, stdin: goal, onLine: { out += $0 }, onExit: { [weak self] code in
                chief.acted(who, actedVerb["goal"] ?? "set the goal", code, out)
                var o = (try? JSONSerialization.jsonObject(with: Data(out.utf8))) as? [String: Any] ?? ["error": noAnswer(h, code)]
                o["path"] = path
                from.callJS("window.mc && mc.goaled", [o])
                self?.wantTrees(.action, only: treesSide(of: h))
            })
        }
        // Steward mode & drift confirmation on a workspace card: dash.py steward on|off|confirm <name>
        if cmd == "steward", let op = b["op"] as? String, ["on", "off", "confirm"].contains(op),
           let name = b["name"] as? String {
            guard isWsName(name) else { from.callJS("window.mc && mc.steward", [["name": name, "error": badNameErr]]); return }
            var out = ""
            let h = workspaceHost(name: name, fallback: winHost)
            greenlight.log(.greenlight, name, .action, "steward \(op)")
            ssh("\(pyCmd(on: h))/dash.py steward \(op) \(shellQuote(name))", on: h, onLine: { out += $0 }, onExit: { [weak self] code in
                chief.acted(name, "steward \(op)", code, out)
                let obj = (out.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] })
                    ?? ["op": op, "name": name, "error": noAnswer(h, code)]
                for w in self?.webs ?? [] where self?.readyDash.contains(ObjectIdentifier(w)) == true {
                    w.callJS("window.mc && mc.steward", [obj])
                }
            })
        }
        // Full send: hand a workspace to Chief or give it back (dash.py fullsend on|off <name>); "settings" opens its model; "confidence" saves orchestrator.min_confidence.
        if cmd == "fullsend", b["op"] as? String == "settings" { greenlight.settingsTab = "Automation"; appSettings() }
        if cmd == "fullsend", b["op"] as? String == "confidence" {
            let seq = (b["seq"] as? NSNumber).flatMap { CFGetTypeID($0) != CFBooleanGetTypeID() ? $0.intValue : nil }
            guard let num = b["value"] as? NSNumber, CFGetTypeID(num) != CFBooleanGetTypeID(),
                  num.doubleValue.isFinite, num.doubleValue >= 0.0, num.doubleValue <= 1.0 else {
                var err: [String: Any] = ["ok": false, "error": "Confidence threshold must be between 0 and 1."]
                if let seq { err["seq"] = seq }
                from.callJS("window.mc && mc.fullsendConf", [err])
                return
            }
            let valStr = String(format: "%.4f", num.doubleValue)
            let originID = String(UInt(bitPattern: ObjectIdentifier(from)))
            fsConfWebs[originID] = from
            if let item = fsConfQueue.enqueue(valStr: valStr, seq: seq, originID: originID) {
                runFullSendConfSave(item)
            }
        }
        if cmd == "fullsend", let op = b["op"] as? String, ["on", "off"].contains(op), let name = b["name"] as? String {
            guard isWsName(name) else { from.callJS("window.mc && mc.fullsend", [["ok": false, "name": name, "error": badNameErr]]); return }
            var out = ""
            // a twin's own host when the page names one (both hosts have the workspace), else where the name lives
            let h = (b["host"] as? String).flatMap { $0 == host || $0 == "local" ? $0 : nil } ?? workspaceHost(name: name, fallback: winHost)
            greenlight.log(.greenlight, name, .action, "full send \(op)")
            ssh("\(pyCmd(on: h))/dash.py fullsend \(op) \(shellQuote(name))", on: h, onLine: { out += $0 }, onExit: { [weak self] code in
                chief.acted(name, "full send \(op)", code, out)
                var obj = (out.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] })
                    ?? ["ok": false, "op": op, "name": name, "error": noAnswer(h, code)]
                obj["host"] = h  // which twin changed
                guard (obj["ok"] as? Bool) == true, obj["error"] == nil else { return from.callJS("window.mc && mc.fullsend", [obj]) }  // only the asker's toast
                for w in self?.webs ?? [] where self?.readyDash.contains(ObjectIdentifier(w)) == true {
                    w.callJS("window.mc && mc.fullsend", [obj])
                }
            })
        }
        // Chief's task ledger actions from Center's Chief's list: close, drop, or nudge (check now).
        if cmd == "chiefTask", let op = b["op"] as? String, ["close", "drop", "nudge"].contains(op), let id = b["id"] as? String {
            guard isValidTaskID(id) else { from.callJS("window.mc && mc.chiefTask", [["ok": false, "op": op, "id": id, "error": "Invalid task id."]]); return }
            var out = ""
            let h = resolveTaskHost(
                id: id,
                explicit: b["host"] as? String,
                serverTasks: serverSnapObj?["tasks"] as? [[String: Any]],
                localTasks: localSnapObj?["tasks"] as? [[String: Any]],
                primaryHost: host,
                fallbackHost: winHost
            )
            greenlight.log(.greenlight, "Chief's list", .action, "\(op) task \(id)")
            ssh("\(pyCmd(on: h))/dash.py chief-task \(op) \(shellQuote(id))", on: h, onLine: { out += $0 }, onExit: { [weak self] code in
                var obj = (out.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] })
                    ?? ["ok": false, "op": op, "id": id, "error": noAnswer(h, code)]
                obj["host"] = h
                guard (obj["ok"] as? Bool) == true, obj["error"] == nil else { return from.callJS("window.mc && mc.chiefTask", [obj]) }
                for w in self?.webs ?? [] where self?.readyDash.contains(ObjectIdentifier(w)) == true {
                    w.callJS("window.mc && mc.chiefTask", [obj])
                }
            })
        }
        if cmd == "suggest", let name = b["name"] as? String {
            guard isWsName(name) else { from.callJS("window.mc && mc.suggest", [["name": name, "error": badNameErr]]); return }
            suggest(name, retry: b["retry"] as? String ?? "")  // already in flight (the background queue): its answer reaches this page too
        }
        // The hex card's Merge (second click): dash.py tree merge, answered with mc.merged
        if cmd == "merge" || cmd == "undraft" || cmd == "signoff", let path = b["path"] as? String, isValidPosixPath(path) {
            var out = ""
            let op = cmd == "undraft" ? "ready" : cmd, who = greenlight.wsName(path: path)
            let h = workspaceHost(path: path, fallback: winHost)
            greenlight.log(.greenlight, who, .action, ["merge": "merging", "ready": "marking ready", "signoff": "signing off"][op] ?? op)
            ssh("\(pyCmd(on: h))/dash.py tree \(op) \(shellQuote(path))", on: h, onLine: { out += $0 }, onExit: { code in
                chief.acted(who, actedVerb[op] ?? op, code, out)
                let js = safeJSONPayload(out, fallback: ["op": op, "path": path, "error": noAnswer(h, code)])
                from.callJSRawJSON("window.mc && mc.merged", js)
            })
        }
        // The workspace page's Diff, Edit goal, Hold and Delete: dash.py tree diff|goal|hold|info|rm|feedback <path>, answered with mc.tree
        if cmd == "tree", let op = b["op"] as? String, pageTreeOps.contains(op), (b["text"] as? String)?.count ?? 0 <= 20000,
           let path = b["path"] as? String, isValidPosixPath(path) {
            var out = ""
            let who = greenlight.wsName(path: path), h = pageHost ?? workspaceHost(path: path, fallback: winHost)
            let req = b["req"] as? Int
            let comparison = op == "feedback" ? " " + shellQuote(b["comparison"] as? String ?? "") : ""
            let isReadOnly = op == "info" || op == "diff"
            if !isReadOnly { greenlight.log(.greenlight, who, .action, actedVerb[op] ?? op) }
            let slotKey = isReadOnly ? "\(ObjectIdentifier(from).hashValue):tree:\(op):\(path)" : nil
            let token = slotKey.map { beginCancelableRPC($0) }
            let proc = ssh("\(pyCmd(on: h))/dash.py tree \(op) \(shellQuote(path))\(comparison)\(b["force"] as? Bool == true ? " --force" : "")", on: h, stdin: b["text"] as? String ?? "",
                onLine: { out += $0 }, onExit: { [weak self, weak from] code in
                if let slotKey, let token {
                    guard let self, self.isCurrentRPC(slotKey, token: token) else { return }
                    self.finishCancelableRPC(slotKey, token: token)
                }
                if !isReadOnly { chief.acted(who, actedVerb[op] ?? op, code, out); self?.wantTrees(.action, only: treesSide(of: h)) }
                var obj = (out.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] })
                    ?? ["op": op, "path": path, "error": noAnswer(h, code)]
                if let req { obj["req"] = req }
                from?.callJS("window.mc && mc.tree", [obj])
            })
            if let slotKey, let token { trackCancelableRPC(slotKey, token: token, proc: proc) }
        }
        // The workspace page's Diff past its cut: Open in editor (Zed, Cursor or VS Code), on the workspace's host, as the Basement's
        if cmd == "edit", let path = b["path"] as? String, isValidPosixPath(path) {
            let fail = { (why: String) in from.callJS("window.mc && mc.tree", [["op": "edit", "path": path, "error": why]]) }
            guard let (bid, app, _) = editorApp() else { return fail("No Zed, Cursor or VS Code installed") }
            let h = pageHost ?? workspaceHost(path: path, fallback: winHost)
            if let target = editorOpen(bid: bid, host: h, cwd: path) { launchEditorTarget(target, app: app) }
            else { fail("Couldn't open it on \(hostDisplayName(h))") }
        }
        if cmd == "editPrompt", let r = b["repo"] as? String, isValidRepoName(r) {
            let k = b["kind"] as? String ?? "", kind = RulesStore.kinds.contains { $0.0 == k } ? "/" + k : ""
            greenlight.settingsTab = "Repositories"; greenlight.settingsRepo = r + kind; appSettings()
        }
        if cmd == "askChief", let text = b["text"] as? String {
            let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty {
                let shown = (b["shown"] as? String).flatMap { $0.isEmpty ? nil : String($0.prefix(300)) }
                if l == nil { setChat(hidden: false) }
                chief.send(String(trimmed.prefix(4000)), shown: shown)
            }
        }
        if cmd == "resetAttempts", let path = b["path"] as? String, isValidPosixPath(path) {
            let h = workspaceHost(path: path, fallback: winHost)
            ssh("\(pyCmd(on: h))/dash.py tree reset-attempts \(shellQuote(path))", on: h, onExit: { [weak self] _ in
                self?.wantTrees(.action, only: treesSide(of: h))
            })
        }
        if cmd == "run", let name = b["name"] as? String {
            let prompt = b["prompt"] as? String ?? ""
            if prompt.isEmpty { return }
            guard isWsName(name) else { from.callJS("window.mc && mc.ran", [["name": name, "error": badNameErr]]); return }
            let kindArg: String = {
                guard let k = b["kind"] as? String, isValidMoveKind(k) else { return "" }
                return " --kind \(k)"
            }()
            var out = ""
            let h = workspaceHost(name: name, fallback: winHost)
            let saved = b["saved"] as? Bool == true && ["ci", "conflicts", "threads"].contains(b["kind"] as? String ?? "")
            let flags = saved ? " --saved" : ""
            greenlight.log(.greenlight, name, .action, saved ? "starting a saved fix" : "starting an agent: \(prompt)")
            ssh("\(pyCmd(on: h))/dash.py run \(shellQuote(name))\(kindArg)\(flags)", on: h, stdin: saved ? "" : prompt, onLine: { out += $0 }, onExit: { code in
                chief.acted(name, "start an agent", code, out)
                let js = safeJSONPayload(out, fallback: ["name": name, "error": noAnswer(h, code)])
                from.callJSRawJSON("window.mc && mc.ran", js)
            })
        }
    }

    func webView(_ w: WKWebView, didStartProvisionalNavigation _: WKNavigation!) {
        if w === standbyTermWeb { standbyTermReady = false; return }
        let id = ObjectIdentifier(w)
        readyDash.remove(id); waitingDash.remove(id)
    }

    // Reset leaving once a new page commits (leaving webViewWebContentProcessDidTerminate unimplemented so WebKit still auto-reloads crashed pages).
    func webView(_ w: WKWebView, didCommit _: WKNavigation!) {
        (w as? CenterWeb)?.resetLeaving()
    }

    func webView(_ w: WKWebView, didFailProvisionalNavigation _: WKNavigation!, withError _: Error) {
        if w === standbyTermWeb { discardStandbyTermWeb() }
    }

    func webView(_ w: WKWebView, didFail _: WKNavigation!, withError _: Error) {
        if w === standbyTermWeb { discardStandbyTermWeb() }
    }

    // Links in the dashboard/terminal open in the browser, never navigating privileged WebViews to arbitrary URLs or file:// links.
    func webView(_ w: WKWebView, decidePolicyFor a: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if a.navigationType == .linkActivated {
            if let u = a.request.url, ["http", "https"].contains(u.scheme?.lowercased() ?? "") { NSWorkspace.shared.open(u) }
            decisionHandler(.cancel); return
        }
        guard let u = a.request.url else { decisionHandler(.cancel); return }
        if u.scheme == "about" { decisionHandler(.allow); return }
        let isTerm = w === standbyTermWeb || termWebs.contains { $0 === w }
        if u.scheme == "file" {
            let ok = isTerm ? (u.path == page("terminal")?.path)
                : (u.path == page("dashboard")?.path || (!greenlight.fluidURL.isEmpty && u.path == URL(fileURLWithPath: (greenlight.fluidURL.trimmingCharacters(in: .whitespaces) as NSString).expandingTildeInPath).path))
            decisionHandler(ok ? .allow : .cancel); return
        }
        if !isTerm, ["http", "https"].contains(u.scheme?.lowercased() ?? "") {
            let s = greenlight.fluidURL.trimmingCharacters(in: .whitespaces)
            if let cfg = URL(string: s), u.scheme?.lowercased() == cfg.scheme?.lowercased(), u.host?.lowercased() == cfg.host?.lowercased(), u.port == cfg.port {
                decisionHandler(.allow); return
            }
        }
        decisionHandler(.cancel)
    }

    private func patchFullSendSnapshots(_ obj: [String: Any]) {
        let keys = Set(["model", "effort", "label", "min_confidence", "zone", "yolo"])
        let patch = obj.filter { keys.contains($0.key) }
        guard !patch.isEmpty else { return }
        func apply(_ snap: inout [String: Any]?) {
            guard var s = snap else { return }
            var fs = (s["full_send"] as? [String: Any]) ?? [:]
            for (k, v) in patch { fs[k] = v }
            s["full_send"] = fs
            snap = s
        }
        apply(&serverSnapObj)
        apply(&localSnapObj)
        apply(&dashSnapObj)
        serverStreamState.patchFullSend(patch)
        localStreamState.patchFullSend(patch)
        dashSnapJSON = nil
    }

    private func runLocalFullSendConfMirror(_ valStr: String) {
        let args = " --min-confidence \(shellQuote(valStr))"
        ssh("\(pyCmd(on: "local"))/dash.py fullsend config\(args)", on: "local", onExit: { [weak self] _ in
            guard let self else { return }
            if let nextVal = self.fsConfQueue.finishLocalMirror() {
                self.runLocalFullSendConfMirror(nextVal)
            }
        })
    }

    private func runFullSendConfSave(_ item: FullSendConfSave) {
        let h = host
        let remote = !isLocalHost(h)
        var out = ""
        greenlight.log(.greenlight, "Full send", .action, "confidence \(item.valStr)")
        let args = " --min-confidence \(shellQuote(item.valStr))"
        ssh("\(pyCmd(on: h))/dash.py fullsend config\(args)", on: h, onLine: { out += $0 }, onExit: { [weak self] code in
            guard let self else { return }
            let parsed = (out.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] })
                ?? ["ok": false, "error": noAnswer(h, code)]
            let ok = (parsed["ok"] as? Bool) == true && parsed["error"] == nil
            let res = self.fsConfQueue.finish(gen: item.gen, valStr: item.valStr, ok: ok, parsed: parsed, mirrorLocal: remote)
            let from = self.fsConfWebs[item.originID]
            if res.shouldPatchSnapshots {
                self.patchFullSendSnapshots(parsed)
                if remote, let mirrorVal = res.localMirrorVal {
                    self.runLocalFullSendConfMirror(mirrorVal)
                }
            }
            if res.broadcastSuccess {
                var peerObj = parsed; peerObj["gen"] = item.gen
                var originObj = peerObj
                if let seq = item.seq { originObj["seq"] = seq }
                for w in self.webs where self.readyDash.contains(ObjectIdentifier(w)) {
                    w.callJS("window.mc && mc.fullsendConf", [w === from ? originObj : peerObj])
                }
            } else if res.notifyError {
                if let fb = res.fallbackBroadcast {
                    var syncObj = fb; syncObj["gen"] = item.gen
                    for w in self.webs where self.readyDash.contains(ObjectIdentifier(w)) {
                        w.callJS("window.mc && mc.fullsendConf", [syncObj])
                    }
                } else if res.notifySupersededRollback {
                    let cur = (self.dashSnapObj?["full_send"] as? [String: Any])
                        ?? (self.serverSnapObj?["full_send"] as? [String: Any]) ?? [:]
                    var syncObj = cur; syncObj["ok"] = true; syncObj["gen"] = item.gen
                    for w in self.webs where self.readyDash.contains(ObjectIdentifier(w)) && w !== from {
                        w.callJS("window.mc && mc.fullsendConf", [syncObj])
                    }
                }
                if let from, self.readyDash.contains(ObjectIdentifier(from)) {
                    var errObj = parsed; errObj["gen"] = item.gen
                    if let seq = item.seq { errObj["seq"] = seq }
                    from.callJS("window.mc && mc.fullsendConf", [errObj])
                }
            }
            if let next = res.next {
                self.runFullSendConfSave(next)
            } else {
                self.fsConfWebs.removeAll()
            }
        })
    }
}
