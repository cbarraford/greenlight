import AVFoundation
import AppKit
import ImageIO
import UniformTypeIdentifiers

/// A picture or recording for a bug report, as it will be public: a prepared copy under a neutral name.
struct BugFile: Identifiable, Equatable {
    let url: URL
    let picked: String  // the name it had, shown only here
    var name: String { url.lastPathComponent }
    var video: Bool { bugVideos.contains(url.pathExtension) }
    var id: String { name }
}
struct BugFileError: Error { let why: String }

/// What GitHub takes (diag.py's ATTACH_RE and `attach` match): 10 MB an image, 100 MB a video, 50 files an issue.
let bugVideos: Set<String> = ["mp4", "mov", "webm"]
let bugFileMax = 50
let bugFileTypes: [UTType] = [.png, .jpeg, .heic, .tiff, .webP, .gif, .svg, .quickTimeMovie, .mpeg4Movie] + [UTType(filenameExtension: "webm")].compactMap { $0 }

/// `src` copied into `dir` as "screenshot-1.png" or "recording-1.mov": the first number `taken` leaves free. A still picture is drawn
/// again and a mov or mp4 written again, so where, when and with what it was taken stay behind; the rest go as they are.
func prepareBugFile(_ src: URL, in dir: URL, taken: Set<String>) async throws -> URL {
    let ext = src.pathExtension.lowercased(), name = src.lastPathComponent
    func out(_ kind: String, _ e: String) -> URL {
        let stems = Set(taken.map { ($0 as NSString).deletingPathExtension })
        return dir.appendingPathComponent("\(kind)-\((1...).first { !stems.contains("\(kind)-\($0)") }!).\(e)")
    }
    func bytes(_ u: URL) -> Int { (try? u.resourceValues(forKeys: [.fileSizeKey]))?.fileSize ?? 0 }
    func checked(_ u: URL) throws -> URL {
        let mb = bugVideos.contains(u.pathExtension) ? 100 : 10, n = bytes(u)
        guard n > 0, n <= mb << 20 else {
            try? FileManager.default.removeItem(at: u)
            throw BugFileError(why: n > 0 ? "\(name) is over GitHub’s limit of \(mb) MB" : "\(name) couldn’t be read")
        }
        return u
    }
    func copied(_ to: URL) throws -> URL {
        guard bytes(src) <= 100 << 20 else { throw BugFileError(why: "\(name) is over GitHub’s limit of 100 MB") }  // before it's read
        guard let d = try? Data(contentsOf: src, options: .mappedIfSafe), (try? d.write(to: to)) != nil else { throw BugFileError(why: "\(name) couldn’t be read") }
        return try checked(to)
    }
    switch ext {
    case "svg": return try copied(out("screenshot", ext))
    case "webm": return try copied(out("recording", ext))
    case "mov", "mp4", "m4v":
        guard bytes(src) <= 101 << 20 else { throw BugFileError(why: "\(name) is over GitHub’s limit of 100 MB") }
        let to = out("recording", ext == "mov" ? "mov" : "mp4"), type: AVFileType = ext == "mov" ? .mov : .mp4
        try? FileManager.default.removeItem(at: to)
        guard let s = AVAssetExportSession(asset: AVURLAsset(url: src), presetName: AVAssetExportPresetPassthrough) else { throw BugFileError(why: "\(name) couldn’t be read") }
        s.metadataItemFilter = .forSharing()
        if #available(macOS 15, *) {
            do { try await s.export(to: to, as: type) } catch { throw BugFileError(why: "\(name) couldn’t be prepared") }
        } else {
            s.outputURL = to; s.outputFileType = type
            await s.export()
            guard s.status == .completed else { throw BugFileError(why: "\(name) couldn’t be prepared") }
        }
        return try checked(to)
    default:
        guard let image = CGImageSourceCreateWithURL(src as CFURL, nil), let type = CGImageSourceGetType(image).flatMap({ UTType($0 as String) }) else {
            throw BugFileError(why: "\(name) isn’t a picture or video GitHub takes")
        }
        if type == .gif || (CGImageSourceGetCount(image) > 1 && [.png, .webP].contains(type)) {  // drawn again, it would stop moving
            return try copied(out("screenshot", type == .gif ? "gif" : type == .png ? "png" : "webp"))
        }
        guard let still = upright(image) else { throw BugFileError(why: "\(name) couldn’t be read") }
        if ![.jpeg, .heic].contains(type) {
            let png = out("screenshot", "png")
            if write(still, to: png, .png), bytes(png) <= 10 << 20 { return try checked(png) }
            try? FileManager.default.removeItem(at: png)  // over the limit: a JPEG of it may fit
        }
        let jpg = out("screenshot", "jpg")
        guard write(still, to: jpg, .jpeg) else { throw BugFileError(why: "\(name) couldn’t be prepared") }
        return try checked(jpg)
    }
}

/// The picture alone, full size, turned the way its metadata said.
private func upright(_ s: CGImageSource) -> CGImage? {
    let i = CGImageSourceGetPrimaryImageIndex(s)
    guard let p = CGImageSourceCopyPropertiesAtIndex(s, i, nil) as? [CFString: Any],
          let w = p[kCGImagePropertyPixelWidth] as? Int, let h = p[kCGImagePropertyPixelHeight] as? Int else { return nil }
    return CGImageSourceCreateThumbnailAtIndex(s, i, [kCGImageSourceCreateThumbnailFromImageAlways: true, kCGImageSourceCreateThumbnailWithTransform: true,
                                                      kCGImageSourceThumbnailMaxPixelSize: max(w, h)] as CFDictionary)
}
private func write(_ image: CGImage, to url: URL, _ type: UTType) -> Bool {
    guard let d = CGImageDestinationCreateWithURL(url as CFURL, type.identifier as CFString, 1, nil) else { return false }
    CGImageDestinationAddImage(d, image, [kCGImageDestinationLossyCompressionQuality: 0.9] as CFDictionary)
    return CGImageDestinationFinalize(d)
}

/// Runs `remote` on `h` with `file` as its stdin, straight from disk (defaultExecutor's stdin is a String). `done` on the main thread.
func sendFile(_ file: URL, to remote: String, on h: String, done: @escaping (Bool) -> Void) -> Process? {
    guard let input = try? FileHandle(forReadingFrom: file) else { done(false); return nil }
    let p = Process(), err = Pipe(), t0 = Date(), verb = Diag.verb(remote)
    let (exe, args) = remoteArgv(remote, on: h)
    let cmdBytes = (args.last ?? remote).utf8.count
    p.executableURL = URL(fileURLWithPath: exe); p.arguments = args
    p.standardInput = input; p.standardOutput = FileHandle.nullDevice; p.standardError = err
    p.terminationHandler = { p in
        let rc = p.terminationStatus
        var f: [String: Any] = ["verb": verb, "rc": Int(rc), "secs": (Date().timeIntervalSince(t0) * 1000).rounded() / 1000, "cmd_bytes": cmdBytes]
        if rc != 0 { f["msg_class"] = Diag.classify(String(decoding: err.fileHandleForReading.availableData, as: UTF8.self)) }
        Diag.event("ssh_exit", f)
        DispatchQueue.main.async { done(rc == 0) }
    }
    do { try p.run() } catch {
        p.terminationHandler = nil
        Diag.event("ssh_exit", ["verb": verb, "rc": -1, "cmd_bytes": cmdBytes, "msg_class": "spawn"])
        done(false); return nil
    }
    return p
}
