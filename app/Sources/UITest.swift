import AppKit
import Darwin
import Foundation
import SwiftUI
import WebKit

/// Transparent, non-hit-testing tag attached behind a SwiftUI control so `--uitest` can address it by `id:<name>`
/// without relying on fragile `SettingsForm~N` index math.
struct UITestTag: NSViewRepresentable {
    let id: String
    final class TagView: NSView { override func hitTest(_ point: NSPoint) -> NSView? { nil } }
    func makeNSView(context: Context) -> NSView {
        let v = TagView()
        v.identifier = NSUserInterfaceItemIdentifier(id)
        return v
    }
    func updateNSView(_ v: NSView, context: Context) { v.identifier = NSUserInterfaceItemIdentifier(id) }
}

/// Background `--uitest` JSON-RPC control server over an owner-only (`0600`) AF_UNIX stream socket.
/// Enables N parallel AI agents to drive, inspect, and visually screenshot isolated Greenlight instances
/// without disturbing the user's keyboard, mouse, window focus, or production state.
final class UITestServer {
    weak var app: App?
    let socketPath: String
    private let stateLock = NSLock()
    private var listenFD: Int32 = -1
    private var stopped = false
    private var lastActivity = Date()
    var lastActivityDate: Date { stateLock.withLock { lastActivity } }
    var requestHandlerOverride: (([String: Any], @escaping ([String: Any]) -> Void) -> Void)?
    private var watchdogTimer: DispatchSourceTimer?
    private let watchdogQ = DispatchQueue(label: "dev.greenlight.uitest.watchdog", qos: .utility)

    enum WatchdogReason: String, Equatable {
        case ownerExited = "owner_exited"
        case socketGone = "socket_gone"
        case idleTimeout = "idle_timeout"
    }

    static func watchdogReason(
        ownerPid: Int32?,
        ownerAlive: (Int32) -> Bool,
        socketExists: () -> Bool,
        idleSeconds: TimeInterval,
        idleLimit: TimeInterval?
    ) -> WatchdogReason? {
        if let pid = ownerPid, pid > 1, !ownerAlive(pid) { return .ownerExited }
        if !socketExists() { return .socketGone }
        if let limit = idleLimit, limit > 0, idleSeconds >= limit { return .idleTimeout }
        return nil
    }

    static func uitestTmuxSockets(env: [String: String] = ProcessInfo.processInfo.environment, defaultSocket: String = tmuxSocketName) -> [String] {
        var out = [String]()
        for cand in [defaultSocket, env["GREENLIGHT_REMOTE_TMUX_SOCKET"] ?? ""] {
            if cand.hasPrefix("gl-uitest-"), !out.contains(cand) { out.append(cand) }
        }
        return out
    }

    static func killUITestTmuxServers(_ sockets: [String] = uitestTmuxSockets()) {
        guard !sockets.isEmpty, let tmuxBin = LocalTmux.findBinary() else { return }
        for sock in sockets where sock.hasPrefix("gl-uitest-") {
            _ = Subprocess.runBounded(exe: tmuxBin, args: ["-L", sock, "kill-server"], timeout: 3.0)
        }
    }

    /// SIGKILLs every process under `root` (not `root` itself), with the group each one leads. Asks the kernel, not our Process
    /// objects: those belong to the main thread, and this runs when it's stuck. Grandchildren are taken before their parent
    /// dies: after that nothing links them to us.
    static func killDescendants(of root: pid_t = getpid()) {
        var kids = [pid_t](repeating: 0, count: 1024)
        let size = Int32(kids.count * MemoryLayout<pid_t>.stride)
        guard proc_listchildpids(root, &kids, size) > 0 else { return }
        for kid in kids where kid > 1 {
            killDescendants(of: kid)
            if getpgid(kid) == kid { kill(-kid, SIGKILL) }
            kill(kid, SIGKILL)
        }
    }

    private func startWatchdog() {
        let env = ProcessInfo.processInfo.environment
        let ownerPid: Int32? = env["GREENLIGHT_UITEST_OWNER_PID"].flatMap { Int32($0) }.flatMap { $0 > 1 ? $0 : nil }
        let idleLimit: TimeInterval? = {
            if let raw = env["GREENLIGHT_UITEST_IDLE_SECS"], let v = Double(raw) {
                return v > 0 ? v : nil
            }
            return 1800  // 30 min default: well under runner-health's 2 h threshold
        }()
        let pollSecs: TimeInterval = {
            if let raw = env["GREENLIGHT_UITEST_WATCHDOG_POLL_SECS"], let v = Double(raw), v.isFinite {
                return min(max(v, 0.1), 30.0)
            }
            return 2.0
        }()
        let t = DispatchSource.makeTimerSource(queue: watchdogQ)
        let ms = max(100, Int((pollSecs * 1000).rounded()))
        t.schedule(deadline: .now() + .milliseconds(ms), repeating: .milliseconds(ms))
        t.setEventHandler { [weak self] in
            self?.checkWatchdog(ownerPid: ownerPid, idleLimit: idleLimit)
        }
        stateLock.withLock {
            watchdogTimer?.cancel()
            watchdogTimer = t
            lastActivity = Date()
        }
        t.resume()
    }

