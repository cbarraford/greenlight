import AppKit
import ImageIO
import UniformTypeIdentifiers

/// Your own bug report: what a picked file becomes, and every way filing can end.
func checkBugReport(check: (String, Bool) -> Void) {
    let fm = FileManager.default, dir = fm.temporaryDirectory.appendingPathComponent("greenlight-bugtest-\(getpid())")
    try? fm.createDirectory(at: dir, withIntermediateDirectories: true)
    defer { try? fm.removeItem(at: dir) }
    func spin(_ until: () -> Bool) { let end = Date() + 10; while !until() && Date() < end { RunLoop.main.run(until: Date() + 0.01) } }
    func prepared(_ u: URL, taken: Set<String> = []) -> (url: URL?, why: String) {
        var got: (URL?, String)?
        Task { @MainActor in
            do { got = (try await prepareBugFile(u, in: dir, taken: taken), "") } catch { got = (nil, (error as? BugFileError)?.why ?? "?") }
        }
        spin { got != nil }
        return got ?? (nil, "timed out")
    }
    func file(_ name: String, _ d: Data) -> URL { let u = dir.appendingPathComponent(name); try? d.write(to: u); return u }
    func image(_ name: String, _ type: UTType, frames: Int = 1) -> URL {  // 40 × 20, lying on its side, with a place in it
        let u = dir.appendingPathComponent(name)
        let c = CGContext(data: nil, width: 40, height: 20, bitsPerComponent: 8, bytesPerRow: 0, space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
        let d = CGImageDestinationCreateWithURL(u as CFURL, type.identifier as CFString, frames, nil)!
        for _ in 0..<frames {
            CGImageDestinationAddImage(d, c.makeImage()!, [kCGImagePropertyOrientation: 6, kCGImagePropertyGPSDictionary: [kCGImagePropertyGPSLatitude: 12.5, kCGImagePropertyGPSLatitudeRef: "N"]] as CFDictionary)
        }
        CGImageDestinationFinalize(d)
        return u
    }
    func props(_ u: URL?) -> [CFString: Any] {
        u.flatMap { CGImageSourceCreateWithURL($0 as CFURL, nil) }.flatMap { CGImageSourceCopyPropertiesAtIndex($0, 0, nil) as? [CFString: Any] } ?? [:]
    }

    let photo = image("Holiday in Oslo.jpg", .jpeg), was = props(photo), now = props(prepared(photo).url)
    check("bug files: a photo loses its place and its name, and stands upright: \(now.keys.count) properties",
          was[kCGImagePropertyGPSDictionary] != nil && now[kCGImagePropertyGPSDictionary] == nil && prepared(photo).url?.lastPathComponent == "screenshot-1.jpg"
          && now[kCGImagePropertyPixelWidth] as? Int == 20 && now[kCGImagePropertyPixelHeight] as? Int == 40 && (now[kCGImagePropertyOrientation] as? Int ?? 1) == 1)
    check("bug files: a TIFF becomes a PNG, under the first free number",
          prepared(image("a.tiff", .tiff), taken: ["screenshot-1.jpg", "screenshot-3.png", "recording-2.mov"]).url?.lastPathComponent == "screenshot-2.png")
    let gif = image("moves.gif", .gif, frames: 2), kept = prepared(gif)
    check("bug files: a GIF goes as it is, so it still moves", kept.url?.lastPathComponent == "screenshot-1.gif" && kept.url.flatMap { try? Data(contentsOf: $0) } == (try? Data(contentsOf: gif)))
    let big = file("big.svg", Data(count: (10 << 20) + 1)), huge = dir.appendingPathComponent("huge.webm")
    fm.createFile(atPath: huge.path, contents: nil)
    if let h = try? FileHandle(forWritingTo: huge) { try? h.truncate(atOffset: (100 << 20) + 1); try? h.close() }
    check("bug files: what GitHub won't take says why, and leaves no copy",
          prepared(big).why == "big.svg is over GitHub’s limit of 10 MB" && prepared(huge).why == "huge.webm is over GitHub’s limit of 100 MB"
          && prepared(file("notes.txt", Data("hi".utf8))).why == "notes.txt isn’t a picture or video GitHub takes" && prepared(file("e.svg", Data())).why == "e.svg couldn’t be read"
          && !fm.fileExists(atPath: dir.appendingPathComponent("screenshot-1.svg").path) && !fm.fileExists(atPath: dir.appendingPathComponent("recording-1.webm").path))
    for (i, b64) in filmsWithPlace.enumerated() {
        let film = Data(base64Encoded: b64, options: .ignoreUnknownCharacters) ?? Data(), at = Data("+12.5000".utf8), sent = prepared(file("At home.mov", film))
        let out = sent.url.flatMap { try? Data(contentsOf: $0) } ?? Data()
        check("bug files: a recording loses its place and keeps its picture (\(i)): \(sent.why)",
              sent.url?.lastPathComponent == "recording-1.mov" && film.range(of: at) != nil && out.count > 300 && out.range(of: at) == nil)
    }

    checkBugFiling(dir, spin, check: check)
}

/// One gray second (ffmpeg, 16 × 16) that says where it was made: in the key an iPhone writes, and in the older box other cameras do.
private let filmsWithPlace = ["""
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
"""]

private func checkBugFiling(_ dir: URL, _ spin: (() -> Bool) -> Void, check: (String, Bool) -> Void) {
    let ui = BugReportState.shared, was = (defaultExecutor, ui.send, ui.open, ui.reveal, ui.recordForm, ui.tempDir)
    defer {
        ui.closed()
        (defaultExecutor, ui.send, ui.open, ui.reveal, ui.recordForm, ui.tempDir) = was
        BugReportState.cleanupQueue.sync {}
    }
    let shot = dir.appendingPathComponent("s.gif")
    try? Data(contentsOf: dir.appendingPathComponent("moves.gif")).write(to: shot)
    var can = "attach", filing = RPCResult(exitCode: 0), sends = [String](), sendOK = true, opened = [URL](), shown = [String]()
    func json(_ s: String) -> RPCResult { RPCResult(stdout: s, exitCode: 0) }
    let mock = MockExecutor { remote, _, _ in
        remote.hasSuffix("--execute") ? filing
            : json(#"{"ok": true, "repo": "o/r", "title": "T", "body": "W\n\n---\nadded", "can": "\#(can)", "form": "https://github.com/o/r/issues/new?title=T", "data": {"a": 1}}"#)
    }
    defaultExecutor = mock
    ui.send = { _, remote, _, done in sends.append(remote); done(sendOK); return nil }
    ui.open = { opened.append($0) }; ui.reveal = { shown += $0.map(\.lastPathComponent) }
    func asked(_ i: Int) -> [String: Any] { ((try? JSONSerialization.jsonObject(with: Data(mock.calls[i].stdin.utf8))) as? [String: Any]) ?? [:] }
    /// A report with `files` pictures, previewed, then filed.
    func run(_ c: String, files: Int, _ reply: RPCResult = json(#"{"ok": true, "filed": true, "url": "https://github.com/o/r/issues/7"}"#)) {
        can = c; filing = reply; sends = []; opened = []; shown = []; mock.reset()
        ui.start(on: "local"); ui.title = "T"; ui.words = "W"
        if files > 0 { ui.add(Array(repeating: shot, count: files)); spin { ui.busy.isEmpty }; ui.looked = true }
        ui.preview(); spin { ui.busy.isEmpty }
        ui.file(); spin { ui.busy.isEmpty }
    }
    ui.start(on: "local"); mock.reset()
    let asks = ui.refusals
    ui.preview()
    check("bug report: no title, nothing asked", ui.refusals == asks + 1 && !ui.titleError.isEmpty && mock.calls.isEmpty && !ui.unsaved && ui.quitLoses == nil)
    ui.title = "T"; ui.add([shot]); spin { ui.busy.isEmpty }
    ui.preview()
    let held = ui.stage == .edit && mock.calls.isEmpty && ui.unsaved
    ui.looked = true; ui.add([shot]); spin { ui.busy.isEmpty }
    check("bug report: files wait for your tick, and one more takes it back", held && !ui.looked && ui.files.map(\.name) == ["screenshot-1.gif", "screenshot-2.gif"])
    check("bug report: quitting asks first, and names the files", ui.quitLoses?.detail.contains("and the files you added") == true)
    let folder = ui.folder
    ui.closed()
    check("bug report: closing it deletes the copies", folder.map { FileManager.default.fileExists(atPath: $0.path) } == false && ui.title.isEmpty)

    run("attach", files: 2)
    let tokens = Set(sends.compactMap { $0.components(separatedBy: " attach ").last?.split(separator: " ").first.map(String.init) })
    check("bug report: the files go first, then the report as it was shown, once and not over the shared connection: \(sends)",
          sends.count == 2 && sends[1].contains(" screenshot-2.gif ") && tokens.count == 1 && mock.calls.count == 2 && mock.calls[0].mux && !mock.calls[1].mux
          && asked(0)["app_events"] is [Any] && asked(1)["shown"] as? String == "W\n\n---\nadded" && asked(1)["token"] as? String == tokens.first
          && asked(1)["files"] as? [String] == ["screenshot-1.gif", "screenshot-2.gif"] && ui.stage == .done(.filed) && ui.body.words == "W" && ui.body.added == "added")
    check("bug report: filed, nothing opens by itself", opened.isEmpty && shown.isEmpty && ui.issue?.path == "/o/r/issues/7" && ui.quitLoses == nil)
    sendOK = false; run("attach", files: 1); sendOK = true
    check("bug report: a file that didn't arrive stops it before anything is public", mock.calls.count == 1 && ui.stage == .preview && ui.error.contains("nothing was filed"))
    run("attach", files: 2, json(#"{"ok": true, "filed": true, "url": "https://github.com/o/r/issues/7", "missing": ["screenshot-2.gif"]}"#))
    check("bug report: filed without a file says which", ui.stage == .done(.missing(["screenshot-2.gif"])) && ui.left.map(\.lastPathComponent) == ["screenshot-2.gif"])
    run("file", files: 1)
    check("bug report: gh that can't upload files the text, then opens the issue and Finder",
          sends.isEmpty && asked(1)["files"] == nil && ui.stage == .done(.drag) && opened.map(\.path) == ["/o/r/issues/7"] && shown == ["screenshot-1.gif"])
    let left = ui.folder
    ui.closed()
    check("bug report: files you still have to drag stay", left.map { FileManager.default.fileExists(atPath: $0.appendingPathComponent("screenshot-1.gif").path) } == true)
    if let left { try? FileManager.default.removeItem(at: left) }
    var recordedForms = [(String, String, String)]()
    ui.recordForm = { t, r, h in recordedForms.append((t, r, h)) }
    run("form", files: 1)
    check("bug report: with no gh, GitHub's form opens and nothing is filed",
          mock.calls.count == 1 && ui.stage == .done(.form) && opened.first?.path == "/o/r/issues/new" && shown == ["screenshot-1.gif", "greenlight-diagnostics.json"]
          && recordedForms.count == 1 && recordedForms[0].0 == "T" && recordedForms[0].1 == "o/r" && recordedForms[0].2 == "local")
    if let f = ui.folder { try? FileManager.default.removeItem(at: f) }
    ui.start(on: "local"); shown = []; ui.title = "T"; ui.words = String(repeating: "w", count: 4001)
    ui.preview(); spin { ui.busy.isEmpty }; ui.file()
    let whole = ui.left.first { $0.lastPathComponent == "full-description.txt" }.flatMap { try? String(contentsOf: $0, encoding: .utf8) }
    check("bug report: words too long for GitHub's form come along in a file", whole == ui.words && shown.contains("full-description.txt"))
    if let f = ui.folder { try? FileManager.default.removeItem(at: f) }
    ui.start(on: "local"); opened = []; ui.title = "T"; ui.words = String(repeating: "w", count: 4001)
    ui.preview(); spin { ui.busy.isEmpty }
    if let f = ui.folder { try? FileManager.default.removeItem(at: f) }
    ui.file()
    check("bug report: words that can't be saved aren't left behind in a closed window", ui.stage == .preview && ui.unsaved && opened.isEmpty && ui.error.contains("couldn’t be saved"))
    for (what, r) in [("no answer", RPCResult(exitCode: 255)), ("a GitHub timeout", json(#"{"ok": false, "filed": false, "unsure": true, "reason": "slow"}"#))] {
        run("attach", files: 0, r)
        if case .done(.unsure) = ui.stage { check("bug report: \(what) while filing says it may be there, and keeps what you wrote", ui.unsaved) } else { check("bug report: \(what) while filing says it may be there", false) }
    }
    run("attach", files: 0, json(#"{"ok": false, "blocked": "description", "reason": "the description contains an email"}"#))
    check("bug report: refused at the end stays on the preview, with why", ui.stage == .preview && ui.error == "The description contains an email")
    run("attach", files: 0, json(#"{"ok": false, "filed": false, "gh": true, "reason": "HTTP 422"}"#))
    check("bug report: GitHub's own words wait behind Details", ui.error.contains("nothing was filed") && ui.detail == "HTTP 422")
    ui.back()
    check("bug report: and go with the error", ui.detail.isEmpty)
    ui.start(on: "local"); mock.reset(); ui.title = "Mine"
    ui.preview()
    let held2 = ui.frozen
    ui.title = "Typed too late"; spin { ui.busy.isEmpty }
    ui.file(); spin { ui.busy.isEmpty }
    check("bug report: the title that was previewed is the one filed", held2 && !ui.frozen && asked(1)["title"] as? String == "T")
    run("form", files: 0, RPCResult(exitCode: 0)); ui.start(on: "local")
    check("bug report: a new one starts empty", ui.stage == .edit && ui.title.isEmpty && ui.words.isEmpty && !ui.unsaved && ui.diagnostics)

    // #1102 & #1130: stale report-folder cleanup runs off the main thread and only removes aged Greenlight-marked UUID directories.
    let fm = FileManager.default, sweepDir = dir.appendingPathComponent("sweep-\(UUID().uuidString)")
    let twoDaysAgo = Date(timeIntervalSinceNow: -2 * 86400), staleCutoff = Date(timeIntervalSinceNow: -86400)
    func reportName() -> String { "\(BugReportState.folderPrefix)\(UUID().uuidString)" }
    func isStale(_ u: URL) -> Bool {
        ((try? fm.attributesOfItem(atPath: u.path))?[.modificationDate] as? Date).map { $0 < staleCutoff } == true
    }
    func fileType(_ u: URL) -> FileAttributeType? {
        (try? fm.attributesOfItem(atPath: u.path))?[.type] as? FileAttributeType
    }
    var setupErrors = [String]()
    func must(_ label: String, _ ok: Bool) { if !ok { setupErrors.append(label) } }
    func markedFolder(_ name: String, in parent: URL = sweepDir, at date: Date? = nil) -> URL {
        let u = parent.appendingPathComponent(name)
        must("mkdir \(name)", (try? fm.createDirectory(at: u, withIntermediateDirectories: true)) != nil)
        must("mark \(name)", fm.createFile(atPath: u.appendingPathComponent(BugReportState.folderMarker).path, contents: nil))
        if let date { must("mtime \(name)", (try? fm.setAttributes([.modificationDate: date], ofItemAtPath: u.path)) != nil) }
        return u
    }
    must("mkdir sweepDir", (try? fm.createDirectory(at: sweepDir, withIntermediateDirectories: true)) != nil)
    // Marker-creation failure rolls back an empty folder via rmdir, and refuses to recursively delete unexpected contents.
    let failDir = dir.appendingPathComponent("fail-\(UUID().uuidString)")
    let emptyFailed = BugReportState.makeReportFolder(in: failDir, mark: { _ in false })
    let emptyRolledBack = emptyFailed == nil && ((try? fm.contentsOfDirectory(atPath: failDir.path)) ?? ["leaked"]).isEmpty
    var unexpectedFile: URL?
    let nonEmptyFailed = BugReportState.makeReportFolder(in: failDir) { marker in
        let f = marker.deletingLastPathComponent().appendingPathComponent("keep.txt")
        unexpectedFile = f
        try? Data("keep".utf8).write(to: f)
        return false
    }
    let nonEmptyPreserved = nonEmptyFailed == nil && unexpectedFile.map { fm.fileExists(atPath: $0.path) } == true
    check("bug report: failed marker creation rolls back empty folders and never recursively deletes unexpected contents",
          emptyRolledBack && nonEmptyPreserved)

    // Create a real report folder via the drag-in flow so start(on:) writes its own marker and closed() leaves it behind.
    ui.tempDir = { sweepDir }
    run("file", files: 1)
    let stale = ui.folder
    let hasMarker = stale.map { fileType($0.appendingPathComponent(BugReportState.folderMarker)) == .typeRegular } == true
    ui.closed()
    BugReportState.cleanupQueue.sync {}
    if let stale { must("mtime stale", (try? fm.setAttributes([.modificationDate: twoDaysAgo], ofItemAtPath: stale.path)) != nil) }
    let fresh = markedFolder(reportName())
    let other = sweepDir.appendingPathComponent("unrelated-old")
    must("write other", (try? Data("keep".utf8).write(to: other)) != nil)
    must("mtime other", (try? fm.setAttributes([.modificationDate: twoDaysAgo], ofItemAtPath: other.path)) != nil)
    // Unrelated items sharing the greenlight-report- prefix (all >24h old) that must never be deleted.
    let prefixedFile = sweepDir.appendingPathComponent(reportName())
    must("write prefixedFile", (try? Data("keep".utf8).write(to: prefixedFile)) != nil)
    must("mtime prefixedFile", (try? fm.setAttributes([.modificationDate: twoDaysAgo], ofItemAtPath: prefixedFile.path)) != nil)
    let unmarkedDir = sweepDir.appendingPathComponent(reportName())
    must("mkdir unmarkedDir", (try? fm.createDirectory(at: unmarkedDir, withIntermediateDirectories: true)) != nil)
    must("mtime unmarkedDir", (try? fm.setAttributes([.modificationDate: twoDaysAgo], ofItemAtPath: unmarkedDir.path)) != nil)
    let nonUUIDMarked = markedFolder("\(BugReportState.folderPrefix)backup", at: twoDaysAgo)
    let dirMarker = sweepDir.appendingPathComponent(reportName())
    let dirMarkerEntry = dirMarker.appendingPathComponent(BugReportState.folderMarker)
    must("mkdir dirMarker", (try? fm.createDirectory(at: dirMarkerEntry, withIntermediateDirectories: true)) != nil)
    must("mtime dirMarker", (try? fm.setAttributes([.modificationDate: twoDaysAgo], ofItemAtPath: dirMarker.path)) != nil)
    let symlinkMarker = sweepDir.appendingPathComponent(reportName())
    let symlinkMarkerEntry = symlinkMarker.appendingPathComponent(BugReportState.folderMarker)
    must("mkdir symlinkMarker", (try? fm.createDirectory(at: symlinkMarker, withIntermediateDirectories: true)) != nil)
    must("link symlinkMarker", (try? fm.createSymbolicLink(atPath: symlinkMarkerEntry.path, withDestinationPath: other.path)) != nil)
    must("mtime symlinkMarker", (try? fm.setAttributes([.modificationDate: twoDaysAgo], ofItemAtPath: symlinkMarker.path)) != nil)
    let symlinkTarget = markedFolder("target-\(UUID().uuidString)", in: dir, at: twoDaysAgo)
    let symlinkDir = sweepDir.appendingPathComponent(reportName())
    must("link symlinkDir", (try? fm.createSymbolicLink(atPath: symlinkDir.path, withDestinationPath: symlinkTarget.path)) != nil)
    var oldTimes = [timespec(tv_sec: Int(twoDaysAgo.timeIntervalSince1970), tv_nsec: 0),
                    timespec(tv_sec: Int(twoDaysAgo.timeIntervalSince1970), tv_nsec: 0)]
    must("utimensat symlinkDir", utimensat(AT_FDCWD, symlinkDir.path, &oldTimes, AT_SYMLINK_NOFOLLOW) == 0)
    let fixturesReady = setupErrors.isEmpty && stale.map(isStale) == true && isStale(prefixedFile) && isStale(unmarkedDir)
        && isStale(nonUUIDMarked) && fileType(nonUUIDMarked.appendingPathComponent(BugReportState.folderMarker)) == .typeRegular
        && isStale(dirMarker) && fileType(dirMarkerEntry) == .typeDirectory
        && isStale(symlinkMarker) && fileType(symlinkMarkerEntry) == .typeSymbolicLink
        && isStale(symlinkDir) && fileType(symlinkDir) == .typeSymbolicLink && isStale(symlinkTarget)

    let entered = DispatchSemaphore(value: 0), hold = DispatchSemaphore(value: 0)
    BugReportState.cleanupQueue.async { entered.signal(); _ = hold.wait(timeout: .now() + 10) }  // bounded: a start that waits for it fails, not hangs
    entered.wait()
    ui.start(on: "local")
    let created = ui.folder.map { fm.fileExists(atPath: $0.path) } ?? false
    let deferred = stale.map { fm.fileExists(atPath: $0.path) } == true
    // a day old by the time the sweep runs, but not when it was asked for
    let late = markedFolder(reportName(), at: Date(timeIntervalSinceNow: -86400 + 0.5))
    let lateReady = setupErrors.isEmpty && fileType(late.appendingPathComponent(BugReportState.folderMarker)) == .typeRegular && !isStale(late)
    Thread.sleep(forTimeInterval: 1)
    hold.signal()
    BugReportState.cleanupQueue.sync {}
    check("bug report: a sweep that runs late keeps a folder that wasn't a day old when it was asked for (\(setupErrors))",
          lateReady && fm.fileExists(atPath: late.path))
    check("bug report: stale cleanup runs off the main thread, removes only old marked report folders, and keeps the new folder",
          hasMarker && created && deferred && stale.map { !fm.fileExists(atPath: $0.path) } == true && fm.fileExists(atPath: fresh.path)
          && fm.fileExists(atPath: other.path) && (ui.folder.map { fm.fileExists(atPath: $0.path) } ?? false))
    check("bug report: sweep leaves files, unmarked folders, non-UUID names, bogus markers and symlinks sharing the prefix intact (\(setupErrors))",
          fixturesReady && fileType(prefixedFile) == .typeRegular && fileType(unmarkedDir) == .typeDirectory
          && fileType(nonUUIDMarked) == .typeDirectory && fileType(dirMarkerEntry) == .typeDirectory
          && fileType(symlinkMarkerEntry) == .typeSymbolicLink && fileType(symlinkDir) == .typeSymbolicLink
          && fileType(symlinkTarget) == .typeDirectory)
    ui.closed()
    let stale2 = markedFolder(reportName(), at: twoDaysAgo)
    let stale2Ready = setupErrors.isEmpty && fileType(stale2) == .typeDirectory
        && fileType(stale2.appendingPathComponent(BugReportState.folderMarker)) == .typeRegular && isStale(stale2)
    ui.start(on: "local")
    BugReportState.cleanupQueue.sync {}
    check("bug report: every new report sweeps again (\(setupErrors))", stale2Ready && !fm.fileExists(atPath: stale2.path) && fm.fileExists(atPath: fresh.path))
}
