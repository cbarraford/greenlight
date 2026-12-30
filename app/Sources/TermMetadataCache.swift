import AppKit
import Foundation
import os

/// Off-main-thread pre-warmed cache for `loadTerm` / `termTheme` metadata: Ghostty config (+ its resolved
/// theme file, validated by cheap `stat()` keys so unchanged reads skip file I/O and theme-directory scans)
/// and the installed editors (`NSWorkspace.urlForApplication`, 60s TTL refreshed off MainActor).
final class TermMetadataCache: Sendable {
    struct EditorInfo: Equatable, Sendable {
        let bid: String
        let url: URL
        let name: String
    }

    struct StatTuple: Equatable, Sendable {
        let ino: UInt64
        let mtimeSec: Int
        let mtimeNsec: Int
        let size: Int64
    }

    private struct State: Sendable {
        var ghosttyLoaded = false
        var ghosttyHome = ""
        var ghosttyConfigSig = ""
        var ghosttyThemeName: String?
        var ghosttyThemePath: String?
        var ghosttyThemeStat: StatTuple?
        var ghosttyThemeDirStats: [StatTuple?] = []
        var ghosttyVal: [String: String] = [:]
        var ghosttyRefreshing = false

        var editorLoaded = false
        var editorAt: Date = .distantPast
        var editorVal: [EditorInfo] = []
        var editorRefreshing = false
        var editorWaiters: [@Sendable ([EditorInfo]) -> Void] = []
    }

    private let state = OSAllocatedUnfairLock(initialState: State())
    private let q = DispatchQueue(label: "greenlight.termmeta", qos: .utility)
    private let builtinThemesDir: String
    private let editorResolver: @Sendable () -> [EditorInfo]
    static let editorTTL: TimeInterval = 60

    init(builtinThemesDir: String = "/Applications/Ghostty.app/Contents/Resources/ghostty/themes",
         editorResolver: @escaping @Sendable () -> [EditorInfo] = { TermMetadataCache.resolveEditors() }) {
        self.builtinThemesDir = builtinThemesDir
        self.editorResolver = editorResolver
    }

    private static func statTuple(_ path: String) -> StatTuple? {
        guard let k = fileStatKey(path) else { return nil }
        return StatTuple(ino: k.ino, mtimeSec: k.mtimeSec, mtimeNsec: k.mtimeNsec, size: k.size)
    }

    private static func ghosttyConfigPaths(home: String) -> [String] {
        ["\(home)/.config/ghostty/config", "\(home)/Library/Application Support/com.mitchellh.ghostty/config"]
    }

    private static func ghosttyConfigSignature(home: String) -> String {
        home + "|" + ghosttyConfigPaths(home: home).map { p in
            if let k = fileStatKey(p) { return "\(k.ino):\(k.mtimeSec).\(k.mtimeNsec):\(k.size)" }
            return "-"
        }.joined(separator: "|")
    }

    private static func ghosttyThemeDirs(home: String, builtinThemesDir: String) -> [String] {
        ["\(home)/.config/ghostty/themes", builtinThemesDir]
    }

    private static func themeFileUnchanged(home: String, builtinThemesDir: String, themeName: String?, themePath: String?, themeStat: StatTuple?, themeDirStats: [StatTuple?]) -> Bool {
        guard let themeName, !themeName.isEmpty else { return true }
        let curDirStats = ghosttyThemeDirs(home: home, builtinThemesDir: builtinThemesDir).map { statTuple($0) }
        guard curDirStats == themeDirStats else { return false }
        if let themePath {
            return statTuple(themePath) == themeStat
        }
        return true
    }

