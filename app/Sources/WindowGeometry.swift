import AppKit
import Combine
import Foundation
import WebKit

/// Only the serial queue reads or updates the last successful replacement for each file.
final class SessionWriter: @unchecked Sendable {
    private let queue = DispatchQueue(label: "greenlight.sessionsave", qos: .utility)
    private var saved = [URL: Data]()
    private let replace: @Sendable (Data, URL) throws -> Void

    init(replace: @escaping @Sendable (Data, URL) throws -> Void = { data, url in
        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        try data.write(to: url, options: .atomic)
    }) {
        self.replace = replace
    }

    func enqueue(_ data: Data, to url: URL) {
        queue.async { [self] in
            guard saved[url] != data else { return }
            do {
                try replace(data, url)
                saved[url] = data
            } catch { return }  // Leave unchanged bytes eligible for retry.
        }
    }

    func flush() {
        dispatchPrecondition(condition: .notOnQueue(queue))
        queue.sync {}
    }
}

/// Once, on the first launch where the main Center keeps its own pick (centerOnly): it starts on the one it shared with its Basement
/// (termOnly0). Saved as an array, [] for all projects, so a key never written stays tellable from All.
func seedCenterPick(_ d: UserDefaults) {
    if d.object(forKey: "centerOnly") == nil { d.set(d.array(forKey: "termOnly0") ?? [], forKey: "centerOnly") }
}
/// pickScope's rule for a narrowed Basement (its pick on `basementHost`): Chief's scope is that pick, not its Center's, only while the
/// Basement is the floor that's up (by `upstairs`, not visibility: full screen keeps the Center visible under it), its Center is narrowed
/// too and the pick is on Chief's host. chat.py keys Chief's conversation, question and approvals on --only being there at all: no ride may flip it.
func basementScopesChief(upstairs: Bool, basementShown: Bool, centerNarrowed: Bool, chiefHost: String, basementHost: @autoclosure () -> String) -> Bool {
    !upstairs && basementShown && centerNarrowed && sameHost(basementHost(), chiefHost)
}
/// The projects a window shows (ids, "" No Man's Land); nil is all of them, the default. Never empty: none ticked, or none of the ticked
/// still among `known` (the projects listed; nil: not listed yet, keep them all), is all again. A gone one drops out of a pick that keeps others.
func livePick(_ only: [String]?, known: [String]?) -> [String]? {
    guard let only else { return nil }
    let k = known.map { ids in only.filter(ids.contains) } ?? only
    return k.isEmpty ? nil : k
}
/// A restored window's frame, kept on a screen that's still there: a monitor unplugged since quit would leave it out of reach. It stays
/// where it was while 60pt of its title bar (half its height) is on some screen; else it keeps its size (at most that screen's) and goes to the
/// middle of `screens[0]` (the main screen's visible frame). No screens (headless): unchanged.
func fitOnScreen(_ f: NSRect, screens: [NSRect]) -> NSRect {
    guard let home = screens.first else { return f }
    let bar = NSRect(x: f.minX, y: f.maxY - 24, width: f.width, height: 24)  // its title bar
    if screens.contains(where: { let i = $0.intersection(bar); return i.width >= min(60, f.width) && i.height >= 12 }) { return f }
    let w = min(f.width, home.width), h = min(f.height, home.height)
    return NSRect(x: home.midX - w / 2, y: home.midY - h / 2, width: w, height: h)
}
/// The rect in an NSWindow frame string ("x y w h screenX screenY screenW screenH "), as saved: `setFrameUsingName` rescales it
/// onto the screen with focus when that's another monitor, so a relaunch moved a window off the laptop onto the external.
func savedFrame(_ s: String?) -> NSRect? {
    let n = (s ?? "").split(separator: " ").prefix(4).compactMap { Double($0) }
    return n.count == 4 && n[2] > 0 && n[3] > 0 ? NSRect(x: n[0], y: n[1], width: n[2], height: n[3]) : nil
}
/// A new window cascaded 30pt right and down from `f`: at least `min` (a small view window's size is too small for a whole
/// Greenlight Center), at most the screen, and inside it, so ⌘N after ⌘N doesn't walk windows off the edge. No screen: just cascaded.
func cascadeFrame(_ f: NSRect, min m: NSSize, in screen: NSRect?) -> NSRect {
    var r = NSRect(x: f.minX + 30, y: 0, width: max(f.width, m.width), height: max(f.height, m.height))
    r.origin.y = f.maxY - 30 - r.height
    guard let s = screen else { return r }
    r.size = NSSize(width: min(r.width, s.width), height: min(r.height, s.height))
    r.origin.y = f.maxY - 30 - r.height
    r.origin.x = min(max(r.minX, s.minX), s.maxX - r.width)
    r.origin.y = min(max(r.minY, s.minY), s.maxY - r.height)
    return r
}
/// The frame a floor switch hands the next window: `f`, grown to its minimum `m` from the top-left corner (a window's
/// title bar stays where it was), and when it grew, shifted back inside `screen` (`f`'s own).
func sharedFrame(_ f: NSRect, min m: NSSize, in screen: NSRect? = nil) -> NSRect {
    var r = NSRect(x: f.minX, y: f.maxY - max(f.height, m.height), width: max(f.width, m.width), height: max(f.height, m.height))
    guard let s = screen, r.size != f.size else { return r }
    r.origin.x = max(min(r.minX, s.maxX - r.width), s.minX)
    r.origin.y = max(min(r.minY, s.maxY - r.height), s.minY)
    return r
}
/// Whether a dashboard window may render snapshots yet: All-projects windows don't wait; filtered ones wait until the project list is loaded
/// so the UI doesn't flash another project's hexes before narrowing to the saved pick.
func canShowDashboard(only: [String]?, projectsLoaded: Bool) -> Bool { only == nil || projectsLoaded }
/// True when a saved terminals.json payload holds at least one tab to restore at launch.
func hasSavedTermTabs(_ data: Data?) -> Bool {
    guard let data,
          let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
          let tabs = obj["tabs"] as? [Any] else { return false }
    return !tabs.isEmpty
}
/// The title-bar project chip for a window: hidden while a saved pick is still loading, instead of flashing "All projects".
func projectChip(only: [String]?, projList: [[String: Any]], projectsLoaded: Bool) -> (text: String, colors: [String]) {
    if only != nil && !projectsLoaded { return ("", []) }
    let o = projList.isEmpty ? nil : livePick(only, known: projList.compactMap { $0["id"] as? String })
    let ps = (o ?? []).compactMap { id in projList.first { $0["id"] as? String == id } }
    let names = ps.compactMap { $0["name"] as? String }.joined(separator: ", ")
    return (o == nil ? "All projects" : names.isEmpty ? "No projects" : names, o == nil ? [] : ps.compactMap { $0["color"] as? String })
}
/// Builds L1's project list (`projList`) from `projects.json` and `dash.py trees` — matching terminal.html's merge + setTitle rules.
/// Each entry has: id ("" No Man's Land last), name, color, repos, dirs, paths, busy. `fallback`: used only if `dash.py trees` failed.
func buildProjectList(saved: [[String: Any]], trees: [[String: Any]], dark: Bool, fallback: Bool = false) -> [[String: Any]] {
    struct Proj { var id: String; var name: String; var repos: [String]; var dirs: [String] }
    let nml = "No Man's Land"
    let palette = projectChipPalette(dark: dark)
    let savedProjs: [Proj] = saved.compactMap { p in
        guard let id = p["id"] as? String, !id.isEmpty,
              let repos = p["repos"] as? [String], let dirs = p["dirs"] as? [String] else { return nil }
        return Proj(id: id, name: p["name"] as? String ?? "Project", repos: repos, dirs: dirs)
    }
    var allP = savedProjs
    for w in trees {
        guard w["main"] as? Bool == true, let repo = w["project"] as? String, !repo.isEmpty,
              let raw = (w["cfg"] as? [String: Any])?["name"] as? String else { continue }
        let name = String(raw.trimmingCharacters(in: .whitespacesAndNewlines).prefix(80))
        guard !name.isEmpty, name.lowercased() != nml.lowercased(),
              !savedProjs.contains(where: { $0.repos.contains(repo) }) else { continue }
        if let i = allP.firstIndex(where: { $0.name.lowercased() == name.lowercased() }) {
            if !allP[i].repos.contains(repo) { allP[i].repos.append(repo) }
        } else {
            let slug = name.lowercased().replacingOccurrences(of: #"[^a-z0-9_]+"#, with: "_", options: .regularExpression)
            allP.append(Proj(id: "p" + String(slug.prefix(40)), name: name, repos: [repo], dirs: []))
        }
    }
    func under(_ path: String, _ dir: String) -> Bool { path == dir || path.hasPrefix(dir + "/") }
    var repoIndices = [String: Int?]()
    func repoIn(_ repo: String) -> Int? {
        if let cached = repoIndices[repo] { return cached }
        let index = allP.firstIndex(where: { $0.repos.contains(repo) }) ?? allP.firstIndex { p in
            trees.contains { w in
                w["main"] as? Bool == true && w["project"] as? String == repo
                    && p.dirs.contains { d in under(w["path"] as? String ?? "", d) }
            }
        }
        // Keep misses too. Individual worktrees can still match different folders.
        repoIndices.updateValue(index, forKey: repo)
        return index
    }
    func projIndex(_ w: [String: Any]) -> Int? {
        if let r = w["project"] as? String, !r.isEmpty, let i = repoIn(r) { return i }
        let path = w["path"] as? String ?? ""
        return allP.firstIndex { p in p.dirs.contains { d in under(path, d) } }
    }
    let indices: [Int?] = allP.indices.map { Optional($0) } + [nil]
    return indices.map { idx in
        let id = idx.map { allP[$0].id } ?? ""
        let name = idx.map { allP[$0].name } ?? nml
        let color = idx.map { palette[$0 % palette.count] } ?? projectChipNeutralHex
        if fallback && trees.isEmpty {
            let rs = idx.map { allP[$0].repos } ?? [], ps = idx.map { allP[$0].dirs } ?? []
            return ["id": id, "name": name, "color": color, "repos": rs, "dirs": ps, "paths": ps, "busy": 0]
        }
        let mine: ([String: Any]) -> Bool = { projIndex($0) == idx }
        var seenR = Set<String>(), rs = [String]()
        for w in trees {
            guard let r = w["project"] as? String, !r.isEmpty, !seenR.contains(r), repoIn(r) == idx else { continue }
            if trees.allSatisfy({ ($0["project"] as? String != r) || mine($0) }) { seenR.insert(r); rs.append(r) }
        }
        let dirs = idx.map { allP[$0].dirs } ?? []
        let paths = trees.filter(mine).compactMap { $0["path"] as? String }
        let busy = trees.filter { ($0["agent"] as? String == "working") && mine($0) }.count
        return ["id": id, "name": name, "color": color, "repos": rs, "dirs": dirs, "paths": paths, "busy": busy]
    }
}

/// Serializable rectangle for window geometry snapshots (AppKit screen coordinates, origin bottom-left).
struct RectSnap: Codable, Equatable {
    var x: Double
    var y: Double
    var width: Double
    var height: Double

    init(_ r: NSRect) {
        x = Double(r.origin.x)
        y = Double(r.origin.y)
        width = Double(r.size.width)
        height = Double(r.size.height)
    }

    init(x: Double, y: Double, width: Double, height: Double) {
        self.x = x; self.y = y; self.width = width; self.height = height
    }

    var nsRect: NSRect { NSRect(x: x, y: y, width: width, height: height) }
}

/// Snapshot of a single persistent app window's geometry, visibility, and presentation state.
struct WindowSnap: Codable, Equatable {
    var id: String
    var frame: RectSnap
    var visible: Bool
    var miniaturized: Bool
    var zoomed: Bool
    var fullScreen: Bool
    var splitPos: Double?

    init(id: String, frame: RectSnap, visible: Bool, miniaturized: Bool, zoomed: Bool, fullScreen: Bool, splitPos: Double?) {
        self.id = id; self.frame = frame; self.visible = visible
        self.miniaturized = miniaturized; self.zoomed = zoomed; self.fullScreen = fullScreen; self.splitPos = splitPos
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .id)
        frame = try c.decode(RectSnap.self, forKey: .frame)
        visible = try c.decodeIfPresent(Bool.self, forKey: .visible) ?? true
        miniaturized = try c.decodeIfPresent(Bool.self, forKey: .miniaturized) ?? false
        zoomed = try c.decodeIfPresent(Bool.self, forKey: .zoomed) ?? false
        fullScreen = try c.decodeIfPresent(Bool.self, forKey: .fullScreen) ?? false
        splitPos = try c.decodeIfPresent(Double.self, forKey: .splitPos)
    }
}

