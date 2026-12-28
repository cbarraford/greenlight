import AppKit
import WebKit

/// One request from Chief's `pane.py app …` or `pane.py on HOST …` (scripts/app_ui.py), read from what a model wrote: every field is checked here.
struct ChiefAsk {
    let id: String, op: String, arg: String, opt: String
    let host: String, argv: [String]
    let looksOnly: Bool  // a watch or a check-in, which the user didn't ask for: it may look, never touch
    let stay: Bool  // the user may still be typing in the terminal they're in: their display doesn't move

    static let acts: Set = ["show", "open", "new", "split", "close", "rename", "window", "zoom", "balance", "clear", "back", "forward", "sidebar", "diff"]

    init(_ q: [String: Any], id: String, looksOnly: Bool, stay: Bool) {
        self.id = id; self.looksOnly = looksOnly; self.stay = stay
        op = q["op"] as? String ?? ""; arg = q["arg"] as? String ?? ""; opt = q["opt"] as? String ?? ""
        host = q["host"] as? String ?? ""; argv = q["argv"] as? [String] ?? []
    }

    /// Why this isn't done, if it isn't. `hosts`: those with Greenlight terminals.
    func refusal(hosts: [String]) -> String? {
        if op == "ls" { return nil }
        if op == "on" {
            guard hosts.contains(where: { sameHost($0, host) }) else { return "no such host: use one that `app ls` shows" }
            guard let sub = argv.first, ["ls", "capture", "send", "key"].contains(sub) else { return "only ls, capture, send and key work on another host" }
            if sub != "ls", argv.count < 2 || argv[1].range(of: #"^mc-[\w-]{1,64}\z"#, options: .regularExpression) == nil { return "name the terminal's session (mc-…) right after \(sub)" }
            return looksOnly && (sub == "send" || sub == "key") ? "only a reply to the user may type in a terminal" : nil
        }
        guard Self.acts.contains(op) else { return "this version of the app can't do that" }
        if looksOnly { return "only a reply to the user may change what's on their screen" }
        return stay && op != "close" && op != "rename" ? "the user may still be typing in their terminal, so it stayed where it is" : nil
    }
}

extension App {
    /// Do what Chief asked, and answer with what the terminal page shows after. `c`: the Center whose Chief asked.
    func chiefUI(_ q: ChiefAsk, from c: NSWindow?, done: @escaping ([String: Any]) -> Void) {
        let hosts = Array(Set(["local", host, greenlight.chatHost] + wsHostByPath.values)).sorted()
        if let no = q.refusal(hosts: hosts) { return done(["ok": false, "error": no]) }
        if q.op == "on", let h = hosts.first(where: { sameHost($0, q.host) }) {  // our own spelling of it, never the request's
            let args = q.argv.map(shellQuote).joined(separator: " ")
            greenlight.executor.run("\(pyCmd(on: h))/pane.py \(args)", on: h) { r in
                let ok = r.exitCode == 0, why = ok ? "" : "exit \(r.exitCode): " + String(r.stderrTail.suffix(500))
                done(["ok": ok, "out": String(r.stdout.suffix(100_000)), "error": why])
            }
            return
        }
        chiefWindows { [weak self] wins in
            guard let self else { return }
            if q.op == "ls" { return done(["ok": true, "hosts": hosts, "center_in_front": c?.isKeyWindow == true, "windows": wins]) }
            chiefDo(q, wins, from: c, done: done)
        }
    }

    private func chiefDo(_ q: ChiefAsk, _ wins: [[String: Any]], from c: NSWindow?, done: @escaping ([String: Any]) -> Void) {
        let mine = termWins.first { $0.value.isKeyWindow }?.key  // the Basement window the user is in, else this Chief's own
        var wid = mine ?? l1(of: c).map { l1Basement($0, floor: nil).tid } ?? 0, arg = q.arg
        if let m = arg.range(of: #"^\d+:\d+\z"#, options: .regularExpression), case let p = arg[m].split(separator: ":"), let n = Int(p[0]) {  // a tab, as `app ls` names it
            guard termWins[n] != nil else { return done(["ok": false, "error": "that window has closed"]) }
            wid = n; arg = String(p[1])
        } else if let w = wins.first(where: { ($0["tabs"] as? [[String: Any]] ?? []).contains { ($0["panes"] as? [[String: Any]] ?? []).contains { $0["session"] as? String == q.arg } } }),
                  let n = w["window"] as? Int { wid = n }  // the window that has this session open
        if q.op == "window" {
            newTermWindow(termOnly(wid), from: termWins[wid])
            wid = termWins.keys.max() ?? wid
        } else if q.op != "close" && q.op != "rename" && wid != mine { bringTerm(wid, from: c) }
        guard let web = (wid == 0 ? termWindow : termWins[wid])?.contentView as? WKWebView else { return done(["ok": false, "error": "that window has closed"]) }
        let args = [q.id, q.op == "window" ? "ready" : q.op, arg, q.opt], until = Date().addingTimeInterval(8)
        func ask() {
            web.terminalJS.chiefAct(args) { [weak self] r, _ in
                guard let self else { return }
                if var a = r as? [String: Any] {
                    if let t = a["now"] as? [String: Any] { a["now"] = chiefTab(t, wid) }
                    return done(a)
                }
                guard Date() < until else { return done(["ok": false, "error": "asked, but the terminal page didn't show it within 8 s: look (`app ls`) before trying again"]) }
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.2) { ask() }
            }
        }
        ask()
    }

    /// Every terminal window and its tabs. A page still loading has none yet.
    private func chiefWindows(_ done: @escaping ([[String: Any]]) -> Void) {
        let all = DispatchGroup()
        var out: [[String: Any]] = []
        for (wid, w) in termWins {
            guard let web = w.contentView as? WKWebView else { continue }
            all.enter()
            web.terminalJS.chiefTabs { [weak self] r, _ in
                let tabs = (r as? [[String: Any]] ?? []).compactMap { self?.chiefTab($0, wid) }
                out.append(["window": wid, "in_front": w.isKeyWindow, "visible": w.isVisible, "tabs": tabs])
                all.leave()
            }
        }
        all.notify(queue: .main) { done(out.sorted { ($0["window"] as? Int ?? 0) < ($1["window"] as? Int ?? 0) }) }
    }

    /// The page's tab, with an id no other window has, and the host its terminals run on.
    private func chiefTab(_ t: [String: Any], _ wid: Int) -> [String: Any] {
        var t = t
        t["tab"] = "\(wid):\(t["tab"] as? String ?? "")"
        t["host"] = hostNorm(paneTarget(t["ws"] as? String ?? "")?.host ?? host)
        return t
    }
}
