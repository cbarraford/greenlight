import AppKit
import Foundation

/// Centralized, `\A...\z`-anchored validators for untrusted WebView inputs that reach shell/SSH commands or file APIs.
func isValidWorkspaceName(_ s: String) -> Bool {
    s.range(of: ##"\A[\w .@+~(),/#=%-]{1,200}\z"##, options: .regularExpression) != nil
}

/// True when any slash-separated segment is literally `..` (splitting on raw UTF-8 `/` so a trailing combining mark cannot hide a slash).
func hasParentTraversalSegment(_ s: String) -> Bool {
    s.utf8.split(separator: UInt8(ascii: "/")).contains { $0.elementsEqual("..".utf8) }
}

private let posixPathRegex = try! NSRegularExpression(
    pattern: ##"\A/[\p{L}\p{M}\p{N}\p{Pc}\u200c\u200d ./@+~(),#=%'&\[\]-]{1,300}\z"##
)

/// A folder's full path, spaces and all ("~/My Projects/app", "Alice's Projects/R&D", iCloud's com~apple~CloudDocs): always pass it on through `shellQuote`.
func isValidPosixPath(_ s: String) -> Bool {
    let range = NSRange(s.startIndex..<s.endIndex, in: s)
    return posixPathRegex.firstMatch(in: s, range: range) != nil && !hasParentTraversalSegment(s)
}

func isValidRepoName(_ s: String) -> Bool {
    s.range(of: #"\A[\w.-]{1,100}\z"#, options: .regularExpression) != nil && !s.hasPrefix(".")
}

func isValidSessionName(_ s: String) -> Bool {
    s.range(of: #"\Amc-[\w-]{1,64}\z"#, options: .regularExpression) != nil
}

func isValidTranscriptCursor(_ s: String) -> Bool {
    s.range(of: #"\A[\w.-]{1,200}:\d{1,9}\z"#, options: .regularExpression) != nil
}

/// What a repository is called: its folder, or the folder around a `.bare` clone (repo_config.repo_name in Python).
func repoFolderName(_ path: String) -> String {
    let p = path as NSString
    return p.lastPathComponent == ".bare" ? (p.deletingLastPathComponent as NSString).lastPathComponent : p.lastPathComponent
}

func isValidMoveKind(_ s: String) -> Bool {
    s.range(of: #"\A[a-z_]{1,32}\z"#, options: .regularExpression) != nil
}

func isValidUsageToken(_ s: String) -> Bool {
    s.range(of: #"\A[A-Za-z0-9][A-Za-z0-9_-]{0,39}\z"#, options: .regularExpression) != nil
}

func isValidResetToken(_ s: String) -> Bool {
    s.range(of: #"\A[A-Za-z0-9_.:-]{1,256}\z"#, options: .regularExpression) != nil
}

/// Uniformly open an `EditorOpen` target (using `--` before `.zedCLI` arguments and discarding child stdio).
func launchEditorTarget(_ target: EditorOpen, app: URL) {
    switch target {
    case .folder(let dir):
        NSWorkspace.shared.open([URL(fileURLWithPath: dir)], withApplicationAt: app, configuration: NSWorkspace.OpenConfiguration())
    case .zedCLI(let arg):
        let p = Process()
        p.executableURL = app.appendingPathComponent("Contents/MacOS/cli")
        p.arguments = ["--", arg]
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        try? p.run()
    case .url(let u):
        NSWorkspace.shared.open(u)
    }
}