/// Active full-screen Space sharing pair: `guest` is shown over full-screen `host` inside `host`'s Space.
struct FSShareSnap: Codable, Equatable {
    var host: String
    var guest: String
}

/// Complete app-level workspace/window session snapshot, written continuously to `support/session.json`
/// so normal quits, crashes, kills, and update/deploy relaunches all bring Greenlight back as it was.
struct SessionSnap: Codable, Equatable {
    var version: Int = 1
    var mainFloor: String = "pipe"         // "greenlight" | "basement" | "pipe"
    var mainVisible: Bool = true           // false when both main Center and main Basement were closed/hidden
    var l1Floors: [String: String] = [:]   // "<l1Id>": "greenlight" | "basement" | "pipe"
    var termFloors: [String: String] = [:] // "<wid>": "basement" | "pipe"
    var windows: [WindowSnap] = []
    var order: [String] = []               // front-to-back canonical window IDs of visible/miniaturized windows
    var keyWindow: String?                 // canonical ID of the last key window
    var fsShare: FSShareSnap?
    var settingsOpen: Bool = false
    var settingsTab: String = "General"
    var inboxOpen: Bool = false

    init(version: Int = 1, mainFloor: String = "pipe", mainVisible: Bool = true,
         l1Floors: [String: String] = [:], termFloors: [String: String] = [:],
         windows: [WindowSnap] = [], order: [String] = [], keyWindow: String? = nil,
         fsShare: FSShareSnap? = nil, settingsOpen: Bool = false, settingsTab: String = "General",
         inboxOpen: Bool = false) {
        self.version = version; self.mainFloor = mainFloor; self.mainVisible = mainVisible
        self.l1Floors = l1Floors; self.termFloors = termFloors; self.windows = windows
        self.order = order; self.keyWindow = keyWindow; self.fsShare = fsShare
        self.settingsOpen = settingsOpen; self.settingsTab = settingsTab; self.inboxOpen = inboxOpen
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        version = try c.decodeIfPresent(Int.self, forKey: .version) ?? 1
        mainFloor = try c.decodeIfPresent(String.self, forKey: .mainFloor) ?? "pipe"
        mainVisible = try c.decodeIfPresent(Bool.self, forKey: .mainVisible) ?? true
        l1Floors = try c.decodeIfPresent([String: String].self, forKey: .l1Floors) ?? [:]
        termFloors = try c.decodeIfPresent([String: String].self, forKey: .termFloors) ?? [:]
        windows = try c.decodeIfPresent([WindowSnap].self, forKey: .windows) ?? []
        order = try c.decodeIfPresent([String].self, forKey: .order) ?? []
        keyWindow = try c.decodeIfPresent(String.self, forKey: .keyWindow)
        fsShare = try c.decodeIfPresent(FSShareSnap.self, forKey: .fsShare)
        settingsOpen = try c.decodeIfPresent(Bool.self, forKey: .settingsOpen) ?? false
        settingsTab = try c.decodeIfPresent(String.self, forKey: .settingsTab) ?? "General"
        inboxOpen = try c.decodeIfPresent(Bool.self, forKey: .inboxOpen) ?? false
    }
}