    /// Parses Ghostty config files plus the referenced theme file (pure, safe off MainActor).
    static func parseGhosttyLook(home: String, builtinThemesDir: String = "/Applications/Ghostty.app/Contents/Resources/ghostty/themes") -> (sig: String, themeName: String?, themePath: String?, themeStat: StatTuple?, themeDirStats: [StatTuple?], val: [String: String]) {
        let paths = ghosttyConfigPaths(home: home)
        let sig = ghosttyConfigSignature(home: home)
        func lines(_ path: String) -> [(String, String)] {
            ((try? String(contentsOfFile: path, encoding: .utf8)) ?? "").split(separator: "\n").compactMap { l in
                let l = l.trimmingCharacters(in: .whitespaces)
                guard !l.hasPrefix("#"), let eq = l.firstIndex(of: "=") else { return nil }
                var v = l[l.index(after: eq)...].trimmingCharacters(in: .whitespaces)
                if v.count > 1, v.hasPrefix("\""), v.hasSuffix("\"") { v = String(v.dropFirst().dropLast()) }  // Ghostty takes values quoted or not
                return (l[..<eq].trimmingCharacters(in: .whitespaces), v)
            }
        }
        let cfg = paths.flatMap(lines)
        var all = cfg
        var resolvedThemeName: String?
        var resolvedThemePath: String?
        let dirs = ghosttyThemeDirs(home: home, builtinThemesDir: builtinThemesDir)
        var themeDirStats: [StatTuple?] = []
        if var name = cfg.last(where: { $0.0 == "theme" })?.1 {
            if name.contains(":") {  // light:A,dark:B
                let parts = Dictionary(name.split(separator: ",").compactMap { p -> (String, String)? in
                    let kv = p.split(separator: ":", maxSplits: 1).map { $0.trimmingCharacters(in: .whitespaces) }
                    return kv.count == 2 ? (kv[0], kv[1]) : nil
                }, uniquingKeysWith: { a, _ in a })
                name = parts["dark"] ?? parts.values.first ?? name
            }
            resolvedThemeName = name
            themeDirStats = dirs.map { statTuple($0) }
            let file = dirs.lazy.compactMap { d in
                let direct = "\(d)/\(name)"
                if FileManager.default.fileExists(atPath: direct) { return direct }
                return (try? FileManager.default.contentsOfDirectory(atPath: d))?.first { $0.lowercased() == name.lowercased() }.map { "\(d)/\($0)" }
            }.first
            resolvedThemePath = file
            all = (file.map(lines) ?? []) + cfg  // the config's own lines win
        }
        let ansi = ["black", "red", "green", "yellow", "blue", "magenta", "cyan", "white"]
        let keys = ["background": "background", "foreground": "foreground", "cursor-color": "cursor", "cursor-text": "cursorAccent",
                    "selection-background": "selectionBackground", "selection-foreground": "selectionForeground",
                    "font-family": "font", "font-size": "size", "macos-option-as-alt": "optAlt"]
        var out = [String: String]()
        for (k, v) in all {
            if let key = keys[k] { out[key] = ["font", "size", "optAlt"].contains(key) ? v : (v.hasPrefix("#") ? v : "#" + v) }
            else if k == "palette", let eq = v.firstIndex(of: "="), let n = Int(v[..<eq]), (0..<16).contains(n) {
                let c = String(v[v.index(after: eq)...])
                out[n < 8 ? ansi[n] : "bright" + ansi[n - 8].capitalized] = c.hasPrefix("#") ? c : "#" + c
            }
        }
        let themeStat = resolvedThemePath.flatMap { statTuple($0) }
        return (sig, resolvedThemeName, resolvedThemePath, themeStat, themeDirStats, out)
    }

    /// The editors on this Mac, in Automatic's order.
    static func resolveEditors() -> [EditorInfo] {
        [("dev.zed.Zed", "Zed"), ("com.todesktop.230313mzl4w4u92", "Cursor"), ("com.microsoft.VSCode", "VS Code")]
            .compactMap { bid, name in
                NSWorkspace.shared.urlForApplication(withBundleIdentifier: bid).map { EditorInfo(bid: bid, url: $0, name: name) }
            }
    }
    /// Settings › General › Editor's pick (a bundle id), else Automatic: the first installed.
    static func pickEditor(_ installed: [EditorInfo], _ pick: String) -> EditorInfo? {
        installed.first { $0.bid == pick } ?? installed.first
    }

    private static func storeGhostty(_ s: inout State, home: String, parsed: (sig: String, themeName: String?, themePath: String?, themeStat: StatTuple?, themeDirStats: [StatTuple?], val: [String: String])) {
        s.ghosttyLoaded = true
        s.ghosttyHome = home
        s.ghosttyConfigSig = parsed.sig
        s.ghosttyThemeName = parsed.themeName
        s.ghosttyThemePath = parsed.themePath
        s.ghosttyThemeStat = parsed.themeStat
        s.ghosttyThemeDirStats = parsed.themeDirStats
        s.ghosttyVal = parsed.val
    }

    /// Returns cached Ghostty look (pre-warmed off MainActor at startup). Re-checks only cheap stat()
    /// keys so unchanged calls skip all file reads and theme-directory scans while external edits land immediately.
    func cachedGhosttyLook(home: String) -> [String: String] {
        let curSig = Self.ghosttyConfigSignature(home: home)
        let candidate: (themeName: String?, themePath: String?, themeStat: StatTuple?, themeDirStats: [StatTuple?], val: [String: String])? = state.withLock { s in
            guard s.ghosttyLoaded && s.ghosttyHome == home && s.ghosttyConfigSig == curSig else { return nil }
            return (s.ghosttyThemeName, s.ghosttyThemePath, s.ghosttyThemeStat, s.ghosttyThemeDirStats, s.ghosttyVal)
        }
        if let c = candidate,
           Self.themeFileUnchanged(home: home, builtinThemesDir: builtinThemesDir, themeName: c.themeName, themePath: c.themePath, themeStat: c.themeStat, themeDirStats: c.themeDirStats) {
            return c.val
        }
        let parsed = Self.parseGhosttyLook(home: home, builtinThemesDir: builtinThemesDir)
        state.withLock { Self.storeGhostty(&$0, home: home, parsed: parsed) }
        return parsed.val
    }

