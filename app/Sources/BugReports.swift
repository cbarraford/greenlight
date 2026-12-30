import AppKit
import WebKit

/// Whether a page's request may reach diag.py: "Manual only" never scans for new crashes, and reopening or auto-filing respects policy.
func bugAllowed(_ op: String, auto: Bool, mode: String) -> Bool {
    switch op {
    case "status": return mode != "manual"
    case "notices", "ack_fixes", "reopen", "reopen_skip": return !auto
    default: return !auto || mode == "auto"
    }
}

extension App {
    /// The footer's Report a bug (issues #777, #1159): diag.py bug on the window's host, with this app's own page errors on stdin.
    func bugCommand(_ op: String, id: String, upto: Double, never: Bool, auto: Bool,
                    form: Bool = false, ids: [String] = [], shown: String = "", from: WKWebView, host h: String) {
        if op == "report" { return appReportBug() }
        if op == "settings" { greenlight.settingsTab = "General"; return appSettings() }
        let mode = greenlight.bugReports
        let reply: ([String: Any]) -> Void = { [weak self, weak from] r in
            // "Don't ask me again" holds once its report is in, never on a skip or a failure
            if never, r["filed"] as? Bool == true || r["known"] as? Bool == true { self?.greenlight.bugReports = "auto" }
            from?.dashboardJS.bug(r.merging(["op": op, "mode": mode, "host": hostDisplayName(h)]) { $1 }.merging(op == "file" && auto ? ["auto": true] : [:]) { $1 })
        }
        guard bugAllowed(op, auto: auto, mode: mode) else { return reply(["ok": op == "status"]) }
        let ui = Updater.shared, curVer = ui.here == .works ? ui.version : "", curBuild = ui.mine, held = ui.unackedFixes
        Diag.q.async {
            let app = Diag.recentJsErrorsOnQueue()
            var ask: [String: Any] = ["op": op, "id": id, "upto": upto, "auto": auto, "app_events": app]
            if mode == "auto" { ask["auto_since"] = ud.double(forKey: "bugAutoSince") }
            if form { ask["form"] = true }
            if !ids.isEmpty { ask["ids"] = ids }
            if !shown.isEmpty { ask["shown"] = shown }
            if !curVer.isEmpty { ask["current_version"] = curVer; ask["current_build"] = curBuild }  // the build: what its page errors carry
            if !held.isEmpty { ask["held_ids"] = held }
            let input = (try? JSONSerialization.data(withJSONObject: ask)) ?? Data("{}".utf8)
            DispatchQueue.main.async {
                _ = defaultExecutor.run("\(pyCmd(on: h))/diag.py bug", on: h, stdin: String(decoding: input, as: UTF8.self), onFinish: { result in
                    reply((try? JSONSerialization.jsonObject(with: Data(result.stdout.utf8))) as? [String: Any]
                          ?? ["ok": false, "reason": noAnswer(host: h, result: result)])
                })
            }
        }
    }
    /// Settings changed what happens to a new error: every dashboard asks again now, not at its next five minutes.
    func bugModeChanged() { for w in webs { w.callJS("window.mc && mc.bug", [["op": "mode"]]) } }
}
