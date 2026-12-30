import Foundation
import WebKit

/// Keep just the work eligible on the latest board. Capacity, host, model, and retry time are
/// checked at launch, including on heartbeats when a slot has opened or a retry has come due.
struct DashboardWork {
    private static func cleanField(_ raw: Any?) -> String? {
        (raw as? String).flatMap { $0.isEmpty || $0.contains("\0") ? nil : $0 }
    }

    struct Page: Equatable {
        let name: String
        let signature: String
        let path: String?
        let host: String?

        init(name: String, signature: String, path: String?, host: String?) {
            self.name = name
            self.signature = signature
            self.path = path
            self.host = host
        }

        init?(_ row: [String: Any]) {
            guard row["built"] as? Bool == false, row["state"] as? String != "done",
                  let name = row["name"] as? String, let signature = row["sig"] as? String,
                  isValidWorkspaceName(name) else { return nil }
            self.name = name
            self.signature = signature
            path = DashboardWork.cleanField(row["path"])
            host = DashboardWork.cleanField(row["_runHost"])
        }
    }

    struct SuggestItem: Equatable {
        let name: String
        let key: String
        let host: String?
        let path: String?
    }

    static func pageFlightKey(name: String, host: String?, path: String?) -> String {
        guard host != nil || path != nil else { return name }
        return "\(host ?? "")\0\(path ?? "")\0\(name)"
    }

    static func suggestFlightKey(name: String, host: String?, path: String?) -> String {
        pageFlightKey(name: name, host: host, path: path)
    }

    static func displayName(forFlightKey key: String) -> String {
        key.split(separator: "\0", omittingEmptySubsequences: false).last.map(String.init) ?? key
    }

    struct BuildingSet: Equatable {
        private var keys = Set<String>()
        var count: Int { keys.count }
        var isEmpty: Bool { keys.isEmpty }
        var names: [String] { keys.map(DashboardWork.displayName(forFlightKey:)).sorted() }

        @discardableResult
        mutating func insert(_ key: String) -> (inserted: Bool, memberAfterInsert: String) {
            keys.insert(key)
        }

        @discardableResult
        mutating func remove(_ keyOrName: String) -> String? {
            if let exact = keys.remove(keyOrName) { return exact }
            let matching = keys.filter { DashboardWork.displayName(forFlightKey: $0) == keyOrName }
            guard !matching.isEmpty else { return nil }
            for k in matching { keys.remove(k) }
            return keyOrName
        }
    }

    private var pages = [Page]()
    private var suggestions = [SuggestItem]()
    private var tried = [String: String]()
    private var suggestTried = [String: SuggestTry]()
    var building = BuildingSet()
    var suggesting = SuggestFlights()
    private var sent: (building: [String], parallel: Int)?

    var buildingNames: [String] {
        building.names
    }

    mutating func replaceRows(_ rows: [[String: Any]]) {
        pages = rows.compactMap(Page.init)
        suggestions = rows.compactMap { row in
            guard let pick = backgroundSuggest(row) else { return nil }
            let path = Self.cleanField(row["path"])
            let runHost = Self.cleanField(row["_runHost"])
            return SuggestItem(name: pick.name, key: pick.key, host: runHost, path: path)
        }
    }

    mutating func startPages(
        limit: Int,
        resolveHost: ((Page) -> String?)? = nil
    ) -> [Page] {
        var starting = [Page]()
        for page in pages {
            guard building.count < limit else { break }
            let resolvedHost: String?
            if let resolveHost {
                guard let h = resolveHost(page) else { continue }
                resolvedHost = h
            } else {
                resolvedHost = page.host
            }
            let fk = Self.pageFlightKey(name: page.name, host: resolvedHost, path: page.path)
            guard tried[fk] != page.signature, building.insert(fk).inserted else { continue }
            tried[fk] = page.signature
            starting.append(Page(name: page.name, signature: page.signature, path: page.path, host: resolvedHost))
        }
        return starting
    }

    mutating func finishPage(_ page: Page) {
        building.remove(Self.pageFlightKey(name: page.name, host: page.host, path: page.path))
    }