    /// Re-checks Ghostty config & theme file stats off the main thread; re-parses only when files changed.
    func refreshGhosttyLookAsync(home: String, onChange: (@Sendable ([String: String]) -> Void)? = nil) {
        let prev: (loaded: Bool, sig: String, themeName: String?, themePath: String?, themeStat: StatTuple?, themeDirStats: [StatTuple?], val: [String: String])? = state.withLock { s in
            guard !s.ghosttyRefreshing else { return nil }
            s.ghosttyRefreshing = true
            return (s.ghosttyLoaded && s.ghosttyHome == home, s.ghosttyConfigSig, s.ghosttyThemeName, s.ghosttyThemePath, s.ghosttyThemeStat, s.ghosttyThemeDirStats, s.ghosttyVal)
        }
        guard let prev else { return }
        q.async { [weak self] in
            guard let self else { return }
            let curSig = Self.ghosttyConfigSignature(home: home)
            if prev.loaded && curSig == prev.sig
                && Self.themeFileUnchanged(home: home, builtinThemesDir: self.builtinThemesDir, themeName: prev.themeName, themePath: prev.themePath, themeStat: prev.themeStat, themeDirStats: prev.themeDirStats) {
                self.state.withLock { $0.ghosttyRefreshing = false }
                return
            }
            let parsed = Self.parseGhosttyLook(home: home, builtinThemesDir: self.builtinThemesDir)
            self.state.withLock { s in
                Self.storeGhostty(&s, home: home, parsed: parsed)
                s.ghosttyRefreshing = false
            }
            if let onChange, !prev.loaded || parsed.val != prev.val {
                onChange(parsed.val)
            }
        }
    }

    /// Returns the installed editors without LaunchServices IPC on the calling thread once warmed;
    /// triggers a background refresh when the 60s TTL elapses.
    func cachedEditors() -> [EditorInfo] {
        let cached: (hit: [EditorInfo], stale: Bool)? = state.withLock { s in
            guard s.editorLoaded else { return nil }
            return (s.editorVal, Date().timeIntervalSince(s.editorAt) >= Self.editorTTL)
        }
        if let cached {
            if cached.stale { refreshEditorsAsync() }
            return cached.hit
        }
        let found = editorResolver()
        state.withLock { s in
            s.editorLoaded = true
            s.editorAt = Date()
            s.editorVal = found
        }
        return found
    }

    /// Non-blocking editor lookup for UI presentation: never runs LaunchServices synchronously on the calling thread.
    /// Returns cached editors immediately if loaded (refreshing asynchronously when stale), or `([], false)` while
    /// triggering a background refresh and invoking `onUpdate` once resolution completes.
    func peekEditors(onUpdate: (@Sendable ([EditorInfo]) -> Void)? = nil) -> (editors: [EditorInfo], loaded: Bool) {
        let snap: (editors: [EditorInfo], loaded: Bool, needsRefresh: Bool) = state.withLock { s in
            if s.editorLoaded {
                let stale = Date().timeIntervalSince(s.editorAt) >= Self.editorTTL
                return (s.editorVal, true, stale)
            }
            return ([], false, true)
        }
        if snap.needsRefresh {
            refreshEditorsAsync(onUpdate: onUpdate)
        }
        return (snap.editors, snap.loaded)
    }

    /// Resolves the installed editors off the main thread when uncached or past TTL.
    func refreshEditorsAsync(onUpdate: (@Sendable ([EditorInfo]) -> Void)? = nil) {
        enum Action { case start, queued, alreadyFresh([EditorInfo]) }
        let action: Action = state.withLock { s in
            if s.editorRefreshing {
                if let onUpdate { s.editorWaiters.append(onUpdate) }
                return .queued
            }
            if s.editorLoaded && Date().timeIntervalSince(s.editorAt) < Self.editorTTL {
                return .alreadyFresh(s.editorVal)
            }
            s.editorRefreshing = true
            if let onUpdate { s.editorWaiters.append(onUpdate) }
            return .start
        }
        switch action {
        case .queued:
            return
        case .alreadyFresh(let hit):
            onUpdate?(hit)
            return
        case .start:
            break
        }
        q.async { [weak self] in
            guard let self else { return }
            let found = self.editorResolver()
            let waiters: [@Sendable ([EditorInfo]) -> Void] = self.state.withLock { s in
                s.editorLoaded = true
                s.editorAt = Date()
                s.editorVal = found
                s.editorRefreshing = false
                let w = s.editorWaiters
                s.editorWaiters.removeAll(keepingCapacity: false)
                return w
            }
            for cb in waiters { cb(found) }
        }
    }
}
