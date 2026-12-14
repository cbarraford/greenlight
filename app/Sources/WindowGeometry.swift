import AppKit
import Foundation

func floatPanel(_ size: NSSize) -> NSPanel {
    let w = NSPanel(contentRect: NSRect(origin: .zero, size: size), styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
    w.isOpaque = false
    w.backgroundColor = .clear
    w.hasShadow = true
    w.isReleasedWhenClosed = false
    w.hidesOnDeactivate = false
    return w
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
    func repoIn(_ repo: String) -> Int? {
        if let i = allP.firstIndex(where: { $0.repos.contains(repo) }) { return i }
        return allP.firstIndex { p in
            trees.contains { w in
                w["main"] as? Bool == true && w["project"] as? String == repo
                    && p.dirs.contains { d in under(w["path"] as? String ?? "", d) }
            }
        }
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
