import Foundation
import WebKit

/// Keep just the work eligible on the latest board. Capacity, host, model, and retry time are
/// checked at launch, including on heartbeats when a slot has opened or a retry has come due.
struct DashboardWork {
    struct Page {
        let name: String
        let signature: String
        let path: String?

        init?(_ row: [String: Any]) {
            guard row["built"] as? Bool == false, row["state"] as? String != "done",
                  let name = row["name"] as? String, let signature = row["sig"] as? String,
                  name.range(of: #"^[\w.@+/-]{1,200}$"#, options: .regularExpression) != nil else { return nil }
            self.name = name
            self.signature = signature
            path = row["path"] as? String
        }
    }

    private var pages = [Page]()
    private var suggestions = [(name: String, key: String)]()
    private var tried = [String: String]()
    private var suggestTried = [String: SuggestTry]()
    var building = Set<String>()
    var suggesting = SuggestFlights()
    private var sent: (building: Set<String>, parallel: Int)?

    mutating func replaceRows(_ rows: [[String: Any]]) {
        pages = rows.compactMap(Page.init)
        suggestions = rows.compactMap(backgroundSuggest)
    }

    mutating func startPages(limit: Int) -> [Page] {
        var starting = [Page]()
        for page in pages {
            guard building.count < limit else { break }
            guard tried[page.name] != page.signature, building.insert(page.name).inserted else { continue }
            tried[page.name] = page.signature
            starting.append(page)
        }
        return starting
    }

    mutating func dueSuggestions(now: Date, limit: Int = 3) -> [String] {
        var names = [String]()
        for pick in suggestions {
            guard suggesting.count + names.count < limit else { break }
            guard !suggesting.contains(pick.name), !names.contains(pick.name),
                  suggestDue(suggestTried[pick.name], key: pick.key, now: now) else { continue }
            let prev = suggestTried[pick.name]
            let attempts = (prev?.key == pick.key ? (prev?.attempts ?? 0) : 0) + 1
            suggestTried[pick.name] = SuggestTry(key: pick.key, at: now, attempts: attempts)
            names.append(pick.name)
        }
        return names
    }

    mutating func shouldPublish(parallel: Int, force: Bool) -> Bool {
        if !force, let sent, sent.parallel == parallel, sent.building == building { return false }
        sent = (building, parallel)
        return true
    }

    mutating func invalidatePublished() {
        sent = nil
    }
}

extension App {
    /// True when background dashboard AI work (`dash.py page`, `dash.py suggest`) should run:
    /// requires the screen to be on and either the app active or a dashboard/terminal WebView actually visible.
    var shouldRunBackgroundWork: Bool {
        guard dashStream.isScreenOn else { return false }
        if uitest { return true }
        return NSApp?.isActive == true
            || webs.contains { dashStream.isWebVisible($0) }
            || termWebs.contains { dashStream.isWebVisible($0) }
    }

    /// Launches eligible background page builds and next-step suggestions when the user is active/visible.
    func kickBackgroundWork() {
        guard shouldRunBackgroundWork else { return }
        for page in dashboardWork.startPages(limit: greenlight.designParallel) { buildPage(page) }
        pushBuilds(force: false)
        for name in dashboardWork.dueSuggestions(now: Date()) { suggest(name) }
    }

    /// The stream still drives the watch, pending console continuations, voice and background
    /// queues on a quiet tick. Only a replacement snapshot needs new agent and activity diffs.
    func updateDashboardWork(_ rows: [[String: Any]]?) {
        if let rows {
            dashboardWork.replaceRows(rows)
            greenlight.pucks = rows
            let agents = agentsOf(rows)
            if agents != greenlight.agents { greenlight.agents = agents }
        }
        greenlight.voice.refs(greenlight.pucks)
        if let rows { greenlight.watched(rows) } else { greenlight.watchTurn() }
        if rows != nil || greenlight.fedFrom == nil { greenlight.fed(greenlight.pucks) }
        else { greenlight.carryOn() }
        for l in secondaryCenters {
            let c = l.core
            // A new window or a change to verbose activity needs a fresh baseline even on a heartbeat.
            let baseline = rows != nil || c.fedFrom == nil
            if baseline {
                c.pucks = greenlight.pucks
                if c.agents != greenlight.agents { c.agents = greenlight.agents }
            }
            c.voice.refs(c.pucks)
            if baseline { c.fed(c.pucks) } else { c.carryOn() }
        }
        kickBackgroundWork()
    }

    private func buildPage(_ page: DashboardWork.Page) {
        let h = workspaceHost(name: page.name, path: page.path, fallback: host)
        let fbs = fallbackCLIArgs(greenlight.activeDesignFallbacks, explicit: greenlight.designFallbacks != nil)
        let cmd = "\(pyCmd(on: h))/dash.py page \(shellQuote(page.name)) --model \(shellQuote(greenlight.designModel))"
            + " --effort \(shellQuote(greenlight.designEffort))\(fbs) >/dev/null"
        ssh(cmd, on: h, onExit: { [weak self] _ in
            self?.dashboardWork.building.remove(page.name)
            self?.pushBuilds()
        })
    }