    mutating func dueSuggestionItems(
        now: Date,
        limit: Int = 3,
        defaultHost: String? = nil,
        resolveHost: ((SuggestItem) -> String?)? = nil
    ) -> [SuggestItem] {
        var picked = [SuggestItem]()
        var pickedKeys = Set<String>()
        for pick in suggestions {
            guard suggesting.count + picked.count < limit else { break }
            let resolvedHost: String?
            if let resolveHost {
                guard let h = resolveHost(pick) else { continue }
                resolvedHost = h
            } else {
                resolvedHost = pick.host ?? defaultHost
            }
            let fk = Self.suggestFlightKey(name: pick.name, host: resolvedHost, path: pick.path)
            guard !suggesting.contains(fk), !suggesting.contains(pick.name), !pickedKeys.contains(fk),
                  suggestDue(suggestTried[fk], key: pick.key, now: now) else { continue }
            let prev = suggestTried[fk]
            let attempts = (prev?.key == pick.key ? (prev?.attempts ?? 0) : 0) + 1
            suggestTried[fk] = SuggestTry(key: pick.key, at: now, attempts: attempts)
            pickedKeys.insert(fk)
            picked.append(SuggestItem(name: pick.name, key: pick.key, host: resolvedHost, path: pick.path))
        }
        return picked
    }

    mutating func dueSuggestions(now: Date, limit: Int = 3) -> [String] {
        dueSuggestionItems(now: now, limit: limit).map(\.name)
    }

    mutating func shouldPublish(parallel: Int, force: Bool) -> Bool {
        let names = buildingNames
        if !force, let sent, sent.parallel == parallel, sent.building == names { return false }
        sent = (names, parallel)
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

    private func resolveBackgroundHost(_ explicitHost: String?, name: String, path: String?) -> String? {
        if let explicitHost, !explicitHost.isEmpty {
            return explicitHost == host || explicitHost == "local" ? explicitHost : nil
        }
        return workspaceHost(name: name, path: path, fallback: host)
    }

    /// Launches eligible background page builds and next-step suggestions when the user is active/visible.
    func kickBackgroundWork(force: Bool = false) {
        guard force || shouldRunBackgroundWork else { return }
        let pages = dashboardWork.startPages(limit: greenlight.designParallel) { [self] page in
            resolveBackgroundHost(page.host, name: page.name, path: page.path)
        }
        for page in pages { buildPage(page) }
        pushBuilds(force: false)
        let items = dashboardWork.dueSuggestionItems(now: Date()) { [self] item in
            resolveBackgroundHost(item.host, name: item.name, path: item.path)
        }
        for item in items {
            suggest(item.name, host: item.host, path: item.path)
        }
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
        guard let h = resolveBackgroundHost(page.host, name: page.name, path: page.path) else {
            dashboardWork.finishPage(page)
            pushBuilds()
            return
        }
        let pathFlag = page.path.map { " --path \(shellQuote($0))" } ?? ""
        let fbs = fallbackCLIArgs(greenlight.activeDesignFallbacks, explicit: greenlight.designFallbacks != nil)
        let cmd = "\(pyCmd(on: h))/dash.py page \(shellQuote(page.name))\(pathFlag) --model \(shellQuote(greenlight.designModel))"
            + " --effort \(shellQuote(greenlight.designEffort))\(fbs) >/dev/null"
        ssh(cmd, on: h, onExit: { [weak self] _ in
            self?.dashboardWork.finishPage(page)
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
        let payload: [Any] = [["building": dashboardWork.buildingNames, "parallel": parallel]]
        visible.forEach { $0.callJS("window.mc && mc.builds", payload) }
    }

    /// dash.py suggest for one workspace; every visible page gets the answer (mc.suggest), so an open hover card relabels at once.
    func suggest(_ name: String, retry: String = "", host explicitHost: String? = nil, path: String? = nil) {
        let h = explicitHost ?? workspaceHost(name: name, path: path)
        let fk = DashboardWork.suggestFlightKey(name: name, host: h, path: path)
        guard dashboardWork.suggesting.begin(fk, retry: retry) else { return }
        let pathFlag = path.map { " --path \(shellQuote($0))" } ?? ""
        let fbs = fallbackCLIArgs(greenlight.activeNextFallbacks, explicit: greenlight.nextFallbacks != nil)
        defaultExecutor.run("\(pyCmd(on: h))/dash.py suggest \(shellQuote(name))\(pathFlag) --model \(shellQuote(greenlight.nextModel)) --effort \(shellQuote(greenlight.nextEffort))\(fbs)", on: h, onFinish: { [weak self] rpc in
            guard let self else { return }
            let flight = self.dashboardWork.suggesting.finish(fk)
            var result = rpc.jsonObject() ?? ["name": name, "error": noAnswer(host: h, result: rpc)]
            result["host"] = h
            if let path { result["path"] = path }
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
          isValidWorkspaceName(name) else { return nil }
    if let mv = p["moves"] as? [Any], !mv.isEmpty, !(p["advice"] is NSNull) { return nil }
    return (name, key)
}