// MARK: - Pure Session Restoration Helpers (unit-tested in app/Tests/)

/// Valid Settings pane names; unknown or removed panes fall back quietly to `"General"`.
func validSettingsTab(_ tab: String?) -> String {
    guard let tab else { return "General" }
    let valid = Set(SettingsView.mac.map(\.0) + SettingsView.gl.map(\.0))
    return valid.contains(tab) ? tab : "General"
}

/// Valid floor name for a Center/Basement pair (`"greenlight"`, `"basement"`, `"pipe"`).
func validFloor(_ floor: String?, fallback: String = "pipe") -> String {
    guard let floor, ["greenlight", "basement", "pipe"].contains(floor) else { return fallback }
    return floor
}

/// Valid terminal-only floor (`"basement"` or `"pipe"`).
func validTermFloor(_ floor: String?, fallback: String = "pipe") -> String {
    guard let floor, ["basement", "pipe"].contains(floor) else { return fallback }
    return floor
}

/// Restores a saved window frame onto an available screen: unplugged monitors move to the main display (`screens[0]`),
/// and windows respect their current `minSize` without spilling offscreen.
func restoredWindowFrame(_ saved: NSRect, minSize: NSSize, screens: [NSRect]) -> NSRect {
    let fitted = fitOnScreen(saved, screens: screens)
    let screen = screens.first { $0.intersects(fitted) } ?? screens.first
    return sharedFrame(fitted, min: minSize, in: screen)
}

/// Clamps a Center window's docked chat split divider so neither dashboard (480pt) nor chat (320pt) collapses.
func clampedSplitPos(_ pos: Double, width: CGFloat) -> CGFloat {
    let hi = max(480, width - 1 - 320)  // thin divider, then chat
    return min(max(CGFloat(pos), 480), hi)
}