    private func checkWatchdog(ownerPid: Int32?, idleLimit: TimeInterval?) {
        let (isStopped, idle) = stateLock.withLock { (stopped, Date().timeIntervalSince(lastActivity)) }
        guard !isStopped else { return }
        let reason = Self.watchdogReason(
            ownerPid: ownerPid,
            ownerAlive: { pid in kill(pid, 0) == 0 || errno == EPERM },
            socketExists: { access(self.socketPath, F_OK) == 0 },
            idleSeconds: idle,
            idleLimit: idleLimit
        )
        guard let reason else { return }
        NSLog("uitest: watchdog triggering shutdown (%@)", reason.rawValue)
        stop()
        Self.killUITestTmuxServers()
        DispatchQueue.main.async { [weak self] in
            self?.app?.greenlight.stopOutbox()
            self?.app?.dashStream.stopAll()
            NSApp.terminate(nil)
        }
        // Fallback in case the main runloop is wedged so a hung --uitest app never lingers past its driver.
        DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + 3.0) {
            Self.killUITestTmuxServers()
            Self.killDescendants()  // stopOutbox and stopAll never ran: the outbox tail would outlive us
            Darwin._exit(0)
        }
    }
    /// nativeDrag's held press (hold: true): the page, where the pointer is in its window, and the modifiers held with it.
    private var held: (web: WKWebView, at: NSPoint, flags: NSEvent.ModifierFlags)?
    /// treesHold's fetches: how many were asked for, how many held ones ended, the one held now.
    /// macDown: the Mac's stream is out (macStream); macAsks: the Mac's own `dash.py trees` fetches beside a server's (never held).
    final class Trees { var asks = 0, ends = 0, hold = false, held: Process?, stream: Process?, macDown = false, macAsks = 0 }
    private let trees = Trees()
    /// treesHold's and macStream's stand-ins for ssh commands. treesHold holds the server's (on a Mac-only run, the Mac's are
    /// the server's): its stream a sleep, each `dash.py trees` counted and, while held, a sleep. macStream fails the Mac's stream.
    private func hookSsh() {
        sshOverride = { [trees] remote, h, _, _, onExit in
            let stream = remote.hasSuffix("dash.py stream 5 --trees")
            if isLocalHost(h) && !isLocalHost(host) {  // the Mac's side of a server's run (uitestOnServer)
                if remote.hasSuffix("dash.py trees") { trees.macAsks += 1 }
                return trees.macDown && stream ? UITestServer.stub("/usr/bin/false", [], onExit) : nil
            }
            if trees.hold, stream {
                trees.stream = UITestServer.stub("/bin/sleep", ["600"], onExit)
                return trees.stream
            }
            guard remote.hasSuffix("dash.py trees") else { return nil }
            trees.asks += 1
            guard trees.hold else { return nil }  // the real fetch
            trees.held = UITestServer.stub("/bin/sleep", ["600"], onExit) { trees.ends += 1 }
            return trees.held
        }
    }
    /// A command's stand-in: its exit goes to onExit on the main queue (after `ended`). nil when it can't launch: never hand
    /// back an unlaunched Process (terminate() on one throws); the real command runs instead.
    private static func stub(_ exe: String, _ args: [String], _ onExit: @escaping (Int32) -> Void, ended: @escaping () -> Void = {}) -> Process? {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: exe); p.arguments = args
        p.terminationHandler = { p in let rc = p.terminationStatus; DispatchQueue.main.async { ended(); onExit(rc) } }
        return (try? p.run()) != nil ? p : nil
    }
    private let q = DispatchQueue(label: "dev.greenlight.uitest.server", qos: .userInitiated)

    /// Injected into every WKWebView under `--uitest` to capture uncaught page errors, rejections & console.error.
    static let errorCollectorJS = """
    window.__uitestErrors = window.__uitestErrors || [];
    window.__uitestConsoleErrors = window.__uitestConsoleErrors || [];
    window.addEventListener('error', e => {
      const loc = e.filename ? ` (${e.filename}:${e.lineno || 0})` : '';
      window.__uitestErrors.push(String(e.message || e.error || 'error') + loc);
    });
    window.addEventListener('unhandledrejection', e => {
      window.__uitestErrors.push(String(e.reason || 'unhandledrejection'));
    });
    if (!window.__uitestConsoleWrapped) {
      window.__uitestConsoleWrapped = true;
      const origErr = console.error;
      console.error = function(...args) {
        try {
          window.__uitestConsoleErrors.push(args.map(a => {
            if (a instanceof Error) return a.stack || a.message;
            try { return typeof a === 'string' ? a : JSON.stringify(a); } catch { return String(a); }
          }).join(' ').slice(0, 500));
        } catch {}
        return origErr.apply(this, args);
      };
    }
    """

    /// Per-process in-memory web storage so `--uitest` instances never share `localStorage`/cookies with each other or the real app.
    private static let nonPersistentStore = WKWebsiteDataStore.nonPersistent()

    /// Installs `--uitest` JS error/console collectors via pure `WKUserScript` (zero `WKScriptMessageHandler`, safe for `stageWeb`/`canvas.web`).
    static func installErrorCollector(_ cfg: WKWebViewConfiguration) {
        guard uitest else { return }
        if cfg.websiteDataStore.isPersistent {
            cfg.websiteDataStore = nonPersistentStore
        }
        let script = WKUserScript(source: errorCollectorJS, injectionTime: .atDocumentStart, forMainFrameOnly: false)
        cfg.userContentController.addUserScript(script)
    }

    init(app: App, socketPath: String) {
        self.app = app
        self.socketPath = socketPath
    }

    func start() {
        unlink(socketPath)
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { NSLog("uitest: socket() failed: %d", errno); return }

        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let pathBytes = Array(socketPath.utf8)
        let maxLen = MemoryLayout.size(ofValue: addr.sun_path) - 1
        guard pathBytes.count <= maxLen else {
            NSLog("uitest: socket path too long: %@", socketPath)
            close(fd)
            return
        }
        withUnsafeMutableBytes(of: &addr.sun_path) { buf in
            for (i, b) in pathBytes.enumerated() { buf[i] = b }
            buf[pathBytes.count] = 0
        }

        let oldMask = umask(0o077)
        let bindRes = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
                bind(fd, sa, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        umask(oldMask)
        guard bindRes == 0 else {
            NSLog("uitest: bind(%@) failed: %d", socketPath, errno)
            close(fd)
            return
        }
        chmod(socketPath, 0o600)
        guard listen(fd, 16) == 0 else {
            NSLog("uitest: listen() failed: %d", errno)
            close(fd)
            return
        }
        stateLock.withLock { listenFD = fd; lastActivity = Date() }
        startWatchdog()
        q.async { [weak self] in self?.acceptLoop() }
    }

    func stop() {
        let (fdToClose, timer): (Int32, DispatchSourceTimer?) = stateLock.withLock {
            stopped = true
            let fd = listenFD
            listenFD = -1
            let t = watchdogTimer
            watchdogTimer = nil
            return (fd, t)
        }
        timer?.cancel()
        if fdToClose >= 0 {
            close(fdToClose)
        }
        unlink(socketPath)
    }

    private func acceptLoop() {
        while true {
            let fd: Int32 = stateLock.withLock { stopped ? -1 : listenFD }
            guard fd >= 0 else { break }
            let client = accept(fd, nil, nil)
            if client < 0 {
                if errno == EINTR { continue }
                break
            }
            DispatchQueue.global(qos: .userInitiated).async { [weak self] in
                self?.handleClient(client)
            }
        }
    }

    private final class ReplyBox {
        private let lock = NSLock()
        private var value: [String: Any] = ["ok": false, "error": "timeout"]
        func set(_ v: [String: Any]) { lock.lock(); value = v; lock.unlock() }
        func get() -> [String: Any] { lock.lock(); defer { lock.unlock() }; return value }
    }

    func handleClient(_ fd: Int32) {
        stateLock.withLock { lastActivity = Date() }
        defer {
            stateLock.withLock { lastActivity = Date() }
            close(fd)
        }
        var tv = timeval(tv_sec: 10, tv_usec: 0)
        _ = setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
        _ = setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
        var data = Data()
        var buf = [UInt8](repeating: 0, count: 4096)
        let maxBytes = 1 << 20  // 1 MiB cap per JSON-RPC request
        while data.count < maxBytes {
            let n = read(fd, &buf, buf.count)
            if n <= 0 { break }
            data.append(buf, count: n)
            if data.contains(0x0A) { break }  // newline-delimited JSON request
        }
        guard data.count < maxBytes else {
            writeJSON(fd, ["ok": false, "error": "request too large"])
            return
        }
        guard !data.isEmpty,
              let line = data.split(separator: 0x0A, maxSplits: 1).first,
              let req = try? JSONSerialization.jsonObject(with: Data(line)) as? [String: Any] else {
            writeJSON(fd, ["ok": false, "error": "invalid JSON request"])
            return
        }
        let sem = DispatchSemaphore(value: 0)
        let box = ReplyBox()
        if let override = requestHandlerOverride {
            override(req) { out in
                box.set(out)
                sem.signal()
            }
        } else {
            DispatchQueue.main.async { [weak self] in
                guard let self, let app = self.app else {
                    box.set(["ok": false, "error": "app gone"])
                    sem.signal()
                    return
                }
                self.dispatch(req, app: app) { out in
                    box.set(out)
                    sem.signal()
                }
            }
        }
        _ = sem.wait(timeout: .now() + 30)
        writeJSON(fd, box.get())
    }

    private func writeJSON(_ fd: Int32, _ obj: [String: Any]) {
        guard var out = try? JSONSerialization.data(withJSONObject: obj) else { return }
        out.append(0x0A)
        out.withUnsafeBytes { raw in
            guard let base = raw.baseAddress else { return }
            var sent = 0
            while sent < out.count {
                let n = write(fd, base.advanced(by: sent), out.count - sent)
                if n <= 0 { break }
                sent += n
            }
        }
    }

    private func webView(for target: String, app: App) -> WKWebView? {
        switch target {
        case "dashboard", "mc", "center": return app.fluid
        case "terminal", "term", "basement", "pipe": return app.termWindow.contentView as? WKWebView
        case "stage": return app.greenlight.voice.stageWeb
        case "canvas": return app.greenlight.canvas.web  // typed chat's canvas (#208)
        default:
            if target.hasPrefix("l1:") {
                let parts = target.split(separator: ":", omittingEmptySubsequences: false)
                if parts.count == 2, let id = Int(parts[1]), id > 0 { return app.centers[id]?.web }
                if parts.count == 3, let id = Int(parts[1]), id > 0, let win = app.centers[id] {
                    if parts[2] == "stage" { return win.core.voice.stageWeb }
                    if parts[2] == "basement" { return win.tid.flatMap { app.termWins[$0]?.contentView as? WKWebView } }
                    if parts[2] == "canvas" { return win.core.canvas.web }
                }
                return nil
            }
            return view(target, app: app)?.contentView as? WKWebView
                ?? termWin(target, app: app)?.contentView as? WKWebView
        }
    }

    private func window(for target: String, app: App) -> NSWindow? {
        switch target {
        case "dashboard", "mc", "center": return app.window
        case "terminal", "term", "basement", "pipe": return app.termWindow
        case "settings": return app.settingsWindow
        case "modelPicker": return app.modelPickerWindow
        case "bugReport": return app.bugReportWindow.attachedSheet ?? app.bugReportWindow  // "Discard this report?" is in front
        case "setup": return app.setupWindow
        case "update": return app.updateWindow
        case "chat": return app.chatWindow  // the chat popped out into its own window (popChat)
        case "palette": return app.palettePanel  // the native Command Palette's panel, while it's up
        case "glance": return UITestServer.glanceWin  // the glance in its stand-in panel, once the "glance" step opened it
        case "popover": return NSApp.windows.first { $0.isVisible && String(describing: type(of: $0)).contains("Popover") }  // a SwiftUI .popover's own window, while it's up
        default:
            if target.hasPrefix("l1:"), target.hasSuffix(":chat"), let id = Int(target.dropFirst(3).dropLast(5)), id > 0 { return app.centers[id]?.chatWindow }  // an L1's popped-out chat
            return l1(target, app: app)?.window ?? l1Basement(target, app: app) ?? view(target, app: app) ?? termWin(target, app: app) ?? (target.contains(":") ? nil : app.upstairs ? app.window : app.termWindow)
        }
    }

    /// "l1:<id>": another Greenlight Center window (File › New Greenlight Center Window, or Open projects › New window).
    private func l1(_ target: String, app: App) -> CenterWindowController? {
        guard target.hasPrefix("l1:"), let id = Int(target.dropFirst(3)), id > 0 else { return nil }
        return app.centers[id]
    }

    /// "l1:<id>:basement": that window's own Basement (issue 450), once a trip down has made it.
    private func l1Basement(_ target: String, app: App) -> NSWindow? {
        let parts = target.split(separator: ":", omittingEmptySubsequences: false)
        guard parts.count == 3, parts[0] == "l1", parts[2] == "basement", let id = Int(parts[1]), id > 0, let t = app.centers[id]?.tid else { return nil }
        return app.termWins[t]
    }

    /// "view:<name>": a view the main window gave its own window (its pop-out button).
    private func view(_ target: String, app: App) -> NSWindow? { target.hasPrefix("view:") ? app.viewWindows[String(target.dropFirst(5))] : nil }

    /// "term:<id>" or "terminal:<id>": a terminal window by id (`0` is the main window's Basement, `termWindow`; the rest File › New Window made).
    private func termWin(_ target: String, app: App) -> NSWindow? {
        let parts = target.split(separator: ":", omittingEmptySubsequences: false)
        guard parts.count == 2, parts[0] == "term" || parts[0] == "terminal", let id = Int(parts[1]) else { return nil }
        return id == 0 ? app.termWindow : app.termWins[id]
    }

    /// Every active WebView surface in the process for health checks, error clearing, and appearance syncing.
    /// `dashboard` and `terminal` are always included (backward-compatible keys);
    /// `stage` and `canvas` use `loadedStageWeb`/`loadedWeb` so passive probes never force-instantiate lazy WebViews.
    private func activeWebViews(app: App) -> [(String, WKWebView?)] {
        var targets: [(String, WKWebView?)] = [
            ("dashboard", app.fluid),
            ("terminal", app.termWindow.contentView as? WKWebView),
            ("stage", app.greenlight.voice.loadedStageWeb),
            ("canvas", app.greenlight.canvas.loadedWeb),
        ]
        for l in app.secondaryCenters {
            targets.append(("l1:\(l.id)", l.web))
            if let sw = l.core.voice.loadedStageWeb { targets.append(("l1:\(l.id):stage", sw)) }
            if let cw = l.core.canvas.loadedWeb { targets.append(("l1:\(l.id):canvas", cw)) }
        }
        for name in app.viewWindows.keys.sorted() {
            targets.append(("view:\(name)", app.viewWindows[name]?.contentView as? WKWebView))
        }
        for id in app.termWins.keys.sorted() where id != 0 {
            targets.append(("term:\(id)", app.termWins[id]?.contentView as? WKWebView))
        }
        return targets
    }

    /// A window's frame (AppKit's: origin bottom-left) and whether it's full screen, minimized, zoomed, key, on the active Space, a full-screen auxiliary.
    static func winState(_ w: NSWindow) -> [String: Any] {
        ["visible": w.isVisible, "x": Int(w.frame.minX), "y": Int(w.frame.minY), "width": Int(w.frame.width), "height": Int(w.frame.height),
         "fullScreen": w.styleMask.contains(.fullScreen), "miniaturized": w.isMiniaturized, "zoomed": w.isZoomed,
         "isKey": NSApp.keyWindow === w, "windowNumber": w.windowNumber,
         "onActiveSpace": w.isOnActiveSpace, "aux": w.collectionBehavior.contains(.fullScreenAuxiliary)]
    }
    /// The app active over the others, a regular one: an accessory app is never made active, nor has a full-screen Space.
    private func activateApp() {
        if NSApp.activationPolicy() != .regular { NSApp.setActivationPolicy(.regular) }
        NSApp.activate(ignoringOtherApps: true)
    }
    /// The app active, win key and (given) web its first responder, as a user's click leaves them; then whether macOS let it,
    /// which may take a moment, or be refused (a locked screen): up to 3 s. It steals focus from every other app.
    private func bringForward(_ win: NSWindow, _ web: NSView?, then: @escaping (_ active: Bool, _ key: Bool) -> Void) {
        activateApp(); win.makeKeyAndOrderFront(nil)
        if let web, win.firstResponder !== web { win.makeFirstResponder(web) }
        func check(_ n: Int) {
            if NSApp.isActive && NSApp.keyWindow === win || n == 0 { return then(NSApp.isActive, NSApp.keyWindow === win) }
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.1) { check(n - 1) }
        }
        check(30)
    }
    /// "focus": true: bringForward first, its result for the reply as "focus": {"active", "key"} (nested: nativeKey's own "key" is
    /// the key's name); else nothing, the window left in the background.
    private func maybeFocus(_ req: [String: Any], _ win: NSWindow, _ web: NSView, then: @escaping ([String: Any]) -> Void) {
        guard req["focus"] as? Bool ?? false else { return then([:]) }
        bringForward(win, web) { then(["focus": ["active": $0, "key": $1]]) }
    }
    /// A window by its uitest target name: dashboard, terminal, l1:<id>, l1:<id>:basement, terminal:<id>, else other.
    static func name(_ w: NSWindow, _ app: App) -> String {
        if w === app.window { return "dashboard" }
        if w === app.termWindow { return "terminal" }
        if let l = app.l1(of: w) { return "l1:\(l.id)" }
        if let t = app.termWins.first(where: { $0.value === w })?.key { return app.basementOwner(t).map { "l1:\($0.id):basement" } ?? "terminal:\(t)" }
        return "other"
    }
    /// Every Greenlight Center window as the app holds it: its projects, title-bar chip, title, frame, and what's saved for a relaunch.
    static func l1State(_ app: App) -> [String: Any] {
        func frame(_ w: NSWindow) -> [Int] { [Int(w.frame.minX), Int(w.frame.minY), Int(w.frame.width), Int(w.frame.height)] }
        let screens = NSScreen.screens.map { s in [Int(s.visibleFrame.minX), Int(s.visibleFrame.minY), Int(s.visibleFrame.width), Int(s.visibleFrame.height)] }
        let others: [[String: Any]] = app.secondaryCenters.map { l in
            ["id": l.id, "floor": l.floor.at, "only": l.only ?? NSNull(), "chip": l.floor.project, "title": l.window.title, "visible": l.window.isVisible, "frame": frame(l.window),
             "miniaturized": l.window.isMiniaturized, "zoomed": l.window.isZoomed, "fullScreen": l.window.styleMask.contains(.fullScreen),
             "draft": l.core.input,
             "scope": app.scope(l.only) ?? NSNull(), "chatHost": l.core.chatHost, "keys": UITestServer.responder(l.window, l.web),
             "basement": l.tid ?? NSNull(), "basementVisible": l.tid.flatMap { app.termWins[$0]?.isVisible } ?? false,
             "chat": chatState(l.core, l.chat, slot: l.chatSlot, hidden: l.chatHidden, shown: l.chatShown, win: l.chatWindow)]
        }
        return ["main": ["floor": app.l1Floor.at, "only": app.mainOnly ?? NSNull(), "chip": app.l1Floor.project, "title": app.window.title, "visible": app.window.isVisible,
                         "frame": frame(app.window), "draft": app.greenlight.input, "chatHost": app.greenlight.chatHost, "scope": app.pickScope ?? NSNull(),
                         "chat": chatState(app.greenlight, app.chat, slot: app.chatSlot, hidden: app.chatHidden, shown: app.chatShown,
                                           win: app.greenlight.chatOut ? app.chatWindow : nil)] as [String: Any],
                "others": others, "saved": ud.array(forKey: "l1Windows") ?? [], "savedTerms": ud.array(forKey: "termWindows") ?? [],
                "projectsLoaded": app.projectsLoaded, "screens": screens,
                "terms": app.termWins.keys.sorted().map { ["id": $0, "only": app.termOnly($0) ?? NSNull(), "windowNumber": app.termWins[$0]?.windowNumber ?? -1,
                                                           "l1": app.basementOwner($0)?.id ?? NSNull()] as [String: Any] }]
    }

    /// A Center window's chat as it's laid out: in its pane (under the pane's 1px edge) or its own window, hidden or not, and how many
    /// controls its header and footer hold (SwiftUI's KeyViewProxy: footer model, Context, Clear).
    static func chatState(_ c: Core, _ chat: NSView, slot: NSView, hidden: Bool, shown: Bool, win: NSWindow?) -> [String: Any] {
        chat.layoutSubtreeIfNeeded()  // flush pending SwiftUI re-renders (e.g., look or voice mode switches) before reading KeyViewProxy frames
        let edge = slot.subviews.first { $0 is NSBox }
        let knobs = chat.subviews.filter { k in
            String(describing: type(of: k)) == "KeyViewProxy" && (chat.isFlipped ? k.frame.minY : chat.bounds.height - k.frame.maxY) < DS.Layout.barHeight
        }
        let footer = chat.subviews.filter { k in
            String(describing: type(of: k)) == "KeyViewProxy" && (chat.isFlipped ? chat.bounds.height - k.frame.maxY : k.frame.minY) < DS.Layout.footerHeight
        }.sorted { $0.frame.minX < $1.frame.minX }
        let footerFits = footer.allSatisfy { $0.frame.minX >= 0 && $0.frame.maxX <= chat.bounds.width }
            && zip(footer, footer.dropFirst()).allSatisfy { $0.0.frame.maxX <= $0.1.frame.minX }
        let footerFrames = footer.map { [Int($0.frame.minX.rounded()), Int($0.frame.minY.rounded()), Int($0.frame.width.rounded()), Int($0.frame.height.rounded())] }
        return ["hidden": hidden, "out": c.chatOut, "shown": shown, "inPane": chat.superview === slot, "paneHidden": slot.isHidden,
                "paneWidth": Int(slot.frame.width), "chatWidth": Int(chat.frame.width), "edgeWidth": edge.map { Int($0.frame.width) } ?? 0,
                "headerKnobs": knobs.count, "footerControls": footer.count, "footerFits": footerFits, "footerFrames": footerFrames,
                "ctxOpen": c.ctxOpen, "chatEpoch": c.chatEpoch,
                "resetComplete": c.msgs.first?.text.hasPrefix("Context cleared. New conversation.") == true
                    && c.context == 0 && c.clearingCount(on: c.chatHost) == 0,
                "missed": c.missed, "hint": c.hint,
                "increaseContrast": NSWorkspace.shared.accessibilityDisplayShouldIncreaseContrast,
                "reduceTransparency": NSWorkspace.shared.accessibilityDisplayShouldReduceTransparency,
                "windowVisible": win?.isVisible ?? false,
                "chatInWindow": win.map { chat.window === $0 } ?? false, "look": c.voice.look.id, "captions": c.voice.captions, "voiceOn": c.voice.on || c.voice.starting,
                "lastMsg": c.shown.last?.text ?? ""]
    }

    private func dispatch(_ req: [String: Any], app: App, done: @escaping ([String: Any]) -> Void) {
        let cmd = req["cmd"] as? String ?? ""
        switch cmd {
        case "ping":
            done([
                "ok": true,
                "pid": ProcessInfo.processInfo.processIdentifier,
                "greenlightHome": greenlightHome,
                "greenlightCode": greenlightCode,
                "tmuxSocket": tmuxSocketName,
                "uitest": uitest,
            ])
        case "state":
            dispatchState(app: app, done: done)
        case "eval":
            dispatchEval(req, app: app, done: done)
        // Native events stay in the background by default: several --uitest apps run side by side on one Mac. "focus": true (on
        // nativeClick and nativeKey), or the focus cmd, first makes the app active and the target's window key, as a user's click
        // would (document.hasFocus() true): it steals focus from every other app, other uitest slots too. macOS refuses it on a
        // locked screen: the reply's "active" and "key" (nativeClick's and nativeKey's "focus": {"active", "key"}) say whether it took.
        case "nativeClick":  // a real AppKit mouse click on a selector's centre, delivered in-process: no Accessibility grant ("right": a right click; "count": 2 a double click; "mods": ["cmd", "alt", "shift", "ctrl"] held)
            nativeClick(req, app: app, done: done)
        case "nativeDrag":  // a real AppKit drag: press on a selector's centre, move dx right / dy down (negative: left / up) in steps, release
            nativeDrag(req, app: app, done: done)  // unless "hold"; no selector: carry on the held press from where it is; "mods" held throughout
        case "nativeKey":  // a real AppKit key press (Tab, Escape, Return, Space, Left, Right or one character; "meta": ⌘, "option": ⌥, "ctrl": ⌃) into the target's page
            nativeKey(req, app: app, done: done)
        case "nativeHover":  // a real AppKit mouse move onto a selector's centre (+ "dx"/"dy" points): :hover, pointerover, mouseenter; "leave": off the page (in the background too)
            nativeHover(req, app: app, done: done)
        case "nativeWheel":  // a real scroll-wheel turn over a selector's centre: "dx"/"dy" whole pixels in the page's terms (dy > 0 scrolls down), "mods" held
            nativeWheel(req, app: app, done: done)
        case "focus":  // opt in: the app active, the target's window key, its page first responder (see above: it steals focus)
            guard let web = webView(for: req["target"] as? String ?? "dashboard", app: app), let win = web.window else { return done(["ok": false, "error": "invalid target"]) }
            bringForward(win, web) { done(["ok": true, "active": $0, "key": $1]) }
        case "action":
            dispatchAction(req, app: app, done: done)
        case "setAppearance":
            applyAppearance(req, app: app, done: done)
        case "screenshot":
            dispatchScreenshot(req, app: app, done: done)
        default:
            done(["ok": false, "error": "unknown cmd: \(cmd)"])
        }
    }

    private func dispatchState(app: App, done: @escaping ([String: Any]) -> Void) {
            collectWebHealth(app: app) { errors, consoleErrors, domNodes in
                let rssMb = (Double(Diag.rss()) / 1048576.0 * 10.0).rounded() / 10.0
                let cpuSecs = (Diag.cpu() * 1000.0).rounded() / 1000.0
                let openFds = (try? FileManager.default.contentsOfDirectory(atPath: "/dev/fd").count) ?? -1
                let ds = app.glance.desk
                let deskStatusDict: [String: Any] = [
                    "state": ds.state.rawValue,
                    "line": ds.line,
                    "detail": ds.detail,
                    "nextRound": ds.nextRound ?? NSNull(),
                    "working": ds.workingCount,
                    "roundDecisions": ds.roundDecisions,
                    "bannerWaiting": ds.bannerWaiting,
                    "budgetLeft": ds.budgetLeft ?? NSNull(),
                    "budgetTotal": ds.budgetTotal,
                ]
                done([
                    "ok": true,
                    "upstairs": app.upstairs,
                    "wantFloor": app.wantFloor ?? "", "pendingFloor": app.pendingFloor.keys.sorted(),  // an L1 Basement's floor its page hasn't had yet
                    "trees": ["asks": self.trees.asks, "ends": self.trees.ends, "inFlight": app.treesProc != nil, "again": app.treesAgain,
                              "macAsks": self.trees.macAsks, "macInFlight": app.localTreesProc != nil,
                              "age": Date().timeIntervalSince(app.dashStream.treesAt), "freshAge": Date().timeIntervalSince(app.treesFreshAt),
                              "streamAge": Date().timeIntervalSince(app.dashStream.streamTreesAt),
                              "localStreamAge": Date().timeIntervalSince(app.dashStream.localStreamTreesAt),
                              "listOk": app.lastTreesObj?["listOk"] as? Bool ?? false, "mark": app.lastTreesObj?["uitestMark"] as? String ?? "",
                              "metricsAsks": app.metricsAsks, "rescanning": app.rescanning, "macSide": macSide, "macStreaming": app.localDashProc?.isRunning ?? false,
                              "hosts": Array(Set((app.lastTreesObj?["trees"] as? [[String: Any]] ?? []).compactMap { $0["_runHost"] as? String })).sorted()] as [String: Any],
                    "riding": app.riding, "rideNext": app.rideNextName, "keysOnShow": app.keysOnShow,
                    "keys": UITestServer.responder(app.window, app.fluid), "keysShown": app.keysShown,  // who has Center's keys (natively); how often show() handed them over
                    "ptyExes": Set(app.ptys.values.map(\.exe)).sorted(),  // what the open panes run (a fixture's: never a real ssh)
                    "standbyReady": app.standbyTermReady,
                    "standbyClaims": app.standbyTermClaims,
                    "termSide": app.termSide,
                    "chatShown": app.chatShown,
                    "chatDraft": app.greenlight.input,
                    "chatScroll": app.greenlight.savedScroll.map { ["top": $0.top, "frac": $0.frac] as [String: Any] } ?? [:],
                    "settingsOpen": app.greenlight.settingsOpen,
                    "settingsTab": app.greenlight.settingsTab,
                    "windowOrder": NSApp.orderedWindows.compactMap { app.sessionWinId(for: $0) },
                    "lastKeyWindow": app.lastKeyWindowId ?? "",
                    "dashPuckCount": app.greenlight.pucks.count,
                    "coreBusy": app.greenlight.run != nil,
                    "runLook": app.greenlight.run.map { RunLook.of($0.steps, now: Date(), mono: app.greenlight.voice.look.id == "phosphor").rawValue } ?? "",
                    "runPicked": app.greenlight.run?.picked ?? -1,
                    "clearing": app.greenlight.clearing,
                    "chatMsgCount": app.greenlight.msgs.count,
                    "lastChatText": app.greenlight.msgs.last?.text ?? "",
                    "lastChatRole": app.greenlight.msgs.last?.role.rawValue ?? "",
                    "lastChatFailed": app.greenlight.msgs.last?.failed ?? false,
                    "lastChatCanvas": app.greenlight.msgs.last?.canvas ?? false,
                    "lastChatBlockKinds": (app.greenlight.msgs.last?.resolvedBlocks ?? []).map { b -> String in
                        switch b {
                        case .prose: return "prose"
                        case .code: return "code"
                        case .table: return "table"
                        case .chart: return "chart"
                        case .timeline: return "timeline"
                        case .card(_, let c): return "card:\(c.kind)"
                        case .fallback: return "fallback"
                        case .streamingPlaceholder: return "pending"
                        }
                    },
                    "visualContextCount": app.greenlight.visualContexts.count,
                    "canvasShown": app.greenlight.canvas.has, "canvasCollapsed": app.greenlight.canvas.collapsed,
                    "pointed": app.greenlight.pointed.map { ["name": $0.name, "typed": $0.typed != nil, "moved": $0.moved ?? ""] } ?? [:],  // Core.point's agent
                    "pendingApproval": app.greenlight.hasPendingApproval,
                    "agentStates": Dictionary(app.greenlight.pucks.compactMap { p in (p["name"] as? String).map { ($0, agentState(p)) } }, uniquingKeysWith: { a, _ in a }),
                    "attached": app.greenlight.attached.map(\.id),  // the main chat's context dock, as the page's "context" post left it
                    "inboxOpen": app.greenlight.inboxOpen,
                    "inboxConfirm": app.greenlight.inboxConfirm,
                    "waitingCount": app.greenlight.waiting.count,
                    "scopedWaitingCount": app.greenlight.scopedWaiting.count,
                    "appScopedWaitingCount": app.greenlight.appScopedWaiting.count,
                    "unread": app.greenlight.unread,
                    "menuBarCount": app.menuBarBadgeCount,
                    "menuBarMark": app.currentMenuBarMarkState.token,
                    "deskStatus": deskStatusDict,
                    "chatQuestions": app.greenlight.questions.filter { !$0.ping }.map { ["text": $0.text, "answer": $0.answer ?? ""] },
                    // the inbox's questions (key, asking host, auto answer, answer) and its keyboard controls (InboxOverlay~n)
                    "inbox": app.greenlight.questions.filter(\.ping).map { ["key": $0.key ?? "", "host": app.greenlight.askedOn($0),
                                                                        "auto": $0.auto ?? "", "answer": $0.answer ?? "",
                                                                        "reopenFailure": app.greenlight.reopenFailures[$0.id]?.text ?? ""] },
                    "inboxShown": !app.inboxHost.isHidden,
                    "inboxKeys": app.inboxHost.subviews.filter { String(describing: type(of: $0)) == "KeyViewProxy" }.count,
                    "feedCount": app.greenlight.feed.lines.count,
                    "webErrors": errors,
                    "consoleErrors": consoleErrors,
                    "appearance": appearanceMode == "auto" ? "system" : appearanceMode,
                    "effectiveDark": isDark,
                    "metrics": [
                        "rssMb": rssMb,
                        "cpuSecs": cpuSecs,
                        "openFds": openFds,
                        "domNodes": domNodes,
                    ],
                    "windows": [
                        "dashboard": UITestServer.winState(app.window),
                        "terminal": UITestServer.winState(app.termWindow),
                        "settings": UITestServer.winState(app.settingsWindow),
                    ],
                    "fsShare": app.fsShare.map { ["host": UITestServer.name($0.host, app), "guest": UITestServer.name($0.guest, app)] } ?? [:],
                ])
            }

    }

    private func dispatchEval(_ req: [String: Any], app: App, done: @escaping ([String: Any]) -> Void) {
        let target = req["target"] as? String ?? "dashboard"
        guard let js = req["js"] as? String, let web = webView(for: target, app: app) else {
            return done(["ok": false, "error": "invalid target or missing js"])
        }
        // Wrap in JSON.stringify so any JS value (objects, arrays, primitives, undefined) crosses cleanly.
        let wrapped = "(() => { const __v = (\(js)); return __v === undefined ? null : JSON.stringify(__v); })()"
        web.evaluateJavaScript(wrapped) { val, err in  // safety-ok: uitest eval RPC
            if let err {
                return done(["ok": false, "error": err.localizedDescription])
            }
            if let s = val as? String, let d = s.data(using: .utf8),
               let parsed = try? JSONSerialization.jsonObject(with: d, options: .fragmentsAllowed) {
                return done(["ok": true, "result": parsed])
            }
            done(["ok": true, "result": NSNull()])
        }
    }

    private func dispatchAction(_ req: [String: Any], app: App, done: @escaping ([String: Any]) -> Void) {
        let name = req["name"] as? String ?? ""
        switch name {
            case "floor":
                let to = req["to"] as? String ?? "basement"
                if to == "center" || to == "greenlight" || to == "runway" {
                    if !app.upstairs { app.followUp() }  // as the app's own switches up: Center rings the tab's workspace
                    app.show()
                    app.pageFloor(to == "center" ? "greenlight" : to, of: app.primaryCenter)
                } else {
                    app.floorDown(to)  // the floor bar's way down, as a cut
                    app.basement()
                }
                done(["ok": true, "upstairs": app.upstairs, "floor": to])
            case "menuItem":  // --text T [--window W]: a click on the main menu's item T, as if W were key, after AppKit validates it
                if let t = req["window"] as? String {
                    guard let w = window(for: t, app: app) else { return done(["ok": false, "error": "no window"]) }
                    app.uitestKeyWindow = w
                }
                defer { app.uitestKeyWindow = nil }
                let title = req["text"] as? String ?? ""
                guard let m = NSApp.mainMenu?.items.compactMap(\.submenu).first(where: { $0.indexOfItem(withTitle: title) >= 0 }) else {
                    return done(["ok": false, "error": "no menu item"])
                }
                let i = m.indexOfItem(withTitle: title)
                m.update()
                guard m.items[i].isEnabled else { return done(["ok": true, "enabled": false]) }
                m.performActionForItem(at: i)
                done(["ok": true, "enabled": true])
            case "floorBar":  // --window W --to runway|greenlight|basement|pipe: W's title-bar floor control, as a click on it (the app's own paths)
                guard let w = window(for: req["window"] as? String ?? "dashboard", app: app), let go = app.floorGo[ObjectIdentifier(w)]?.1
                else { return done(["ok": false, "error": "no floor bar"]) }
                go(req["to"] as? String ?? "basement")
                done(["ok": true])
            case "toggleChat":
                app.setChat(hidden: !app.chatHidden)
                done(["ok": true, "chatShown": app.chatShown])
            case "popChat":  // --out true|false: the chat pane's pop-out knob (its own window, or back on Center's right wall)
                app.popChat(out: req["out"] as? Bool ?? true)
                done(["ok": true, "chatOut": app.greenlight.chatOut, "visible": app.chatWindow.isVisible])
            case "openSettings":
                if let tab = (req["tab"] ?? req["to"]) as? String, !tab.isEmpty { app.greenlight.settingsTab = tab }  // a pane by name, for screenshots
                if let r = req["path"] as? String, !r.isEmpty { app.greenlight.settingsTab = "Repositories"; app.greenlight.settingsRepo = r }  // "repo" or "repo/kind": its Prompts tab
                app.greenlight.settingsOpen = true
                app.presentWindow(app.settingsWindow)
                done(["ok": true, "settingsOpen": true, "tab": app.greenlight.settingsTab])
            case "audioPick":  // --to input|output --text <uid>[\n<name>] ("" for System default): Settings' device pick, e.g. one unplugged
                let p: AudioPick = req["to"] as? String == "output" ? .output : .input, t = (req["text"] as? String ?? "").components(separatedBy: "\n")
                p.set(t[0].isEmpty ? nil : AudioDevice(uid: t[0], name: t.count > 1 ? t[1] : t[0])); app.greenlight.objectWillChange.send()
                done(["ok": true, "uid": p.uid, "route": audioRoute(p.uid, AudioDevices.shared.list(p)).rawValue])
            case "speechPick":  // --to apple|live|gemini [--text <saved voice>]: Settings' Speaking voice as saved, no preview (it would open a socket)
                let kind = req["to"] as? String ?? "apple"
                ud.set(kind, forKey: "speech")
                if let api = LiveAPI.of(kind), let v = req["text"] as? String { ud.set(v, forKey: api.voiceKey) }
                app.greenlight.objectWillChange.send()
                done(["ok": true, "kind": Speech.shared.kind, "voice": LiveAPI.of(kind)?.voice ?? ""])
            case "settingsFit":  // where Settings' native controls (search field, pop-ups, switches, sliders) sit against window & scroll-clip edges
                func controls(_ v: NSView) -> [NSView] { (v is NSControl && !v.isHiddenOrHasHiddenAncestor ? [v] : []) + v.subviews.flatMap(controls) }
                app.settingsWindow.contentView?.layoutSubtreeIfNeeded()
                let vs = controls(app.settingsHost), xs = vs.map { $0.convert($0.bounds, to: nil) }, w = app.settingsWindow.contentLayoutRect.width
                let out = zip(vs, xs).compactMap { v, r -> String? in
                    if r.minX < 0 || r.maxX > w { return "\(type(of: v)) \(String(format: "%.1f…%.1f", r.minX, r.maxX))" }
                    if !(v is NSScroller), let clip = v.enclosingScrollView?.contentView {
                        let cr = clip.convert(clip.bounds, to: nil)
                        if r.minX < cr.minX - 0.5 || r.maxX > cr.maxX + 0.5 {
                            return "\(type(of: v)) \(String(format: "%.1f…%.1f", r.minX, r.maxX)) clip \(String(format: "%.1f…%.1f", cr.minX, cr.maxX))"
                        }
                    }
                    return nil
                }
                let round1: (CGFloat) -> Double = { Double(($0 * 10).rounded() / 10) }
                let panes = UITestServer.settingsScrolls(app.settingsHost)
                var tags = [String]()
                _ = UITestServer.firstView(in: app.settingsWindow) { v in
                    if v is UITestTag.TagView, let id = v.identifier?.rawValue { tags.append(id) }
                    return false
                }
                var barList: Any = NSNull()  // null: no report yet, or a host older than #682
                if let bars = app.greenlight.autonomy?.writtenBar { barList = bars.map { ["id": $0.id, "min": $0.min] as [String: Any] } }
                done(["ok": true, "width": Int(w), "controls": xs.count, "fields": vs.filter { $0 is NSTextField }.count,
                      "tab": app.greenlight.settingsTab, "tags": tags, "launch": app.greenlight.termOpens, "appearance": appearanceMode,
                      "accent": accentName, "theme": themeName, "custom": customColors, "contrastWarning": customContrastWarningText() ?? "", "size": Int(fontSize),
                      "paneKeys": panes.first.map { UITestServer.keyViews($0.contentView).count } ?? 0,
                      "formKeys": panes.dropFirst().last.map { UITestServer.keyViews($0.contentView).count } ?? 0,
                      "formHeight": Int(panes.dropFirst().last?.documentView?.frame.height ?? 0),
                      "buttons": vs.filter { $0 is NSButton }.count, "switches": vs.filter { $0 is NSSwitch }.count, "outside": out,
                      "awayEnabled": app.greenlight.awayHoursEnabled, "awayKinds": app.greenlight.awayInterruptKinds,
                      "testHostEnabled": app.greenlight.testHostEnabled,
                      // Autonomy › Full send answers: the entries as the host last reported them, the add row's scope, the (?) popover
                      "bars": barList,
                      "barDraft": [app.greenlight.barDraftRepo, app.greenlight.barDraftKind], "barHelpOpen": app.greenlight.barHelpOpen,
                      "popoverShown": NSApp.windows.contains { $0.isVisible && String(describing: type(of: $0)).contains("Popover") },
                      "speech": Speech.shared.kind, "speechVoice": LiveAPI.of(Speech.shared.kind)?.voice ?? "",
                      "minX": round1(xs.map(\.minX).min() ?? 0), "maxX": round1(xs.map(\.maxX).max() ?? 0)])
            case "models":  // --text "name\tid" lines: added to the model list as `harness.py models` lists them (call again until `loading` is false:
                // a list still loading replaces it); --fallbacks [[harness, model, effort]]: the chat model's, as saved; --resetFallbacks true: restore nil;
                // --failed true|false: as when the list couldn't be read, or could
                let c = app.greenlight
                if let f = req["fallbacks"] as? [[String]] {
                    guard f.allSatisfy({ $0.count >= 2 }) else { return done(["ok": false, "error": "fallback needs [harness, model]"]) }
                    c.modelFallbacks = f.map { ModelFallback(harness: $0[0], model: $0[1], effort: $0.count > 2 ? $0[2] : "") }
                }
                if req["resetFallbacks"] as? Bool == true { c.modelFallbacks = nil }
                var added = false
                for l in (req["text"] as? String ?? "").split(separator: "\n") {
                    let p = l.split(separator: "\t", maxSplits: 1).map(String.init)
                    if p.count == 2 {
                        added = true
                        if !c.availableModels.contains(where: { $0.1 == p[1] }) { c.availableModels.append((p[0], p[1])) }
                    }
                }
                if added {
                    c.telemetry.uitestCatalogInjected = true
                    if c.modelDiscovery != .loading { c.modelDiscovery = .loaded }  // --uitest only: keep later onAppear loadModels() from overwriting injected items
                }
                if let failed = req["failed"] as? Bool { c.modelDiscovery = failed ? .failed : .loaded }
                done(["ok": true, "loading": c.modelDiscovery == .loading, "loaded": c.modelDiscovery == .loaded, "models": c.availableModels.count])
            case "modelPicker":  // --path chat|pages|fullsend: opens it on that setting; --to all|favorites|<maker>, --text <query>, --favorites [[model, effort]],
                // --more true: all of each maker's models; --reset true: closes it. Always: what the setting holds, and `drawn`: the tags in the window
                let c = app.greenlight, ui = ModelPickerState.shared
                func on<T>(_ key: ReferenceWritableKeyPath<Core, T>) -> Binding<T> { Binding(get: { c[keyPath: key] }, set: { c[keyPath: key] = $0 }) }
                switch req["path"] as? String {
                case "chat": app.openModelPicker(ModelPickerRequest(title: "Chat model", model: on(\.model), effort: on(\.effort), fallbacks: on(\.modelFallbacks)))
                case "pages": app.openModelPicker(ModelPickerRequest(title: "Workspace pages", model: on(\.designModel), effort: on(\.designEffort), fallbacks: on(\.designFallbacks), allowedHarnesses: writerHarnesses, tier: .fast))
                case "fullsend": app.openModelPicker(ModelPickerRequest(title: "Full send model", model: on(\.fsModel), effort: on(\.fsEffort)))
                default: break
                }
                if let f = req["favorites"] as? [[String]] { c.settings.modelFavorites = f.filter { $0.count == 2 }.map { ModelFavorite(model: $0[0], effort: $0[1]) } }
                if let to = req["to"] as? String { ui.filter = to == "all" ? .all : to == "favorites" ? .favorites : ModelManufacturer(rawValue: to).map { .maker($0) } ?? .all }
                if let q = req["text"] as? String { ui.query = q }
                if let more = req["more"] as? Bool { ui.expanded = more ? Set(ModelManufacturer.allCases) : [] }
                if req["reset"] as? Bool == true { ui.close() }
                let chain = ui.request?.chain()  // what's saved; `drawn` is what the window shows
                var drawn = [String]()
                _ = UITestServer.firstView(in: app.modelPickerWindow) { v in
                    if v is UITestTag.TagView, !v.isHiddenOrHasHiddenAncestor, let id = v.identifier?.rawValue { drawn.append(id) }  // SwiftUI's lazy list keeps a removed row's views, hidden
                    return false
                }
                done(["ok": true, "open": ui.request != nil || ui.chain != nil, "visible": app.modelPickerWindow.isVisible, "title": app.modelPickerWindow.title,
                      "chain": (chain?.entries ?? []).map { [$0.model, $0.effort] }, "automatic": chain?.automatic ?? false,
                      "missing": (chain?.entries ?? []).map(\.model).filter { !c.modelDiscovery.lists($0, in: c.availableModels) },
                      "favorites": c.settings.modelFavorites.map { [$0.model, $0.effort] }, "drawn": drawn, "query": ui.query])
            case "bugReport":  // --open true: Help › Report a Bug…; --title, --text, --files [paths], --looked, --diagnostics: as typed, picked or ticked;
                // --tab words|diagnostics|attachments. Always: where it is, and `drawn`: the tags in the window
                let ui = BugReportState.shared
                if req["open"] as? Bool == true { app.appReportBug() }
                if let t = req["title"] as? String { ui.title = t }
                if let t = req["text"] as? String { ui.words = t }
                if let f = req["files"] as? [String] { ui.add(f.map { URL(fileURLWithPath: $0) }) }
                if let on = req["looked"] as? Bool { ui.looked = on }
                if let on = req["diagnostics"] as? Bool { ui.diagnostics = on }
                if let t = req["tab"] as? String { ui.tab = t == "diagnostics" ? .diagnostics : t == "attachments" ? .attachments : .words }
                var drawn = [String]()
                _ = UITestServer.firstView(in: app.bugReportWindow) { v in
                    if v is UITestTag.TagView, let id = v.identifier?.rawValue { drawn.append(id) }
                    return false
                }
                let stage: String = switch ui.stage {
                case .edit: "edit"
                case .preview: "preview"
                case .done(let o): switch o { case .filed: "filed"; case .missing: "missing"; case .drag: "drag"; case .form: "form"; case .unsure: "unsure" }
                }
                done(["ok": true, "visible": app.bugReportWindow.isVisible, "stage": stage, "busy": ui.busy, "error": ui.error, "titleError": ui.titleError, "wordsError": ui.wordsError,
                      "title": ui.title, "files": ui.files.map(\.name), "looked": ui.looked, "can": ui.can, "sheet": app.bugReportWindow.attachedSheet != nil, "drawn": drawn])
            case "setup":  // --open true: Help › Set Up Greenlight…; --facts "os Darwin\n…": what the host answers (Setup.swift), "" for no answer;
                // --installs JSON: what an install answers; --secs N: after how long; --stage move|check; --archive PATH; --protocol N: the one this app speaks. Always: where it is, and `drawn`
                let ui = SetupState.shared
                if let f = req["facts"] as? String { ui.executor = SetupStub(facts: f, installs: req["installs"] as? String ?? "", secs: (req["secs"] as? NSNumber)?.doubleValue ?? 0) }
                if let a = req["archive"] as? String { ui.archive = URL(fileURLWithPath: a) }
                if let n = (req["protocol"] as? NSNumber)?.intValue { appProtocol = n }
                if let s = req["stage"] as? String { ui.stage = s == "move" ? .move : .check }
                if req["open"] as? Bool == true { app.appSetup() }
                var drawn = [String]()
                _ = UITestServer.firstView(in: app.setupWindow) { v in
                    if v is UITestTag.TagView, let id = v.identifier?.rawValue { drawn.append(id) }
                    return false
                }
                done(["ok": true, "visible": app.setupWindow.isVisible, "stage": "\(ui.stage)", "busy": ui.busy, "error": ui.error, "detail": ui.detail, "code": ui.facts?.code ?? "",
                      "canInstall": ui.canInstall, "command": ui.facts?.command ?? "", "missing": ui.facts?.rows.filter { !$0.ok }.map(\.id) ?? [], "drawn": drawn])
            case "update":  // --stage ready|voice|action|report|typing|inUse|applying|failed|idle, with --version V --notes T --busy T --title T --note T
                // --forwards N: the updater in that state (it checks nothing here). Always: the stage it's in, and `drawn`
                let ui = Updater.shared, text = { (k: String) in req[k] as? String ?? "" }
                if let s = req["stage"] as? String {
                    let r = Release(channel: text("version").hasPrefix("main") ? "main" : "stable", version: text("version"), build: 1234, notes: text("notes"),
                                    app: .init(url: URL(fileURLWithPath: "/"), sha256: "", size: 1))
                    app.wireUpdater()
                    let n = (req["forwards"] as? NSNumber)?.intValue ?? 0
                    ui.forwards = { n }
                    ui.held = { _, away in away ? .inUse : nil }  // not this Mac's real idle time
                    ui.stub(Updater.Hold(rawValue: s).map { .waiting($0) } ?? ["ready": .ready, "applying": .applying, "failed": .failed(text("note"))][s] ?? .idle,
                            text("version").isEmpty ? nil : r, busy: text("busy"), title: text("title"), note: text("note"),
                            fixes: FixedBug.parse(req["fixes"]))
                    s == "idle" ? ui.close() : app.showUpdate(key: false)
                }
                var drawn = [String]()
                _ = UITestServer.firstView(in: app.updateWindow) { v in
                    if v is UITestTag.TagView, let id = v.identifier?.rawValue { drawn.append(id) }
                    return false
                }
                done(["ok": true, "visible": app.updateWindow.isVisible, "stage": "\(ui.stage)", "drawn": drawn])
            case "closeSettings":
                app.greenlight.settingsOpen = false
                app.settingsWindow.orderOut(nil)
                done(["ok": true, "settingsOpen": false])
            case "inboxPing":  // --text "<question>\nOptions: a | b" [--path <workspace>]; not Core.ping, whose banner needs a bundle
                guard let text = req["text"] as? String else { return done(["ok": false, "error": "missing text"]) }
                let (said, options) = splitOptions(text), ws = req["path"] as? String
                app.greenlight.questions.append(Question(text: said, options: options, ping: true, key: ws, ws: ws.map { [$0] }))
                done(["ok": true, "waiting": app.greenlight.waiting.count])
            case "inboxConfirm":  // Clear all's question in the footer, as ⇧⌫ asks it
                app.greenlight.inboxConfirm = true
                done(["ok": true])
            case "clearInbox":
                app.greenlight.clearInbox()
                done(["ok": true, "waiting": app.greenlight.waiting.count])
            case "undoAuto":  // --key K [--host H]: what the Answered row's Ask again runs, on the auto answer from that host
                let h = req["host"] as? String
                guard let q = app.greenlight.questions.last(where: { $0.auto != nil && $0.key == req["key"] as? String
                                                                   && (h == nil || sameHost(app.greenlight.askedOn($0), h ?? "")) })
                else { return done(["ok": false, "error": "no auto answer"]) }
                app.greenlight.undoAuto(q)
                done(["ok": true, "auto": q.auto ?? ""])
            case "openInbox", "closeInbox":
                app.greenlight.inboxOpen = name == "openInbox"
                done(["ok": true, "waiting": app.greenlight.waiting.count])
            case "rescan":
                app.rescan()
                done(["ok": true])
            case "treesHold":  // --on true|false: count dash.py trees fetches (state.trees); while on, each hangs (a sleep) until treesEnd or the app kills it,
                // and the stream is quiet (its frames are `frame`'s): cut now, it comes back in 10 s as a sleep, and real once off
                trees.hold = req["on"] as? Bool ?? true
                if trees.hold || trees.stream != nil { app.dashProc?.terminate(); trees.stream = nil }
                hookSsh()
                done(["ok": true])
            case "macStream":  // --on true|false: the Mac's own stream beside a server's (uitestOnServer): off, it's cut now and
                // every restart (10 s apart) fails at once, an outage the server's frames don't hide; on, the next restart is real
                trees.macDown = !(req["on"] as? Bool ?? true)
                if trees.macDown { app.localDashProc?.terminate() }
                hookSsh()
                done(["ok": true, "macSide": macSide])
            case "treesEnd":  // the held fetch exits (a failure), as a dead link's would
                trees.held?.terminate()
                done(["ok": true])
            case "pushTrees":  // a fetch asked for, as the sidebar's ↻ asks (a tree op's refresh pokes a live stream: wantTrees)
                app.pushTrees()
                done(["ok": true, "again": app.treesAgain])
            case "ageTrees":  // --secs N: the last fetch started, both streams' last frames landed and the bridges were last asked for
                // metrics N s ago (the 5 s refresh going down, the 60 s hung-fetch kill, the 30 s metrics ask)
                let at = Date(timeIntervalSinceNow: -(req["secs"] as? Double ?? 0))
                app.dashStream.treesAt = at; app.dashStream.localTreesAt = at; app.dashStream.metricsAt = at
                if req["stream"] as? String == "mac" { app.dashStream.localStreamTreesAt = at }  // --stream mac: the Mac's frame only, the server's stays
                else if req["stream"] as? Bool ?? true { app.dashStream.streamTreesAt = at; app.dashStream.localStreamTreesAt = at }  // --stream false: the frames' stay
                done(["ok": true])
            case "frame":  // --server true|false [--mark M]: a stream line through the real handler (dashFrame), its `basement` the
                // last published trees (marked M, listOk) and no snapshot (an error line: Center's pucks stay)
                var b = app.lastTreesObj ?? ["trees": []]
                b["panes"] = nil; b["pane_events"] = nil; b["listOk"] = true; b["uitestMark"] = req["mark"] as? String ?? ""
                if let at = req["listedAt"] as? Double { b["listedAt"] = at }  // --listedAt T: when its host listed it (newerTrees)
                let line = (try? JSONSerialization.data(withJSONObject: ["error": "uitest", "basement": b])).map { String(decoding: $0, as: UTF8.self) } ?? ""
                app.dashFrame(line, server: req["server"] as? Bool ?? true)
                done(["ok": !line.isEmpty])
            case "heartbeat":  // a quiet tick through the real handler, without advancing the live stream sequence
                guard let ts = req["ts"] as? Int, app.serverSnapObj != nil || app.localSnapObj != nil else {
                    return done(["ok": false, "error": "no snapshot or timestamp"])
                }
                let start = ProcessInfo.processInfo.systemUptime
                app.dashFrame("{\"kind\":\"heartbeat\",\"ts\":\(ts)}", server: app.serverSnapObj != nil)
                done(["ok": true, "ms": (ProcessInfo.processInfo.systemUptime - start) * 1000])
            case "snapshots":  // --n N: the stream's last snapshot again, N times, through the real handler (dashFrame): the next N
                // snapshots with nothing changed, landed now, not 5 s apart (Core.carryOn's "nothing happens over two more snapshots")
                let server = app.serverSnapObj != nil
                // as a legacy frame (no kind/seq/rev): a replay must not rewind the live stream's seq, or its next frame reads as a
                // gap and the app restarts the stream (a 10 s hole a later poke_stream can fall into)
                let replay = (app.serverSnapObj ?? app.localSnapObj).map { $0.filter { !["kind", "seq", "base_seq", "rev", "basement_rev"].contains($0.key) } }
                let line = replay.flatMap { try? JSONSerialization.data(withJSONObject: $0) }
                    .map { String(decoding: $0, as: UTF8.self) } ?? ""
                for _ in 0..<(req["n"] as? Int ?? 1) { app.dashFrame(line, server: server) }
                done(["ok": !line.isEmpty])
            case "ride":  // --up [true, false, …]: app.ride for each in turn, at once; the ones after the first land mid-ride
                for up in req["up"] as? [Bool] ?? [] { app.ride(up: up) }
                done(["ok": true, "riding": app.riding, "rideNext": app.rideNextName])
            case "press":  // --steps [..]: the user's own ways between floors, in turn at once (the ones after the first land mid-ride)
                let errs = (req["steps"] as? [String] ?? []).compactMap { press($0, app: app) }
                done(["ok": errs.isEmpty, "errors": errs, "riding": app.riding, "rideNext": app.rideNextName])
            case "chatClear":
                app.greenlight.clear()
                done(["ok": true])
            case "sendChat":  // [--window l1:<id>]: that window's chat (its composer's send), else the main one's
                guard let text = req["text"] as? String, !text.isEmpty else {
                    return done(["ok": false, "error": "missing text"])
                }
                (l1(req["window"] as? String ?? "", app: app)?.core ?? app.greenlight).send(text)
                done(["ok": true])
            case "voiceDemo":  // --to stage|transcript|off [--text "your words\nChief's"] [--window l1:<id>] [--board true]: voice mode's
                // screen without the mic, for screenshots; --board: the idle board (what needs you, its rows' links), as voice mode's start draws it
                let v = (l1(req["window"] as? String ?? "", app: app)?.core ?? app.greenlight).voice, to = req["to"] as? String ?? "stage"
                v.on = to != "off"; v.transcript = to == "transcript"
                if v.on && req["board"] as? Bool == true { v.listening() }
                if let t = req["text"] as? String { let p = t.components(separatedBy: "\n"); v.heard = p[0]; v.caption = p.count > 1 ? p[1] : "" }
                done(["ok": true, "on": v.on, "transcript": v.transcript, "captions": v.captions])
            case "runDemo":  // --to think|stack|long|parallel|screens|ask|reply|asked|count|off: the chat as such a run shows it (RunLooks.swift), its steps
                // backdated, nothing sent; "reply", "asked" and "count" leave a reply in its place. --look default|phosphor: the chat's look
                if let l = req["look"] as? String { app.greenlight.voice.look = lookNamed(l) }
                Self.runDemo(app.greenlight, req["to"] as? String ?? "stack")
                done(["ok": true])
            case "agePointed":  // --secs N: Chief pointed at its agent N s ago (Core.pointed: the 10-minute cutoff)
                app.greenlight.pointed?.at = Date(timeIntervalSinceNow: -(req["secs"] as? Double ?? 0))
                done(["ok": true, "pointed": app.greenlight.pointed != nil])
            case "voiceTurn":  // --text: the recognizer's last words as push to talk lets go (Voice.turn); no mic, nothing starts listening
                let v = app.greenlight.voice, was = v.ptt
                v.ptt = true; v.heard = req["text"] as? String ?? ""; v.turn(); v.ptt = was
                done(["ok": true, "captions": v.captions])
            case "voiceCaptions":  // the header's captions knob
                app.greenlight.voice.captions.toggle()
                done(["ok": true, "captions": app.greenlight.voice.captions])
            case "toggleCanvas":  // the chat canvas's header (#208): collapse or show it
                app.greenlight.canvas.collapsed.toggle()
                done(["ok": true, "collapsed": app.greenlight.canvas.collapsed])
            case "expandLastVisual":  // inline visual header's Expand in Canvas button (#1308)
                let visuals = (app.greenlight.msgs.last?.resolvedBlocks ?? []).filter(\.isVisual)
                let idx = req["index"] as? Int ?? 0
                guard visuals.indices.contains(idx) else {
                    return done(["ok": false, "error": "no visual block at index \(idx) in last reply"])
                }
                app.greenlight.canvas.inspect(visuals[idx], popout: req["popout"] as? Bool ?? false)
                done(["ok": true, "canvasShown": app.greenlight.canvas.has])
            case "chatControl":  // inspect/click native chat controls via UITestTag or send real key events in inline table filter (#1318)
                let op = req["op"] as? String ?? "frames"
                let chatView: NSView = app.primaryCenter.chat
                let chatWin = chatView.window ?? app.window
                chatView.layoutSubtreeIfNeeded()
                func collectTags(_ root: NSView) -> [(id: String, frame: CGRect, view: NSView)] {
                    var out: [(String, CGRect, NSView)] = []
                    func walk(_ v: NSView) {
                        if v is UITestTag.TagView, !v.isHiddenOrHasHiddenAncestor, let raw = v.identifier?.rawValue, !raw.isEmpty {
                            out.append((raw, v.convert(v.bounds, to: nil), v))
                        }
                        for sub in v.subviews { walk(sub) }
                    }
                    walk(root)
                    return out
                }
                let query = req["text"] as? String ?? ""
                let tags = collectTags(chatView)
                if op == "frames" {
                    let matched = tags.filter { query.isEmpty || $0.id == query || $0.id.hasPrefix(query) }
                    done([
                        "ok": true,
                        "items": matched.map { [
                            "id": $0.id,
                            "x": Int($0.frame.origin.x.rounded()), "y": Int($0.frame.origin.y.rounded()),
                            "w": Int($0.frame.width.rounded()), "h": Int($0.frame.height.rounded()),
                        ] },
                    ])
                } else if op == "clearVisualContexts" {
                    app.greenlight.visualContexts = []
                    done(["ok": true, "visualContextCount": 0])
                } else if op == "click" {
                    guard let hit = tags.last(where: { $0.id == query || $0.id.hasPrefix(query) }) else {
                        return done([
                            "ok": false,
                            "error": "no chat tag matching \(query)",
                            "tags": tags.map(\.id),
                        ])
                    }
                    let frameNow: CGRect
                    let inView: Bool
                    if let root = chatWin.contentView, let scroll = hit.view.enclosingScrollView {
                        if let scrolled = UITestServer.scrollIntoSettingsClip(scroll, root, hit.view) {
                            frameNow = scrolled
                            inView = true
                        } else {
                            frameNow = hit.view.convert(hit.view.bounds, to: nil)
                            let seen = scroll.contentView.convert(scroll.contentView.bounds, to: nil)
                            inView = frameNow.width > 1 && frameNow.height > 1 && seen.contains(CGPoint(x: frameNow.midX, y: frameNow.midY))
                        }
                    } else {
                        frameNow = hit.view.convert(hit.view.bounds, to: nil)
                        inView = frameNow.width > 1 && frameNow.height > 1
                    }
                    let winPt = CGPoint(x: frameNow.midX, y: frameNow.midY)
                    let ts = ProcessInfo.processInfo.systemUptime
                    let wn = chatWin.windowNumber
                    var pressed = false
                    if let down = NSEvent.mouseEvent(with: .leftMouseDown, location: winPt, modifierFlags: [], timestamp: ts, windowNumber: wn, context: nil, eventNumber: 0, clickCount: 1, pressure: 1),
                       let up = NSEvent.mouseEvent(with: .leftMouseUp, location: winPt, modifierFlags: [], timestamp: ts + 0.02, windowNumber: wn, context: nil, eventNumber: 0, clickCount: 1, pressure: 0) {
                        NSApp.postEvent(up, atStart: true)
                        chatWin.sendEvent(down)
                        if let e = NSApp.nextEvent(matching: .leftMouseUp, until: .distantPast, inMode: .default, dequeue: true) { chatWin.sendEvent(e) }
                        RunLoop.main.run(until: Date().addingTimeInterval(0.05))
                        pressed = true
                    }
                    var reply: [String: Any] = [
                        "ok": pressed,
                        "id": hit.id,
                        "inView": inView,
                        "w": Int(frameNow.width.rounded()),
                        "h": Int(frameNow.height.rounded()),
                        "visualContextCount": app.greenlight.visualContexts.count,
                        "visualContextLabels": app.greenlight.visualContexts.map(\.label),
                        "draft": app.greenlight.input,
                    ]
                    if query == "prose-copy-text" {
                        reply["pasteboard"] = NSPasteboard.general.string(forType: .string) ?? ""
                    }
                    done(reply)
                } else if op == "filterKey" {
                    let prevDraft = app.greenlight.input
                    let prevVim = app.greenlight.vim
                    let prevFiles = app.greenlight.files
                    if let draft = req["draft"] as? String { app.greenlight.input = draft }
                    func findFilterField(_ v: NSView) -> NSTextField? {
                        if let tf = v as? NSTextField, tf.accessibilityIdentifier() == "inline-table-filter" || tf.placeholderString?.contains("Filter rows") == true {
                            return tf
                        }
                        for sub in v.subviews { if let found = findFilterField(sub) { return found } }
                        return nil
                    }
                    func findComposerControl(_ v: NSView) -> NSResponder? {
                        if let tf = v as? NSTextField, tf.isEditable,
                           tf.accessibilityIdentifier() != "inline-table-filter",
                           tf.placeholderString?.contains("Filter rows") != true { return tf }
                        if let tv = v as? NSTextView, tv.isEditable, !Core.isNonComposerTextView(tv) { return tv }
                        for sub in v.subviews { if let found = findComposerControl(sub) { return found } }
                        return nil
                    }
                    guard let tf = findFilterField(chatView) else {
                        app.greenlight.input = prevDraft
                        return done(["ok": false, "error": "no inline-table-filter field found in chat"])
                    }
                    chatWin.makeFirstResponder(tf)
                    if let typed = req["typed"] as? String, !typed.isEmpty, let editor = chatWin.firstResponder as? NSTextView {
                        editor.insertText(typed, replacementRange: NSRange(location: NSNotFound, length: 0))
                    }
                    let ts = ProcessInfo.processInfo.systemUptime
                    let wn = chatWin.windowNumber
                    let ctrlC = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: .control, timestamp: ts, windowNumber: wn, context: nil, characters: "\u{03}", charactersIgnoringModifiers: "c", isARepeat: false, keyCode: 8)
                    let ctrlR = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: .control, timestamp: ts + 0.02, windowNumber: wn, context: nil, characters: "\u{12}", charactersIgnoringModifiers: "r", isARepeat: false, keyCode: 15)
                    let vimX = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [], timestamp: ts + 0.04, windowNumber: wn, context: nil, characters: "x", charactersIgnoringModifiers: "x", isARepeat: false, keyCode: 7)
                    let cmdV = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: .command, timestamp: ts + 0.06, windowNumber: wn, context: nil, characters: "v", charactersIgnoringModifiers: "v", isARepeat: false, keyCode: 9)
                    // Route through the real App.vimMonitor handler (handleChatKeyDown) so local-monitor logic is truly exercised
                    let ctrlCPassed = ctrlC.map { app.handleChatKeyDown($0) != nil } ?? false
                    let ctrlRPassed = ctrlR.map { app.handleChatKeyDown($0) != nil } ?? false
                    app.greenlight.vim = true
                    let vimPassed = vimX.map { app.handleChatKeyDown($0) != nil } ?? false
                    app.greenlight.vim = prevVim
                    // ⌘V with a file URL on the pasteboard must NOT attach it to the composer while Filter rows is focused
                    let tmpFile = FileManager.default.temporaryDirectory.appendingPathComponent("gl-uitest-filter-\(UUID().uuidString).txt")
                    try? "probe".write(to: tmpFile, atomically: true, encoding: .utf8)
                    defer { try? FileManager.default.removeItem(at: tmpFile) }
                    let pb = NSPasteboard.general
                    let savedPB = pb.string(forType: .string)
                    pb.clearContents()
                    pb.writeObjects([tmpFile as NSURL])
                    let pastePassed = cmdV.map { app.handleChatKeyDown($0) != nil } ?? false
                    let filesAfterFilterPaste = app.greenlight.files.count
                    pb.clearContents()
                    if let savedPB { pb.setString(savedPB, forType: .string) }
                    let draftAfter = app.greenlight.input
                    let histOpen = app.greenlight.hq != nil
                    let filtText = tf.stringValue
                    // Positive control: Control-C in the actual composer DOES clear the draft
                    var composerCtrlCCleared = false
                    if let comp = findComposerControl(chatView) {
                        chatWin.makeFirstResponder(comp)
                        RunLoop.main.run(until: Date().addingTimeInterval(0.02))
                        if let ctrlC { _ = app.handleChatKeyDown(ctrlC) }
                        composerCtrlCCleared = app.greenlight.input.isEmpty
                    }
                    app.greenlight.input = prevDraft
                    app.greenlight.files = prevFiles
                    chatWin.makeFirstResponder(nil)
                    done([
                        "ok": true,
                        "draft": draftAfter,
                        "historyOpen": histOpen,
                        "filterText": filtText,
                        "ctrlCPassed": ctrlCPassed,
                        "ctrlRPassed": ctrlRPassed,
                        "vimPassed": vimPassed,
                        "pastePassed": pastePassed,
                        "filesAttached": filesAfterFilterPaste - prevFiles.count,
                        "composerCtrlCCleared": composerCtrlCCleared,
                    ])
                } else {
                    done(["ok": false, "error": "unknown chatControl op \(op)"])
                }
            case "openPalette":
                app.basement()
                (app.termWindow.contentView as? WKWebView)?.callJS("window.term && term.palette", [true])
                done(["ok": true])
            case "paletteText":  // the native search field's text-input path
                guard let input = app.palettePanel?.firstResponder as? NSTextInputClient, let text = req["text"] as? String else {
                    return done(["ok": false, "error": "no palette input"])
                }
                input.insertText(text, replacementRange: NSRange(location: NSNotFound, length: 0))
                done(["ok": true])
            case "composerText":  // the native chat composer's text-input path (into the window's focused NSTextInputClient)
                let target = req["window"] as? String ?? "dashboard"
                guard let win = window(for: target, app: app),
                      let input = win.firstResponder as? NSTextInputClient,
                      let text = req["text"] as? String else {
                    return done(["ok": false, "error": "no focused composer input in \(target)"])
                }
                input.insertText(text, replacementRange: NSRange(location: NSNotFound, length: 0))
                done(["ok": true])
            case "paletteState":
                done(["ok": true, "visible": app.palettePanel?.isVisible == true, "query": app.paletteModel.query,
                      "scope": app.paletteModel.scope.rawValue, "items": app.paletteModel.allItems.map { $0.id },
                      "ranked": app.paletteModel.ranked.map { $0.item.id },
                      "selected": app.paletteModel.selectedItem?.item.id ?? "",
                      "transcriptSearching": app.paletteModel.transcriptSearching,
                      "transcriptCount": app.paletteModel.transcriptItems.count,
                      "termWindow": app.paletteTermWeb?.window.map { UITestServer.name($0, app) } ?? NSNull(),  // the Basement its tab items are
                      "pending": Dictionary(uniqueKeysWithValues: app.pendingPalette.map { (String($0.key), $0.value.count) })])
            case "lastBanner":  // the userInfo of the banner Core.notify would have posted last (none: --uitest posts no OS banner)
                if req["clear"] as? Bool == true { app.greenlight.lastBanner = nil }
                done(["ok": true, "info": app.greenlight.lastBanner ?? NSNull()])
            case "awayClock":  // [--hour H --minute M | --reset true] [--clearBanner true]: pin local clock for away-hours tests
                if req["clearBanner"] as? Bool == true { app.greenlight.lastBanner = nil }
                Core.outboxGrace = req["reset"] as? Bool == true ? Core.defaultOutboxGrace : 0  // pinned: what the tail read is caught up (a reconnect's wait is unit-tested)
                if req["reset"] as? Bool == true {
                    app.allCenters.forEach { $0.core.awayClock = Core.defaultAwayClock }
                } else if let h = req["hour"] as? Int, (0...23).contains(h) {
                    let m = max(0, min(59, req["minute"] as? Int ?? 0))
                    var comps = Calendar.current.dateComponents([.year, .month, .day], from: Date())
                    comps.hour = h; comps.minute = m; comps.second = 0
                    let pinned = Calendar.current.date(from: comps) ?? Date()
                    app.allCenters.forEach { $0.core.awayClock = { pinned } }
                }
                let flushed = app.greenlight.flushAwayHeld()
                app.tick()
                done(["ok": true, "away": app.greenlight.awayHoursConfig.isAway(at: app.greenlight.awayClock(), calendar: app.greenlight.awayCalendar), "enabled": app.greenlight.awayHoursEnabled,
                      "start": app.greenlight.awayStartMinutes, "end": app.greenlight.awayEndMinutes,
                      "interrupt": app.greenlight.awayInterruptKinds, "flushed": flushed,
                      "lastBanner": app.greenlight.lastBanner ?? NSNull()])
            case "olderBanner":  // --kind round --slot S --settled N | --kind morning-brief, each [--text T]: the banner an app from before silent news posted, through Core.notify (held while away)
                let kind = req["kind"] as? String ?? "", slot = req["slot"] as? String ?? ""
                guard kind == "morning-brief" || (kind == "round" && !slot.isEmpty) else { return done(["ok": false, "error": "kind: round (with slot) or morning-brief"]) }
                let round: [String: Any]? = kind == "round" ? ["slot": slot, "settled": req["settled"] as? Int ?? 0] : nil
                app.greenlight.lastBanner = nil
                app.greenlight.notify(title: round == nil ? "\(app.greenlight.name): Morning brief" : app.greenlight.name, body: req["text"] as? String ?? "",
                                      subtitle: nil, reply: false, id: "\(round == nil ? "brief" : "round"):\(slot)",
                                      pingKind: kind, roundMeta: round, openChat: round == nil)
                done(["ok": true, "info": app.greenlight.lastBanner ?? NSNull()])
            case "olderHeld":  // --key K: that open question, as an app from before the interrupt rule left it when it held its banner overnight; then the morning's flush
                guard let i = app.greenlight.questions.lastIndex(where: { $0.key == req["key"] as? String && $0.answer == nil }) else { return done(["ok": false, "error": "no open question with that key"]) }
                app.greenlight.questions[i].awayHeldAt = app.greenlight.awayClock().addingTimeInterval(-86_400)
                _ = app.greenlight.flushAwayHeld()
                done(["ok": true])
            case "bannerClick":  // --info <a lastBanner's info>: the notification delegate's click on that banner (App.bannerClicked)
                guard let info = req["info"] as? [String: Any] else { return done(["ok": false, "error": "missing info"]) }
                app.bannerClicked(info)
                done(["ok": true])
            case "deskRound":  // [--times ["04:00"]] [--settled N] [--budget N] [--resetBudget true] [--reset true]: configure scheduled round state for --uitest
                if req["reset"] as? Bool == true {
                    app.greenlight.roundTimes = []
                    app.greenlight.deskSettledSinceLastRound = 0
                    app.greenlight.lastRoundSlot = ""
                    app.greenlight.resetBriefRuntimeState()
                    app.greenlight.emptySlot = ""
                    app.greenlight.pendingRound = nil
                    app.greenlight.recordedRoundSlots = []
                    app.greenlight.briefsEnabled = true
                    app.greenlight.speakBriefs = false
                    app.greenlight.bannerBudget = -1
                    app.greenlight.resetBannerBudget()
                } else {
                    if let times = req["times"] as? [String] { app.greenlight.roundTimes = times }
                    if let settled = req["settled"] as? Int { app.greenlight.deskSettledSinceLastRound = settled }
                    if let be = req["briefsEnabled"] as? Bool { app.greenlight.briefsEnabled = be }
                    if let budget = req["budget"] as? Int { app.greenlight.bannerBudget = budget }
                    if req["resetBudget"] as? Bool == true { app.greenlight.resetBannerBudget() }
                }
                app.syncGlance()
                app.tick()
                done(["ok": true, "roundTimes": app.greenlight.roundTimes, "settled": app.greenlight.deskSettledSinceLastRound,
                      "bannerBudget": app.greenlight.bannerBudget,
                      "budgetLeft": app.greenlight.bannerBudgetRemaining() ?? NSNull(),
                      "deskStatus": ["state": app.glance.desk.state.rawValue, "line": app.glance.desk.line, "detail": app.glance.desk.detail],
                      "pendingRound": app.greenlight.pendingRound.map { ["slot": $0.slot, "n": $0.n, "settled": $0.settled] } ?? NSNull(),
                      "lastBanner": app.greenlight.lastBanner ?? NSNull()])
            case "closePalette":
                (app.termWindow.contentView as? WKWebView)?.callJS("window.term && term.palette", [false])
                done(["ok": true])
            case "clearErrors":
                let js = "(() => { window.__uitestErrors = []; window.__uitestConsoleErrors = []; return true; })()"
                var cleared = [String]()
                for (key, web) in activeWebViews(app: app) {
                    guard let web else { continue }
                    web.evaluateJavaScript(js, completionHandler: nil)  // safety-ok
                    cleared.append(key)
                }
                done(["ok": true, "cleared": cleared])
            case "setAppearance":
                applyAppearance(req, app: app, done: done)
            case "previewChatHover":  // capture the hover look while the test Mac keeps background windows inactive
                let target = req["window"] as? String ?? "dashboard"
                guard let c = target == "dashboard" ? app.greenlight : l1(target, app: app)?.core else {
                    return done(["ok": false, "error": "no chat: \(target)"])
                }
                let tip = req["on"] as? Bool == true ? ChatFooterBar.clearTip : ""
                c.hint = tip
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.1) {
                    app.tab.orderOut(nil)  // the OS pointer is elsewhere; keep the visual state through the screenshot
                    c.hint = tip  // a queued hover-exit may have cleared it while the pointer was away
                    done(["ok": true])
                }
            case "textSize":  // --to 11…17 (a number or a string): Settings › Text size, whole points as its slider sets them
                guard let v = (req["to"] as? Double) ?? (req["to"] as? String).flatMap({ Double($0.trimmingCharacters(in: .whitespaces)) }),
                      v.isFinite else { return done(["ok": false, "error": "textSize needs --to 11…17"]) }
                app.greenlight.restyle { fontSize = min(textSizes.upperBound, max(textSizes.lowerBound, v.rounded())) }
                done(["ok": true, "size": fontSize])
            case "restyle":  // [--accent <id>] [--theme <id>] [--colors <json>] [--codeFont <name>]: Settings › Appearance's setters (Core.restyle)
                app.greenlight.restyle {
                    if let a = req["accent"] as? String, accents.contains(where: { $0.id == a }) { accentName = a }
                    if let t = req["theme"] as? String, DSPalette.themes.contains(where: { $0.id == t }) { themeName = t }
                    if let j = req["colors"] as? String, let d = try? JSONSerialization.jsonObject(with: Data(j.utf8)) as? [String: Any] { customColors = cleanCustomColors(d) }
                    if let f = req["codeFont"] as? String, !f.isEmpty { codeFont = f }
                }
                done(["ok": true, "accent": accentSet.id, "theme": themeName, "custom": customColors, "codeFont": codeFont])
            case "openWorkspace":
                guard let path = req["path"] as? String else { return done(["ok": false, "error": "missing path"]) }
                app.toWorkspace(path)
                done(["ok": true])
            case "resize":
                let w = req["width"] as? Double ?? 1300
                let h = req["height"] as? Double ?? 900
                let target = req["window"] as? String ?? "active"
                guard let win = window(for: target, app: app) else { return done(["ok": false, "error": "no window"]) }
                var f = win.frame
                f.size = NSSize(width: max(w, Double(win.minSize.width)), height: max(h, Double(win.minSize.height)))
                win.setFrame(f, display: true)
                app.noteNormalFrame(win)
                app.scheduleSessionSave()
                done(["ok": true, "width": Int(win.frame.width), "height": Int(win.frame.height)])
            case "scroll":  // --window settings --height <points down from the top>: a pane's part below the screen's fold, for screenshots
                guard let win = window(for: req["window"] as? String ?? "active", app: app) else { return done(["ok": false, "error": "no window"]) }
                // the pane's: the tallest document (the sidebar's list is shorter)
                guard let s = win.contentView.map(UITestServer.scrollers)?.max(by: { ($0.documentView?.frame.height ?? 0) < ($1.documentView?.frame.height ?? 0) }) else {
                    return done(["ok": false, "error": "no scroll view"])
                }
                let y = req["height"] as? Double ?? 0, flipped = s.documentView?.isFlipped ?? true
                let top = flipped ? y : Double(s.documentView?.frame.height ?? 0) - Double(s.contentSize.height) - y
                s.contentView.scroll(to: NSPoint(x: 0, y: max(0, top))); s.reflectScrolledClipView(s.contentView)
                done(["ok": true, "y": Int(s.contentView.bounds.origin.y)])
            case "newL1":  // File › New Greenlight Center Window from the main one: --only a,b (omit: its projects)
                let only = req["only"] as? [String]
                app.newL1(req["only"] == nil ? app.mainOnly : only, from: app.window)
                done(["ok": true, "id": app.secondaryCenters.map(\.id).max() ?? 0, "l1": UITestServer.l1State(app)])
            case "newWindow":  // File › New Window (⌘N) with --window (dashboard, terminal, l1:<id>) as the key window
                let before = Set(app.secondaryCenters.map(\.id)), terms = app.termWins.count
                app.newWindow(in: window(for: req["window"] as? String ?? "dashboard", app: app))
                done(["ok": true, "newL1": Array(Set(app.secondaryCenters.map(\.id)).subtracting(before)), "newTerminals": app.termWins.count - terms, "l1": UITestServer.l1State(app)])
            case "paletteProject":  // ⌘J over --window, then its project item --id (omit: All projects), as Return on it picks it
                app.openPalette(actionsMode: false, from: window(for: req["window"] as? String ?? "dashboard", app: app))
                let key = "proj:\(req["id"] as? String ?? "__all__")"
                guard let item = app.paletteModel.allItems.first(where: { $0.id == key }) else { return done(["ok": false, "error": "no \(key)"]) }
                app.paletteModel.execute(item.target)
                done(["ok": true, "l1": UITestServer.l1State(app)])
            case "openProjects":  // in --window (dashboard, l1:<id>, view:<name>, terminal): the title-bar chip (--here), else File › Open Projects… (⌘⇧N)
                let t = req["window"] as? String ?? "dashboard"
                if req["here"] as? Bool ?? true { app.l1Pick(here: true, in: l1(t, app: app)) } else { app.openProjects(in: window(for: t, app: app)) }
                done(["ok": true])
            case "fullScreen":  // --window dashboard|terminal: its green button (Enter or Exit Full Screen)
                guard let win = window(for: req["window"] as? String ?? "", app: app) else { return done(["ok": false, "error": "no window"]) }
                activateApp(); win.toggleFullScreen(nil)  // an accessory app can't have a full-screen Space
                done(["ok": true])
            case "setFrame":  // --window l1:<id> --x --y --width --height: a frame as a monitor's layout left it
                guard let win = window(for: req["window"] as? String ?? "", app: app) else { return done(["ok": false, "error": "no window"]) }
                win.setFrame(NSRect(x: req["x"] as? Double ?? 0, y: req["y"] as? Double ?? 0, width: req["width"] as? Double ?? 900, height: req["height"] as? Double ?? 600), display: true)
                if !win.frameAutosaveName.isEmpty { win.saveFrame(usingName: win.frameAutosaveName) }
                app.noteNormalFrame(win)
                app.scheduleSessionSave()
                done(["ok": true, "l1": UITestServer.l1State(app)])
            case "miniaturize":  // --window W: miniaturize target window (Window › Minimize)
                guard let win = window(for: req["window"] as? String ?? "active", app: app) else { return done(["ok": false, "error": "no window"]) }
                if !win.isMiniaturized { win.miniaturize(nil) }
                app.scheduleSessionSave()
                done(["ok": true, "window": UITestServer.winState(win)])
            case "deminiaturize":
                guard let win = window(for: req["window"] as? String ?? "active", app: app) else { return done(["ok": false, "error": "no window"]) }
                if win.isMiniaturized { win.deminiaturize(nil) }
                app.scheduleSessionSave()
                done(["ok": true, "window": UITestServer.winState(win)])
            case "zoom":  // --window W: toggle zoom (Window › Zoom)
                guard let win = window(for: req["window"] as? String ?? "active", app: app) else { return done(["ok": false, "error": "no window"]) }
                app.noteNormalFrame(win)
                win.zoom(nil)
                app.scheduleSessionSave()
                done(["ok": true, "window": UITestServer.winState(win)])
            case "winState":  // --window W: inspect any window's frame & state
                guard let win = window(for: req["window"] as? String ?? "active", app: app) else { return done(["ok": false, "error": "no window"]) }
                done(["ok": true, "window": UITestServer.winState(win)])
            case "flushSession":  // flush pending session/draft/terminal persistence (before SIGKILL crash simulation in tests)
                app.flushSessionState()
                app.flushTermStates()
                app.allCenters.forEach { $0.core.flushPersistence() }
                done(["ok": true])
            case "close":  // --window l1:<id>, view:<name>, modelPicker, bugReport, setup, dashboard or terminal (the main ones hide): its close button
                let t = req["window"] as? String ?? ""
                guard t.contains(":") || ["dashboard", "terminal", "modelPicker", "bugReport", "setup", "update"].contains(t), let w = window(for: t, app: app) else { return done(["ok": false, "error": "no window"]) }
                w.performClose(nil)
                done(["ok": true, "l1": UITestServer.l1State(app)])
            case "activate":  // --window W: the app active with W key, as a click on W leaves it on a desktop (--uitest never is otherwise)
                guard let win = window(for: req["window"] as? String ?? "", app: app) else { return done(["ok": false, "error": "no window"]) }
                bringForward(win, nil) { done(["ok": true, "active": $0, "key": $1]) }
            case "keyEquivalent":  // --key t: ⌘T, --key T: ⌘⇧T, as the keyboard sends it: NSApp.sendEvent to the key window, then the main menu
                guard let k = NSApp.keyWindow, let key = req["key"] as? String, let code = ["t": 17, "g": 5][key.lowercased()] else { return done(["ok": false, "error": "no key window or key"]) }
                let flags: NSEvent.ModifierFlags = key == key.lowercased() ? .command : [.command, .shift]
                func ev(_ type: NSEvent.EventType) -> NSEvent? {
                    NSEvent.keyEvent(with: type, location: .zero, modifierFlags: flags, timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: k.windowNumber,
                                     context: nil, characters: key, charactersIgnoringModifiers: key, isARepeat: false, keyCode: UInt16(code))
                }
                guard let down = ev(.keyDown), let up = ev(.keyUp) else { return done(["ok": false, "error": "no event"]) }
                NSApp.sendEvent(down); NSApp.sendEvent(up)
                done(["ok": true])
            case "glanceControls":  // the glance, opened afresh: its controls in the order SwiftUI made them (GlanceView#n), as window frames
                openGlance(app)
                guard let win = UITestServer.glanceWin, let keys = UITestServer.firstView(in: win, named: "GlanceView").map(UITestServer.keyViews) else {
                    return done(["ok": false, "error": "no glance"])
                }
                let fs = keys.map { $0.convert($0.bounds, to: nil) }.map { [Double($0.minX), Double($0.minY), Double($0.width), Double($0.height)] }
                done(["ok": true, "width": Double(win.contentView?.bounds.width ?? 0), "controls": fs])
            case "l1State":
                app.tick()  // titles follow the chips on the tick
                done(["ok": true, "l1": UITestServer.l1State(app)])
            case "watchAsShipped":  // the Basement's hang check with its real guards from here on, not --uitest's stand-ins; replies what they read now
                app.watchAsShipped = true
                guard let web = webView(for: "terminal", app: app) else { return done(["ok": false, "error": "no terminal page"]) }
                let g = app.termWatchGuards(web)
                done(["ok": true, "active": g.active, "screenOn": g.screenOn, "visible": g.visible])
            case "hang":  // the main thread stuck for good, as a wedged app's is: only the watchdog's fallback can end it now
                done(["ok": true])
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.05) { while true { sleep(60) } }
            case "quit":
                done(["ok": true])
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.05) { NSApp.terminate(nil) }
            default:
                done(["ok": false, "error": "unknown action: \(name)"])
            }
    }

    private func dispatchScreenshot(_ req: [String: Any], app: App, done: @escaping ([String: Any]) -> Void) {
        let target = req["window"] as? String ?? "active"
        guard let path = req["path"] as? String, !path.isEmpty else {
            return done(["ok": false, "error": "missing path"])
        }
        let bar = target.hasPrefix("titlebar:")  // titlebar:<window>: the title bar alone (floor bar, project chip); snap() draws only the content
        guard let win = window(for: bar ? String(target.dropFirst(9)) : target, app: app) else {
            return done(["ok": false, "error": "unknown window: \(target)"])
        }
        if !win.isVisible { app.presentWindow(win) }
        win.displayIfNeeded()
        let shot: (@escaping (NSImage?) -> Void) -> Void = !bar ? { app.snap(win, $0) } : { f in
            guard let tb = win.standardWindowButton(.closeButton)?.superview, let rep = tb.bitmapImageRepForCachingDisplay(in: tb.bounds) else { return f(nil) }
            tb.cacheDisplay(in: tb.bounds, to: rep); let i = NSImage(size: tb.bounds.size); i.addRepresentation(rep); f(i)
        }
        shot { img in
            guard let img,
                  let tiff = img.tiffRepresentation,
                  let rep = NSBitmapImageRep(data: tiff),
                  let png = rep.representation(using: .png, properties: [:]) else {
                return done(["ok": false, "error": "snapshot failed"])
            }
            do {
                try png.write(to: URL(fileURLWithPath: path))
                done(["ok": true, "path": path, "width": Int(img.size.width), "height": Int(img.size.height), "bytes": png.count])
            } catch {
                done(["ok": false, "error": error.localizedDescription])
            }
        }
    }

    /// Native events go to the WKWebView itself, as the window would route them, so WebKit treats them as the user's:
    /// trusted, with its own focus rules (a clicked button on macOS doesn't take focus). Over ssh there's no TCC grant for
    /// CGEvent posting, and a background --uitest window ignores the pointer, so this is how a verifier clicks for real.
    private func nativeClick(_ req: [String: Any], app: App, done: @escaping ([String: Any]) -> Void) {
        let target = req["target"] as? String ?? "dashboard"
        guard let sel = req["selector"] as? String, let web = webView(for: target, app: app), let win = web.window else {
            return done(["ok": false, "error": "invalid target or missing selector"])
        }
        guard let flags = UITestServer.mods(req, done) else { return }
        maybeFocus(req, win, web) { focused in
            // Make the WKWebView first responder before the centre() JS round trip so WebKit's
            // focus IPC settles before mouseDown/mouseUp are dispatched.
            win.makeFirstResponder(web)
            self.centre(of: sel, in: web, done: done) { xy, p in
                let t = ProcessInfo.processInfo.systemUptime, right = req["right"] as? Bool ?? false, count = max(1, req["count"] as? Int ?? 1)
                func ev(_ type: NSEvent.EventType, _ n: Int, _ dt: Double) -> NSEvent? {
                    NSEvent.mouseEvent(with: type, location: p, modifierFlags: flags, timestamp: t + dt, windowNumber: win.windowNumber,
                                       context: nil, eventNumber: n, clickCount: n, pressure: type == .leftMouseDown || type == .rightMouseDown ? 1 : 0)
                }
                for n in 1...count {  // "count": 2 a double click, as AppKit numbers one: each press carries its click's number
                    let base = Double(n - 1) * 0.02
                    guard let down = ev(right ? .rightMouseDown : .leftMouseDown, n, base), let up = ev(right ? .rightMouseUp : .leftMouseUp, n, base + 0.01) else {
                        return done(["ok": false, "error": "no event"])
                    }
                    if right { web.rightMouseDown(with: down); web.rightMouseUp(with: up) } else { web.mouseDown(with: down); web.mouseUp(with: up) }
                }
                done(focused.merging(["ok": true, "x": xy[0], "y": xy[1]]) { $1 })
            }
        }
    }

    /// The modifiers a native event holds, "mods": ["cmd", "alt", "shift", "ctrl"]; nil (and the error replied) for one it doesn't know.
    private static func mods(_ req: [String: Any], _ done: ([String: Any]) -> Void) -> NSEvent.ModifierFlags? {
        let keyed: [String: NSEvent.ModifierFlags] = ["cmd": .command, "alt": .option, "shift": .shift, "ctrl": .control]
        let names = req["mods"] as? [String] ?? [], mods = names.compactMap { keyed[$0] }
        guard mods.count == names.count else { done(["ok": false, "error": "unknown modifier in \(names)"]); return nil }
        return NSEvent.ModifierFlags(mods)
    }

    /// A request's dx and dy points, refused (nil, the error replied) past ±10000: a huge one traps a conversion or blocks the main thread.
    private static func offset(_ req: [String: Any], _ done: ([String: Any]) -> Void) -> (dx: Double, dy: Double)? {
        let dx = (req["dx"] as? NSNumber)?.doubleValue ?? 0, dy = (req["dy"] as? NSNumber)?.doubleValue ?? 0
        guard dx.isFinite, dy.isFinite, abs(dx) <= 10_000, abs(dy) <= 10_000 else { done(["ok": false, "error": "dx/dy out of range (±10000)"]); return nil }
        return (dx, dy)
    }

    /// The pointer moved over the page so WebKit hit-tests it: :hover, pointerover/mouseenter on what's under it, pointerout/
    /// mouseleave on what it left. Onto a selector's centre, dx/dy points off it (dy down); "leave": just off the page's top-left.
    /// A buttonless leftMouseDragged, not a mouseMoved: WebKit hit-tests a mouseMoved only for an active page (a key window) and a
    /// background --uitest one never is, but a move with a button always. No press went before it (nor pressed(true)), so the
    /// page sees a plain move: buttons 0, no click or drag. (After an AppKit drag session, WebKit drops mouseDragged until the next
    /// mouseDown: a hover then needs a click first. No --uitest page starts one: no draggable elements.)
    private func nativeHover(_ req: [String: Any], app: App, done: @escaping ([String: Any]) -> Void) {
        let target = req["target"] as? String ?? "dashboard", leave = req["leave"] as? Bool ?? false
        guard let web = webView(for: target, app: app), let win = web.window, leave || req["selector"] is String else {
            return done(["ok": false, "error": "invalid target or missing selector"])
        }
        guard held == nil else { return done(["ok": false, "error": "a drag is held: carry it on, or release it, first"]) }
        guard !leave || ["selector", "dx", "dy"].allSatisfy({ req[$0] == nil }) else {
            return done(["ok": false, "error": "leave goes off the page: no selector, dx or dy with it"])
        }
        guard let flags = UITestServer.mods(req, done), let (dx, dy) = UITestServer.offset(req, done) else { return }
        func move(_ at: NSPoint, _ reply: [String: Any]) {
            guard let e = NSEvent.mouseEvent(with: .leftMouseDragged, location: at, modifierFlags: flags, timestamp: ProcessInfo.processInfo.systemUptime,
                                             windowNumber: win.windowNumber, context: nil, eventNumber: 0, clickCount: 0, pressure: 0)
            else { return done(["ok": false, "error": "no event"]) }
            web.mouseDragged(with: e)
            done(reply)
        }
        if leave { return move(web.convert(NSPoint(x: -1, y: web.isFlipped ? -1 : web.bounds.height + 1), to: nil), ["ok": true, "left": true]) }
        centre(of: req["selector"] as? String ?? "", in: web, done: done) { xy, p in
            // again here: another request may have pressed while the lookup ran, and a move then would drag it
            guard self.held == nil else { return done(["ok": false, "error": "a drag is held: carry it on, or release it, first"]) }
            move(NSPoint(x: p.x + dx, y: p.y - dy), ["ok": true, "x": xy[0] + dx, "y": xy[1] + dy])
        }
    }

    /// A scroll-wheel turn as the window routes one to the WKWebView: a CGEvent in pixels (a trackpad's precise deltas), made an
    /// NSEvent over the selector's centre in its window. A began/changed/ended gesture lets WebKit perform the default scroll.
    /// dx/dy in the page's terms: dy > 0 scrolls down, the page's deltaY > 0.
    private func nativeWheel(_ req: [String: Any], app: App, done: @escaping ([String: Any]) -> Void) {
        let target = req["target"] as? String ?? "dashboard"
        guard let sel = req["selector"] as? String, let web = webView(for: target, app: app), let win = web.window else {
            return done(["ok": false, "error": "invalid target or missing selector"])
        }
        guard let flags = UITestServer.mods(req, done), let (dx, dy) = UITestServer.offset(req, done) else { return }
        guard dx.rounded() != 0 || dy.rounded() != 0 else { return done(["ok": false, "error": "dx/dy round to no wheel turn (whole pixels)"]) }
        centre(of: sel, in: web, done: done) { xy, p in
            let x = dx.rounded(), y = dy.rounded()
            let startX = x == 0 ? 0 : x.sign == .minus ? -1.0 : 1.0
            let startY = y == 0 ? 0 : y.sign == .minus ? -1.0 : 1.0
            for (stepX, stepY, phase) in [(startX, startY, CGScrollPhase.began),
                                          (x - startX, y - startY, .changed), (0.0, 0.0, .ended)] {
                guard let e = UITestServer.wheel(dx: stepX, dy: stepY, flags: flags, at: p, in: win, phase: phase) else {
                    return done(["ok": false, "error": "no wheel event at the selector's point"])
                }
                web.scrollWheel(with: e)
            }
            done(["ok": true, "x": xy[0], "y": xy[1]])
        }
    }

    /// The wheel's NSEvent at p in win. NSEvent(cgEvent:) finds its window by the window-under-the-pointer field and p by the event's
    /// screen location (top-left origin); with no window found, the screen location stands for the window's, so p goes there instead.
    private static func wheel(dx: Double, dy: Double, flags: NSEvent.ModifierFlags, at p: NSPoint, in win: NSWindow, phase: CGScrollPhase) -> NSEvent? {
        guard let cg = CGEvent(scrollWheelEvent2Source: nil, units: .pixel, wheelCount: 2, wheel1: Int32(-dy.rounded()), wheel2: Int32(-dx.rounded()), wheel3: 0) else { return nil }
        let top = NSScreen.screens.first?.frame.maxY ?? 0, s = win.convertPoint(toScreen: p)
        cg.flags = CGEventFlags(rawValue: UInt64(flags.rawValue))
        cg.setIntegerValueField(.scrollWheelEventScrollPhase, value: Int64(phase.rawValue))
        cg.setIntegerValueField(.mouseEventWindowUnderMousePointer, value: Int64(win.windowNumber))
        cg.setIntegerValueField(.mouseEventWindowUnderMousePointerThatCanHandleThisEvent, value: Int64(win.windowNumber))
        for at in [CGPoint(x: s.x, y: top - s.y), CGPoint(x: p.x, y: top - p.y)] {
            cg.location = at
            if let e = NSEvent(cgEvent: cg), abs(e.locationInWindow.x - p.x) < 1, abs(e.locationInWindow.y - p.y) < 1 { return e }
        }
        return nil
    }

    /// A selector's centre: in the page (scrolled into view first), and in its window's coordinates.
    private func centre(of sel: String, in web: WKWebView, done: @escaping ([String: Any]) -> Void, then: @escaping ([Double], NSPoint) -> Void) {
        let js = "((s) => { const e = document.querySelector(s); if (!e) return null; e.scrollIntoView({block: 'nearest'}); const r = e.getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2] })"
        web.callJS(js, [sel], done: { val, _ in
            guard let xy = val as? [Double], xy.count == 2 else { return done(["ok": false, "error": "no element for selector"]) }
            then(xy, web.convert(NSPoint(x: xy[0], y: web.isFlipped ? xy[1] : web.bounds.height - xy[1]), to: nil))
        })
    }

    /// A drag as the window routes one to the WKWebView: mouseDown, mouseDragged every 4 points (WebKit coalesces a burst: the
    /// page may see one pointermove, at the end), mouseUp. While it's held,
    /// NSEvent.pressedMouseButtons (which WebKit reads for a pointer event's `buttons`) says the left button is down, as the
    /// hardware would: synthesized events never press it. "hold": keep it pressed, for a snapshot to land mid-drag. "mods": held
    /// from the press to the release (a carried-on drag keeps its press's).
    private func nativeDrag(_ req: [String: Any], app: App, done: @escaping ([String: Any]) -> Void) {
        let hold = req["hold"] as? Bool ?? false
        guard let (dx, dy) = UITestServer.offset(req, done) else { return }  // before the press: a huge dx/dy traps the step count or blocks the main thread
        var flags = held?.flags ?? []
        func ev(_ type: NSEvent.EventType, _ at: NSPoint, _ win: NSWindow) -> NSEvent? {
            NSEvent.mouseEvent(with: type, location: at, modifierFlags: flags, timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: win.windowNumber,
                               context: nil, eventNumber: 0, clickCount: 1, pressure: type == .leftMouseUp ? 0 : 1)
        }
        func drag(_ web: WKWebView, from: NSPoint) {
            guard let win = web.window else { held = nil; UITestServer.pressed(false); return done(["ok": false, "error": "no window"]) }
            let dist = hypot(dx, dy)
            let steps = max(1, Int((dist / 4).rounded(.up)))
            var at = from
            for i in 1...steps where dist > 0 {
                let frac = Double(i) / Double(steps)
                at = NSPoint(x: from.x + dx * frac, y: from.y - dy * frac)  // window y runs up, the page's down
                if let e = ev(.leftMouseDragged, at, win) { web.mouseDragged(with: e) }
            }
            if hold {
                held = (web, at, flags)
            } else {
                held = nil
                UITestServer.pressed(false)  // first: WebKit reads the buttons as it takes the up, and one still down makes it a pointermove
                if let up = ev(.leftMouseUp, at, win) { web.mouseUp(with: up) }
            }
            done(["ok": true, "held": hold])
        }
        if let sel = req["selector"] as? String {
            let target = req["target"] as? String ?? "dashboard"
            guard held == nil else { return done(["ok": false, "error": "a drag is held: carry it on, or release it, first"]) }
            guard let web = webView(for: target, app: app), let win = web.window else { return done(["ok": false, "error": "invalid target"]) }
            guard let mods = UITestServer.mods(req, done) else { return }
            flags = mods
            centre(of: sel, in: web, done: done) { _, p in
                // again here: another request may have pressed while the lookup ran (drag() is synchronous, so this holds)
                guard self.held == nil else { return done(["ok": false, "error": "a drag is held: carry it on, or release it, first"]) }
                guard let down = ev(.leftMouseDown, p, win) else { return done(["ok": false, "error": "no event"]) }
                win.makeFirstResponder(web)
                UITestServer.pressed(true)
                web.mouseDown(with: down)
                drag(web, from: p)
            }
        } else if let (web, at, _) = held {
            // the press's mods held on: a carry-on can't change them, so it refuses any rather than drop them unseen
            guard req["mods"] == nil else { return done(["ok": false, "error": "a held drag keeps its press's mods: give none to carry it on"]) }
            drag(web, from: at)
        } else {
            done(["ok": false, "error": "no drag held: give a selector"])
        }
    }

    /// The left button's state for NSEvent.pressedMouseButtons, its getter swapped once for one that adds it to the hardware's.
    private static var leftDown = false, swapped = false
    private static func pressed(_ down: Bool) {
        leftDown = down
        let sel = #selector(getter: NSEvent.pressedMouseButtons)
        guard !swapped, let m = class_getClassMethod(NSEvent.self, sel) else { return }
        swapped = true
        typealias Getter = @convention(c) (AnyObject, Selector) -> Int
        let real = unsafeBitCast(method_getImplementation(m), to: Getter.self)
        let mine: @convention(block) (AnyObject) -> Int = { me in real(me, sel) | (UITestServer.leftDown ? 1 : 0) }
        method_setImplementation(m, imp_implementationWithBlock(mine))
    }

    private static let nativeKeys: [String: (UInt16, String)] = ["tab": (48, "\t"), "escape": (53, "\u{1b}"), "return": (36, "\r"), "space": (49, " "),
        "j": (38, "j"), "k": (40, "k"),
                                                                         "left": (123, "\u{F702}"), "right": (124, "\u{F703}"), "[": (33, "["), "]": (30, "]")]

    private func nativeKey(_ req: [String: Any], app: App, done: @escaping ([String: Any]) -> Void) {
        let target = req["target"] as? String ?? "dashboard", key = req["key"] as? String ?? ""
        if target == "palette" {
            var flags: NSEvent.ModifierFlags = []
            if req["command"] as? Bool == true { flags.insert(.command) }
            if req["option"] as? Bool == true { flags.insert(.option) }
            guard let panel = app.palettePanel, panel.isVisible, let (code, chars) = UITestServer.nativeKeys[key.lowercased()],
                  let event = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: flags, timestamp: ProcessInfo.processInfo.systemUptime,
                                              windowNumber: panel.windowNumber, context: nil, characters: chars, charactersIgnoringModifiers: chars, isARepeat: false, keyCode: code)
            else { return done(["ok": false, "error": "no palette or invalid key"]) }
            if !app.paletteModel.handleKey(event) { panel.sendEvent(event) }
            return done(["ok": true])
        }
        guard let web = webView(for: target, app: app), let win = web.window else { return done(["ok": false, "error": "invalid target"]) }
        guard let (code, chars) = UITestServer.nativeKeys[key.lowercased()] ?? (key.count == 1 ? (0, key) : nil) else {
            return done(["ok": false, "error": "unknown key: \(key)"])
        }
        var flags: NSEvent.ModifierFlags = (req["shift"] as? Bool ?? false) ? .shift : []
        if req["meta"] as? Bool ?? false { flags.insert(.command) }
        if req["option"] as? Bool ?? false { flags.insert(.option) }
        if req["ctrl"] as? Bool ?? false { flags.insert(.control) }
        let typed = req["chars"] as? String ?? chars  // what the modifiers make of it (⌥[ is “ on a Mac); the key itself stays `chars`
        func ev(_ type: NSEvent.EventType) -> NSEvent? {
            NSEvent.keyEvent(with: type, location: .zero, modifierFlags: flags, timestamp: ProcessInfo.processInfo.systemUptime,
                             windowNumber: win.windowNumber, context: nil, characters: typed, charactersIgnoringModifiers: chars,
                             isARepeat: false, keyCode: code)
        }
        guard let down = ev(.keyDown), let up = ev(.keyUp) else { return done(["ok": false, "error": "no event"]) }
        maybeFocus(req, win, web) { focused in
            if win.firstResponder !== web { win.makeFirstResponder(web) }
            // "equiv": as AppKit routes a ⌘ key, the window's views (the page) first, then the main menu, else a plain keyDown
            if req["equiv"] as? Bool ?? false {
                if !win.performKeyEquivalent(with: down), NSApp.mainMenu?.performKeyEquivalent(with: down) != true { web.keyDown(with: down) }
            } else { web.keyDown(with: down) }
            web.keyUp(with: up)
            done(focused.merging(["ok": true, "key": key, "shift": flags.contains(.shift), "meta": flags.contains(.command), "option": flags.contains(.option),
                                  "ctrl": flags.contains(.control)]) { $1 })
        }
    }

    private func applyAppearance(_ req: [String: Any], app: App, done: @escaping ([String: Any]) -> Void) {
        let raw = (req["mode"] ?? req["appearance"] ?? req["to"] ?? req["value"]) as? String ?? ""
        let lower = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let stored: String
        let normalized: String
        let jsMode: String
        switch lower {
        case "light":
            stored = "light"; normalized = "light"; jsMode = "light"
        case "dark":
            stored = "dark"; normalized = "dark"; jsMode = "dark"
        case "system", "auto":
            stored = "auto"; normalized = "system"; jsMode = ""
        default:
            return done(["ok": false, "error": "invalid appearance: \(raw) (expected light, dark, or system)"])
        }
        app.greenlight.restyle { ud.set(stored, forKey: "appearance") }
        NSApp.appearance = appAppearance
        app.palettePanel?.appearance = appAppearance
        UITestServer.glanceWin?.appearance = appAppearance
        for l in app.secondaryCenters { l.core.look += 1 }
        for c in app.allCenters {
            if let sw = c.core.voice.loadedStageWeb { sw.appearance = c.core.voice.stageAppearance }
        }
        app.tick()
        let webs: [(String, WKWebView)] = activeWebViews(app: app).compactMap { key, web in web.map { (key, $0) } }
        guard !webs.isEmpty else {
            return done(["ok": true, "appearance": normalized, "effectiveDark": isDark, "targets": [String]()])
        }
        let pushFn = "((m) => { if (m) { document.documentElement.dataset.appearance = m; } else { delete document.documentElement.dataset.appearance; } if (window.term && typeof term.mode === 'function') { term.mode(m); } return document.documentElement.dataset.appearance || 'system'; })"
        var remaining = webs.count
        let updated = webs.map(\.0)
        for (_, web) in webs {
            web.callJS(pushFn, [jsMode]) { _, _ in
                remaining -= 1
                if remaining == 0 {
                    done(["ok": true, "appearance": normalized, "effectiveDark": isDark, "targets": updated])
                }
            }
        }
    }

    private func collectWebHealth(app: App, done: @escaping ([String: [String]], [String: [String]], [String: Int]) -> Void) {
        var errs = [String: [String]]()
        var consoleErrs = [String: [String]]()
        var domNodes = [String: Int]()
        let targets = activeWebViews(app: app)
        guard !targets.isEmpty else { return done(errs, consoleErrs, domNodes) }
        let probeJS = """
        (() => JSON.stringify({
          e: window.__uitestErrors || [],
          c: window.__uitestConsoleErrors || [],
          n: document.getElementsByTagName('*').length
        }))()
        """
        var remaining = targets.count
        for (name, web) in targets {
            guard let web else {
                errs[name] = []
                consoleErrs[name] = []
                domNodes[name] = 0
                remaining -= 1
                if remaining == 0 { done(errs, consoleErrs, domNodes) }
                continue
            }
            web.evaluateJavaScript(probeJS) { val, _ in  // safety-ok
                if let s = val as? String, let d = s.data(using: .utf8),
                   let obj = try? JSONSerialization.jsonObject(with: d) as? [String: Any] {
                    errs[name] = obj["e"] as? [String] ?? []
                    consoleErrs[name] = obj["c"] as? [String] ?? []
                    domNodes[name] = obj["n"] as? Int ?? 0
                } else {
                    errs[name] = []
                    consoleErrs[name] = []
                    domNodes[name] = 0
                }
                remaining -= 1
                if remaining == 0 { done(errs, consoleErrs, domNodes) }
            }
        }
    }
}

