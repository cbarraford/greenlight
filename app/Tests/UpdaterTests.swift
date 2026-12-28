import CryptoKit
import Foundation
import Security

/// Over-the-air updates: which feeds and apps are believed, which hosts can go along, what a restart waits for, and every way one
/// can end. tests/test_app_update.py swaps real apps; tests/test_uitest.py draws the window.
func checkUpdater(check: (String, Bool) -> Void) {
    checkFeed(check: check)
    checkHostFit(check: check)
    checkHolds(check: check)
    let dir = FileManager.default.temporaryDirectory.appendingPathComponent("greenlight-updater-\(getpid())")
    defer { try? FileManager.default.removeItem(at: dir) }
    checkGenuine(dir.appendingPathComponent("sign"), check: check)
    checkRestart(dir.appendingPathComponent("run"), check: check)
}

/// scripts/release.py signed this one, with a throwaway key: what it publishes and what the app believes are the same thing.
private let released = #"""
{"body": "ewogImFwcCI6IHsKICAic2hhMjU2IjogImExNzJjZWRjYWU0NzQ3NGI2MTVjNTRkNTEwYTVkODRhOGRlYTMwMzJlOTU4NTg3NDMwYjQxMzUzOGJlM2YzMzMiLAogICJzaXplIjogMywKICAidXJsIjogImh0dHBzOi8vZXhhbXBsZS5jb20vci9HcmVlbmxpZ2h0LTAuMi4wLnppcCIKIH0sCiAiYmFja2VuZCI6IHsKICAic2hhMjU2IjogIjEwZTA4YTQxOWU4NTBlYmExZWJiYTE4ZmRkMjhlYjdlYzFiN2U4YmFhOWJjYzNiOTczZTJiODg5MWVjNzI2YmUiLAogICJzaXplIjogNywKICAidXJsIjogImh0dHBzOi8vZXhhbXBsZS5jb20vci9ncmVlbmxpZ2h0LTAuMi4wLnRhci5neiIKIH0sCiAiYnVpbGQiOiA3LAogImNoYW5uZWwiOiAic3RhYmxlIiwKICJjb21taXQiOiAiYWJjZGVmMCIsCiAiY29tcGF0IjogWwogIDEsCiAgMQogXSwKICJmb3JtYXQiOiAxLAogIm1pbl9tYWNvcyI6ICIxNS4wIiwKICJub3Rhcml6ZWQiOiBmYWxzZSwKICJub3RlcyI6ICItIEZhc3RlclxuIiwKICJwcm90b2NvbCI6IDEsCiAicHVibGlzaGVkIjogIjIwMjYtMTItMjNUMTg6MzI6MzdaIiwKICJzY2hlbWEiOiAxLAogInNpZ25pbmciOiAiYWRob2MiLAogInZlcnNpb24iOiAiMC4yLjAiCn0=", "sig": "f/pmPoJhNWMY/YD8DxKG+CVkJrw4Um0ELX+FslKKyE3zTo20YGiYWvCCSHG5UdP6GscCaH9/XCbyrj91My0GDQ==", "key": "fe812c12f3ab4ce6"}
"""#
private let releasedKey = "ea4a6c63e29c520abef5507b132ec5f9954776aebebe7b92421eea691446d22c"

private func checkFeed(check: (String, Bool) -> Void) {
    func why(_ d: Data, key: Data = unhex(releasedKey), channel: String = "stable", scheme: String = "https") -> Updater.Failure? {
        do { _ = try Release.read(d, key: key, channel: channel, scheme: scheme); return nil } catch { return error as? Updater.Failure }
    }
    let good = Data(released.utf8), r = try? Release.read(good, key: unhex(releasedKey), channel: "stable")
    check("update: a feed release.py signed is read", r?.version == "0.2.0" && r?.build == 7 && r?.commit == "abcdef0" && r?.speaks == 1 && r?.minMacOS == "15.0" && r?.notes == "- Faster\n"
          && r?.name == "Greenlight 0.2.0" && r?.app == .init(url: URL(string: "https://example.com/r/Greenlight-0.2.0.zip")!, sha256: SHA256.hash(data: Data("app".utf8)).map { String(format: "%02x", $0) }.joined(), size: 3))
    let parsedFixes = FixedBug.parse([
        ["id": "gle-abc", "record_ids": ["gle-abc", "issue:x/y#42"], "title": "Crash in adopt", "issue_number": 42, "issue_url": "https://github.com/x/y/issues/42"],
        ["id": "bad", "title": "Unsafe link", "issue_url": "javascript:alert(1)"],
        ["id": "", "title": "Empty id"],
    ])
    check("update: fixed bug notices parse valid items and strip non-https links",
          parsedFixes.count == 2 && parsedFixes[0].label == "#42" && parsedFixes[0].recordIDs == ["gle-abc", "issue:x/y#42"]
          && parsedFixes[0].issueURL?.absoluteString == "https://github.com/x/y/issues/42" && parsedFixes[1].issueURL == nil)
    let main = Release(channel: "main", version: "main-1234-abcdef0", notes: "A build of main at abcdef0: Fix it\n\nCommit: https://example.com/c\n", app: .init(url: URL(fileURLWithPath: "/"), sha256: "", size: 1))
    check("update: a main build is called by its number, and its channel is its own", main.name == "Greenlight main build 1234" && Release.name("main-") == "Greenlight main-"
          && Updater.home("main-1234-abcdef0") == "main" && Updater.home("0.2.0") == "stable" && Updater.home("") == "stable")
    check("update: the notes are for reading, not Markdown", r?.news == "•  Faster" && main.news == "A build of main at abcdef0: Fix it")
    check("update: another key, a changed byte, no key, or no feed at all is a bad signature",
          why(good, key: Curve25519.Signing.PrivateKey().publicKey.rawRepresentation) == .badSig && why(good, key: Data()) == .badSig && why(Data("{}".utf8)) == .badSig
          && why(Data(released.replacingOccurrences(of: "ewogImFwcCI6", with: "ewogImFwcSI6").utf8)) == .badSig)
    check("update: a feed signed for another channel, or that fetches some other way, is turned down", why(good, channel: "main") == .badFeed && why(good, scheme: "file") == .badFeed)
}

private func release(_ build: Int = 9, version: String = "0.3.0", speaks: Int = 1, channel: String = "stable") -> Release {
    Release(channel: channel, version: version, build: build, speaks: speaks, app: .init(url: URL(fileURLWithPath: "/x"), sha256: "", size: 1))
}
/// What the setup probe prints for these lines.
func probed(_ lines: String...) -> String { lines.map { SetupFacts.tag + $0 + "\n" }.joined() }
private func facts(_ code: String, _ version: String, serves: String = "[1]") -> SetupFacts {
    SetupFacts(probed("os Linux", "code \(code)", "python3 /usr/bin/python3", "bare yes", "speaks {\"version\": \"\(version)\", \"serves\": \(serves)}", "end yes"))!
}

private func checkHostFit(check: (String, Bool) -> Void) {
    func no(_ f: Release.Fit, _ part: String) -> Bool { if case .no(let why) = f { return why.contains(part) }; return false }
    let r = release(), next = release(speaks: 2)
    check("update: an older install gets this build's scripts first", r.fit(facts("versions", "0.2.0"), on: "box") == .install(from: "0.2.0") && next.fit(facts("versions", "0.2.0"), on: "box") == .install(from: "0.2.0"))
    check("update: the same or newer scripts stay, if they serve it", r.fit(facts("versions", "0.3.0"), on: "box") == .fits && r.fit(facts("versions", "0.10.0"), on: "box") == .fits
          && r.fit(facts("versions", "main-12-abcdef0"), on: "box") == .fits && no(r.fit(facts("versions", "0.10.0", serves: "[3]"), on: "box"), "newer Greenlight"))
    check("update: main builds compare by number", release(version: "main-9-abcdef0", channel: "main").fit(facts("versions", "main-8-1234567"), on: "box") == .install(from: "main-8-1234567")
          && release(version: "main-9-abcdef0", channel: "main").fit(facts("versions", "main-10-1234567"), on: "box") == .fits)
    check("update: a checkout, copy or link is never installed over: it serves the new app, or you're told what to do",
          ["git", "copy", "link"].allSatisfy { r.fit(facts($0, "abcdef0"), on: "box") == .fits } && no(next.fit(facts("git", "abcdef0"), on: "box"), "Pull there")
          && no(next.fit(facts("copy", "abcdef0"), on: "box"), "yourself"))
    check("update: a host that doesn't answer waits; one with nothing on it doesn't", no(r.fit(nil, on: "box"), "didn’t answer") && r.fit(SetupFacts(probed("os Linux", "end yes")), on: "box") == .fits)
}

private func checkHolds(check: (String, Bool) -> Void) {
    func hold(voice: Bool = false, actions: Int = 0, report: Bool = false, typed: TimeInterval = 99, touched: TimeInterval = 400, clicked: TimeInterval = 60, away: Bool = false) -> Updater.Hold? {
        Updater.hold(voice: voice, actions: actions, report: report, typed: typed, touched: touched, clicked: clicked, away: away)
    }
    check("update: a restart waits for voice, an action, a bug report and typing", hold() == nil && hold(voice: true) == .voice && hold(actions: 1) == .action && hold(report: true) == .report && hold(typed: 3) == .typing)
    check("update: what you typed before the click doesn't hold it", hold(typed: 3, clicked: 1) == nil && hold(typed: 1, clicked: 3) == .typing)
    check("update: when idle also waits until you've been gone 5 minutes", hold(touched: 100) == nil && hold(touched: 100, away: true) == .inUse && hold(away: true) == nil)
    check("update: streams, tails and chat turns aren't running actions; a merge or a scan is",
          !LiveActions.counts("dash.stream", streams: true) && !LiveActions.counts("chat.send", streams: true) && !LiveActions.counts("shell", streams: true)
          && LiveActions.counts("greenlight.scan", streams: true) && LiveActions.counts("shell", streams: false) && LiveActions.counts("dash.answer", streams: false))
    let before = LiveActions.shared.count
    var during = 0, after = -1
    SSHExecutor().run("sleep 0.2", on: "local", stdin: "", mux: false) { _ in after = LiveActions.shared.count }
    during = LiveActions.shared.count
    let end = Date() + 10
    while after < 0, Date() < end { RunLoop.main.run(until: Date() + 0.01) }
    check("update: a command counts while it runs, and not once it's done: \(before) \(during) \(after)", during == before + 1 && after == before)
}

/// Real signatures (ad hoc: a Developer ID needs a certificate): the app that's running, against what a download can be.
private func checkGenuine(_ dir: URL, check: (String, Bool) -> Void) {
    let fm = FileManager.default
    func app(_ name: String, id: String = "test.greenlight", build: Int = 9, sign: Bool = true) -> URL {
        let a = dir.appendingPathComponent("\(name).app"), c = a.appendingPathComponent("Contents")
        try? fm.createDirectory(at: c.appendingPathComponent("MacOS"), withIntermediateDirectories: true)
        try? fm.createDirectory(at: c.appendingPathComponent("Resources"), withIntermediateDirectories: true)
        try? Data("one".utf8).write(to: c.appendingPathComponent("Resources/page.html"))
        try? fm.copyItem(atPath: "/usr/bin/true", toPath: c.path + "/MacOS/Greenlight")
        let info: [String: Any] = ["CFBundleIdentifier": id, "CFBundleExecutable": "Greenlight", "CFBundlePackageType": "APPL", "CFBundleVersion": "\(build)"]
        try? PropertyListSerialization.data(fromPropertyList: info, format: .xml, options: 0).write(to: c.appendingPathComponent("Info.plist"))
        let args = sign ? ["--force", "--sign", "-", a.path] : ["--remove-signature", c.path + "/MacOS/Greenlight"]
        _ = Subprocess.runBounded(exe: "/usr/bin/codesign", args: args, timeout: 30)
        return a
    }
    var mine: SecStaticCode?
    SecStaticCodeCreateWithPath(app("mine", build: 5) as CFURL, [], &mine)
    let good = app("good"), changed = app("changed")
    check("update: a whole app by the same maker is believed", Updater.genuine(good, build: 9, by: mine))
    try? Data("two".utf8).write(to: changed.appendingPathComponent("Contents/Resources/page.html"))
    check("update: a changed file, another app, another build, no signature or no app isn't", !Updater.genuine(changed, build: 9, by: mine) && !Updater.genuine(app("other", id: "test.other"), build: 9, by: mine)
          && !Updater.genuine(good, build: 10, by: mine) && !Updater.genuine(app("bare", sign: false), build: 9, by: mine) && !Updater.genuine(dir.appendingPathComponent("none.app"), build: 9, by: mine))
    check("update: an app that can't tell who signed it believes nothing", !Updater.genuine(good, build: 9, by: nil))
}

/// From a feed on disk to the hand-over, with a host in between; nothing here quits or swaps.
private func checkRestart(_ dir: URL, check: (String, Bool) -> Void) {
    let fm = FileManager.default, keys = ["updateTried", "updateUndo", "updateSkip", "updateLater", "updateLaterUntil", "updateChannel", "updateCheck", "updateAnnouncedFixes"]
    let clean = { keys.forEach { ud.removeObject(forKey: $0) } }
    clean(); defer { clean() }
    let secret = Curve25519.Signing.PrivateKey(), feeds = dir.appendingPathComponent("feeds"), apps = dir.appendingPathComponent("apps")
    for d in [feeds.appendingPathComponent("feed-stable"), apps.appendingPathComponent("Greenlight.app"), dir.appendingPathComponent("src/Greenlight.app/Contents/Resources")] {
        try? fm.createDirectory(at: d, withIntermediateDirectories: true)
    }
    try? Data("tar".utf8).write(to: dir.appendingPathComponent("src/Greenlight.app/Contents/Resources/backend.tar.gz"))
    let zip = feeds.appendingPathComponent("app.zip")
    _ = Subprocess.runBounded(exe: "/usr/bin/ditto", args: ["-c", "-k", "--keepParent", dir.appendingPathComponent("src/Greenlight.app").path, zip.path], timeout: 30)
    let bytes = (try? Data(contentsOf: zip)) ?? Data(), sha = SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined()
    func publish(_ build: Int, sha: String, version: String = "0.3.0", min: String = "15.0") {
        let body: [String: Any] = ["format": 1, "channel": "stable", "version": version, "build": build, "protocol": 1, "min_macos": min, "notes": "",
                                   "app": ["url": zip.absoluteString, "sha256": sha, "size": bytes.count]]
        let raw = (try? JSONSerialization.data(withJSONObject: body)) ?? Data(), sig = (try? secret.signature(for: raw)) ?? Data()
        try? JSONSerialization.data(withJSONObject: ["body": raw.base64EncodedString(), "sig": sig.base64EncodedString()]).write(to: feeds.appendingPathComponent("feed-stable/channel-stable.json"))
    }
    let old = probed("os Linux", "code versions", "python3 /usr/bin/python3", "bare yes", "speaks {\"version\": \"0.2.0\", \"serves\": [1]}", "end yes")
    var probe = old, install = "{\"ok\": true, \"changed\": true}", shown = 0, quits = 0, hold: Updater.Hold?, real = true
    let ex = MockExecutor { cmd, _, stdin in RPCResult(stdout: cmd.contains("update.py swap") ? "" : stdin.isEmpty ? probe : install, exitCode: 0) }
    func updater(_ mine: Int = 5) -> Updater {
        let u = Updater()
        u.here = .works; u.mine = mine; u.key = secret.publicKey.rawRepresentation; u.feeds = feeds.absoluteString.hasSuffix("/") ? String(feeds.absoluteString.dropLast()) : feeds.absoluteString
        u.app = apps.appendingPathComponent("Greenlight.app"); u.dir = dir.appendingPathComponent("state"); u.hosts = ["box"]; u.executor = ex
        u.genuine = { url, _ in real && fm.fileExists(atPath: url.path) }; u.held = { _, _ in hold }; u.show = { _ in shown += 1 }; u.quit = { quits += 1 }
        u.every = 0.01; u.healthy = 0.01
        let sh = dir.appendingPathComponent("update.sh"); try? "echo \"$@\" > '\(dir.path)/args'\n".write(to: sh, atomically: true, encoding: .utf8); u.helper = sh
        return u
    }
    func spin(_ until: () -> Bool) { let end = Date() + 10; while !until(), Date() < end { RunLoop.main.run(until: Date() + 0.01) } }
    func settled(_ u: Updater) { spin { u.busy.isEmpty } }
    let swaps = { ex.calls.filter { $0.remote.contains("update.py swap") }.map(\.remote) }

    var u = updater()
    u.check(); settled(u)
    check("update: a channel with nothing in it says so", u.noteTitle == "No updates yet" || u.noteTitle == "Couldn’t check for updates")
    publish(5, sha: sha); u.check(); settled(u)
    check("update: the build you have, or an older one, is never offered", u.stage == .idle && u.release == nil && u.note.isEmpty && shown == 0)
    publish(9, sha: String(repeating: "0", count: 64)); u.check(); settled(u)
    check("update: a download that isn't the one in the feed is thrown away: \(u.noteTitle)", u.stage == .idle && u.noteTitle == "Turned down an update" && shown == 0)
    publish(9, sha: sha); real = false; u.check(); settled(u)
    check("update: so is an app someone else made", u.stage == .idle && u.noteTitle == "Turned down an update" && shown == 0)
    real = true; publish(9, sha: sha, min: "99.0"); u.check(); settled(u)
    check("update: one this macOS is too old for says which it needs", u.stage == .idle && u.note.contains("macOS 99.0"))
    publish(9, sha: sha); probe = ""; u.check(); settled(u)
    check("update: nobody is asked while a host can't go along", u.stage == .idle && u.note.contains("didn’t answer") && shown == 0)
    probe = old; u.check(); settled(u)
    check("update: downloaded, checked, then asked, with nothing changed yet", u.stage == .ready && shown == 1 && quits == 0 && ex.calls.allSatisfy { $0.stdin.isEmpty })
    u.later(); u.check(); settled(u)
    check("update: Later keeps it quiet, though Settings still has it", shown == 1 && u.stage == .ready)
    u.check(asked: true); settled(u)
    check("update: asking again brings it back", shown == 2)

    hold = .voice; u.restart()
    check("update: a restart waits its turn", u.stage == .waiting(.voice) && quits == 0 && ud.integer(forKey: "updateTried") == 0)
    u.dismiss(); hold = nil; RunLoop.main.run(until: Date() + 0.1)
    check("update: a wait you called off never restarts", u.stage == .ready && quits == 0)
    install = "motd\n{\"ok\": false, \"reason\": \"busy\"}"; u.restart(); spin { if case .failed = u.stage { true } else { false } }
    check("update: a host that's busy stops it, and the app stays: \(u.stage)", quits == 0 && ud.integer(forKey: "updateTried") == 0)
    probe = ""; u.check(); check("update: nothing checks by itself over a failure you haven't read", u.busy.isEmpty)
    shown = 0; u.check(asked: true); settled(u)
    check("update: Check again says in the window how it went: \(u.stage)", { if case .failed(let why) = u.stage { why.contains("didn’t answer") } else { false } }() && shown == 1)
    probe = old; u.check(asked: true); settled(u)
    check("update: and asks once it works", u.stage == .ready && shown == 2)
    ex.reset(); install = "{\"ok\": true}"
    u.restart(); spin { quits > 0 }
    spin { fm.fileExists(atPath: dir.path + "/args") }
    RunLoop.main.run(until: Date() + 0.05)
    let args = (try? String(contentsOfFile: dir.path + "/args", encoding: .utf8))?.trimmed ?? ""
    check("update: the host's scripts first, then update.sh takes over: \(args)", quits == 1 && ex.calls.contains { $0.stdin == Data("tar".utf8).base64EncodedString() && $0.remote.hasSuffix(" update") }
          && args.hasPrefix("\(getpid()) ") && args.hasSuffix(" 9") && args.contains("Greenlight.app") && ud.integer(forKey: "updateTried") == 9 && ud.dictionary(forKey: "updateUndo") as? [String: String] == ["box": "0.2.0"])

    Updater.launchctl("bootout", "gui/\(getuid())/\(Bundle.main.bundleIdentifier ?? "greenlight").update.\(getpid())")
    let job = Updater.job("l", ["/bin/bash", "x"], log: "/log", env: ["A": "b"])
    check("update: launchd runs it once, with the app's environment: \(job.keys.sorted())", job["RunAtLoad"] as? Bool == true && job["KeepAlive"] == nil
          && job["EnvironmentVariables"] as? [String: String] == ["A": "b"] && !fm.fileExists(atPath: dir.path + "/update.plist"))
    u = updater(9); u.reckon(); spin { ud.integer(forKey: "updateTried") == 0 }
    check("update: the new build, up for a while, says so and forgets the old scripts", (try? String(contentsOf: u.dir.appendingPathComponent("launched"), encoding: .utf8))?.trimmed == "9"
          && ud.dictionary(forKey: "updateUndo") == nil && swaps().isEmpty && u.stage == .idle)
    ud.set(9, forKey: "updateTried"); ud.set(["box": "0.2.0"], forKey: "updateUndo"); shown = 0
    try? "9\n".write(to: u.dir.appendingPathComponent("failed"), atomically: true, encoding: .utf8)
    u = updater(5); u.reckon()
    check("update: back on the old build after a crash loop, it says so and puts the scripts back: \(swaps())", { if case .failed = u.stage { true } else { false } }() && shown == 1
          && swaps().count == 1 && swaps()[0].contains("update.py swap '0.2.0'") && ud.integer(forKey: "updateTried") == 0)
    u.closed(); u.check(); settled(u)
    check("update: and that build isn't offered again, but the next one is", u.stage == .idle && u.noteTitle.contains("didn’t work here") && shown == 1)
    publish(10, sha: sha); u.check(); settled(u)
    check("update: the one after it is", u.stage == .ready && shown == 2)

    // Fixed-bug notices (#1159): asked of every host before the prompt, told to every host once the new build is up, never after a rollback
    let row: (String) -> String = { #"{"id": "\#($0)", "record_ids": ["\#($0)"], "title": "KeyError in adopt.py:rows", "issue_number": 42, "issue_url": "https://github.com/x/y/issues/42"}"# }
    var acks = "{\"ok\": true}"
    let bugs = MockExecutor { cmd, h, stdin in
        if stdin.contains("fixes_for_update") { return RPCResult(stdout: "{\"ok\": true, \"fixes\": [\(row(h == "box" ? "gle-box" : "gle-mac"))]}", exitCode: 0) }
        if stdin.contains("ack_fixes") { return RPCResult(stdout: h == "box" ? acks : "{\"ok\": true}", exitCode: 0) }
        return RPCResult(stdout: cmd.contains("update.py swap") ? "" : stdin.isEmpty ? old : "{\"ok\": true}", exitCode: 0)
    }
    func asking(_ mine: Int) -> Updater { let u = updater(mine); u.executor = bugs; u.hosts = ["box", "local"]; u.asksFixes = true; return u }
    func sent(_ op: String) -> [(on: String, ask: [String: Any])] {
        bugs.calls.compactMap { c in
            guard c.remote.hasSuffix("/diag.py bug"), let j = (try? JSONSerialization.jsonObject(with: Data(c.stdin.utf8))) as? [String: Any], j["op"] as? String == op else { return nil }
            return (c.host, j)
        }
    }
    u = asking(5); u.version = "0.2.0"
    publish(11, sha: sha); u.check(); settled(u)
    check("update: both hosts say which of your bugs the offered build fixes, and one bug is one row", u.stage == .ready && u.fixedBugs.count == 1
          && Set(u.fixedBugs[0].recordIDs) == ["gle-box", "gle-mac"] && Set(sent("fixes_for_update").map(\.on)) == ["box", "local"]
          && sent("fixes_for_update").allSatisfy { $0.ask["target_version"] as? String == "0.3.0" && $0.ask["target_build"] as? Int == 11 && $0.ask["current_version"] as? String == "0.2.0" })
    quits = 0; u.restart(); spin { quits > 0 }
    check("update: announced fix IDs are saved across the restart", Set(u.unackedFixes) == ["gle-box", "gle-mac"] && sent("ack_fixes").isEmpty)
    Updater.launchctl("bootout", "gui/\(getuid())/\(Bundle.main.bundleIdentifier ?? "greenlight").update.\(getpid())")
    try? "11\n".write(to: u.dir.appendingPathComponent("failed"), atomically: true, encoding: .utf8)
    u = asking(5); u.reckon()
    check("update: rollback does not mark fixes announced", sent("ack_fixes").isEmpty && u.unackedFixes.isEmpty)
    ud.set(11, forKey: "updateTried"); ud.set(["gle-box", "gle-mac"], forKey: "updateAnnouncedFixes"); acks = ""
    u = asking(11); u.version = "0.3.0"; u.reckon()
    spin { ud.integer(forKey: "updateTried") == 0 }; RunLoop.main.run(until: Date() + 0.05)
    check("update: a host that didn't answer is told again later", sent("ack_fixes").count == 2 && u.unackedFixes == ["gle-box", "gle-mac"])
    bugs.reset(); u.auto = false; u.period = 0.05; ud.set(12, forKey: "updateTried"); u.begin(); RunLoop.main.run(until: Date() + 0.2)
    check("update: nothing is told while a restart is still being judged", sent("ack_fixes").isEmpty && u.unackedFixes.count == 2)
    ud.removeObject(forKey: "updateTried"); ud.set(["gle-box", "gle-mac"], forKey: "updateAnnouncedFixes"); spin { sent("ack_fixes").count >= 2 }
    check("update: the timer tells it again, automatic checks or not", sent("ack_fixes").count >= 2 && u.unackedFixes.count == 2)
    acks = "{\"ok\": true}"; spin { u.unackedFixes.isEmpty }
    u = asking(11); u.version = "0.3.0"; u.auto = false; ud.set(["gle-box", "gle-mac"], forKey: "updateAnnouncedFixes"); bugs.reset(); u.begin()
    check("update: the next launch tells it, once", sent("ack_fixes").count == 2 && u.unackedFixes.isEmpty
          && sent("ack_fixes").allSatisfy { $0.ask["ids"] as? [String] == ["gle-box", "gle-mac"] && $0.ask["version"] as? String == "0.3.0" && $0.ask["via"] as? String == "update_prompt" })
}