/// Computes the front-to-back window ordering for restoration: preserves `order`, appends any visible window
/// missing from `order`, deduplicates, drops unknown/hidden windows, and excludes `share.guest` (which joins
/// `share.host` after `host` finishes entering full screen).
func orderedRestoreIds(order: [String], windows: [WindowSnap], share: FSShareSnap?) -> [String] {
    let visibleById = Dictionary(windows.filter(\.visible).map { ($0.id, $0) }, uniquingKeysWith: { a, _ in a })
    let guestId: String? = {
        guard let sh = share,
              let h = visibleById[sh.host], h.fullScreen,
              visibleById[sh.guest] != nil,
              sh.host != sh.guest else { return nil }
        return sh.guest
    }()
    var out = [String]()
    var seen = Set<String>()
    for id in order where visibleById[id] != nil && id != guestId && !seen.contains(id) {
        seen.insert(id); out.append(id)
    }
    for w in windows where w.visible && w.id != guestId && !seen.contains(w.id) {
        seen.insert(w.id); out.append(w.id)
    }
    return out
}

/// Validates a dashboard state payload for persistence: must be a valid JSON dictionary within the byte cap.
func isValidDashStatePayload(_ state: [String: Any], maxBytes: Int = 524_288) -> Bool {
    guard JSONSerialization.isValidJSONObject(state),
          let data = try? JSONSerialization.data(withJSONObject: state) else { return false }
    return data.count <= maxBytes
}

// MARK: - App Session & Dashboard View State Persistence

extension App {
    var sessionFile: URL { sessionDir.appendingPathComponent("session.json") }
    var dashStateFile: URL { sessionDir.appendingPathComponent("dash-state.json") }

    /// Single source of truth enumerating all instantiated tracked windows for capture, lookup, and restore.
    func trackedWindows() -> [(id: String, w: NSWindow, split: NSSplitView?, paneShown: Bool)] {
        var out = [(id: String, w: NSWindow, split: NSSplitView?, paneShown: Bool)]()
        if let mainWin = primaryCenter.loadedWindow {
            out.append((primaryCenter.sessionKey, mainWin, primaryCenter.split, primaryCenter.paneShown && !primaryCenter.chatSlot.isHidden))
        }
        if let tw0 = termWins[0] { out.append(("term:0", tw0, nil, false)) }
        if let mainChat = primaryCenter.chatWindow { out.append((primaryCenter.chatSessionKey, mainChat, nil, false)) }
        if settingsWindowLoaded { out.append(("settings", settingsWindow, nil, false)) }
        for l in secondaryCenters {
            out.append((l.sessionKey, l.window, l.split, l.paneShown && !l.chatSlot.isHidden))
            if let cw = l.chatWindow { out.append((l.chatSessionKey, cw, nil, false)) }
            if let tid = l.tid, let bw = termWins[tid] { out.append(("l1:\(l.id):basement", bw, nil, false)) }
        }
        for wid in termWins.keys.sorted() where wid != 0 && basementOwner(wid) == nil {
            if let w = termWins[wid] { out.append(("term:\(wid)", w, nil, false)) }
        }
        for v in viewWindows.keys.sorted() {
            if let w = viewWindows[v] { out.append(("view:\(v)", w, nil, false)) }
        }
        return out
    }

    /// Canonical relaunch ID for any tracked window, or `nil` for transient panels (palette, hover tooltip, ride).
    func sessionWinId(for w: NSWindow?) -> String? {
        guard let w else { return nil }
        return trackedWindows().first { $0.w === w }?.id
    }

    /// Canonical dashboard state key for a Center or detached view `WKWebView`, or `nil` for unknown/closing views.
    func dashStateKey(for web: WKWebView) -> String? {
        if let c = allCenters.first(where: { $0.owns(web: web) }) { return c.sessionKey }
        if let v = viewWindows.first(where: { $0.value.contentView === web })?.key { return "view:\(v)" }
        return nil
    }

    func loadedDashboardWebs() -> [WKWebView] {
        allCenters.compactMap(\.loadedWeb) + viewWindows.values.compactMap { $0.contentView as? WKWebView }
    }

    /// Tracks non-zoomed, non-full-screen frames so zoomed windows restore their exact unzoomed frame + zoom state.
    func noteNormalFrame(_ w: NSWindow) {
        guard sessionWinId(for: w) != nil else { return }
        guard !w.styleMask.contains(.fullScreen), !w.isZoomed, !w.isMiniaturized, fsShare?.guest !== w else { return }
        preZoomFrames[ObjectIdentifier(w)] = w.frame
    }

    /// Updates `lastKeyWindowId` whenever a tracked window becomes key (so focus survives `make restart` or quit from another app).
    func noteKeyWindow(_ w: NSWindow) {
        guard let id = sessionWinId(for: w) else { return }
        if lastKeyWindowId != id {
            lastKeyWindowId = id
            scheduleSessionSave()
        }
    }

    /// Captures a single window's snapshot using its pre-fullscreen / pre-share / pre-zoom frame.
    func captureWindowSnap(id: String, w: NSWindow, split: NSSplitView? = nil, paneShown: Bool = false) -> WindowSnap {
        let oid = ObjectIdentifier(w)
        let isFS = w.styleMask.contains(.fullScreen)
        let isGuest = fsShare?.guest === w
        let isZoom = !isFS && !isGuest && w.isZoomed
        let isMin = w.isMiniaturized || pendingMinimize.contains(oid)
        let normalFrame: NSRect
        if let rf = restoreFrames[oid] {
            normalFrame = rf
        } else if isFS {
            normalFrame = preFullScreen[oid] ?? preZoomFrames[oid] ?? w.frame
        } else if isGuest, let sh = fsShare {
            normalFrame = sh.frame
        } else if let pending = pendingRestoreShare, pending.guest === w {
            normalFrame = pending.frame
        } else if isZoom {
            normalFrame = preZoomFrames[oid] ?? w.frame
        } else {
            normalFrame = w.frame
        }
        var splitPos: Double? = nil
        if let split, paneShown, let left = split.arrangedSubviews.first, left.frame.width >= 400 {
            splitPos = Double(left.frame.width.rounded())
        }
        let pendingGuest = pendingRestoreShare?.guest === w
        return WindowSnap(
            id: id,
            frame: RectSnap(normalFrame),
            visible: w.isVisible || isMin || pendingGuest,
            miniaturized: isMin,
            zoomed: isZoom,
            fullScreen: isFS || pendingFSHosts.contains(oid),
            splitPos: splitPos
        )
    }