    /// A newly ready web view always gets the current queue, even when the other windows already have it.
    func pushBuilds(force: Bool = true) {
        let visible = webs.filter { dashStream.isWebVisible($0) }
        guard !visible.isEmpty else {
            if force { dashboardWork.invalidatePublished() }
            return
        }
        let parallel = greenlight.designParallel
        guard dashboardWork.shouldPublish(parallel: parallel, force: force) else { return }
        let payload: [Any] = [["building": dashboardWork.building.sorted(), "parallel": parallel]]
        visible.forEach { $0.callJS("window.mc && mc.builds", payload) }
    }

    /// dash.py suggest for one workspace; every visible page gets the answer (mc.suggest), so an open hover card relabels at once.
    func suggest(_ name: String, retry: String = "") {
        guard dashboardWork.suggesting.begin(name, retry: retry) else { return }
        let h = workspaceHost(name: name)
        let fbs = fallbackCLIArgs(greenlight.activeNextFallbacks, explicit: greenlight.nextFallbacks != nil)
        defaultExecutor.run("\(pyCmd(on: h))/dash.py suggest \(shellQuote(name)) --model \(shellQuote(greenlight.nextModel)) --effort \(shellQuote(greenlight.nextEffort))\(fbs)", on: h, onFinish: { [weak self] rpc in
            guard let self else { return }
            let flight = self.dashboardWork.suggesting.finish(name)
            let result = rpc.jsonObject() ?? ["name": name, "error": noAnswer(host: h, result: rpc)]
            let explicit = !flight.ticket.isEmpty || !flight.displaced.isEmpty
            for w in self.webs where explicit || self.dashStream.isWebVisible(w) {
                w.callJS("window.mc && mc.suggest", [result, flight.ticket, flight.displaced])
            }
            for w in self.termWebs where explicit || self.dashStream.isWebVisible(w) {
                w.callJS("window.term && term.suggest", [result])  // the sidebar card's button
            }
        })
    }
}

/// One model call per workspace. A click can join that call, but only the last explicit
/// retry receives permission to run it. Passive asks never overwrite a retry ticket.
struct SuggestFlights {
    private var tickets: [String: [String]] = [:]
    var count: Int { tickets.count }
    func contains(_ name: String) -> Bool { tickets[name] != nil }
    mutating func begin(_ name: String, retry: String = "") -> Bool {
        let start = !contains(name)
        if start { tickets[name] = [] }
        if !retry.isEmpty { tickets[name]?.append(retry) }
        return start
    }
    mutating func finish(_ name: String) -> (ticket: String, displaced: [String]) {
        var clicks = tickets.removeValue(forKey: name) ?? []
        let ticket = clicks.popLast() ?? ""
        return (ticket, clicks)
    }
}

/// A background `suggest` the queue started: the key it was for, when, and consecutive attempts under that key.
struct SuggestTry {
    let key: String
    let at: Date
    let attempts: Int
    init(key: String, at: Date, attempts: Int = 1) {
        self.key = key; self.at = at; self.attempts = max(1, attempts)
    }
}
let suggestRetrySecs: TimeInterval = 600
let suggestRetrySchedule: [TimeInterval] = [600, 1800, 7200]

/// Exponential retry delay for repeated `dash.py suggest` attempts on the same key: 600s -> 1800s -> 7200s.
func suggestRetryDelay(attempts: Int) -> TimeInterval {
    let idx = min(max(0, attempts - 1), suggestRetrySchedule.count - 1)
    return suggestRetrySchedule[idx]
}

/// The queue asks again for a puck it already tried once its next step moves on (a new key), or after the exponential
/// retry delay (`600s -> 1800s -> 7200s`) under the same key: the run failed (a usage limit, a host that didn't answer),
/// since a written one makes the snapshot's `suggestion` current and the puck is no pick.
func suggestDue(_ tried: SuggestTry?, key: String, now: Date) -> Bool {
    guard let tried else { return true }
    return tried.key != key || now.timeIntervalSince(tried.at) >= suggestRetryDelay(attempts: tried.attempts)
}

/// The background `suggest` queue's pick from a snapshot puck: (its name, the key its next step is written under) when a
/// card would show that step and the snapshot has none current for it, else nil. The key is dash.py's suggest_key (what
/// the step is written from, so an agent coming and going doesn't rewrite it), or a host's older dash.py's sig. A card
/// never shows the step of a puck with a move (dash.py moves: the smart button takes its place) whose advice line is a
/// rule's, and nothing is written while its agent works or asks.
func backgroundSuggest(_ p: [String: Any]) -> (name: String, key: String)? {
    guard let name = p["name"] as? String, let key = p["suggest_key"] as? String ?? p["sig"] as? String, p["suggestion"] is NSNull,
          p["state"] as? String != "done",
          !["working", "waiting"].contains((p["agent"] as? [String: Any])?["state"] as? String ?? ""),
          name.range(of: #"^[\w.@+/-]{1,200}$"#, options: .regularExpression) != nil else { return nil }
    if let mv = p["moves"] as? [Any], !mv.isEmpty, !(p["advice"] is NSNull) { return nil }
    return (name, key)
}