extension UITestServer {
    /// One way between floors as the user takes it: ⌘⇧T and ⌘⇧G through the main menu's key equivalents,
    /// a floor bar's go (Center's main window down, the Basement's up), the glance's rows and the palette's actions.
    static func runDemo(_ c: Core, _ to: String) {
        if to == "off" { c.run = nil; c.msgs.removeAll { $0.text.hasPrefix("Demo: ") }; c.questions.removeAll { $0.text.hasPrefix("Demo: ") }; return }
        if to == "reply" {
            guard let r = c.run else { return }
            c.msgs.append(r.reply("Demo: they pass, 84 passed and 1 was skipped.", ok: true)); c.run = nil
            return
        }
        if to == "asked" || to == "count" {
            guard let r = c.run else { return }
            let m = r.reply(to == "count" ? "Demo: fix-auth asks you something; the other three are working." : "Demo: fix-auth is stopped on this. Let it run the tests?", ok: true)
            if to == "count" { m.count = "1 space needs you" } else {
                m.options = ["Yes", "No"]
                var q = Question(text: "Demo: let it run?", options: m.options, ping: false)
                q.rows = [consolePuck("fix-auth", c.pucks)?["name"] as? String ?? "fix-auth"]
                c.questions.append(q)
            }
            c.msgs.append(m); c.run = nil
            return
        }
        if c.run == nil { c.msgs.append(Msg(.you, "Demo: run the UI tests and tell me if they pass")) }
        // title, command, output, seconds it took (nil: still going), seconds after the last one started
        let quick: [(String, String, String, Double?, Double)] = [
            ("Find the branch", "git branch --list 'tab-*'", "tab-bar", 2, 1), ("Look up the PR", "gh pr view 1166", "open, 12 checks", 3, 2.5),
            ("Read its checks", "gh pr checks 1166", "1 failing", 2, 3.5), ("Check its open questions", "decisions.py list", "", nil, 2.5)]
        let long = quick.prefix(3) + [("Run the UI tests on the test Mac", "tryout.py run --gates test-ui", "", nil, 2.5)]
        let reads = [("List the spaces", "greenlight.py scan", "4 spaces", 2.0, 1.0), ("Read their agents' screens", "tmux capture-pane -p -t mc-1a2b3c4d", "", 2.0, 2.5)] as [(String, String, String, Double?, Double)]
        let (steps, secs): ([(String, String, String, Double?, Double)], Double) = switch to {
        case "long": (Array(long), 85)
        case "parallel": (Array(long) + [("Watch CI", "gh run watch", "", nil, 5), ("Read the log", "tail -n 50 test.log", "no such file", 9, 4)], 60)
        case "think": ([], 2)
        case "screens", "ask": (reads, 6)
        default: (quick, 11)
        }
        let r = Run("demo", on: c.chatHost)
        r.start = Date(timeIntervalSinceNow: -secs)
        var at = r.start
        for (i, s) in steps.enumerated() {
            at += s.4
            r.steps.append(Step(id: "demo\(i)", title: s.0, detail: s.1, out: s.2, ok: s.3.map { _ in s.2 != "no such file" }, start: at, end: s.3.map { at + $0 }))
        }
        if to == "screens" || to == "ask" {
            r.steps[1].screens = [AgentScreen(id: "mc-1a2b3c4d", text: "● Bash(make test-js)\n  ⎿ Running 212 tests\n✻ Testing… (1m 12s)"),
                                  AgentScreen(id: "mc-2b3c4d5e", text: "● Read(app/terminal.html)\n● The tab bar measures itself before the sidebar has slid."),
                                  AgentScreen(id: "%7", text: "● CI is green on #1166.\n● Waiting for the review bot."),
                                  AgentScreen(id: "fix-auth", text: "Bash command\n  python3 scripts/tryout.py run --gates test-ui\nDo you want to proceed?\n❯ 1. Yes\n  2. No", ask: to == "ask" ? "Do you want to proceed?" : "")]
        }
        r.status = steps.last { $0.3 == nil }?.0 ?? "Thinking"
        c.now = Date(); c.run = r
    }