    /// Captures the full live session snapshot across all open and hidden tracked windows.
    func captureSessionSnap() -> SessionSnap {
        var snaps = [WindowSnap]()
        var seenIds = Set<String>()
        for entry in trackedWindows() where !seenIds.contains(entry.id) {
            seenIds.insert(entry.id)
            snaps.append(captureWindowSnap(id: entry.id, w: entry.w, split: entry.split, paneShown: entry.paneShown))
        }
        var l1Floors = [String: String]()
        for l in secondaryCenters {
            if let tid = l.tid, termWins[tid] != nil, l.down {
                let tf = floors[tid]?.at == "basement" ? "basement" : (pendingFloor[tid] ?? "pipe")
                l1Floors["\(l.id)"] = validTermFloor(tf)
            } else {
                l1Floors["\(l.id)"] = "greenlight"
            }
        }
        var termFloors = [String: String]()
        for wid in termWins.keys.sorted() where wid != 0 && basementOwner(wid) == nil {
            let tf = floors[wid]?.at == "basement" ? "basement" : (pendingFloor[wid] ?? "pipe")
            termFloors["\(wid)"] = validTermFloor(tf)
        }

        // Preserve frames of any previously-saved main/term:0 window that was never instantiated during this run
        if let prev = lastRestoredSession {
            for old in prev.windows where (old.id == "main" || old.id == "term:0") && !seenIds.contains(old.id) {
                seenIds.insert(old.id)
                var kept = old
                kept.visible = false; kept.miniaturized = false; kept.fullScreen = false
                snaps.append(kept)
            }
        }

        var order = [String]()
        var seen = Set<String>()
        for w in NSApp.orderedWindows {
            guard let id = sessionWinId(for: w), (w.isVisible || w.isMiniaturized), !seen.contains(id) else { continue }
            seen.insert(id); order.append(id)
        }
        for s in snaps where s.visible && !seen.contains(s.id) {
            seen.insert(s.id); order.append(s.id)
        }

        let shareSnap: FSShareSnap? = {
            if let sh = fsShare, let h = sessionWinId(for: sh.host), let g = sessionWinId(for: sh.guest), h != g {
                return FSShareSnap(host: h, guest: g)
            }
            if let sh = pendingRestoreShare, let h = sessionWinId(for: sh.host), let g = sessionWinId(for: sh.guest), h != g {
                return FSShareSnap(host: h, guest: g)
            }
            return nil
        }()

        let mainFloor: String = upstairs ? "greenlight" : (wantFloor ?? (termSide ? "basement" : "pipe"))
        let mainWinVisible = (windowLoaded && (window.isVisible || window.isMiniaturized))
        let term0Visible = (termWins[0].map { $0.isVisible || $0.isMiniaturized } ?? false)
        let mainVisible = mainWinVisible || term0Visible

        let activeKey = NSApp.keyWindow.flatMap { sessionWinId(for: $0) }
        let keyId: String? = {
            if let k = activeKey, order.contains(k) { return k }
            if let k = lastKeyWindowId, order.contains(k) { return k }
            return order.first
        }()

        return SessionSnap(
            version: 1,
            mainFloor: validFloor(mainFloor),
            mainVisible: mainVisible,
            l1Floors: l1Floors,
            termFloors: termFloors,
            windows: snaps,
            order: order,
            keyWindow: keyId,
            fsShare: shareSnap,
            settingsOpen: greenlight.settingsOpen,
            settingsTab: validSettingsTab(greenlight.settingsTab),
            inboxOpen: greenlight.inboxOpen
        )
    }

