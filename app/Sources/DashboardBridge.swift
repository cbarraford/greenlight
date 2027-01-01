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
                    if cmd == "ready" {
                        standbyTermReady = true
                        w.setPagePaused(true)
                        dashStream.webPaused[ObjectIdentifier(w)] = true
                    } else if cmd == "error" {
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
        if let b = m.body as? [String: Any], let from = m.webView { dashMessage(b, from: from) }
    }

    /// Runs `go` once every earlier one with this key has called its `next`.
    func inOrder(_ key: String, _ go: @escaping (@escaping () -> Void) -> Void) {
        let start = { [weak self] in
            go {
                guard let self, var rest = self.fsRuns[key] else { return }
                if rest.isEmpty { self.fsRuns[key] = nil } else { let n = rest.removeFirst(); self.fsRuns[key] = rest; n() }
            }
        }
        if fsRuns[key] == nil { fsRuns[key] = []; start() } else { fsRuns[key]?.append(start) }
    }

    /// Where a full send on or off goes: a twin's own host when the page names one (both hosts have the workspace), else where the name lives.
    /// An Undo that names none goes where that page's send went. Nil once the send it takes back failed or was taken back: another window's may have gone since.
    func fullSendTo(_ op: String, _ name: String, named: String?, path: String? = nil, undo: Bool, page: ObjectIdentifier, fallback: String) -> SentTo? {
        let key = "\(UInt(bitPattern: page))\n\(name)\n\(named ?? "")\n\(path ?? "")"
        if undo, let to = fsSentTo[key] { return to.over ? nil : to }
        if undo, named == nil { return nil }
        let to = SentTo(name, named ?? workspaceHost(name: name, path: path, fallback: fallback), path: path)
        if op == "on" { fsSentTo[key] = to }
        return to
    }

    func dashMessage(_ b: [String: Any], from: WKWebView) {
        guard let rawCmd = b["cmd"] as? String else { return }
        Diag.enter("dash:" + rawCmd); defer { Diag.leave() }
        if !DashboardCommand.silentCommands.contains(rawCmd) {
            Diag.event("action", ["cmd": rawCmd])  // the command, never its payload
        }
        if DashboardCommand.activeCommands.contains(rawCmd) { greenlight.active() }
        guard let command = DashboardCommand.decode(b) else { return }

        let target = center(for: from)  // primary Center (or its detached views) or secondary L1 window
        let chief = target.core  // this window's Chief hears what its buttons did (Core.acted)
        let winHost = chief.chatHost
        let badNameErr = "Unsupported characters in workspace name."
        let resolvePageHost: (String?) -> String? = { raw in
            raw.flatMap { $0 == host || $0 == "local" ? $0 : nil }
        }
        let targetError: (String, String?, String?) -> String? = { name, rawHost, path in
            if !isValidWorkspaceName(name) { return badNameErr }
            if let path, path.contains("\0") || path.utf8.count > 4096 { return "invalid workspace path" }
            if let rawHost, !rawHost.isEmpty, resolvePageHost(rawHost) == nil { return "target host changed" }
            return nil
        }
        let attachTarget: (inout [String: Any], String?, String?) -> Void = { obj, h, path in
            if let h, !h.isEmpty { obj["host"] = h }
            if let path { obj["path"] = path }
        }

        switch command {
        case .ready:
            if !target.isPrimary { target.sync.reset(); target.core.attached = [] }
            painted(from)
            from.dashboardJS.mode(modeJSON(for: from))
            if let st = dashStateFor(web: from) {
                from.dashboardJS.restoreState(st)
            }
            let id = ObjectIdentifier(from)
            if canShowDash(for: from) {
                waitingDash.remove(id); readyDash.insert(id)
                pushPaths(to: from)
                dashStream.replayInitialBoard(to: from)
            } else {
                readyDash.remove(id); waitingDash.insert(id)
                if treesProc == nil { pushTrees() }
            }
            pushBuilds(); pushPicks(from)
            for c in target.isPrimary ? [greenlight] : [greenlight, target.core] {
                for a in c.answersOut { c.sendingWord(a.q.id.uuidString).map { from.dashboardJS.answerState($0) } }
            }
            if from === web(showing: "hex") { greenlight.attached = [] }  // a reloaded hive starts with an empty dock
            dashSync.resetSurface()  // tick sends the code font and the bell
            dashStream.webPaused.removeValue(forKey: ObjectIdentifier(from))
            dashStream.syncWebPausedStates()

        case .error(let message, let name, let line, let col):
            NSLog("greenlight page error: %@", message)
            Diag.event("js_error", ["page": "dashboard", "name": name, "line": line, "col": col])

        case .saveState(let state):
            saveDashState(for: from, state: state)

        case .detach(let view):
            detach(view)

        case .unpick(let gone):  // a click on a lit hex clears them in every window (on its chat's)
            if let gone {  // a refresh dropped these: every window already let go of them, so just forget them, or a reload lights them again
                target.removePicked(gone)
            } else if !target.isPrimary {
                target.core.light([], false)
            } else {
                pick([])
            }

        case .project(let only):  // L1's Open projects (or Clear filters: null)
            setPick(only, in: target)  // this window's alone (never its Basement's)

        case .window(let only):  // L1's Open projects, New window: another Greenlight Center, with its own Chief
            newL1(only, from: from.window)

        case .pickNew:
            l1Pick(here: false, in: target, on: from)  // ⌘⇧N on L1 (a detached view: there)

        case .editProjects:
            greenlight.settingsTab = "Projects"; appSettings()  // L1's Edit projects…: Settings › Projects

        case .openPage(let name, let target):
            // A click in one window that belongs to a view in another: forward it there and bring that window up.
            fluid.dashboardJS.openPage(name, target: target); show()  // the hive lives in the main window

        case .basement(let path, let rawResume):
            // A workspace's Basement button: down to B1, on that worktree.
            var resume = resumeOf(rawResume)
            resume["_runHost"] = snapHostByPath[path]  // native snapshot route, never the cached startup fallback
            toWorkspace(path, resume: resume, from: !target.isPrimary ? target.window : (from === fluid ? window : nil))

        case .connectSession(let path, let rawResume):
            // Agents view Connect button: a new Terminal window in the workspace with the session-resume command typed and submitted.
            let r = resumeOf(rawResume)
            if let h = r["harness"], let sid = r["sessionId"] {
                var clean = ["harness": h, "sessionId": sid]
                if let bin = r["bin"] { clean["bin"] = bin }
                if let home = r["home"] { clean["home"] = home }
                clean["_runHost"] = snapHostByPath[path]
                openSessionWindow(path: path, resume: clean, only: target.only, from: from.window)
            }

        case .settings:
            appSettings()  // the top bar's gear: its own window, to the front

        case .palette(let actionsMode):
            openPalette(actionsMode: actionsMode, from: from.window)

        case .inbox:
            greenlight.settingsOpen = false
            if !target.isPrimary { show(); greenlight.inboxOpen = true } else { greenlight.inboxOpen.toggle() }  // one inbox, the main window's

        case .pingOpen(let qid, let rawVia):
            let via = rawVia.flatMap { Core.pingOpenViaTokens.contains($0) ? $0 : nil } ?? "queue"
            greenlight.recordPingOpen(id: qid, via: via)

        case .roundDone(let slot, let n, let settled, let answered, let secs):
            greenlight.recordRound(slot: slot, n: n, settled: settled, answered: answered, secs: secs)
            invalidateScopedSurfaces(); tick()

        case .answerPing(let id, let text, let dismiss):
            // An answer from a lifted workspace's page or Decision Queue: answers that window's chat question or greenlight's outbox ping.
            if !target.isPrimary, let q = target.core.openQuestions.first(where: { $0.id.uuidString == id }) {
                target.core.recordPingOpen(q, via: "board")
                dismiss ? target.core.answer(q, "(dismissed)", send: false) : target.core.answer(q, text)
            } else if let q = greenlight.openQuestions.first(where: { $0.id.uuidString == id }) {
                greenlight.recordPingOpen(q, via: "board")
                dismiss ? greenlight.answer(q, "(dismissed)", send: false) : greenlight.answer(q, text, replyTo: target.isPrimary ? nil : target.core)
            } else {  // closed or answered elsewhere first: the queue hears it now, not after its give-up timer (not counted as answered)
                let said = greenlight.sendingWord(id) ?? target.core.sendingWord(id) ?? ["id": id, "ws": [String](), "state": "stale", "why": "already closed"]
                webs.forEach { $0.dashboardJS.answerState(said) }
            }
            invalidateScopedSurfaces(); tick()  // re-push even when it was already answered elsewhere, so the page drops its "Sending…"

        case .toggleChat:
            toggleChat(in: target)  // the window's own chat

        case .floor(let at):  // the page moved between Runway and Center: the floor bar follows it (a detached view has no floors)
            guard from === target.web, target.floor.at != at else { return }
            target.floor.at = at
            Diag.event("floor", ["to": at == "runway" ? "runway" : "center"])

        case .queue:
            lastQueue = Date(); greenlight.inboxOpen = false  // the page opened its own queue on ⌘⇧U or the bell: close the native inbox and dedupe the menu key

        case .approve(let id, let always):
            // The Decision Queue's Approve & run / Deny of a Chief call (this window's Chief; the page arms Bash first)
            chief.decideApproval(id, approve: true, always: always); invalidateScopedSurfaces(); tick()

        case .deny(let id, let always):
            chief.decideApproval(id, approve: false, always: always); invalidateScopedSurfaces(); tick()

        case .context(let items):
            let was = Dictionary(chief.attached.map { ($0.id, $0.sent) }, uniquingKeysWith: { a, _ in a })
            chief.attached = items.compactMap { i in
                guard let k = i["key"] as? String, let label = i["label"] as? String, let t = i["text"] as? String else { return nil }
                return Attached(id: k, label: label, color: hexColor(i["color"] as? String ?? ""), mrs: i["mrs"] as? Int ?? 1, text: String(t.prefix(20000)), sent: was[k] ?? false)
            }

        case .offer(let items):
            if from === chief.board?()?.web { chief.offered(items) }  // the window's own board: a detached view may show other workspaces

        case .sendBack(let id):
            chief.sentBack(id)

        case .rescan:
            rescan()

        case .usageReset(let raw):
            runUsageReset(raw, from: from, forTerminal: false, fallbackHost: winHost)

        case .page(let name, let path, let req, let fresh, let quick, let rawHost):
            if let w = from.window { noteFocus(w) }  // a workspace opened while you're in that window
            guard isValidWorkspaceName(name) else {
                var err: [String: Any] = ["name": name, "error": badNameErr]
                if let req { err["req"] = req }
                from.dashboardJS.page(err)
                return
            }
            let pathFlag = path.map { " --path \(shellQuote($0))" } ?? ""  // which one, when two repos' workspaces share the name
            let freshFlag = fresh ? " --fresh" : ""
            let quickFlag = quick ? " --quick" : ""  // facts now, the cached layout marked stale; the page asks again for a new one
            var out = ""
            let h = resolvePageHost(rawHost) ?? workspaceHost(name: name, fallback: winHost)
            let fbs = fallbackCLIArgs(greenlight.activeDesignFallbacks, explicit: greenlight.designFallbacks != nil)
            let slotKey = "\(ObjectIdentifier(from).hashValue):page"
            let token = beginCancelableRPC(slotKey)
            let proc = ssh("\(pyCmd(on: h))/dash.py page \(shellQuote(name))\(pathFlag)\(freshFlag)\(quickFlag) --model \(shellQuote(greenlight.designModel)) --effort \(shellQuote(greenlight.designEffort))\(fbs)", on: h, onLine: { out += $0 }, onExit: { [weak self, weak from] code in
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
                from?.dashboardJS.page(payload)
            })
            trackCancelableRPC(slotKey, token: token, proc: proc)

        case .transcript(let name, let before, let rawHost, let path):
            // The agent card's All output: a page of the workspace's agent conversation (newest, or the one before a cursor), polled while it's open.
            let badBefore = !before.isEmpty && !isValidTranscriptCursor(before)
            if let why = targetError(name, rawHost, path) ?? (badBefore ? badNameErr : nil) {
                var err: [String: Any] = ["name": name, "before": before.isEmpty ? NSNull() : before, "error": why]
                attachTarget(&err, rawHost, path)
                from.dashboardJS.transcript(err)
                return
            }
            let h = resolvePageHost(rawHost) ?? workspaceHost(name: name, path: path, fallback: winHost)
            let pathFlag = path.map { " --path \(shellQuote($0))" } ?? ""
            let slotKey = "\(ObjectIdentifier(from).hashValue):transcript:\(before.isEmpty ? "new" : "older:\(h):\(path ?? ""):\(name):\(before)")"
            let token = beginCancelableRPC(slotKey)
            let proc = defaultExecutor.run("\(pyCmd(on: h))/dash.py transcript \(shellQuote(name))\(pathFlag)\(before.isEmpty ? "" : " --before \(shellQuote(before))")", on: h, onFinish: { [weak self, weak from] result in
                guard let self, self.isCurrentRPC(slotKey, token: token) else { return }
                self.finishCancelableRPC(slotKey, token: token)
                var obj = result.jsonObject() ?? ["name": name, "before": before.isEmpty ? NSNull() : before, "error": noAnswer(host: h, result: result)]
                attachTarget(&obj, h, path)
                from?.dashboardJS.transcript(obj)
            })
            trackCancelableRPC(slotKey, token: token, proc: proc)

        case .logextras(let name, let text, let req, let rawHost, let path):
            // All output's extras: the sessions' tokens and cost, the files touched.
            if let why = targetError(name, rawHost, path) {
                var err: [String: Any] = ["name": name, "req": req, "error": why]
                attachTarget(&err, rawHost, path)
                from.dashboardJS.logextras(err)
                return
            }
            let h = resolvePageHost(rawHost) ?? workspaceHost(name: name, path: path, fallback: winHost)
            let pathFlag = path.map { " --path \(shellQuote($0))" } ?? ""
            defaultExecutor.run("\(pyCmd(on: h))/dash.py logextras \(shellQuote(name))\(pathFlag) --req \(req)", on: h, stdin: text, onFinish: { result in
                var obj = result.jsonObject() ?? ["name": name, "req": req, "error": noAnswer(host: h, result: result)]
                attachTarget(&obj, h, path)
                from.dashboardJS.logextras(obj)
            })

        case .logshare(let name, let text, let req, let rawHost, let path):
            // All output's share: a redacted copy of the log to share.
            if let why = targetError(name, rawHost, path) {
                var err: [String: Any] = ["name": name, "req": req, "error": why]
                attachTarget(&err, rawHost, path)
                from.dashboardJS.logshared(err)
                return
            }
            let h = resolvePageHost(rawHost) ?? workspaceHost(name: name, path: path, fallback: winHost)
            let pathFlag = path.map { " --path \(shellQuote($0))" } ?? ""
            defaultExecutor.run("\(pyCmd(on: h))/dash.py logshare \(shellQuote(name))\(pathFlag) --req \(req)", on: h, stdin: text, onFinish: { result in
                var obj = result.jsonObject() ?? ["name": name, "req": req, "error": noAnswer(host: h, result: result)]
                attachTarget(&obj, h, path)
                from.dashboardJS.logshared(obj)
            })

        case .stats(let window):
            // The Stats sheet: diag.py bench over 7 or 30 days on the window's host, repo names resolved there (dash.py stats).
            let slotKey = "\(ObjectIdentifier(from).hashValue):stats"
            let token = beginCancelableRPC(slotKey)
            let proc = defaultExecutor.run("\(pyCmd(on: winHost))/dash.py stats --since \(window)", on: winHost, onFinish: { [weak self, weak from] result in
                guard let self, self.isCurrentRPC(slotKey, token: token) else { return }
                self.finishCancelableRPC(slotKey, token: token)
                let js = safeJSONPayload(result.stdout, fallback: ["window": window, "error": noAnswer(host: winHost, result: result)])
                from?.dashboardJS.stats(js)
            })
            trackCancelableRPC(slotKey, token: token, proc: proc)

        case .bug(let op, let id, let upto, let never, let auto, let form, let ids, let shown):
            bugCommand(op, id: id, upto: upto, never: never, auto: auto, form: form, ids: ids, shown: shown, from: from, host: winHost)

        case .copyText(let text):
            // Share log…'s Copy: text the page already redacted (logshare).
            NSPasteboard.general.clearContents()
            NSPasteboard.general.setString(text, forType: .string)

        case .saveText(let text, let filename):
            let s = NSSavePanel()
            let n = filename.replacingOccurrences(of: #"[^\w.-]"#, with: "-", options: .regularExpression)
            s.nameFieldStringValue = n.isEmpty ? "agent-log.txt" : String(n.prefix(80))
            guard s.runModal() == .OK, let u = s.url else { return }
            do {
                try text.write(to: u, atomically: true, encoding: .utf8)
                from.dashboardJS.saved(ok: true)
            } catch {
                from.dashboardJS.saved(ok: false, error: error.localizedDescription)
            }

        case .ask(let name, let text, let write, let seq, let suggest, let rawHost):
            // A waiting agent's question (ask), or Full send card's question (write: true -> mc.fsWrote).
            guard isValidWorkspaceName(name) else {
                var err: [String: Any] = ["name": name, "error": badNameErr, "seq": seq]
                if let rawHost, !rawHost.isEmpty { err["host"] = rawHost }
                if write { from.dashboardJS.fsWrote(err) } else { from.dashboardJS.asked(err) }
                return
            }
            let h = resolvePageHost(rawHost) ?? workspaceHost(name: name, fallback: winHost), pyH = pyCmd(on: h)
            let designFbs = fallbackCLIArgs(greenlight.activeDesignFallbacks, explicit: greenlight.designFallbacks != nil)
            let remote = "\(pyH)/dash.py ask \(shellQuote(name))\(suggest ? " --suggest" : "")\(write ? " --write" : "") --model \(shellQuote(greenlight.designModel)) --effort \(shellQuote(greenlight.designEffort))\(designFbs)"
            defaultExecutor.run(remote, on: h, stdin: text, onFinish: { result in
                let out = result.stdout
                let fb: [String: Any] = ["name": name, "error": noAnswer(host: h, result: result)]
                if write {
                    var r = (out.hasPrefix("{") ? result.jsonObject() : nil) ?? fb
                    r["seq"] = seq
                    from.dashboardJS.fsWrote(r)
                    return
                }
                var r = result.jsonObject() ?? fb
                r["host"] = h  // whose question: by the time it comes the page may show another copy's
                from.dashboardJS.asked(r)
            })

        case .answer(let name, let text, let chat, let pick, let batch, let rawHost):
            guard isValidWorkspaceName(name) else {
                var err: [String: Any] = ["name": name, "error": badNameErr, "seq": 0]
                if let rawHost, !rawHost.isEmpty { err["host"] = rawHost }
                from.dashboardJS.answered(err)
                return
            }
            if let rawHost, !rawHost.isEmpty, resolvePageHost(rawHost) == nil {
                from.dashboardJS.answered(["name": name, "host": rawHost, "error": "target host changed"])
                return
            }
            let h = resolvePageHost(rawHost) ?? workspaceHost(name: name, fallback: winHost), pyH = pyCmd(on: h)
            let remote = "\(pyH)/dash.py answer \(shellQuote(name))\(chat ? " --chat" : "")\(pick ? " --pick" : "")\(batch ? " --batch" : "")"
            greenlight.log(.greenlight, name, .action, "\(chat ? "chatting with" : "answering") its agent: \(batch ? "\(text.count) characters of answers" : text)")
            defaultExecutor.run(remote, on: h, stdin: text, onFinish: { result in
                chief.acted(name, "answer its agent", result.exitCode, result.stdout)
                let fb: [String: Any] = ["name": name, "error": noAnswer(host: h, result: result)]
                var obj = result.jsonObject() ?? fb
                obj["host"] = h
                from.dashboardJS.answered(obj)
            })

        case .park(let name, let on, let rawHost, let path):
            if let why = targetError(name, rawHost, path) {
                var err: [String: Any] = ["name": name, "error": why]
                attachTarget(&err, rawHost, path)
                from.dashboardJS.parked(err)
                return
            }
            let h = resolvePageHost(rawHost) ?? workspaceHost(name: name, path: path, fallback: winHost)  // each host's copy is parked on its own
            let pathFlag = path.map { " --path \(shellQuote($0))" } ?? ""
            greenlight.log(.greenlight, name, .action, on ? "parking" : "unparking")
            defaultExecutor.run("\(pyCmd(on: h))/dash.py park \(shellQuote(name)) \(on ? "on" : "off")\(pathFlag)", on: h, onFinish: { result in
                chief.acted(name, on ? "park" : "unpark", result.exitCode, result.stdout)
                var obj = result.jsonObject() ?? ["name": name, "error": noAnswer(host: h, result: result)]
                attachTarget(&obj, h, path)  // which copy
                from.dashboardJS.parked(obj)
            })

        case .goal(let path, let goal):
            // g on Center's focused workspace: its goal, through dash.py tree goal (as the Basement sidebar's Edit goal), answered with mc.goaled
            let h = workspaceHost(path: path, fallback: winHost), who = chief.wsName(path: path)
            chief.log(.greenlight, who, .action, "setting the goal")
            defaultExecutor.run("\(pyCmd(on: h))/dash.py tree goal \(shellQuote(path))", on: h, stdin: goal, onFinish: { [weak self] result in
                chief.acted(who, actedVerb["goal"] ?? "set the goal", result.exitCode, result.stdout)
                var o = result.jsonObject() ?? ["error": noAnswer(host: h, result: result)]
                o["path"] = path
                from.dashboardJS.goaled(o)
                self?.wantTrees(.action, only: treesSide(of: h))
            })

        case .steward(let op, let name, let rawHost, let path):
            // Steward mode & drift confirmation on a workspace card: dash.py steward on|off|confirm <name> [--path <path>]
            if let why = targetError(name, rawHost, path) {
                var err: [String: Any] = ["op": op, "name": name, "error": why]
                attachTarget(&err, rawHost, path)
                from.dashboardJS.steward(err)
                return
            }
            let h = resolvePageHost(rawHost) ?? workspaceHost(name: name, path: path, fallback: winHost)
            let pathFlag = path.map { " --path \(shellQuote($0))" } ?? ""
            greenlight.log(.greenlight, name, .action, "steward \(op)")
            defaultExecutor.run("\(pyCmd(on: h))/dash.py steward \(op) \(shellQuote(name))\(pathFlag)", on: h, onFinish: { [weak self] result in
                chief.acted(name, "steward \(op)", result.exitCode, result.stdout)
                var obj = result.jsonObject() ?? ["op": op, "name": name, "error": noAnswer(host: h, result: result)]
                attachTarget(&obj, h, path)
                for w in self?.webs ?? [] where self?.readyDash.contains(ObjectIdentifier(w)) == true {
                    w.dashboardJS.steward(obj)
                }
            })
        case .fullsend(let fsOp):
            // Full send: hand a workspace to Chief or give it back (dash.py fullsend on|off <name>); "settings" opens its model; "confidence" saves orchestrator.min_confidence.
            switch fsOp {
            case .settings:
                greenlight.settingsTab = "Automation"; appSettings()
            case .confidence(let rawValue, let seq):
                guard let num = rawValue as? NSNumber, CFGetTypeID(num) != CFBooleanGetTypeID(),
                      num.doubleValue.isFinite, num.doubleValue >= 0.0, num.doubleValue <= 1.0 else {
                    var err: [String: Any] = ["ok": false, "error": "Confidence threshold must be between 0 and 1."]
                    if let seq { err["seq"] = seq }
                    from.dashboardJS.fullsendConf(err)
                    return
                }
                let valStr = String(format: "%.4f", num.doubleValue)
                let originID = String(UInt(bitPattern: ObjectIdentifier(from)))
                fsConfWebs[originID] = from
                if let item = fsConfQueue.enqueue(valStr: valStr, seq: seq, originID: originID) {
                    runFullSendConfSave(item)
                }
            case .toggle(let op, let name, let rawHost, let path, let undo, let seq):
                let attachSeq: (inout [String: Any]) -> Void = { obj in
                    if let seq { obj["seq"] = seq }
                }
                if let why = targetError(name, rawHost, path) {
                    var err: [String: Any] = ["ok": false, "op": op, "name": name, "error": why]
                    attachTarget(&err, rawHost, path)
                    attachSeq(&err)
                    from.dashboardJS.fullsend(err)
                    return
                }
                let notGone = { (h: String) in
                    var err: [String: Any] = ["ok": false, "op": op, "name": name, "error": "there was nothing to undo: it hadn't gone, or it came back since"]
                    attachTarget(&err, h, path)
                    attachSeq(&err)
                    from.dashboardJS.fullsend(err)
                }
                guard let to = fullSendTo(op, name, named: resolvePageHost(rawHost), path: path, undo: undo, page: ObjectIdentifier(from), fallback: winHost) else {
                    return notGone(resolvePageHost(rawHost) ?? workspaceHost(name: name, path: path, fallback: winHost))
                }
                let h = to.host
                let pathFlag = path.map { " --path \(shellQuote($0))" } ?? ""
                greenlight.log(.greenlight, name, .action, "full send \(op)")
                inOrder("\(h)\n\(name)") { [weak self] next in
                    if undo, to.over { next(); return notGone(h) }  // while this waited
                    to.ran = true
                    defaultExecutor.run("\(pyCmd(on: h))/dash.py fullsend \(op) \(shellQuote(name))\(pathFlag)", on: h, onFinish: { [weak self] result in
                        defer { next() }
                        chief.acted(name, "full send \(op)", result.exitCode, result.stdout)
                        var obj = result.jsonObject() ?? ["ok": false, "op": op, "name": name, "error": noAnswer(host: h, result: result)]
                        attachTarget(&obj, h, path)  // which twin changed
                        guard (obj["ok"] as? Bool) == true, obj["error"] == nil else {
                            if op == "on" { to.over = true }
                            attachSeq(&obj)
                            from.dashboardJS.fullsend(obj)
                            return  // only the asker's toast
                        }
                        if op == "off" {
                            for s in (self?.fsSentTo ?? [:]).values where s.ran && s.host == h && s.name == name && (path == nil || s.path == nil || s.path == path) {
                                s.over = true
                            }
                        }  // not one waiting behind this
                        var originObj = obj
                        attachSeq(&originObj)
                        var peerObj = obj
                        peerObj["peer"] = true
                        for w in self?.webs ?? [] where self?.readyDash.contains(ObjectIdentifier(w)) == true {
                            w.dashboardJS.fullsend(w === from ? originObj : peerObj)
                        }
                    })
                }
            }

        case .suggest(let name, let retry, let rawHost, let path):
            if let why = targetError(name, rawHost, path) {
                var err: [String: Any] = ["name": name, "error": why]
                attachTarget(&err, rawHost, path)
                from.dashboardJS.suggest(err, ticket: retry)
                return
            }
            let h = resolvePageHost(rawHost) ?? workspaceHost(name: name, path: path, fallback: winHost)
            suggest(name, retry: retry, host: h, path: path)  // already in flight (the background queue): its answer reaches this page too

        case .merge(let path, let rawHost, let expected):
            // The hex card's, workspace page's or Decision Queue's Merge (confirmed): dash.py tree merge, answered with mc.merged
            let who = greenlight.wsName(path: path)
            if let rawHost, !rawHost.isEmpty, resolvePageHost(rawHost) == nil {
                from.dashboardJS.merged(["op": "merge", "path": path, "host": rawHost, "error": "merge target host changed"])
                return
            }
            let h = resolvePageHost(rawHost) ?? workspaceHost(path: path, fallback: winHost)
            greenlight.log(.greenlight, who, .action, "merging")
            defaultExecutor.run("\(pyCmd(on: h))/dash.py tree merge \(shellQuote(path))", on: h, stdin: expected?.jsonString() ?? "", onFinish: { result in
                chief.acted(who, actedVerb["merge"] ?? "merge", result.exitCode, result.stdout)
                var obj = result.jsonObject() ?? ["op": "merge", "path": path, "error": noAnswer(host: h, result: result)]
                obj["host"] = h
                from.dashboardJS.merged(obj)
            })

        case .undraft(let path, let rawHost), .signoff(let path, let rawHost):
            // The hex card's Mark ready / Sign off: dash.py tree ready|signoff, answered with mc.merged
            let op: String
            switch command {
            case .undraft: op = "ready"
            default: op = "signoff"
            }
            let who = greenlight.wsName(path: path)
            if let rawHost, !rawHost.isEmpty, resolvePageHost(rawHost) == nil {
                from.dashboardJS.merged(["op": op, "path": path, "host": rawHost, "error": "\(op) target host changed"])
                return
            }
            let h = resolvePageHost(rawHost) ?? workspaceHost(path: path, fallback: winHost)
            greenlight.log(.greenlight, who, .action, ["ready": "marking ready", "signoff": "signing off"][op] ?? op)
            defaultExecutor.run("\(pyCmd(on: h))/dash.py tree \(op) \(shellQuote(path))", on: h, onFinish: { result in
                chief.acted(who, actedVerb[op] ?? op, result.exitCode, result.stdout)
                var obj = result.jsonObject() ?? ["op": op, "path": path, "error": noAnswer(host: h, result: result)]
                obj["host"] = h
                from.dashboardJS.merged(obj)
            })

        case .tree(let op, let path, let text, let force, let req, let rawHost, let comparisonRaw):
            // The workspace page's Diff, Edit goal, Hold and Delete: dash.py tree diff|goal|hold|info|rm|feedback <path>, answered with mc.tree
            let who = greenlight.wsName(path: path), h = resolvePageHost(rawHost) ?? workspaceHost(path: path, fallback: winHost)
            let comparison = op == "feedback" ? " " + shellQuote(comparisonRaw) : ""
            let isReadOnly = op == "info" || op == "diff"
            if !isReadOnly { greenlight.log(.greenlight, who, .action, actedVerb[op] ?? op) }
            let slotKey = isReadOnly ? "\(ObjectIdentifier(from).hashValue):tree:\(op):\(path)" : nil
            let token = slotKey.map { beginCancelableRPC($0) }
            let proc = defaultExecutor.run("\(pyCmd(on: h))/dash.py tree \(op) \(shellQuote(path))\(comparison)\(force ? " --force" : "")", on: h, stdin: text,
                onFinish: { [weak self, weak from] result in
                if let slotKey, let token {
                    guard let self, self.isCurrentRPC(slotKey, token: token) else { return }
                    self.finishCancelableRPC(slotKey, token: token)
                }
                if !isReadOnly { chief.acted(who, actedVerb[op] ?? op, result.exitCode, result.stdout); self?.wantTrees(.action, only: treesSide(of: h)) }
                var obj = result.jsonObject() ?? ["op": op, "path": path, "error": noAnswer(host: h, result: result)]
                if let req { obj["req"] = req }
                from?.dashboardJS.tree(obj)
            })
            if let slotKey, let token { trackCancelableRPC(slotKey, token: token, proc: proc) }

        case .edit(let path, let rawHost):
            // The workspace page's Diff past its cut: Open in editor (Zed, Cursor or VS Code), on the workspace's host, as the Basement's
            let fail = { (why: String) in from.dashboardJS.tree(["op": "edit", "path": path, "error": why]) }
            guard let (bid, app, _) = editorApp() else { return fail("No Zed, Cursor or VS Code installed") }
            let h = resolvePageHost(rawHost) ?? workspaceHost(path: path, fallback: winHost)
            if let target = editorOpen(bid: bid, host: h, cwd: path) { launchEditorTarget(target, app: app) }
            else { fail("Couldn't open it on \(hostDisplayName(h))") }

        case .editPrompt(let repo, let kindRaw):
            let kind = RulesStore.kinds.contains { $0.0 == kindRaw } ? "/" + kindRaw : ""
            greenlight.settingsTab = "Repositories"; greenlight.settingsRepo = repo + kind; appSettings()

        case .askChief(let text, let shown):
            if target.isPrimary { setChat(hidden: false) }
            chief.send(buttonNote + text, shown: shown ?? text)

        case .resetAttempts(let path):
            let h = workspaceHost(path: path, fallback: winHost)
            ssh("\(pyCmd(on: h))/dash.py tree reset-attempts \(shellQuote(path))", on: h, onExit: { [weak self] _ in
                self?.wantTrees(.action, only: treesSide(of: h))
            })

        case .run(let name, let prompt, let kind, let saved, let rawHost, let path):
            guard isValidWorkspaceName(name) else {
                var err: [String: Any] = ["name": name, "error": badNameErr]
                if let rawHost, !rawHost.isEmpty { err["host"] = rawHost }
                if let path { err["path"] = path }
                from.dashboardJS.ran(err)
                return
            }
            if let path, path.contains("\0") {
                var err: [String: Any] = ["name": name, "path": path, "error": "invalid workspace path"]
                if let rawHost, !rawHost.isEmpty { err["host"] = rawHost }
                from.dashboardJS.ran(err)
                return
            }
            if let rawHost, !rawHost.isEmpty, resolvePageHost(rawHost) == nil {
                var err: [String: Any] = ["name": name, "host": rawHost, "error": "target host changed"]
                if let path { err["path"] = path }
                from.dashboardJS.ran(err)
                return
            }
            let pathFlag = path.map { " --path \(shellQuote($0))" } ?? ""  // which one, when two workspaces on this host share the name
            let kindArg = kind.map { " --kind \($0)" } ?? ""
            let h = resolvePageHost(rawHost) ?? workspaceHost(name: name, fallback: winHost)
            let flags = saved ? " --saved" : ""
            greenlight.log(.greenlight, name, .action, saved ? "starting a saved fix" : "starting an agent: \(prompt)")
            defaultExecutor.run("\(pyCmd(on: h))/dash.py run \(shellQuote(name))\(pathFlag)\(kindArg)\(flags)", on: h, stdin: saved ? "" : prompt, onFinish: { result in
                chief.acted(name, "start an agent", result.exitCode, result.stdout)
                var obj = result.jsonObject() ?? ["name": name, "error": noAnswer(host: h, result: result)]
                obj["host"] = h
                if let path { obj["path"] = path }
                from.dashboardJS.ran(obj)
            })
        }
    }

    func webView(_ w: WKWebView, didStartProvisionalNavigation _: WKNavigation!) {
        let id = ObjectIdentifier(w)
        dashStream.webPaused.removeValue(forKey: id)
        if w === standbyTermWeb { standbyTermReady = false; return }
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
        dashStream.serverStreamState.patchFullSend(patch)
        dashStream.localStreamState.patchFullSend(patch)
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
        greenlight.log(.greenlight, "Full send", .action, "confidence \(item.valStr)")
        let args = " --min-confidence \(shellQuote(item.valStr))"
        defaultExecutor.run("\(pyCmd(on: h))/dash.py fullsend config\(args)", on: h, onFinish: { [weak self] result in
            guard let self else { return }
            let parsed = result.jsonObject() ?? ["ok": false, "error": noAnswer(host: h, result: result)]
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