    func press(_ step: String, app: App) -> String? {
        func key(_ c: String, _ code: UInt16, _ mods: NSEvent.ModifierFlags = [.command, .shift]) {
            guard let e = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: mods, timestamp: 0, windowNumber: 0,
                                           context: nil, characters: c, charactersIgnoringModifiers: c, isARepeat: false, keyCode: code) else { return }
            _ = NSApp.mainMenu?.performKeyEquivalent(with: e)
        }
        switch step {
        case "toggle": key("T", 17)  // ⌘⇧T: Window › Basement (Terminal)
        case "up": key("G", 5)  // ⌘⇧G: Window › Up to Greenlight Center
        case "floorBar:basement": app.floorGo[ObjectIdentifier(app.window)]?.1("basement")
        case "floorBar:center": app.floorGo[ObjectIdentifier(app.termWindow)]?.1("greenlight")
        case "glance:basement": app.glanceDid(.basement)
        case "glance:center": app.glanceDid(.center)
        case "palette:basement": app.executePaletteAction(.appAction(id: "goBasement"))
        case "palette:center": app.executePaletteAction(.appAction(id: "goCenter"))
        case "queue": key("U", 32)  // ⌘⇧U: Window › Decision Queue
        case "reload": key("r", 15, .command)  // ⌘R: Window › Reload Dashboard
        case "glance": openGlance(app)
        case "keys": app.window.makeFirstResponder(app.fluid)  // Center's page takes the keys back natively, as show() hands them over
        default: return pressMore(step, app: app)
        }
        return nil
    }

    /// The steps that name a window (`<what>@<window>`, the window as `window(for:)` reads it, `glance` among them): "click:<control>@<window>"
    /// (a mouse click on it, viewFrame; none: the window's middle), "key:<c>@<window>" (one key, or return/tab/escape/space/left/right, to whatever has
    /// that window's keys) and "keys@<window>" (its page takes the keys). An error string when it can't be taken.
    private func pressMore(_ step: String, app: App) -> String? {
        guard let at = step.lastIndex(of: "@") else { return "unknown step: \(step)" }
        let what = String(step[..<at]), target = String(step[step.index(after: at)...])
        guard let win = window(for: target, app: app) else { return "no window: \(target)" }
        if what.hasPrefix("click:") {
            return click(win, String(what.dropFirst(6)))
        } else if what.hasPrefix("pick:") {
            return pick(win, String(what.dropFirst(5)))
        } else if what == "find" {
            guard let event = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: .command, timestamp: ProcessInfo.processInfo.systemUptime,
                                               windowNumber: win.windowNumber, context: nil, characters: "f", charactersIgnoringModifiers: "f",
                                               isARepeat: false, keyCode: 3), win.performKeyEquivalent(with: event) else { return "Find not handled" }
        } else if what.hasPrefix("key:"), let (code, c) = UITestServer.nativeKeys[String(what.dropFirst(4))] ?? (what.count == 5 ? (0, String(what.suffix(1))) : nil) {
            func ev(_ t: NSEvent.EventType) -> NSEvent? {
                NSEvent.keyEvent(with: t, location: .zero, modifierFlags: [], timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: win.windowNumber,
                                 context: nil, characters: c, charactersIgnoringModifiers: c, isARepeat: false, keyCode: code)
            }
            guard let down = ev(.keyDown), let up = ev(.keyUp) else { return "no event" }
            win.sendEvent(down); win.sendEvent(up)  // the window's own dispatch: to its first responder, never moved here
        } else if what == "toggle" || what == "up" {  // "toggle@W", "up@W": ⌘⇧T and ⌘⇧G with W the key window (--uitest never makes one key)
            what == "toggle" ? app.toggleTerm(in: win) : app.goUp(in: win)
        } else if what == "keys", let web = webView(for: target, app: app) {
            win.makeFirstResponder(web)  // "keys@l1:<id>": that Center's page takes the keys back, as "keys" does for the main one
        } else { return "unknown step: \(step)" }
        return nil
    }

    /// A left click delivered as AppKit delivers the window server's: NSWindow.sendEvent hit-tests it to the view under the
    /// point (no Accessibility grant: the events never leave the process). The mouse-up is queued first, so a control that
    /// tracks the press (a text field's selection) finds it. `spec`: where (viewFrame); empty: the window's middle.
    private func click(_ win: NSWindow, _ spec: String) -> String? {
        guard win.isVisible else { return "window not visible" }  // nobody clicks a hidden one
        win.contentView?.superview?.layoutSubtreeIfNeeded()  // the title bar's controls too: the floor bar's segments change width with the floor
        let f = spec.isEmpty ? win.contentView?.frame : UITestServer.viewFrame(win, spec)
        guard let f else { return "no control: \(spec)" }
        let p = NSPoint(x: f.midX, y: f.midY), t = ProcessInfo.processInfo.systemUptime
        func ev(_ type: NSEvent.EventType) -> NSEvent? {
            NSEvent.mouseEvent(with: type, location: p, modifierFlags: [], timestamp: t, windowNumber: win.windowNumber,
                               context: nil, eventNumber: 0, clickCount: 1, pressure: type == .leftMouseDown ? 1 : 0)
        }
        guard let down = ev(.leftMouseDown), let up = ev(.leftMouseUp) else { return "no event" }
        NSApp.postEvent(up, atStart: true)
        win.sendEvent(down)
        if let e = NSApp.nextEvent(matching: .leftMouseUp, until: .distantPast, inMode: .default, dequeue: true) { win.sendEvent(e) }  // no tracking loop took it
        return nil
    }

    /// "pick:<control>=<title>": a real click on a pop-up (`control` as click: takes it, e.g. SettingsForm~3; SwiftUI draws its menu
    /// pickers itself, so they're key views, not NSPopUpButtons) opens the menu it builds, and the item titled so is chosen from that
    /// menu while it tracks, as a user's pick would be: its own action runs, then the menu closes. An error when no menu opened or it
    /// has no such item (its titles listed).
    private func pick(_ win: NSWindow, _ spec: String) -> String? {
        let parts = spec.split(separator: "=", maxSplits: 1).map(String.init)
        guard parts.count == 2 else { return "bad pick: \(spec)" }
        var outcome: String? = "no menu opened"
        let obs = NotificationCenter.default.addObserver(forName: NSMenu.didBeginTrackingNotification, object: nil, queue: nil) { note in
            guard let menu = note.object as? NSMenu else { return }
            RunLoop.current.perform(inModes: [.eventTracking, .default, .modalPanel]) {  // inside its tracking loop, once it's up
                if let i = menu.items.firstIndex(where: { $0.title == parts[1] }) {
                    menu.performActionForItem(at: i)
                    outcome = nil
                } else {
                    outcome = "no item \(parts[1]) in [\(menu.items.map(\.title).joined(separator: ", "))]"
                }
                menu.cancelTracking()
            }
        }
        defer { NotificationCenter.default.removeObserver(obs) }
        win.contentView?.layoutSubtreeIfNeeded()  // a pick just before this one may have resized the row
        if let e = click(win, parts[0]) { return e }
        let until = Date(timeIntervalSinceNow: 2)  // SwiftUI opens its menu on a later turn of the run loop, not in the click
        while outcome == "no menu opened" && Date() < until { RunLoop.current.run(mode: .default, before: Date(timeIntervalSinceNow: 0.05)) }
        return outcome
    }

    private static func scrollers(_ v: NSView) -> [NSScrollView] {
        ((v as? NSScrollView).map { [$0] } ?? []) + v.subviews.flatMap(scrollers)
    }

    // SwiftUI places the sidebar's buttons and the form's buttons in separate scroll views.
    private static func settingsScrolls(_ root: NSView) -> [NSScrollView] {
        scrollers(root).sorted { $0.convert($0.bounds, to: nil).minX < $1.convert($1.bounds, to: nil).minX }
    }

    /// A control's frame in window coordinates, found by its view (SwiftUI builds no accessibility tree without a client):
    /// "<Class>" the first view whose class name contains it, "<Class>#n" the n-th keyboard-focusable control in that
    /// view (SwiftUI's KeyViewProxy, in the order SwiftUI made them): Floors#0–3 Runway, Center, Basement, Pipe; GlanceView#4–5 Center, Basement.
    /// "<Class>~n": the n-th in reading order (top to bottom, then left to right; negative from the end), for a view whose
    /// controls come and go: InboxOverlay~-1 the inbox footer's Clear all, ~-2 the last Answered row's Ask again.
    /// "segment:n": the n-th of equal parts of the window's first segmented control. Wide labels move the segments: check what it chose.
    static func viewFrame(_ win: NSWindow, _ spec: String) -> NSRect? {
        if spec.hasPrefix("segment:") {
            guard let n = Int(spec.dropFirst(8)), let v = UITestServer.firstView(in: win, where: { $0 is NSSegmentedControl }) as? NSSegmentedControl,
                  (0..<v.segmentCount).contains(n) else { return nil }
            let f = v.convert(v.bounds, to: nil), w = f.width / CGFloat(v.segmentCount)
            return NSRect(x: f.minX + w * CGFloat(n), y: f.minY, width: w, height: f.height)
        }
        if spec.hasPrefix("id:") {
            let id = String(spec.dropFirst(3))
            guard let v = UITestServer.firstView(in: win, where: { $0.identifier?.rawValue == id }) else { return nil }
            if let root = win.contentView, let scroll = v.enclosingScrollView {
                return scrollIntoSettingsClip(scroll, root, v)
            }
            return v.convert(v.bounds, to: nil)
        }
        let byPlace = spec.contains("~"), parts = spec.split(separator: byPlace ? "~" : "#"), name = String(parts.first ?? "")
        if name == "SettingsSwitch" { return settingsSwitch(win, parts.count == 2 ? Int(parts[1]) : nil) }
        let match: NSView?
        if name == "SettingsForm" || name == "SettingsSidebar", let root = win.contentView {
            let panes = settingsScrolls(root)
            match = (name == "SettingsSidebar" ? panes.first : panes.dropFirst().last)?.contentView
        } else {
            match = UITestServer.firstView(in: win, named: name)
        }
        guard let v = match else { return nil }
        guard parts.count == 2, let n = Int(parts[1]) else { return v.convert(v.bounds, to: nil) }
        var keys = UITestServer.keyViews(v)
        if byPlace {  // by centre (within 2 pt: a row's buttons of different heights share it), then left to right
            let row = { (k: NSView) in (v.isFlipped ? 1 : -1) * k.frame.midY }
            keys.sort { abs(row($0) - row($1)) > 2 ? row($0) < row($1) : $0.frame.minX < $1.frame.minX }
        }
        let i = n < 0 ? keys.count + n : n
        guard keys.indices.contains(i) else { return nil }
        if (name == "SettingsForm" || name == "SettingsSidebar"), let root = win.contentView, let scroll = keys[i].enclosingScrollView {
            return scrollIntoSettingsClip(scroll, root, keys[i])
        }
        return keys[i].convert(keys[i].bounds, to: nil)
    }

    private static func scrollIntoSettingsClip(_ scroll: NSScrollView, _ root: NSView, _ target: NSView) -> NSRect? {
        guard let form = scroll.documentView else { return target.convert(target.bounds, to: nil) }
        let clip = scroll.contentView, seen = clip.convert(clip.bounds, to: nil), at = target.convert(target.bounds, to: nil)
        if !seen.contains(at) {  // centred in the clip, within the form's height (window points: the form's own run off from them)
            let y = clip.bounds.minY + (seen.midY - at.midY) * (clip.isFlipped ? 1 : -1)
            clip.scroll(to: NSPoint(x: clip.bounds.minX, y: min(max(0, y), max(0, form.frame.height - clip.bounds.height))))
            scroll.reflectScrolledClipView(clip)
            root.layoutSubtreeIfNeeded()
        }
        let f = target.convert(target.bounds, to: nil)
        return seen.contains(f) ? f : nil
    }

    /// "SettingsSwitch~n": the n-th switch in the Settings form in reading order (negative from the end), scrolled into view
    /// first. Switches aren't key views (SettingsForm~n) unless keyboard navigation is on. No frame when it's still outside the
    /// form's visible clip: a click there would hit nothing. The form's clip view is scrolled here, in the same turn as the click:
    /// SwiftUI puts back its own offset on a re-render (the `scroll` action's doesn't last), and `scrollToVisible` on a switch
    /// sent the form to its top, the switch far below the window.
    private static func settingsSwitch(_ win: NSWindow, _ n: Int?) -> NSRect? {
        func switches(_ v: NSView) -> [NSView] { (v is NSSwitch && !v.isHiddenOrHasHiddenAncestor ? [v] : []) + v.subviews.flatMap(switches) }
        guard let n, let root = win.contentView, let scroll = settingsScrolls(root).dropFirst().last, let form = scroll.documentView else { return nil }
        root.layoutSubtreeIfNeeded()  // a pending re-render leaves the switches' frames stale until then
        let all = switches(form).sorted {
            let a = $0.convert($0.bounds, to: nil), b = $1.convert($1.bounds, to: nil)
            return abs(a.midY - b.midY) > 2 ? a.midY > b.midY : a.minX < b.minX
        }
        let i = n < 0 ? all.count + n : n
        guard all.indices.contains(i) else { return nil }
        return scrollIntoSettingsClip(scroll, root, all[i])
    }

    /// The first view in a window matching `match`, breadth first from the frame view.
    static func firstView(in win: NSWindow, where match: (NSView) -> Bool) -> NSView? {
        var todo = [win.contentView?.superview ?? win.contentView].compactMap { $0 }
        while !todo.isEmpty {
            let v = todo.removeFirst()
            if match(v) { return v }
            todo += v.subviews
        }
        return nil
    }
    /// The first view in a window whose class name contains `name`, breadth first from the frame view.
    static func firstView(in win: NSWindow, named name: String) -> NSView? {
        firstView(in: win, where: { String(describing: type(of: $0)).contains(name) })
    }

    /// That view's keyboard-focusable controls (SwiftUI's KeyViewProxy), in the order SwiftUI made them.
    static func keyViews(_ v: NSView) -> [NSView] { v.subviews.filter { String(describing: type(of: $0)) == "KeyViewProxy" } }

    /// The glance as its popover shows it (GlanceView, the app's glanceDid), in a panel ordered back: --uitest has no status item.
    static var glanceWin: NSPanel?
    private func openGlance(_ app: App) {
        UITestServer.glanceWin?.orderOut(nil)
        app.syncGlance()
        let host = NSHostingView(rootView: GlanceView(c: app.greenlight, v: app.greenlight.voice, g: app.glance) { [weak app] a in
            let keepOpen: Bool
            switch a { case .quiet, .answer: keepOpen = true; default: keepOpen = false }
            if !keepOpen { UITestServer.glanceWin?.orderOut(nil) }  // a tap closes it, as it closes the popover
            app?.glanceDid(a)
        })
        host.sizingOptions = [.intrinsicContentSize]
        let p = NSPanel(contentRect: NSRect(origin: .zero, size: host.fittingSize), styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
        p.appearance = appAppearance
        p.contentView = host; p.isReleasedWhenClosed = false; p.ignoresMouseEvents = true; p.orderBack(nil)  // as presentWindow's --uitest windows
        UITestServer.glanceWin = p
    }

    /// Who has a window's keys: its page (`web` or inside it), a text field or view (the chat composer), the window itself, none.
    static func responder(_ w: NSWindow, _ web: NSView) -> String {
        guard let r = w.firstResponder else { return "none" }
        if let v = r as? NSView, v === web || v.isDescendant(of: web) { return "page" }
        if r is NSText || r is NSTextField { return "text" }
        return r === w ? "window" : "other"
    }
}

extension App {
    var rideNextName: String { rideNext.map { $0 ? "up" : "down" } ?? "" }
}

/// The `setup` action's host: it answers the probe with `facts` and an install (the one with something on stdin) with `installs`.
private struct SetupStub: RemoteExecutor {
    let facts: String, installs: String, secs: Double
    func run(_ remote: String, on h: String, stdin: String, mux: Bool, onFinish: @escaping (RPCResult) -> Void) -> Process {
        let out = stdin.isEmpty ? facts : installs
        DispatchQueue.main.asyncAfter(deadline: .now() + secs) {
            onFinish(RPCResult(stdout: out, stderrTail: out.isEmpty ? "ssh: connect to host box port 22: Operation timed out" : "", exitCode: out.isEmpty ? 255 : 0))
        }
        return Process()
    }
    func stream(_ remote: String, on h: String, stdin: String, mux: Bool, keepStdin: Bool, onReplace: ((Process) -> Void)?,
                onLine: @escaping (String) -> Void, onFinish: @escaping (RPCResult) -> Void) -> Process {
        run(remote, on: h, stdin: stdin, mux: mux, onFinish: onFinish)
    }
}