    /// Schedules a coalesced atomic write of `support/session.json` so crashes/kills never lose state.
    func scheduleSessionSave() {
        guard !restoringSession, !selftest, !unittest, !NSApp.isHidden else { return }
        sessionSaveWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self, !self.restoringSession, !NSApp.isHidden else { return }
            self.sessionSaveWork = nil
            self.writeSessionSnap()
        }
        sessionSaveWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.2, execute: work)
    }

    /// Synchronously captures and flushes `session.json` and `dash-state.json` (called before `dropShare()` on quit).
    func flushSessionState() {
        guard !selftest, !unittest else { return }
        flushSessionState(isHidden: NSApp.isHidden)
    }

    func flushSessionState(isHidden: Bool) {
        sessionSaveWork?.cancel(); sessionSaveWork = nil
        if !restoringSession && !isHidden {
            writeSessionSnap()
        }
        dashStateSaveWork?.cancel(); dashStateSaveWork = nil
        writeDashStates()
        sessionWriter.flush()
    }

    func writeSessionSnap() {
        let enc = JSONEncoder()
        enc.outputFormatting = [.sortedKeys]
        guard let data = try? enc.encode(captureSessionSnap()) else { return }
        sessionWriter.enqueue(data, to: sessionFile)
    }

    /// Loads `support/session.json` if present and valid; returns `nil` on first launch or corrupt data.
    func loadSessionState() -> SessionSnap? {
        guard let data = try? Data(contentsOf: sessionFile),
              let snap = try? JSONDecoder().decode(SessionSnap.self, from: data),
              snap.version >= 1 else { return nil }
        return snap
    }

    // MARK: - Per-Window Dashboard State (`support/dash-state.json`)

    func loadDashStatesFromDisk() {
        guard !dashStatesLoaded else { return }
        dashStatesLoaded = true
        guard let data = try? Data(contentsOf: dashStateFile),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: [String: Any]] else {
            dashStates = [:]
            return
        }
        dashStates = obj
    }

    func dashStateFor(web: WKWebView) -> [String: Any]? {
        loadDashStatesFromDisk()
        guard let key = dashStateKey(for: web) else { return nil }
        return dashStates[key]
    }

    func saveDashState(for web: WKWebView, state: [String: Any]) {
        guard !selftest, !unittest else { return }
        recordDashState(for: web, state: state)
    }

    func recordDashState(for web: WKWebView, state: [String: Any]) {
        guard let key = dashStateKey(for: web), isValidDashStatePayload(state) else { return }
        loadDashStatesFromDisk()
        dashStates[key] = state
        scheduleDashStateWrite()
    }

    /// Flushes pending JS dashboard state from loaded dashboard WebViews before Quit tears them down.
    func beginQuitDashFlush(for app: NSApplication) -> NSApplication.TerminateReply {
        beginQuitDashFlush(reply: { app.reply(toApplicationShouldTerminate: $0) })
    }

    func beginQuitDashFlush(
        query: ((WKWebView, @escaping ([String: Any]?) -> Void) -> Void)? = nil,
        reply: @escaping (Bool) -> Void
    ) -> NSApplication.TerminateReply {
        beginQuitDashFlush(
            webs: loadedDashboardWebs(),
            timeout: 0.5,
            query: query ?? { web, done in
                web.callJS("window.mc?.flushState") { val, _ in done(val as? [String: Any]) }
            },
            save: { [weak self] web, state in
                self?.saveDashState(for: web, state: state)
            },
            reply: reply
        )
    }

    func beginQuitDashFlush(
        webs: [WKWebView],
        timeout: TimeInterval,
        query: (WKWebView, @escaping ([String: Any]?) -> Void) -> Void,
        save: ((WKWebView, [String: Any]) -> Void)? = nil,
        reply: @escaping (Bool) -> Void
    ) -> NSApplication.TerminateReply {
        guard !restoringSession else { return .terminateNow }
        if quitDashFlushPending { return .terminateLater }
        guard !webs.isEmpty else { return .terminateNow }
        quitDashFlushPending = true
        final class Gate: @unchecked Sendable {
            var remaining: Int
            var replied = false
            var timeoutTimer: Timer?
            init(remaining: Int) { self.remaining = remaining }
        }
        let gate = Gate(remaining: webs.count)
        let finish = { [weak self] in
            guard !gate.replied else { return }
            gate.replied = true
            gate.timeoutTimer?.invalidate(); gate.timeoutTimer = nil
            self?.quitDashFlushPending = false
            reply(true)
        }
        // Schedule timeout and completions on RunLoop.main (.common) rather than DispatchQueue.main:
        // AppKit runs a nested modal run loop during .terminateLater, so DispatchQueue.main blocks
        // would deadlock when NSApp.terminate(nil) is invoked from an executing main-queue block.
        let timer = Timer(timeInterval: timeout, repeats: false) { _ in finish() }
        gate.timeoutTimer = timer
        RunLoop.main.add(timer, forMode: .common)
        for web in webs {
            query(web) { [weak self] state in
                let mainLoop = CFRunLoopGetMain()
                CFRunLoopPerformBlock(mainLoop, CFRunLoopMode.commonModes.rawValue) {
                    guard !gate.replied else { return }
                    if let self, let state {
                        if let save { save(web, state) } else { self.recordDashState(for: web, state: state) }
                    }
                    gate.remaining -= 1
                    if gate.remaining == 0 { finish() }
                }
                CFRunLoopWakeUp(mainLoop)
            }
        }
        return .terminateLater
    }

    func removeDashState(key: String) {
        loadDashStatesFromDisk()
        guard dashStates.removeValue(forKey: key) != nil else { return }
        scheduleDashStateWrite()
    }

    private func scheduleDashStateWrite() {
        dashStateSaveWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self else { return }
            self.dashStateSaveWork = nil
            self.writeDashStates()
        }
        dashStateSaveWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.15, execute: work)
    }

    func writeDashStates() {
        guard dashStatesLoaded,
              JSONSerialization.isValidJSONObject(dashStates),
              let data = try? JSONSerialization.data(withJSONObject: dashStates, options: [.sortedKeys]) else { return }
        sessionWriter.enqueue(data, to: dashStateFile)
    }

    // MARK: - Session Restoration on Launch

    /// Registers window/split/settings/inbox observers so state saves continuously as it changes.
    func installSessionObservers() {
        let nc = NotificationCenter.default
        let geomNotes: [Notification.Name] = [
            NSWindow.didMoveNotification,
            NSWindow.didResizeNotification,
            NSWindow.didEndLiveResizeNotification,
            NSWindow.didMiniaturizeNotification,
            NSWindow.didDeminiaturizeNotification,
            NSWindow.didEnterFullScreenNotification,
            NSWindow.didExitFullScreenNotification,
            NSWindow.willCloseNotification,
        ]
        for name in geomNotes {
            nc.addObserver(forName: name, object: nil, queue: .main) { [weak self] n in
                guard let self, let w = n.object as? NSWindow, self.sessionWinId(for: w) != nil else { return }
                if name == NSWindow.didMoveNotification || name == NSWindow.didResizeNotification || name == NSWindow.didEndLiveResizeNotification {
                    self.noteNormalFrame(w)
                } else if name == NSWindow.didMiniaturizeNotification || name == NSWindow.didDeminiaturizeNotification {
                    self.pendingMinimize.remove(ObjectIdentifier(w))
                } else if name == NSWindow.willCloseNotification {
                    let oid = ObjectIdentifier(w)
                    self.preZoomFrames[oid] = nil
                    self.preFullScreen[oid] = nil
                    self.pendingMinimize.remove(oid)
                }
                self.scheduleSessionSave()
            }
        }
        // Snapshot open windows right before ⌘H / NSApp.hide makes every NSWindow report isVisible == false.
        nc.addObserver(forName: NSApplication.willHideNotification, object: nil, queue: .main) { [weak self] _ in
            guard let self, !self.restoringSession, !selftest, !unittest else { return }
            self.sessionSaveWork?.cancel(); self.sessionSaveWork = nil
            self.writeSessionSnap()
        }
        sessionSubs.removeAll()
        greenlight.settings.$settingsOpen.dropFirst().receive(on: RunLoop.main).sink { [weak self] _ in self?.scheduleSessionSave() }.store(in: &sessionSubs)
        greenlight.settings.$settingsTab.dropFirst().receive(on: RunLoop.main).sink { [weak self] _ in self?.scheduleSessionSave() }.store(in: &sessionSubs)
        greenlight.$inboxOpen.dropFirst().receive(on: RunLoop.main).sink { [weak self] _ in self?.scheduleSessionSave() }.store(in: &sessionSubs)
    }

    /// Restores every saved window, floor, view, geometry, min/zoom/full-screen state, guest share,
    /// stacking order, key window, Settings pane, and Inbox state from `snap`.
    func restoreSession(_ snap: SessionSnap) {
        restoringSession = true
        lastRestoredSession = snap
        let screens = NSScreen.screens.map(\.visibleFrame)
        var byId = Dictionary(snap.windows.map { ($0.id, $0) }, uniquingKeysWith: { a, _ in a })

        // 1. Detached views (quietly, without ordering front yet)
        for v in detached where App.viewTitles[v] != nil {
            detach(v, present: false)
        }

        // 2. Standalone terminal windows (remembering Basement vs Pipe floor)
        for d in ud.array(forKey: "termWindows") as? [[String: Any]] ?? [] {
            guard let id = d["id"] as? Int, id > 0, d["l1"] == nil else { continue }
            if let tf = snap.termFloors["\(id)"] {
                pendingFloor[id] = validTermFloor(tf)
            }
            let w = makeTermWindow(id, only: termOnly(id))
            if byId["term:\(id)"]?.miniaturized != true, let web = w.contentView as? WKWebView { revealOnPaint(w, web) }
        }

        // 3. Extra Center windows (l1Windows) and any L1 Basement that was active or sharing full screen
        let savedL1s = ud.array(forKey: "l1Windows") as? [[String: Any]] ?? []
        for d in savedL1s {
            guard let id = d["id"] as? Int, id > 0 else { continue }
            let l = makeL1(id, only: livePick(d["only"] as? [String], known: nil), present: false)
            let floor = validFloor(snap.l1Floors["\(id)"], fallback: "greenlight")
            let baseId = "l1:\(id):basement"
            let needBase = floor != "greenlight"
                || snap.fsShare?.host == baseId
                || snap.fsShare?.guest == baseId
                || (byId[baseId]?.visible == true)
            if needBase {
                let bFloor = floor != "greenlight" ? floor : "basement"
                let (bw, _) = l1Basement(l, floor: bFloor)
                l.down = (floor != "greenlight")
                if byId[baseId]?.miniaturized != true, let web = bw.contentView as? WKWebView { revealOnPaint(bw, web) }
            } else {
                l.down = false
                if byId["l1:\(id)"]?.miniaturized != true { revealOnPaint(l.window, l.web) }
            }
        }

        // 4. Main Center & Main Basement floor setup
        let mainFloor = validFloor(snap.mainFloor, fallback: greenlight.termOpens)
        upstairs = (mainFloor == "greenlight")
        let needMainCenter = snap.mainVisible && upstairs
            || snap.fsShare?.host == "main"
            || snap.fsShare?.guest == "main"
            || (byId["main"]?.visible == true)
            || snap.inboxOpen
        let needMainTerm = snap.mainVisible && !upstairs
            || snap.fsShare?.host == "term:0"
            || snap.fsShare?.guest == "term:0"
            || (byId["term:0"]?.visible == true)

        if !upstairs {
            let tf = validTermFloor(mainFloor, fallback: "pipe")
            wantFloor = tf
            termSide = (tf == "basement")
        }
        if needMainCenter {
            _ = window
            placeChat(present: false)
            if byId["main"]?.miniaturized != true { revealOnPaint(window, fluid) }
        }
        if needMainTerm {
            _ = termWindow
            if byId["term:0"]?.miniaturized != true, let web = termWindow.contentView as? WKWebView { revealOnPaint(termWindow, web) }
            wantTrees(.visit)
        }
        // Main popped-out chat window (even when launching into Basement/Pipe)
        if greenlight.chatOut && !chatHidden {
            _ = window
            placeChat(present: false)
        }

        // 5. Settings pane & Inbox state
        greenlight.settingsTab = validSettingsTab(snap.settingsTab)
        if snap.settingsOpen {
            _ = settingsWindow
            greenlight.settingsOpen = true
        }
        if snap.inboxOpen && needMainCenter {
            greenlight.inboxOpen = true
        }

        // 6. Map canonical IDs to live NSWindow instances & apply frames + split dividers
        let tracked = trackedWindows()
        let liveWindows = Dictionary(tracked.map { ($0.id, $0.w) }, uniquingKeysWith: { a, _ in a })
        var effectiveSnaps = snap.windows.filter { liveWindows[$0.id] != nil }

        for entry in tracked {
            if let ws = byId[entry.id] {
                applyWindowFrame(entry.w, snap: ws, screens: screens, split: entry.split, paneShown: entry.paneShown)
            } else if entry.id.hasPrefix("l1:") || entry.id.hasPrefix("term:") && entry.id != "term:0" || entry.id.hasPrefix("view:") {
                // Window existed in ud (l1Windows/termWindows/detached) before session.json's 0.2s debounce landed: never leave it invisible.
                let fallback = WindowSnap(id: entry.id, frame: RectSnap(entry.w.frame), visible: true, miniaturized: false, zoomed: false, fullScreen: false, splitPos: nil)
                byId[entry.id] = fallback
                effectiveSnaps.append(fallback)
            }
        }

        // 7. Determine valid full-screen Space share (if host & guest both exist and host was full-screen)
        var validShare: (hostId: String, host: NSWindow, guestId: String, guest: NSWindow, guestFrame: NSRect)? = nil
        if let sh = snap.fsShare,
           let hs = byId[sh.host], hs.fullScreen, hs.visible,
           let gs = byId[sh.guest], gs.visible,
           let hw = liveWindows[sh.host], let gw = liveWindows[sh.guest], hw !== gw {
            let gf = restoredWindowFrame(gs.frame.nsRect, minSize: gw.minSize, screens: screens)
            validShare = (sh.host, hw, sh.guest, gw, gf)
        }

        // 8. Order windows back-to-front in exact saved stacking order, applying zoom & minimize
        let frontToBack = orderedRestoreIds(
            order: snap.order,
            windows: effectiveSnaps,
            share: validShare.map { FSShareSnap(host: $0.hostId, guest: $0.guestId) }
        )

        var fsHosts = [NSWindow]()
        var toMinimize = [NSWindow]()
        var prevWin: NSWindow? = nil
        /// macOS pulls a window that hangs off the screen onto it as it first shows: put it back where it was left.
        func show(_ w: NSWindow, _ order: () -> Void) {
            let f = w.frame
            order()
            if w.frame != f { w.setFrame(f, display: false) }
        }

        for id in frontToBack.reversed() {
            guard let w = liveWindows[id], let ws = byId[id] else { continue }
            if uitest { w.ignoresMouseEvents = true }
            if ws.miniaturized {
                show(w) { w.orderBack(nil) }
                if ws.zoomed && !w.isZoomed { w.zoom(nil) }
                toMinimize.append(w)
                continue
            }
            show(w) {
                if let prev = prevWin {
                    w.order(.above, relativeTo: prev.windowNumber)
                } else if uitest {
                    w.orderBack(nil)
                } else {
                    w.orderFront(nil)
                }
            }
            prevWin = w
            if ws.fullScreen {
                fsHosts.append(w)
            } else if ws.zoomed && !w.isZoomed {
                w.zoom(nil)
            }
        }

        // 9. Focus the saved key window (if visible and not miniaturized)
        let resolvedKeyId: String? = {
            if let k = snap.keyWindow, liveWindows[k] != nil, let ws = byId[k], ws.visible, !ws.miniaturized { return k }
            return frontToBack.first { byId[$0]?.miniaturized != true }
        }()
        lastKeyWindowId = resolvedKeyId
        if let k = resolvedKeyId, let kw = liveWindows[k], validShare?.guestId != k {
            if !uitest {
                if frontToBack.first == k { kw.makeKeyAndOrderFront(nil) } else { kw.makeKey() }
                NSApp.activate(ignoringOtherApps: true)
            } else if NSApp.isActive {
                kw.makeKey()
            }
        }

        // 10. Miniaturize minimized windows asynchronously after applicationDidFinishLaunching commits orderBack,
        // with a short retry in case macOS drops the first transition during launch activation or full-screen entry.
        if !toMinimize.isEmpty {
            pendingMinimize = Set(toMinimize.map { ObjectIdentifier($0) })
            DispatchQueue.main.async { [weak self] in
                self?.miniaturizePending(toMinimize)
            }
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) { [weak self] in
                self?.miniaturizePending(toMinimize)
            }
        }

        // 11. Re-enter full screen (and reattach any full-screen guest once its host finishes entering)
        if !fsHosts.isEmpty {
            pendingFSHosts = Set(fsHosts.map { ObjectIdentifier($0) })
            if let sh = validShare {
                pendingRestoreShare = (host: sh.host, guest: sh.guest, frame: sh.guestFrame)
            }
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                if uitest {
                    if NSApp.activationPolicy() != .regular { NSApp.setActivationPolicy(.regular) }
                    NSApp.activate(ignoringOtherApps: true)
                }
                for hw in fsHosts where !hw.styleMask.contains(.fullScreen) {
                    hw.toggleFullScreen(nil)
                }
                // Fallback if macOS refuses full-screen entry (e.g., locked display): never leave guest invisible or restoring stuck
                DispatchQueue.main.asyncAfter(deadline: .now() + 6.0) { [weak self] in
                    guard let self else { return }
                    if let cur = self.pendingRestoreShare {
                        self.pendingRestoreShare = nil
                        if cur.host.styleMask.contains(.fullScreen) {
                            self.joinShare(cur.guest, host: cur.host, restoreFrame: cur.frame)
                            self.presentWindow(cur.guest)
                        } else {
                            cur.guest.setFrame(cur.frame, display: true)
                            self.presentWindow(cur.guest)
                        }
                    }
                    self.pendingFSHosts.removeAll()
                    self.pendingMinimize.removeAll()
                    if self.restoringSession {
                        self.restoringSession = false
                        self.scheduleSessionSave()
                    }
                }
            }
        }

        // 12. Idle-prewarm main Center when launching on Basement/Pipe (if not loaded yet)
        if !uitest && !selftest && devDir == nil && !windowLoaded && snap.mainVisible && !upstairs {
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { [weak self] in _ = self?.window }
        }
        tick()

        // Allow saving once the initial launch layout has settled (full-screen restores clear this in didEnterFullScreenNotification)
        if fsHosts.isEmpty {
            let settle = toMinimize.isEmpty ? 0.5 : 0.9
            DispatchQueue.main.asyncAfter(deadline: .now() + settle) { [weak self] in
                guard let self else { return }
                self.pendingMinimize.removeAll()
                self.restoringSession = false
                self.scheduleSessionSave()
            }
        }
    }

    func miniaturizePending(_ wins: [NSWindow]) {
        for w in wins where pendingMinimize.contains(ObjectIdentifier(w)) {
            if w.isMiniaturized {
                pendingMinimize.remove(ObjectIdentifier(w))
            } else {
                w.miniaturize(nil)
            }
        }
    }

    private func applyWindowFrame(_ w: NSWindow, snap: WindowSnap, screens: [NSRect], split: NSSplitView? = nil, paneShown: Bool = false) {
        let target = restoredWindowFrame(snap.frame.nsRect, minSize: w.minSize, screens: screens)
        w.setFrame(target, display: false)
        preZoomFrames[ObjectIdentifier(w)] = target
        if let split, paneShown, let pos = snap.splitPos {
            split.layoutSubtreeIfNeeded()
            split.setPosition(clampedSplitPos(pos, width: split.bounds.width), ofDividerAt: 0)
        }
    }
}
