import AppKit
import SwiftUI

/// A hex or stack dragged from the dashboard onto the chat's edge: its MRs go to greenlight with the next message.
struct Attached: Identifiable {
    let id: String, label: String, color: Color, mrs: Int, text: String
    var sent = false
}

/// A file attached in the chat's composer (its +, a drop, ⌘V), checked as chat.py's attach.py checks it again where greenlight runs.
/// Only its own name and its bytes go there: the folder it was in on this Mac is never sent, shown or logged.
struct ChatFile: Identifiable {
    let id = UUID()
    let name: String, kind: String, data: Data, thumb: NSImage?
    static let limits = ["image": 5 << 20, "pdf": 10 << 20, "text": 1 << 20], maxFiles = 5, maxTotal = 20 << 20
    static let kinds = ["image": "image", "pdf": "PDF", "text": "text"]
    static let supported = "images (PNG, JPEG, GIF, WebP), PDFs and text files"
    var json: [String: String] { ["name": name, "data": data.base64EncodedString()] }
    var kindName: String { let k = ChatFile.kinds[kind] ?? kind; return k.prefix(1).uppercased() + k.dropFirst() }  // "Image", "PDF", "Text"
}
func byteSize(_ n: Int) -> String { n < 1024 ? "\(n) B" : n < 1 << 20 ? "\(Int((Double(n) / 1024).rounded())) KB" : String(format: "%.1f MB", Double(n) / Double(1 << 20)) }
/// image | pdf | text, from the bytes (never the name), as attach.kind.
func fileKind(_ d: Data) -> String? {
    let b = [UInt8](d.prefix(12)), has = { (p: [UInt8]) in b.starts(with: p) }
    if has([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]) || has([0xFF, 0xD8, 0xFF]) || has(Array("GIF87a".utf8)) || has(Array("GIF89a".utf8))
        || (has(Array("RIFF".utf8)) && b.count == 12 && Array(b[8..<12]) == Array("WEBP".utf8)) { return "image" }
    if has(Array("%PDF-".utf8)) { return "pdf" }
    return !d.contains(0) && String(data: d, encoding: .utf8) != nil ? "text" : nil
}
/// A file to attach, or why it can't be. Another image format (HEIC, TIFF), or an image over 5 MB (a phone photo, a big screenshot),
/// goes as a PNG when that fits, else a JPEG at most 2576 px on its long side. Slow for big images: call it off the main thread.
func chatFile(_ data: Data, name raw: String) -> (file: ChatFile?, error: String?) {
    let last = raw.split(separator: "/").last.map { $0.trimmingCharacters(in: .whitespacesAndNewlines) } ?? "", name = last.isEmpty ? "file" : last
    if data.isEmpty { return (nil, "\(name) is empty.") }
    var d = data, n = name, kind = fileKind(data)
    let limit = ChatFile.limits["image"]!
    if kind == nil || (kind == "image" && d.count > limit), let img = NSImage(data: data), let cg = img.cgImage(forProposedRect: nil, context: nil, hints: nil) {
        let stem = (name as NSString).deletingPathExtension, full = NSBitmapImageRep(cgImage: cg)
        if kind == nil, let png = full.representation(using: .png, properties: [:]), png.count <= limit { (d, n, kind) = (png, stem + ".png", "image") }
        else {
            let k = min(1, 2576 / CGFloat(max(cg.width, cg.height))), w = max(1, Int(CGFloat(cg.width) * k)), h = max(1, Int(CGFloat(cg.height) * k))
            if let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: w, pixelsHigh: h, bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
                                          colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0), let ctx = NSGraphicsContext(bitmapImageRep: rep) {
                NSGraphicsContext.saveGraphicsState(); NSGraphicsContext.current = ctx
                ctx.cgContext.interpolationQuality = .high
                ctx.cgContext.setFillColor(CGColor(gray: 1, alpha: 1)); ctx.cgContext.fill(CGRect(x: 0, y: 0, width: w, height: h))  // JPEG has no alpha: white, not black
                ctx.cgContext.draw(cg, in: CGRect(x: 0, y: 0, width: w, height: h))
                NSGraphicsContext.restoreGraphicsState()
                for q in [0.85, 0.7, 0.5] as [CGFloat] {
                    if let jpg = rep.representation(using: .jpeg, properties: [.compressionFactor: q]), jpg.count <= limit { (d, n, kind) = (jpg, stem + ".jpg", "image"); break }
                }
            }
        }
    }
    guard let k = kind else { return (nil, "\(name) isn't a file the chat can use: attach \(ChatFile.supported).") }
    if d.count > ChatFile.limits[k]! { return (nil, "\(name) is \(byteSize(d.count)): \(ChatFile.kinds[k]!)s can be up to \(byteSize(ChatFile.limits[k]!)).") }
    let thumb = k == "image" ? NSImage(data: d).map { t -> NSImage in t.size = NSSize(width: 36, height: 36 * t.size.height / max(t.size.width, 1)); return t } : nil
    return (ChatFile(name: n, kind: k, data: d, thumb: thumb), nil)
}
/// A file on disk (a symlink's target), read only up to the biggest file the chat takes: a 3 GB video is refused unread.
func chatFile(at url: URL) -> (file: ChatFile?, error: String?) {
    let name = url.lastPathComponent, real = url.resolvingSymlinksInPath(), v = try? real.resourceValues(forKeys: [.isDirectoryKey, .isRegularFileKey])
    if v?.isDirectory == true { return (nil, "\(name) is a folder: attach the files in it instead.") }
    guard let v else { return (nil, "\(name) couldn't be read.") }
    if v.isRegularFile != true { return (nil, "\(name) isn't a file the chat can use: attach \(ChatFile.supported).") }  // a pipe or a device would never finish reading
    let cap = ChatFile.limits["image"]! * 8  // a photo that big still shrinks to fit; a bigger file won't
    guard let fh = try? FileHandle(forReadingFrom: real) else { return (nil, "\(name) couldn't be read.") }
    defer { try? fh.close() }
    guard let d = try? fh.read(upToCount: cap + 1) ?? Data() else { return (nil, "\(name) couldn't be read.") }
    if d.count > cap { return (nil, "\(name) is over \(byteSize(cap)): too big to attach.") }
    return chatFile(d, name: name)
}
/// The chat's drop target, over the whole pane: files and images dragged anywhere on it, the text field too, attach. It takes
/// only those types, so dragged text still lands in the field, and clicks pass through it. (A SwiftUI onDrop can't: AppKit gives a
/// file drag over the field to the field's editor first, which would type the file's path.)
final class DropCatcher: NSView {
    weak var c: Core?
    static let types: [NSPasteboard.PasteboardType] = [.fileURL, .tiff, .png] + NSFilePromiseReceiver.readableDraggedTypes.map { .init($0) }
    override init(frame: NSRect) { super.init(frame: frame); registerForDraggedTypes(Self.types) }
    required init?(coder: NSCoder) { nil }
    override func hitTest(_ p: NSPoint) -> NSView? { nil }
    override func draggingEntered(_ s: NSDraggingInfo) -> NSDragOperation {
        guard Core.takes(s.draggingPasteboard) else { return [] }  // rich text's picture: not ours to take
        c?.dropping = true; return .copy
    }
    override func draggingExited(_ s: NSDraggingInfo?) { c?.dropping = false }
    override func draggingEnded(_ s: NSDraggingInfo) { c?.dropping = false }
    override func performDragOperation(_ s: NSDraggingInfo) -> Bool { c?.dropping = false; return c?.dropped(s.draggingPasteboard) ?? false }
}
struct DropArea: NSViewRepresentable {
    let c: Core
    func makeNSView(context: Context) -> DropCatcher { let v = DropCatcher(); v.c = c; return v }
    func updateNSView(_ v: DropCatcher, context: Context) { v.c = c }
}

