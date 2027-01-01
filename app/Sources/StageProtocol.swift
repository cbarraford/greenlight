import AppKit
import Foundation
import WebKit
#if canImport(FoundationModels)
import FoundationModels
#endif

// MARK: voice mode: a hands-free conversation with the chat, and the stage that draws what it says

/// Chief's reply, split for voice mode: its own ```stage block (chart/card JSON, HTML, or markdown notes), and the rest. An unclosed fence (still streaming) hides everything from it on.
/// The rest splits again at a `[screen]` line: `text` before it is what's spoken (the gist), `screen` after it is the detail that is
/// only shown (on the stage, and in the transcript under the gist), never read out.
struct Staged: Equatable {
    var text: String; var stage: String?; var end = false; var hexes: [String]? = nil; var reset = false; var console: String? = nil; var open: URL? = nil; var screen: String? = nil
    /// A ```stage block still being written (its fence not closed yet): what's in it so far, to draw as soon as it can be read (#208).
    var stageOpen: String? = nil
    var questionExpired = false
    var count: String? = nil
    var questionAlreadyAnswered = false
    static let expiredQuestionNotice = "This question expired. Ask again to check the current state."
    mutating func applyQuestionStatus(_ status: String?) {
        questionAlreadyAnswered = status == "already_answered"
        questionExpired = !questionAlreadyAnswered && (status == "expired" || (status == "none" && !parts.options.isEmpty))
    }
    /// What the transcript shows: the gist, then the detail.
    var shown: String { [text, screen ?? ""].filter { !$0.isEmpty }.joined(separator: "\n\n") }
    /// The finished reply's parts with the Options lines off, whichever part Chief ended with one: what's shown, the gist,
    /// the detail alone, and the options. A gist that asks the options' question goes last in what's shown, over its buttons.
    var parts: (shown: String, gist: String, detail: String?, options: [String]) {
        let (gist, o1) = splitOptions(text), (more, o2) = splitOptions(screen ?? "")
        let options = (questionExpired || questionAlreadyAnswered) ? [] : o1 + o2
        let order = !options.isEmpty && gist.contains("?") ? [more, gist] : [gist, more]
        return (order.filter { !$0.isEmpty }.joined(separator: "\n\n"), gist, more.isEmpty ? nil : more, options)
    }
    /// The reply as the transcript keeps it. One that only gave its count says that, over any Options.
    func body(count: String?) -> String {
        let said = parts.shown
        return !said.isEmpty ? said : count ?? (shown.isEmpty ? "(no reply)" : "")
    }
}
private let taskFenceRe = try! NSRegularExpression(pattern: #"^[ \t]*(`{3,}|~{3,})"#)
private let closedMarkerRe = try! NSRegularExpression(pattern: #"\[[a-z]+:(?:[^\[\]\n]|\[[^\[\]\n]*+\])*+\]"#, options: [.caseInsensitive])
private let taskMarkerRe = try! NSRegularExpression(pattern: #"\[task:(?:[^\[\]\n]|\[[^\[\]\n]*+(?:\]|$))*+(?:\]|$)"#, options: [.caseInsensitive])

/// Whether a reply's lines are code, read top to bottom: a ``` or ~~~ fence and all that's in it.
private struct CodeFence {
    private var open: (ch: Character, len: Int)?
    var oneLiners = true  // a line that opens and closes its own backticks opens a fence, as _take_count and tasks.py read it
    mutating func covers(_ line: String) -> Bool {
        guard let m = taskFenceRe.firstMatch(in: line, range: NSRange(location: 0, length: (line as NSString).length)), let r = Range(m.range(at: 1), in: line) else { return open != nil }
        let tok = line[r], ch = tok.first!
        if open == nil {
            if !oneLiners, ch == "`", line[r.upperBound...].contains("`") { return false }
            open = (ch, tok.count)
        }
        else if open!.ch == ch, tok.count >= open!.len, line[r.upperBound...].allSatisfy(\.isWhitespace) { open = nil }
        return true
    }
}

/// Takes out Chief's `[count: 12 open PRs]`, the answer as one number drawn in dots (DotCount): a line of its own outside code, or
/// the last one still being written. `said`: what the first closed one says, a number or not. `words`: leave what it says in its place.
private func takeCount(_ s: String, words: Bool = false) -> (text: String, said: String?) {
    guard s.range(of: "[count:", options: .caseInsensitive) != nil else { return (s, nil) }
    let lines = s.components(separatedBy: "\n")
    var out = [String](), said: String?, fence = CodeFence()
    for (i, line) in lines.enumerated() {
        let t = line.trimmingCharacters(in: .whitespaces)
        if fence.covers(line) || t.range(of: #"^\[count:[^\]]*\]?$"#, options: [.regularExpression, .caseInsensitive]) == nil || (!t.hasSuffix("]") && i < lines.count - 1) { out.append(line); continue }
        guard t.hasSuffix("]") else { continue }
        let inner = t.dropFirst(7).dropLast().trimmingCharacters(in: .whitespaces)
        if words { out.append(inner) }
        said = said ?? inner
    }
    return (out.joined(separator: "\n"), said)
}

/// Takes out the `[question: …]` lines by which Chief marks a question answered or replaced, outside code, closed or the last one still
/// being written. One between blank lines takes the gap under it along. The same rule as decisions.py hide_marks.
private func hideQuestionMarks(_ s: String) -> String {
    guard s.range(of: "[question:", options: .caseInsensitive) != nil else { return s }
    let lines = s.components(separatedBy: "\n"), blank = { (l: String) in l.allSatisfy(\.isWhitespace) }
    var out = [String](), hid = false, fence = CodeFence()
    fence.oneLiners = false
    for (i, line) in lines.enumerated() {
        if !fence.covers(line), hid || line.range(of: "[question:", options: .caseInsensitive) != nil {
            let mark = i == lines.count - 1 ? #"^[ \t]*`?\[question:[^\]]*(\]`?[ \t]*)?$"# : #"^[ \t]*`?\[question:[^\]]*\]`?[ \t]*$"#
            if line.range(of: mark, options: [.regularExpression, .caseInsensitive]) != nil { hid = true; continue }
            if hid, blank(line), out.last.map(blank) ?? true { continue }
        }
        hid = false
        out.append(line)
    }
    return out.joined(separator: "\n")
}

/// Strips hidden `[task: …]` ledger markers on marker-only lines (closed or still streaming) outside fenced code blocks,
/// matching Python's `tasks.parse_markers` grammar so inline prose is never silently mangled.
func stripTaskMarkers(_ s: String) -> String {
    guard s.range(of: "[task:", options: .caseInsensitive) != nil else { return s }
    let lines = s.components(separatedBy: "\n")
    var out = [String](), fence = CodeFence()
    for line in lines {
        let ns = line as NSString, full = NSRange(location: 0, length: ns.length)
        if fence.covers(line) || line.range(of: "[task:", options: .caseInsensitive) == nil { out.append(line); continue }
        let noClosed = closedMarkerRe.stringByReplacingMatches(in: line, range: full, withTemplate: "")
        let noOpen = taskMarkerRe.stringByReplacingMatches(in: noClosed, range: NSRange(location: 0, length: (noClosed as NSString).length), withTemplate: "")
        if !noOpen.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { out.append(line); continue }
        let cleaned = taskMarkerRe.stringByReplacingMatches(in: line, range: full, withTemplate: "")
        if cleaned.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { continue }
        out.append(cleaned.trimmingCharacters(in: .whitespaces))
    }
    return out.joined(separator: "\n")
}

private let stagedCacheLock = NSLock()
nonisolated(unsafe) private var stagedCacheKey = ""
nonisolated(unsafe) private var stagedCacheVal: Staged?

/// Every reply splits, voice mode or not: a session that ends voice mode may keep writing the marker, and only the line goes.
func staged(_ s: String) -> Staged {
    stagedCacheLock.lock()
    if let hit = stagedCacheVal, stagedCacheKey == s {
        stagedCacheLock.unlock()
        return hit
    }
    stagedCacheLock.unlock()
    let out = _stagedUncached(s)
    stagedCacheLock.lock()
    stagedCacheKey = s; stagedCacheVal = out
    stagedCacheLock.unlock()
    return out
}

struct ExtractedControlMarkers {
    let text: String
    let hexes: [String]?
    let end: Bool
    let console: String?
    let open: URL?
    let reset: Bool
}

private let controlStageFenceRe = try! NSRegularExpression(pattern: #"^[ \t]*(`{3,})[ \t]*stage(?![A-Za-z0-9])(.*)$"#, options: [.caseInsensitive])

/// Extracts and strips Greenlight control markers (`[hexes:]`, `[voice: off]`, `[console:]`, `[open:]`,
/// `[chat: reset]`, `[stage: full|normal]`) strictly outside fenced code and `stage` blocks.
/// Unterminated streaming markers match only on the final line, never mid-reply.
func extractControlMarkersOutsideFences(_ raw: String) -> ExtractedControlMarkers {
    guard raw.contains("[") else {
        return ExtractedControlMarkers(text: raw, hexes: nil, end: false, console: nil, open: nil, reset: false)
    }
    let lines = raw.components(separatedBy: "\n")
    var out = [String]()
    out.reserveCapacity(lines.count)
    var inFence: (ch: Character, len: Int, isStage: Bool)? = nil
    var hexes: [String]? = nil, end = false, console: String? = nil, link: URL? = nil, reset = false
    var strippedHexes = false, strippedVoice = false, strippedConsole = false, strippedReset = false, strippedStageMode = false

    func stripMarkers(in line: String, isLast: Bool) -> String {
        guard line.contains("[") else { return line }
        var cur = line
        let hexPat = isLast ? #"\[hexe?s?:([^\]\n]*)(\]|$)"# : #"\[hexe?s?:([^\]\n]*)\]"#
        if !strippedHexes, let r = cur.range(of: hexPat, options: [.regularExpression, .caseInsensitive]) {
            let inner = cur[r].dropFirst().drop { $0 != ":" }.dropFirst().replacingOccurrences(of: "]", with: "")
            hexes = inner.split(separator: ",").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty && $0.lowercased() != "none" }
            cur.removeSubrange(r); strippedHexes = true
        }
        if !strippedVoice, let r = cur.range(of: #"\[voice: ?off\]"#, options: [.regularExpression, .caseInsensitive]) {
            end = true; cur.removeSubrange(r); strippedVoice = true
        }
        let consolePat = isLast ? #"\[console:([^\]\n]*)(\]|$)"# : #"\[console:([^\]\n]*)\]"#
        if !strippedConsole, let r = cur.range(of: consolePat, options: [.regularExpression, .caseInsensitive]) {
            console = cur[r].dropFirst(9).replacingOccurrences(of: "]", with: "").trimmingCharacters(in: .whitespaces)
            cur.removeSubrange(r); strippedConsole = true
        }
        let openPat = isLast
            ? #"\[open:(?:[^\[\]\n]|\[[^\]\n]*+(?:\]|$))*+(?:\]|$)"#
            : #"\[open:(?:[^\[\]\n]|\[[^\]\n]*+\])*+\]"#
        while let r = cur.range(of: openPat, options: [.regularExpression, .caseInsensitive]) {
            let closed = cur[r].range(of: #"^\[open:(?:[^\[\]\n]|\[[^\]\n]*+\])*+\]$"#, options: [.regularExpression, .caseInsensitive]) != nil
            if link == nil, closed { link = forgeURL(String(cur[r].dropFirst(6).dropLast())) }
            cur.removeSubrange(r)
        }
        if !strippedReset, let r = cur.range(of: #"\[chat: ?reset\]"#, options: [.regularExpression, .caseInsensitive]) {
            reset = true; cur.removeSubrange(r); strippedReset = true
        }
        if !strippedStageMode, let r = cur.range(of: #"\[stage: ?(full|normal)\]"#, options: [.regularExpression, .caseInsensitive]) {
            cur.removeSubrange(r); strippedStageMode = true
        }
        return cur
    }

    func isTrailingMarkerTail(_ rest: String, isLast: Bool) -> Bool {
        var s = rest
        let hexPat = isLast ? #"\[hexe?s?:([^\]\n]*)(\]|$)"# : #"\[hexe?s?:([^\]\n]*)\]"#
        let consolePat = isLast ? #"\[console:([^\]\n]*)(\]|$)"# : #"\[console:([^\]\n]*)\]"#
        let openPat = isLast
            ? #"\[open:(?:[^\[\]\n]|\[[^\]\n]*+(?:\]|$))*+(?:\]|$)"#
            : #"\[open:(?:[^\[\]\n]|\[[^\]\n]*+\])*+\]"#
        for pat in [hexPat, #"\[voice: ?off\]"#, consolePat, openPat, #"\[chat: ?reset\]"#, #"\[stage: ?(full|normal)\]"#] {
            while let r = s.range(of: pat, options: [.regularExpression, .caseInsensitive]) { s.removeSubrange(r) }
        }
        return s.trimmingCharacters(in: .whitespaces).isEmpty
    }

    for (i, line) in lines.enumerated() {
        let isLast = i == lines.count - 1
        let t = line.trimmingCharacters(in: .whitespaces)
        if let f = inFence {
            let closeTok = String(repeating: f.ch, count: f.len)
            if t.count >= f.len && t.allSatisfy({ $0 == f.ch }) {
                out.append(line)
                inFence = nil
            } else if f.isStage, let closeRange = line.range(of: closeTok, options: .backwards),
                      isTrailingMarkerTail(String(line[closeRange.upperBound...]), isLast: isLast) {
                let prefix = String(line[..<closeRange.upperBound])
                let rest = String(line[closeRange.upperBound...])
                out.append(prefix + stripMarkers(in: rest, isLast: isLast))
                inFence = nil
            } else {
                out.append(line)
            }
            continue
        }
        let nsLine = line as NSString
        if let m = controlStageFenceRe.firstMatch(in: line, range: NSRange(location: 0, length: nsLine.length)) {
            let fenceLen = m.range(at: 1).length
            let closeTok = String(repeating: "`", count: fenceLen)
            let tailStart = m.range(at: 2).location
            let tail = nsLine.substring(with: m.range(at: 2))
            if let closeRange = tail.range(of: closeTok, options: .backwards),
               isTrailingMarkerTail(String(tail[closeRange.upperBound...]), isLast: isLast) {
                let openPrefix = nsLine.substring(to: tailStart)
                let closedPart = openPrefix + String(tail[..<closeRange.upperBound])
                let rest = String(tail[closeRange.upperBound...])
                out.append(closedPart + stripMarkers(in: rest, isLast: isLast))
            } else {
                out.append(line)
                inFence = ("`", fenceLen, true)
            }
            continue
        }
        if let ch = t.first, ch == "`" || ch == "~" {
            let n = t.prefix(while: { $0 == ch }).count
            if n >= 3 && !t.dropFirst(n).contains(ch) {
                inFence = (ch, n, false)
                out.append(line)
                continue
            }
        }
        out.append(stripMarkers(in: line, isLast: isLast))
    }
    return ExtractedControlMarkers(
        text: out.joined(separator: "\n"),
        hexes: hexes,
        end: end,
        console: console,
        open: link,
        reset: reset
    )
}

private func _stagedUncached(_ s: String) -> Staged {
    if !s.contains("[") && !s.contains("`") {
        return Staged(text: s.trimmingCharacters(in: .whitespacesAndNewlines), stage: nil, end: false, hexes: nil, reset: false,
                      console: nil, open: nil, screen: nil, stageOpen: nil)
    }
    let extracted = extractControlMarkersOutsideFences(stripTaskMarkers(s))
    var text = extracted.text, stage: String?
    let end = extracted.end, hexes = extracted.hexes, console = extracted.console, link = extracted.open, reset = extracted.reset
    var stageOpen: String?
    while let open = text.range(of: #"```[ \t]*stage(?![A-Za-z0-9])"#, options: [.regularExpression, .caseInsensitive]) {  // every one, ```Stage too: never for the transcript
        guard let close = text[open.upperBound...].range(of: "```") else {
            if stage == nil { stageOpen = String(text[open.upperBound...]).trimmingCharacters(in: .whitespacesAndNewlines) }
            text = String(text[..<open.lowerBound]); break
        }
        if stage == nil { stage = String(text[open.upperBound..<close.lowerBound]).trimmingCharacters(in: .whitespacesAndNewlines) }  // the first is drawn
        text.removeSubrange(open.lowerBound..<close.upperBound)
    }
    text = hideQuestionMarks(text)  // once the stage blocks are out, as in chat.py asked_question
    var screen: String?
    if let r = screenMark(text) {  // the gist is spoken; what follows is only shown
        screen = String(text[r.upperBound...]).trimmingCharacters(in: .whitespacesAndNewlines)
        text = String(text[..<r.lowerBound])
    }
    if let s = screen { screen = takeCount(s, words: true).text }  // under [screen] it's only shown, so it's prose there: never the spoken count
    let counted = takeCount(text), count = counted.said.flatMap { dotCount($0) == nil ? nil : $0 }
    text = counted.text
    let rest = text.trimmingCharacters(in: .whitespacesAndNewlines)
    if count == nil, let said = counted.said, stage == nil, splitOptions(rest).0.isEmpty { text = said + "\n" + rest }  // no number to draw (1,204 tests), and all it said: as text
    return Staged(text: text.trimmingCharacters(in: .whitespacesAndNewlines), stage: stage, end: end, hexes: hexes, reset: reset,
                  console: console?.isEmpty == false ? console : nil, open: link, screen: screen?.isEmpty == false ? screen : nil,
                  stageOpen: stageOpen?.isEmpty == false ? stageOpen : nil, count: count)
}

/// Chief's [console: @center]: back up to the Center view. No session, path or workspace name starts with @.
let centerMark = "@center"

/// The forges Greenlight tracks (greenlight.py's forge_project): the only hosts Chief's [open: …] may send the browser to.
let forgeHosts: Set<String> = ["github.com", "gitlab.com"]
/// Chief's [open: URL] (or [open: [!3](URL)]) as a URL the browser may open: http(s) on a forge host (or its www.), no user:password@, no odd port; else nil.
func forgeURL(_ s: String) -> URL? {
    var t = s.trimmingCharacters(in: .whitespaces)
    t = t.replacingOccurrences(of: #"^\[[^\]]*\]\(([^)]*)\)$"#, with: "$1", options: .regularExpression)  // [!3](url): Chief's Markdown link
    t = t.trimmingCharacters(in: CharacterSet(charactersIn: "<>`\"' "))
    guard let c = URLComponents(string: t), let scheme = c.scheme?.lowercased(), ["http", "https"].contains(scheme),
          var host = c.host?.lowercased(), c.user == nil, c.password == nil, c.port == nil else { return nil }
    if host.hasPrefix("www.") { host.removeFirst(4) }
    return forgeHosts.contains(host) ? c.url : nil
}

/// The first `[screen]` marker: at the start of a line (the detail may follow on it) or at the end of one (the gist before it),
/// bold or a colon around it allowed (backticks only when alone on its line), and outside a code fence, so prose quoting it isn't split.
func screenMark(_ s: String) -> Range<String.Index>? {
    var from = s.startIndex
    let mark = #"[*_]*\[screen\][*_]*:?[*_]*"#
    while let r = s.range(of: #"(?m)^[ \t]*"# + mark + #"[ \t]*|[ \t]+"# + mark + #"[ \t]*$|^[ \t]*`\[screen\]:?`:?[ \t]*$"#, options: [.regularExpression, .caseInsensitive], range: from..<s.endIndex) {
        if s[..<r.lowerBound].components(separatedBy: "```").count % 2 == 1 { return r }  // an even number of fences before it: outside
        from = r.upperBound
    }
    return nil
}

private let hashPat = #"(?<![\w#.\-/])(?!\d+e\d+(?![\w\-]))(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}(?![\w\-/]|\.\w|\.\.)"#
private let forEarParenRe = try! NSRegularExpression(pattern: #"[ \t]*\([ \t]*"# + hashPat + #"[ \t]*\)"#)
private let forEarAfterCommitRe = try! NSRegularExpression(pattern: #"\b((?i:commits?))[ \t]+"# + hashPat)
private let forEarBeforeCommitRe = try! NSRegularExpression(pattern: hashPat + #"[ \t]+(?=(?i:commits?)\b)"#)
private let forEarBareHashRe = try! NSRegularExpression(pattern: hashPat)
private let spokenMarksRe = try! NSRegularExpression(pattern: #"^[ \t]*(?:(?:[^\sA-Za-z0-9`]+|\d+\.)[ \t]+)*"#)
private let spokenHeadRe = try! NSRegularExpression(pattern: #"^[*_]*blocked[*_]*:[*_]*[ \t]*[*_("'\[]*(?=`(?!``))"#)
private let spokenTickRe = try! NSRegularExpression(pattern: #"(?<!`)`{1,2}(?!`)[^`]*(?:`{1,2}(?!`)[*_)"'\]]*|$)"#)
private let optionsLineRe = try! NSRegularExpression(pattern: #"(?im)^[ \t]*options:.*$"#)
private let plainFenceRe = try! NSRegularExpression(pattern: #"```[\s\S]*?```"#)
private let plainTransforms: [(NSRegularExpression, String)] = [
    (try! NSRegularExpression(pattern: #"\[([^\]]*)\]\([^)]*\)"#), "$1"),
    (try! NSRegularExpression(pattern: #"`([^`]*)`"#), "$1"),
    (try! NSRegularExpression(pattern: #"https?://\S+"#), ""),
    (try! NSRegularExpression(pattern: #"(?m)^[ \t]*(#+|>|[-*+]|(?:\d+\.))[ \t]+"#), ""),
    (try! NSRegularExpression(pattern: #"\*+|~~"#), ""),
]

private func subAll(_ re: NSRegularExpression, _ s: String, _ tmpl: String) -> String {
    re.stringByReplacingMatches(in: s, range: NSRange(s.startIndex..., in: s), withTemplate: tmpl)
}

/// A spoken sentence made easy to listen to: a commit hash isn't read out character by character (the screen keeps it).
/// A hash is a whole word of 7 to 40 lowercase hex with a digit and a letter, not a number like 1e10000. In brackets it goes;
/// after "commit" the word stays; anywhere else it's said as "a commit", so the sentence still reads.
func forEar(_ s: String) -> String {
    var t = subAll(forEarParenRe, s, "")
    t = subAll(forEarAfterCommitRe, t, "$1")
    t = subAll(forEarBeforeCommitRe, t, "")
    t = subAll(forEarBareHashRe, t, "a commit")
    return t.trimmingCharacters(in: .whitespaces)
}

/// The gist as it streams, without an Options line (its buttons, never said). Removing it whole keeps `said` valid: the line
/// is always removed, from its first characters on. A "blocked: `call`" line the base prompt asks for (when the model put it in
/// the gist despite the voice note) is said as a pointer with its reason, every code span on it dropped: matched once its
/// backtick streams in, before which "blocked:" is no whole sentence, so `said` stays valid. A ``` fence after it is left to
/// plain(), which drops the fenced call whole.
/// ponytail: a line-start lowercase `blocked:` with a backticked call only; an unquoted, mid-sentence or capitalised call, an
/// inline span broken across lines, or a backtick inside a ``double`` span, is still spoken. The prompts are the defence, this is the net.
func spokenSoFar(_ gist: String) -> String {
    let lines = gist.split(separator: "\n", omittingEmptySubsequences: false).map { line -> String in
        let s = String(line)
        let full = NSRange(s.startIndex..., in: s)
        let mEnd: String.Index
        if let m = spokenMarksRe.firstMatch(in: s, range: full), let r = Range(m.range, in: s) { mEnd = r.upperBound }
        else { mEnd = s.startIndex }
        let rem = NSRange(mEnd..<s.endIndex, in: s)
        guard let h = spokenHeadRe.firstMatch(in: s, range: rem), let hr = Range(h.range, in: s) else { return s }
        let rest = subAll(spokenTickRe, String(s[hr.upperBound...]), "")
        return s[..<mEnd] + "That call is blocked and on your screen" + rest
    }
    return shownSoFar(lines.joined(separator: "\n"))
}
/// The gist as the stage shows it while it streams: spokenSoFar without the blocked-call pointer, so the call stays on screen.
func shownSoFar(_ gist: String) -> String {
    subAll(optionsLineRe, plain(gist), "")
}

/// Markdown off, for speaking: code blocks and bare URLs out, links to their text, emphasis/heading/quote/bullet marks gone.
/// The reply without a leading emoji-only line: Chief used to open with a three-emoji mood line, and older transcripts
/// (and a resumed session imitating them) still carry one. A reply that just starts with an emoji keeps it.
func unmood(_ s: String) -> String {
    let (first, rest) = s.firstIndex(of: "\n").map { (s[..<$0], String(s[s.index(after: $0)...])) } ?? (s[...], "")
    let m = first.trimmingCharacters(in: .whitespaces)
    let emoji = !m.isEmpty && m.allSatisfy { ch in ch.isWhitespace || (ch.unicodeScalars.first.map { $0.properties.isEmojiPresentation || ($0.properties.isEmoji && ch.unicodeScalars.count > 1) } ?? false) }
    return emoji ? rest.drop { $0.isNewline }.description : s
}

func plain(_ s: String) -> String {
    var t = s.contains("```") ? subAll(plainFenceRe, s, "") : s
    if let r = t.range(of: "```") { t = String(t[..<r.lowerBound]) }
    for (re, w) in plainTransforms { t = subAll(re, t, w) }
    return t.filter { ch in  // emoji aren't spoken (Apple's voice reads their names); digits, # and * are "emoji" too, so keep those
        guard let u = ch.unicodeScalars.first, u.properties.isEmoji else { return true }
        return !(u.properties.isEmojiPresentation || ch.unicodeScalars.count > 1)
    }
}

/// The complete sentences in s past `from` (a character offset): ended by . ! ? and a space, or by a line break.
func sentences(_ s: String, from: Int) -> (said: [String], to: Int) {
    let cs = Array(s)
    var out = [String](), start = min(max(from, 0), cs.count), i = start
    while i < cs.count {
        if cs[i] == "\n" || (".!?".contains(cs[i]) && i + 1 < cs.count && cs[i + 1].isWhitespace) {
            let t = String(cs[start...i]).trimmingCharacters(in: .whitespacesAndNewlines)
            if !t.isEmpty { out.append(t) }
            start = i + 1
        }
        i += 1
    }
    return (out, start)
}

/// What voice mode shows and says while Chief works, one per turn (it used to always be "One minute").
let waitWords = """
Pondering Mulling Musing Ruminating Cogitating Deliberating Contemplating Considering Reflecting Brooding Chewing Noodling
Puzzling Figuring Reckoning Calculating Computing Crunching Tallying Weighing Sifting Sorting Combing Rummaging Digging
Excavating Unearthing Spelunking Delving Probing Scouting Exploring Surveying Investigating Sleuthing Snooping Detecting Tracking
Tracing Hunting Foraging Fishing Angling Trawling Dredging Mining Prospecting Panning Scavenging Gathering Collecting Harvesting
Gleaning Brewing Steeping Simmering Stewing Marinating Percolating Fermenting Distilling Infusing Whisking Stirring Kneading
Baking Roasting Toasting Sautéing Braising Caramelizing Seasoning Garnishing Plating Cooking Concocting Mixing Blending Churning
Folding Proofing Tinkering Fiddling Twiddling Jiggling Wiggling Wrangling Juggling Shuffling Rearranging Untangling Unraveling
Unknotting Unpacking Unscrambling Decoding Deciphering Decrypting Translating Parsing Reading Skimming Scanning Studying Cramming
Researching Reviewing Assembling Building Constructing Crafting Forging Smithing Welding Soldering Wiring Rigging Engineering
Architecting Drafting Sketching Doodling Drawing Painting Sculpting Whittling Carving Chiseling Polishing Buffing Sanding Honing
Sharpening Tuning Calibrating Adjusting Tweaking Finessing Massaging Smoothing Ironing Tidying Arranging Organizing Filing
Indexing Cataloging Labeling Stacking Packing Loading Booting Spinning Revving Warming Charging Powering Humming Buzzing Whirring
Clicking Ticking Beeping Booping Bleeping Blipping Pinging Polling Querying Fetching Retrieving Summoning Conjuring Divining
Scrying Channeling Manifesting Enchanting Spellcasting Alchemizing Transmuting Hatching Incubating Germinating Sprouting
Blossoming Cultivating Gardening Pruning Weeding Watering Composting Nesting Burrowing Tunneling Navigating Charting Mapping
Plotting Scheming Strategizing Planning Orchestrating Conducting Composing Harmonizing Improvising Riffing Jamming Drumming
Strumming Whistling Daydreaming Wondering Imagining Envisioning Visualizing Dreaming Hypothesizing Theorizing Philosophizing
Speculating Extrapolating Synthesizing Analyzing Diagnosing Triangulating Deducing Inferring Concluding Resolving Untwisting
Clarifying Condensing Summarizing Paraphrasing Editing Proofreading Revising Rewriting Wordsmithing Scribbling Jotting Noting
Annotating Highlighting Cross-referencing Double-checking Fact-checking Verifying Validating Testing Debugging Refactoring
Optimizing Compiling Linting Diffing Merging Rebasing Committing Shipping Deploying Herding Shepherding Corralling Lassoing
Wrestling Taming Coaxing Nudging Cajoling Persuading Negotiating Haggling Bartering Bargaining Galloping Trotting Moseying
Sauntering Meandering Wandering Pacing Tiptoeing Scurrying Scampering Hustling Bustling Zooming Whooshing Zipping Accelerating
Gearing Caffeinating Stretching Limbering Meditating Breathing Centering Focusing Concentrating Zeroing Homing Locking Aligning
Syncing Buffering Rendering Pixelating Vectorizing Quantizing Tokenizing Embedding Inferencing Reasoning Thinking Processing
Working Grinding Plugging Chugging Trundling Puttering Pottering Dawdling Lollygagging Dillydallying Shilly-shallying
Flibbertigibbeting Bamboozling Befuddling Discombobulating Recombobulating Kerfuffling Hullabalooing Gallivanting Frolicking
Cavorting Moonwalking Breakdancing Boogieing Shimmying Twirling Pirouetting Somersaulting Cartwheeling Snorkeling Scuba-diving
Sailing Rowing Paddling Surfing Skating Gliding Soaring Hovering Orbiting Launching Rocketing Teleporting Time-traveling Warping
Beaming Abacusing Slide-ruling Hmm-ing Umm-ing Head-scratching Chin-stroking Pipe-puffing Monocle-polishing Tea-sipping
Coffee-brewing Lightbulbing Eureka-ing Aha-ing Puzzle-solving Rubik's-cubing Sudoku-ing Crosswording Chess-playing Checkmating
Domino-toppling Jigsawing
""".split(whereSeparator: \.isWhitespace).map { String($0) + "…" }

/// What voice mode does itself instead of sending to Chief: only when that's all you said (give or take "ok", "thanks", "chief").
enum VoiceCmd: Equatable { case bye, stop, cancel, captions(Bool), reset, undo, back, forward }
func voiceCommand(_ heard: String) -> VoiceCmd? {
    let t = heard.lowercased().replacingOccurrences(of: "’", with: "'").replacingOccurrences(of: "[^a-z0-9' ]", with: "", options: .regularExpression)
        .replacingOccurrences(of: #"\b(ok|okay|alright|all right|well|so|cool|great|thanks|thank you|chief|greenlight|for now|then|now)\b"#, with: " ", options: .regularExpression)
        .split(separator: " ").joined(separator: " ")
    switch t {
    case "that's all", "thats all", "that is all", "that's it", "thats it", "i'm done", "im done", "we're done", "were done", "stop listening",
         "goodbye", "good bye", "bye", "bye bye", "see you", "see ya", "see you later", "later", "talk to you later", "talk later", "catch you later",
         "good night", "goodnight", "end voice mode", "exit voice mode", "turn off voice mode", "voice off": return .bye
    case "stop", "stop that": return .stop
    case "never mind", "nevermind", "cancel": return .cancel
    case "reset", "reset context", "reset the context", "reset the chat", "clear", "clear context", "clear the context", "clear the chat",
         "start over", "start fresh", "fresh start", "new chat", "new conversation", "forget everything", "wipe it": return .reset
    case "undo", "undo that", "undo it", "take that back", "put it back", "put them back": return .undo
    case "captions on", "turn on captions", "show captions": return .captions(true)
    case "captions off", "turn off captions", "hide captions": return .captions(false)
    case "go back", "back", "previous card", "the previous card", "last card", "the last card", "show the last card", "show me the last card",
         "go back a card", "back one": return .back  // the stage's card history (#208)
    case "go forward", "forward", "next card", "the next card", "go to the latest", "latest card", "the latest card": return .forward
    default: return nil
    }
}
func voiceStopsPending(_ cmd: VoiceCmd, chiefRunning: Bool, pending: Bool) -> Bool {
    pending && (cmd == .cancel || !chiefRunning)
}

/// While Chief speaks: you cutting in, not its own voice leaking back? 3+ of your latest words, mostly not ones it just said.
func isBargeIn(_ heard: String, _ spoken: String) -> Bool {
    let w = { (s: String) in s.lowercased().split { !$0.isLetter && $0 != "'" }.map(String.init) }
    let h = w(heard).suffix(6), said = Set(w(spoken))
    return h.count >= 3 && Double(h.filter { !said.contains($0) }.count) / Double(h.count) > 0.5
}

/// DWIM (scripts/dwim.py): a board command said, typed in the chat or typed in ⌘J's palette ("park the two auth ones", "hold #42",
/// "kick off CI fixes on the red ones") is done in well under a second, without a Chief turn. This is only the cheap gate on the
/// words: a verb dwim.py knows. dwim.py decides the rest (the route, the workspaces, the guards) and anything it won't do goes to Chief.
let dwimVerbs = try! NSRegularExpression(pattern: #"\b(?:un-?park|park|shelve|snooze|un-?shelve|unsnooze|un-?hold|hold|freeze|do ?n[o'’]?t merge|do not merge|"#
    + #"release (?:the )?hold|lift (?:the )?hold|remove (?:the )?hold|clear (?:the )?hold|ok to merge|rebase|put (?:\w+ ){0,4}aside|bring (?:\w+ ){0,4}back|"#
    + #"fix(?:es|ing)? (?:the |its |their )?(?:ci|build|builds|pipelines?|tests?|red|(?:merge )?conflicts?)|fix (?:for )?ci|ci fix(?:es)?|get (?:\w+ ){0,3}green|put .{1,80} on ice|"#
    + #"(?:address|answer|fix|resolve|handle)(?:es)? (?:the |its |their )?(?:review |open )?(?:threads|comments|feedback|review))\b"#, options: [.caseInsensitive])
func dwimCandidate(_ t: String) -> Bool {
    let s = t.trimmingCharacters(in: .whitespacesAndNewlines)
    return !s.isEmpty && s.count <= 300 && !s.contains("\n") && dwimVerbs.firstMatch(in: s, range: NSRange(s.startIndex..., in: s)) != nil
}
/// The snapshot facts dwim.py reads, trimmed: the stage card and the router want names, goals, MRs, moves and lifecycle, not pages.
func dwimPucks(_ pucks: [[String: Any]]) -> [[String: Any]] {
    pucks.map { p in
        var o = p.filter { ["name", "path", "project", "repo", "goal", "goal_live", "state", "step", "steps", "step_index", "owner", "hidden", "action", "agent", "mr", "life", "moves", "branch"].contains($0.key) }
        if let ag = p["agent"] as? [String: Any] { o["agent"] = ["state": ag["state"] ?? ""] }
        return o
    }
}
func dwimScopedPucks(_ pucks: [[String: Any]], _ scope: String?) -> [[String: Any]] {
    guard let scope else { return pucks }
    guard let o = (try? JSONSerialization.jsonObject(with: Data(scope.utf8))) as? [String: Any] else { return [] }
    let paths = o["paths"] as? [String] ?? [], repos = o["repos"] as? [String] ?? []
    return pucks.filter { p in
        (p["path"] as? String).map(paths.contains) == true ||
            (p["repo"] as? String).map { !$0.isEmpty && repos.contains($0) } == true
    }
}
/// The Undo toast: a direct board action just done (Undo puts the goals back), or an agent launch waiting out its grace (Undo cancels it).
struct DwimToast: Identifiable, Equatable {
    let id = UUID()
    var text: String
    var undo: String?  // dwim.py's undo id, once applied
    var pending = false  // a launch that hasn't started: Undo cancels it
    var applying = false  // goal edits on their way: Undo waits for their undo id
    var undoing = false, failed = false
    var runHost: String = host
    var undoable: Bool { pending || applying || undo != nil }
}
func keepingToast(_ toasts: [DwimToast], _ t: DwimToast) -> [DwimToast] {
    var out = toasts
    if let i = out.firstIndex(where: { $0.id == t.id }) { out[i] = t } else { out.append(t) }
    return out
}
func canBeginDwimUndo(_ t: DwimToast) -> Bool { !t.undoing }
struct DwimPlans {
    private var pending = [UUID: String]()
    mutating func begin(_ text: String) -> UUID { let id = UUID(); pending[id] = text; return id }
    mutating func finish(_ id: UUID) -> Bool { pending.removeValue(forKey: id) != nil }
    mutating func cancel() -> [String] { let texts = Array(pending.values); pending.removeAll(); return texts }
}
func dwimUndoReply(_ out: String, _ code: Int) -> [String: Any]? {
    guard code == 0, let r = (try? JSONSerialization.jsonObject(with: Data(out.utf8))) as? [String: Any] else { return nil }
    if r["error"] is String { return r }
    return r["ok"] as? Bool == true && r["undone"] is [String] && r["kept"] is [String] ? r : nil
}
func dwimApplyReply(_ out: String, failure: String, recovery: String?) -> [String: Any] {
    if let r = (try? JSONSerialization.jsonObject(with: Data(out.utf8))) as? [String: Any] { return r }
    return ["errors": [failure], "undo": recovery.map { $0 as Any } ?? NSNull()]
}
func dwimSkipped(_ plan: [String: Any]) -> String {
    let skipped = (plan["skipped"] as? [[String: String]] ?? []).compactMap { s -> String? in
        guard let name = s["ws"], let why = s["why"] else { return nil }
        return "\(name): \(why)"
    }
    return skipped.isEmpty ? "" : " Skipped " + skipped.joined(separator: "; ") + "."
}

/// A stage block's JSON, past the fence's own label (```stage json, ```Stage JSON, ```stage-card). nil when it isn't JSON:
/// notes that open with a link, timestamp, bullet or placeholder ("[!12](…) green", "[10:30] standup", "Plan {draft}") aren't.
func stageJSON(_ s: String) -> String? {
    let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
    let start = #"^(?:[._:-]?[A-Za-z][A-Za-z0-9_-]*)?\s*(?=\{\s*(?:\}|\z|["']|[A-Za-z_]\w*\s*:)|\[\s*(?:\z|\]\s*\z|["'\[{]|(?:-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|(?:true|false|null)\b)\s*(?:,|\]\s*\z|\z)))"#
    return t.range(of: start, options: .regularExpression).map { String(t[$0.upperBound...]) }
}

/// A stage block's HTML/SVG fragment, past an optional ```stage html/svg label. nil for plain notes ("Note:\n<foo>").
func stageHTML(_ s: String) -> String? {
    let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
    if t.hasPrefix("<") { return t }
    return t.range(of: #"^(?i)[_.:-]?(?:html|svg)\s+(?=<[A-Za-z!?])"#, options: .regularExpression).map { String(t[$0.upperBound...]) }
}

/// The trail's name for a stage call (#208): "stage.spec" → "spec".
func stageDraw(_ f: String) -> String { f.hasPrefix("stage.") ? String(f.dropFirst(6)) : "other" }
/// A card's kind for the trail: one the draw knows, else "other" (a model's made-up kind could be any word). Charts by type.
let stageSpecKinds: Set<String> = ["table", "timeline", "diff", "lifecycle", "list", "steps", "stat", "flow", "compare", "quote"]
let stageChartKinds: Set<String> = ["bar", "line", "pie"]
func stageCardKind(_ f: String, _ arg: Any?) -> String? {
    let o = arg as? [String: Any]
    switch f {
    case "stage.chart": let k = o?["chart"] as? String ?? "bar"; return stageChartKinds.contains(k) ? k : "other"
    case "stage.spec": let k = o?["kind"] as? String ?? "list"; return stageSpecKinds.contains(k) ? k : "other"  // no kind: drawn as a list
    default: return nil
    }
}
/// True when a parsed JSON stage object declares a chart (non-empty string, never null/false/empty).
func isStageChart(_ o: [String: Any]) -> Bool {
    (o["chart"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty == false
}

/// A markdown link whose target is a URL or a path, for its text: [!12](https://…). Not fns[0](x).
let mdLink = #"\[([^\]]*)\]\((?:https?://|mailto:|\.{0,2}/|#|[\w-]+(?:\.[\w-]+)+/)[^)]*\)"#
/// Markdown a stage line drops: links to their text, code ticks, and emphasis only in real pairs (**kwargs, x ** 2 stay).
let mdMarks: [(String, String)] = [(mdLink, "$1"), ("`([^`\n]*)`", "$1"),
    (#"(?<![\w*])\*\*(?=\S)([^*\n]*?\S)\*\*(?![\w*])"#, "$1"), (#"(?<![\w~])~~(?=\S)([^~\n]*?\S)~~(?![\w~])"#, "$1")]
func unmark(_ s: String) -> String { mdMarks.reduce(s) { $0.replacingOccurrences(of: $1.0, with: $1.1, options: .regularExpression) } }

/// One line of a card as the stage shows it (text only): links to their text, code and emphasis marks off, one line;
/// true/false as yes/no; a list's values joined. `unnumber` drops a leading "1." or "2)" (the steps card counts for itself).
func cardText(_ v: Any?, unnumber: Bool = false) -> String {
    var t: String
    if let n = v as? NSNumber { t = CFGetTypeID(n) == CFBooleanGetTypeID() ? (n.boolValue ? "yes" : "no") : "\(n)" }
    else if let s = v as? String { t = s } else { t = v.map { jsonLines($0).map { cardText($0) }.filter { !$0.isEmpty }.joined(separator: ", ") } ?? "" }
    t = unmark(t)
    for (p, w) in [(#"\s+"#, " ")] + (unnumber ? [(#"^\s*\d+[.)]\s+"#, "")] : []) {
        t = t.replacingOccurrences(of: p, with: w, options: .regularExpression)
    }
    return t.trimmingCharacters(in: .whitespaces)
}

/// A card item from a line or an object: label, detail and tone by their usual names, any other values kept in the detail.
func cardItem(_ v: Any, unnumber: Bool) -> [String: String]? {
    guard let d = v as? [String: Any] else { let l = cardText(v, unnumber: unnumber); return l.isEmpty ? nil : ["label": l, "detail": "", "tone": ""] }
    let named = ["label", "title", "name", "mr", "ref", "id", "ws", "workspace", "path"].first { !cardText(d[$0]).isEmpty }  // else the first by key
    let said = ["detail", "value", "text"].first { !cardText(d[$0]).isEmpty }
    var rest = d.keys.filter { $0 != "tone" && $0 != named && $0 != said }.sorted().compactMap { k -> String? in
        let t = cardText(d[k])
        guard !t.isEmpty else { return nil }
        return d[k] is NSNumber ? "\(k): \(t)" : t
    }
    let strip = { (s: String) in unnumber ? s.replacingOccurrences(of: #"^\s*\d+[.)]\s+"#, with: "", options: .regularExpression).trimmingCharacters(in: .whitespaces) : s }
    var label = strip(cardText(named.flatMap { d[$0] }))
    if label.isEmpty, !rest.isEmpty { label = strip(rest.removeFirst()) }
    var detail = ([cardText(said.flatMap { d[$0] })] + rest).filter { !$0.isEmpty }.joined(separator: " · ")
    if label.isEmpty { (label, detail) = (strip(detail), "") }
    let tone = d["tone"] as? String ?? ""
    return label.isEmpty ? nil : ["label": label, "detail": detail, "tone": ["needs", "bad", "now", "ok"].contains(tone) ? tone : ""]
}

/// A native template kind (stage.html's TEMPLATES) that has the fields stage.html reads; else the block is read as a card.
func templateDraws(_ o: [String: Any]) -> Bool {
    let all = { (k: String, ok: (Any) -> Bool) in (o[k] as? [Any]).map { !$0.isEmpty && $0.allSatisfy(ok) } ?? false }
    let has = { (v: Any, k: String) in (v as? [String: Any]).map { !cardText($0[k]).isEmpty } ?? false }
    switch o["kind"] as? String {
    case "table": return all("rows") { ($0 as? [Any]).map { !$0.isEmpty } ?? false }
    case "timeline": return all("items") { has($0, "label") }
    case "lifecycle": return all("stages") { has($0, "label") }
    case "diff":
        let okF = all("files") { has($0, "path") }, okL = all("lines") { ($0 as? [String: Any])?["s"] is String }
        let emptyOrNil = { (v: Any?) in v == nil || v is NSNull || (v as? [Any])?.isEmpty == true }
        return (okF || okL) && (emptyOrNil(o["files"]) || okF) && (emptyOrNil(o["lines"]) || okL)
    default: return false
    }
}

/// A template's strings as the stage shows them: markdown marks off (unmark), all the way down, spacing kept. A diff's code
/// (its lines and file paths) stays exactly as written.
func cardClean(_ v: Any) -> Any {
    if let s = v as? String { return unmark(s) }
    if let a = v as? [Any] { return a.map(cardClean) }
    guard let d = v as? [String: Any] else { return v }
    return Dictionary(uniqueKeysWithValues: d.map { k, x in (k, d["kind"] as? String == "diff" && (k == "lines" || k == "files") ? x : cardClean(x)) })
}

/// Chief's ```stage JSON that isn't a chart: a card ({title, items, eyebrow, kind, stat}, items as lines or objects, under items,
/// steps, notes, list or lines, or just a list; plain values beside the title become lines too), drawn as stage.spec at once,
/// never shown as raw JSON. A native template with its facts goes through whole. nil when it isn't
/// one, or holds a shape a card can't show (a table without its kind, a list given as text): fallbackSpec extracts its lines.
func stageCard(_ s: String) -> [String: Any]? {
    guard let j = stageJSON(s), let any = try? JSONSerialization.jsonObject(with: Data(j.utf8)) else { return nil }
    let o = (any as? [String: Any]) ?? (any as? [Any]).map { ["items": $0] } ?? [:]
    guard !isStageChart(o) else { return nil }
    if templateDraws(o) { return cardClean(o) as? [String: Any] }
    let listKey = ["items", "steps", "notes", "list", "lines"].first { o[$0] != nil && !(o[$0] is NSNull) }
    var head: Set<String> = ["title", "heading", "kind", "eyebrow", "stat", "tone",
                             "source", "observed_at", "observedAt",
                             "partial", "truncated", "partial_note", "truncated_note", "note"]
    if listKey != nil { head.formUnion(["unit", "units", "host"]) }
    let noChart = { (k: String) in k == "chart" && ((o[k] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty == true
        || (o[k] as? NSNumber).map { CFGetTypeID($0) == CFBooleanGetTypeID() && !$0.boolValue } == true) }
    let rest = o.keys.filter { !head.contains($0) && $0 != listKey && !(o[$0] is NSNull) && !noChart($0) }.sorted()
    let list: [Any]? = listKey.map { o[$0] as? [Any] } ?? []  // nil: a list given as text or an object
    guard rest.allSatisfy({ o[$0] is String || o[$0] is NSNumber }), let raw = list else { return nil }
    let numbered = !raw.isEmpty && raw.allSatisfy { ($0 as? String)?.range(of: #"^\s*\d+[.)]\s"#, options: .regularExpression) != nil }
    let given = o["kind"] as? String ?? ""
    let kind = ["list", "steps", "stat", "flow", "compare", "quote"].contains(given) ? given : (numbered || (listKey == "steps" && !raw.isEmpty)) ? "steps" : "list"
    let prose = ["sub", "subtitle", "summary", "body", "text", "detail"]  // said, not named: the value is the line
    let extra = rest.compactMap { k -> [String: String]? in
        let v = cardText(o[k])
        return v.isEmpty ? nil : prose.contains(k) ? ["label": v, "detail": "", "tone": ""] : ["label": k, "detail": v, "tone": ""]
    }
    let items = Array((raw.compactMap { cardItem($0, unnumber: kind == "steps") } + extra).prefix(8))
    let title = [o["title"], o["heading"]].map { cardText($0) }.first { !$0.isEmpty } ?? ""
    guard !(title.isEmpty && items.isEmpty) else { return nil }
    var out: [String: Any] = ["title": title, "kind": kind, "eyebrow": cardText(o["eyebrow"]), "stat": cardText(o["stat"]), "items": items]
    let src = cardText(o["source"]); if !src.isEmpty { out["source"] = src }
    let obs = cardText(o["observed_at"] ?? o["observedAt"]); if !obs.isEmpty { out["observed_at"] = obs }
    if (o["partial"] as? Bool == true) || (o["truncated"] as? Bool == true) { out["partial"] = true }
    let pnote = cardText(o["partial_note"] ?? o["truncated_note"]); if !pnote.isEmpty { out["partial_note"] = pnote }
    let note = cardText(o["note"]); if !note.isEmpty { out["note"] = note }
    if listKey != nil {
        let unit = cardText(o["unit"] ?? o["units"]); if !unit.isEmpty { out["unit"] = unit }
        let host = cardText(o["host"]); if !host.isEmpty { out["host"] = host }
    }
    return out
}

/// Stage-schema enum values (kind/tone/chart) that aren't user facts when falling back to plain lines.
func isStageMeta(_ key: String, _ v: Any) -> Bool {
    guard let s = v as? String else { return false }
    switch key {
    case "kind": return ["list", "steps", "stat", "flow", "compare", "quote", "table", "timeline", "diff", "lifecycle"].contains(s)
    case "tone": return ["needs", "bad", "now", "ok"].contains(s)
    case "chart": return ["bar", "line", "pie"].contains(s)
    default: return false
    }
}

/// Every string and number in a JSON value, in order (an object's title/heading first): what a block the stage can't draw still says.
func jsonLines(_ v: Any) -> [String] {
    if let s = v as? String { return [s] }
    if let n = v as? NSNumber { return [cardText(n)] }
    if let a = v as? [Any] { return a.flatMap(jsonLines) }
    if let d = v as? [String: Any] {
        let rank = { (k: String) in k == "title" ? 0 : k == "heading" ? 1 : 2 }
        return d.keys.sorted { (rank($0), $0) < (rank($1), $1) }.flatMap { isStageMeta($0, d[$0]!) ? [] : jsonLines(d[$0]!) }
    }
    return []
}

/// Single-pass unescape for a broken JSON string token: keeps \\n literal as \n, turns \n/\t/\r into spaces, decodes \uXXXX.
func unescapeJSON(_ s: String) -> String {
    var out = "", i = s.startIndex
    let hex4 = { (from: String.Index) -> (UInt32, String.Index)? in
        guard let end = s.index(from, offsetBy: 4, limitedBy: s.endIndex), let v = UInt32(s[from..<end], radix: 16) else { return nil }
        return (v, end)
    }
    while i < s.endIndex {
        let ch = s[i], next = s.index(after: i)
        guard ch == "\\", next < s.endIndex else { out.append(ch); i = next; continue }
        let esc = s[next], after = s.index(after: next)
        switch esc {
        case "\"", "'", "\\", "/": out.append(esc); i = after
        case "n", "t", "r", "b", "f": out.append(" "); i = after
        case "u":
            if let (u1, e1) = hex4(after) {
                if (0xD800...0xDBFF).contains(u1), e1 < s.endIndex, s[e1...].hasPrefix("\\u"),
                   let (u2, e2) = hex4(s.index(e1, offsetBy: 2)), (0xDC00...0xDFFF).contains(u2),
                   let sc = UnicodeScalar(0x10000 + ((u1 - 0xD800) << 10) + (u2 - 0xDC00)) {
                    out.append(Character(sc)); i = e2; continue
                }
                if let sc = UnicodeScalar(u1) { out.append(Character(sc)); i = e1; continue }
            }
            out.append("\\u"); i = after
        default: out.append("\\"); out.append(esc); i = after
        }
    }
    return out
}

/// Fallback stage card spec: the first sentence as the title, the rest as a list.
/// JSON (a ```stage block `stageCard` couldn't match) is read as a card, else its values as lines, its quoted values when it doesn't
/// parse: never the raw JSON.
func fallbackSpec(_ text: String) -> [String: Any] {
    if let c = stageCard(text) { return c }
    let ss: [String]
    if let j = stageJSON(text) {
        let quoted = { () -> [String] in  // malformed: quoted values left to right, title/heading first, metadata enum values out
            let re = try! NSRegularExpression(pattern: #"(["'])((?:(?!\1)[^\\]|\\.)*)\1(\s*:)?|([A-Za-z_]\w*)\s*:"#)
            var titled: String?, vals = [String](), key: (name: String, end: String.Index)?
            for m in re.matches(in: j, range: NSRange(j.startIndex..., in: j)) {
                guard let full = Range(m.range, in: j) else { continue }
                if m.range(at: 3).location != NSNotFound, let r = Range(m.range(at: 2), in: j) { key = (unescapeJSON(String(j[r])), full.upperBound); continue }
                if m.range(at: 4).location != NSNotFound, let r = Range(m.range(at: 4), in: j) { key = (String(j[r]), full.upperBound); continue }
                guard let r = Range(m.range(at: 2), in: j) else { continue }
                let val = unescapeJSON(String(j[r]))
                let direct = key.flatMap { j[$0.end..<full.lowerBound].allSatisfy(\.isWhitespace) ? $0.name : nil }
                key = nil
                if let direct, isStageMeta(direct, val) { continue }
                if titled == nil, let direct, direct == "title" || direct == "heading", !cardText(val).isEmpty { titled = val } else { vals.append(val) }
            }
            return (titled.map { [$0] } ?? []) + vals
        }
        ss = ((try? JSONSerialization.jsonObject(with: Data(j.utf8))).map(jsonLines) ?? quoted()).map { cardText($0) }.filter { !$0.isEmpty }
    } else { ss = sentences(plain(text) + "\n", from: 0).said }  // JSON with nothing to say draws blank, never its source
    return ["title": ss.first ?? "", "kind": "list", "eyebrow": "", "stat": "", "items": ss.dropFirst().prefix(6).map { ["label": $0, "detail": ""] }]
}

// MARK: voice mode's status line (#176): what Chief is doing, on the stage's strip, while it says nothing. Never spoken.

/// Seconds of a running turn with nothing said before the strip gets a fresh line (and again after each line).
let statusQuiet = 20.0
/// Words a status line keeps at most: it's a glance, not a report.
let statusWords = 12

/// What Chief has been doing, newest last, for the status line's model: its last few steps' titles (never their details: a shell
/// step's is the whole command line, with whatever tokens, hosts or paths it holds) and whether each is still going, its plan, and
/// a thinking phrase. Not the connecting status either (a host name). Empty when there's nothing to go on.
func statusActivity(_ r: Run) -> String {
    var out = r.steps.suffix(6).map { s in "- \(s.ok == nil ? "running" : s.ok == true ? "done" : "failed") · \(String(s.title.prefix(120)))" }
    if let p = r.plan, p.total > 0 { out.append("Plan: \(p.done) of \(p.total) done" + (p.title.isEmpty ? "" : ", now: \(p.title)")) }
    let now = r.status.trimmingCharacters(in: .whitespacesAndNewlines)
    if r.thinking, !now.isEmpty { out.append("Status: \(String(now.prefix(120)))") }
    return out.joined(separator: "\n")
}

/// A status line fit for the strip: one sentence, at most `statusWords` words, markdown and line breaks off, a full stop at the end.
/// nil when it's empty or says what a line this turn already said (case, spacing and the final mark aside): the strip keeps that one.
func statusLine(_ raw: String, shown: [String]) -> String? {
    var t = plain(raw).replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression).trimmingCharacters(in: .whitespaces)
    if let end = t.range(of: #"[.!?](\s|$)"#, options: .regularExpression) { t = String(t[..<end.lowerBound]) }  // the first sentence
    let words = t.split(separator: " ")
    t = words.prefix(statusWords).joined(separator: " ").trimmingCharacters(in: CharacterSet(charactersIn: " ,;:-–—…."))
    guard t.rangeOfCharacter(from: .alphanumerics) != nil else { return nil }
    t += words.count > statusWords ? "…" : "."
    let key = { (s: String) in s.lowercased().filter { $0.isLetter || $0.isNumber } }
    return shown.contains { key($0) == key(t) } ? nil : t
}

/// The reply's [screen] detail is on its way: the block streaming now has one and no step has started since its text (else it was
/// commentary before more work, and the quiet that follows still gets lines).
/// How often a streaming [screen] text is sent to the stage at most (#208): the page isn't called per token.
let streamEvery = 0.05
/// The [screen] text as far as it can be shown while it streams: its Options line (the buttons, never on the stage) and a last
/// line that may yet become one ("Opt…") held back, as is a fence that may yet open a ```stage block (never on the page as code);
/// the page holds back half-written markdown itself.
func streamable(_ md: String) -> String {
    var lines = md.components(separatedBy: "\n")
    let raw = lines.last?.trimmingCharacters(in: .whitespaces).lowercased() ?? "", l = raw.trimmingCharacters(in: CharacterSet(charactersIn: "`"))
    if (!l.isEmpty && (l.hasPrefix("options:") || "options:".hasPrefix(l))) || (raw.hasPrefix("```") && "```stage".hasPrefix(raw)) { lines.removeLast() }  // or a fence that may open a ```stage block
    return lines.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
}
func screenStreaming(_ r: Run) -> Bool {
    staged(r.live).screen != nil && !(r.steps.last.map { $0.start > r.textAt } ?? false)
}

/// The strip's line when the model can't write one (no available model or an error): the newest step still going ("Ran gh pr list" as "Running
/// gh pr list"), else the newest one as it's titled; before any step, the turn's own status (a thinking phrase).
func statusFallback(_ r: Run, shown: [String]) -> String? {
    if let s = r.steps.last(where: { $0.ok == nil }) {
        return statusLine(s.title.hasPrefix("Ran ") ? "Running " + s.title.dropFirst(4) : s.title, shown: shown)
    }
    return statusLine(r.steps.last?.title ?? r.status, shown: shown)
}

func statusReply(_ text: String) -> String? {
    let object = try? JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: String]
    return object?.count == 1 ? object?["line"] : nil
}

/// The next-step model writes the strip's line from Chief's activity: one short present-tense sentence, nothing it doesn't see, no repeat.
func statusSpec(_ heard: String, _ activity: String, shown: [String], core: Core?, done: @escaping (String?) -> Void) {
    guard let core, let app = NSApp.delegate as? App else { return done(nil) }
    let prompt = "A voice assistant is working on the user's request and hasn't spoken for a while. Write the one status line their screen "
            + "shows meanwhile: what it is doing right now, one sentence in the present tense, under \(statusWords) words, no first person, "
            + "e.g. \"Checking PR 153's CI.\" or \"Reading the auth workspace's last test run.\" Name the newest thing still running; "
            + "when it's the same work as before, say how it's going instead (\"Still waiting on the test run.\"). "
            + "Use only names, numbers and refs from the activity; never invent any. No markdown, no emoji, no commands or paths. "
            + "Reply only with a JSON object containing one string field named line.\n\n"
            + (heard.isEmpty ? "" : "The user said: \(heard)\n\n") + "Its activity, newest last:\n\(activity)"
            + (shown.isEmpty ? "" : "\n\nLines already shown (say something new):\n" + shown.map { "- " + $0 }.joined(separator: "\n"))
    app.desktopAnswer(prompt, chain: core.helperChain(.status)) { text in
        done(statusReply(text))
    }
}

/// The stage's card for one workspace: its MR, where it is and what's next, from the dashboard's snapshot.
func workspaceSpec(_ p: [String: Any]) -> [String: Any] {
    let s = { (k: String) in p[k] as? String ?? "" }, mr = p["mr"] as? [String: Any] ?? [:]
    let label = ["needs": "Needs you", "crashed": "Crashed", "raised": "Your move", "working": "Working", "queued": "Queued", "quiet": "Waiting on others", "done": "Done"]
    let items: [[String: String]] = [
        ["label": [mr["ref"] as? String, mr["title"] as? String].compactMap { $0 }.joined(separator: " "),
         "detail": [mr["draft"] as? Bool == true ? "draft" : nil, (mr["pipeline"] as? String).map { "CI \($0)" }, mr["conflicts"] as? Bool == true ? "conflicts" : nil].compactMap { $0 }.joined(separator: " · ")],
        ["label": label[s("state")] ?? s("state"), "detail": s("why")],
        ["label": "Next: " + s("step").replacingOccurrences(of: "_", with: " "), "detail": s("action")],
        ["label": "Goal", "detail": s("goal")],
    ].filter { !($0["label"]!.isEmpty || $0["label"] == "Goal" && $0["detail"]!.isEmpty) }
    return ["title": s("name"), "kind": "list", "eyebrow": (label[s("state")] ?? s("state")).lowercased(), "stat": "", "items": items]
}

/// The window you were last in, in words for Chief: a terminal's project and tab, or the dashboard's open workspace.
func focusLine(terminal id: Int?, project: String, _ o: [String: Any]) -> String {
    let s = { (k: String) in (o[k] as? String).map { String($0.prefix(200)) } ?? "" }
    if id != nil {
        let tab = s("name").isEmpty ? "" : ", on the tab for workspace \(s("name")) (\(s("path"))\(s("mr").isEmpty ? "" : ", \(s("mr"))"))"
        let at = s("session").isEmpty ? "" : ", in terminal \(s("session"))"
        return "a Basement terminal window" + (project.isEmpty ? "" : " showing \(project)") + tab + at
    }
    return s("page").isEmpty ? "the dashboard (\(s("view")))" : "the dashboard, with workspace \(s("page")) open"
}

/// The window's scope for Chief's BOARD (`chat.py send --only`), from a page's focus(): its worktrees' paths and their repos, so a
/// workspace created after the window listed them (`ade worktree create`) is on the board too. nil: the window shows every project.
func focusScope(_ o: [String: Any]) -> String? {
    guard let paths = o["paths"] as? [String] else { return nil }
    let scope: [String: [String]] = ["paths": paths, "repos": o["repos"] as? [String] ?? []]
    return (try? JSONSerialization.data(withJSONObject: scope, options: .sortedKeys)).flatMap { String(data: $0, encoding: .utf8) }
}

/// Chief's scope from the projects picked: their worktrees and repos while a window showing them is up. nil: every project (none
/// picked, or no window up: you're in the menubar alone).
func windowScope(paths: [String]?, repos: [String]?, shown: Bool) -> String? {
    guard shown, let paths else { return nil }
    return focusScope(["paths": paths, "repos": repos ?? []])
}

/// Chief's [hexes: …] names to the board's: exact, the short name (after a "/"), or an MR/PR ref; unknown ones dropped.
func resolveHexes(_ said: [String], _ pucks: [[String: Any]]) -> [String] {
    let names = pucks.compactMap { $0["name"] as? String }
    return said.compactMap { w in
        let k = w.lowercased().trimmingCharacters(in: CharacterSet(charactersIn: "`*\"' "))
        return names.first { $0.lowercased() == k } ?? names.first { $0.lowercased().split(separator: "/").last.map(String.init) == k }
            ?? pucks.first { ((($0["mr"] as? [String: Any])?["ref"] as? String)?.lowercased()) == k }?["name"] as? String
    }.reduce(into: []) { if !$0.contains($1) { $0.append($1) } }
}

/// Chief's [hexes: …] in a window (`scope`, its --only): each name or ref resolved among the window's workspaces first, so another
/// project's `!21` never lights in place of this one's; a name only another project has (the user asked past the window) still lights.
func resolveHexes(_ said: [String], _ pucks: [[String: Any]], scope: String?) -> [String] {
    let inWindow = dwimScopedPucks(pucks, scope)
    return said.flatMap { w -> [String] in
        let here = resolveHexes([w], inWindow)
        return here.isEmpty ? resolveHexes([w], pucks) : here
    }.reduce(into: []) { if !$0.contains($1) { $0.append($1) } }
}

/// The model's pick counts only when the reply points at it: its name, its MR number, or two of its title's longer words.
/// ponytail: without this the small model lights the top of the list for small talk
func grounded(_ reply: String, _ p: [String: Any]) -> Bool {
    let low = reply.lowercased(), mr = p["mr"] as? [String: Any] ?? [:]
    let name = String((p["name"] as? String ?? "").lowercased().split(separator: "/").last ?? "")
    let num = (mr["ref"] as? String).map { String($0.drop { !$0.isNumber }) } ?? ""
    let has = { (k: String) in low.range(of: "(?<![\\w])" + NSRegularExpression.escapedPattern(for: k) + "(?![\\w])", options: .regularExpression) != nil }
    let words = (mr["title"] as? String ?? "").lowercased().split { !$0.isLetter }.map(String.init).filter { $0.count >= 5 }
    return !name.isEmpty && has(name) || !num.isEmpty && has(num) || Set(words.filter(has)).count >= 2
}

/// A ```stage block as the stage draws it (#208): a chart or a catalog card natively, HTML as is, JSON that doesn't parse as what
/// can be read of it (never raw), and plain notes as markdown under the lead. `by` is who the trail says drew it.
func stageCall(_ h: String, lead: String = "") -> (f: String, arg: Any, by: String) {
    let o = stageJSON(h).flatMap { try? JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any] }  // ```stage json
    if let o, isStageChart(o) { return ("stage.chart", o, "chief") }
    if let card = stageCard(h) { return ("stage.spec", card, "chief") }
    if let html = stageHTML(h) { return ("stage.html", html, "chief") }
    if stageJSON(h) != nil { return ("stage.spec", fallbackSpec(h), "app") }
    return ("stage.text", ["lead": plain(splitOptions(lead).0), "md": h], "chief")
}
/// A reply's markdown tables, each whole (its header, rule and rows): the transcript draws them as raw pipes.
func markdownTables(_ s: String) -> [String] {
    let lines = s.components(separatedBy: "\n").map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
    let rule = #"^\|\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?$"#  // stage.html's pipeTable needs a leading | on every row, the rule included
    var out = [String](), i = 0, fenceChar: Character? = nil, fenceLen = 0
    while i < lines.count {
        let t = lines[i]
        if let f = fenceChar {
            if t.count >= fenceLen, t.allSatisfy({ $0 == f }) { fenceChar = nil; fenceLen = 0 }
            i += 1; continue
        }
        if let f = t.first, f == "`" || f == "~" {
            let n = t.prefix(while: { $0 == f }).count
            if n >= 3, !t.dropFirst(n).contains(f) { fenceChar = f; fenceLen = n; i += 1; continue }  // inline ```x``` isn't a fence
        }
        if t.hasPrefix("|"), i + 1 < lines.count, lines[i + 1].range(of: rule, options: .regularExpression) != nil {
            var j = i + 2
            while j < lines.count, lines[j].hasPrefix("|") { j += 1 }
            out.append(lines[i..<j].joined(separator: "\n")); i = j
        } else { i += 1 }
    }
    return out
}
/// Whether a finished turn may draw the chat's canvas (#208): a typed reply that finished, not a stopped one, a watch or
/// check-in turn's (the canvas is what you asked for), nor anything while voice mode has its own stage.
func drawsCanvas(_ r: Run, ok: Bool, voiceOn: Bool) -> Bool { ok && !r.stopping && !r.watch && !r.checkIn && !voiceOn }
/// What a typed reply puts on the chat's canvas (#208): its ```stage block, else its tables; nil for prose alone.
func canvasCall(_ st: Staged) -> (f: String, arg: Any)? {
    if let h = st.stage ?? st.stageOpen, !h.isEmpty { let c = stageCall(h, lead: st.text); return (c.f, c.arg) }
    let t = markdownTables(st.shown)
    return t.isEmpty ? nil : ("stage.text", ["lead": "", "md": t.joined(separator: "\n\n")])
}

/// The idle board (#208): in place of "Listening", what needs you and what's being worked on, from the snapshot, with no model
/// call. Each row an MR (or a workspace without one): its ref, what it is, how long since it moved, and one line of why.
/// Nil when nothing needs you and nothing is being worked on: then the stage just listens.
private func parseStageISO8601(_ s: String) -> Date? {
    (try? Date.ISO8601FormatStyle(includingFractionalSeconds: true).parse(s))
        ?? (try? Date.ISO8601FormatStyle(includingFractionalSeconds: false).parse(s))
}

func idleBoard(_ pucks: [[String: Any]], now: Date = Date()) -> [String: Any]? {
    func row(_ p: [String: Any]) -> [String: String] {
        let mr = p["mr"] as? [String: Any] ?? [:], life = p["life"] as? [String: Any] ?? [:]
        let up = (mr["updated_at"] as? String).flatMap(parseStageISO8601)
        let why = [life["do"], life["why"], p["why"], p["action"]].compactMap { $0 as? String }.first { !$0.isEmpty } ?? ""
        let s = Int(now.timeIntervalSince(up ?? now)), age = up == nil ? "" : s < 3600 ? "\(max(1, s / 60))m" : s < 86400 ? "\(s / 3600)h" : "\(s / 86400)d"
        return ["ref": mr["ref"] as? String ?? (p["name"] as? String).map { String($0.split(separator: "/").last ?? "") } ?? "",
                "title": unmark(mr["title"] as? String ?? p["goal"] as? String ?? ""), "age": age, "why": unmark(String(why.prefix(140)))]
    }
    let live = pucks.filter { $0["hidden"] as? Bool != true }
    let pile = { (k: String) in live.filter { (($0["life"] as? [String: Any])?["pile"] as? String) == k }.prefix(5).map(row) }
    let needs = pile("yours"), working = pile("working")
    guard !needs.isEmpty || !working.isEmpty else { return nil }
    return ["kind": "board", "title": "",
            "sections": [["label": "Needs you", "tone": "needs", "rows": needs], ["label": "Working", "tone": "now", "rows": working]].filter { !(($0["rows"] as? [Any])?.isEmpty ?? true) }]
}
/// What the stage does with a navigation (#208): the page itself loads; a click you made in the stage's own frame on a web link
/// opens it in the browser; a click on an option button (greenlight-option:N, the index only) sends that option; anything
/// else, a click inside Chief's sandboxed page included, is cancelled and does nothing.
/// Feature #14: a workspace link (greenlight-ws:N) opens that workspace in Center, greenlight-basement:N in the Basement, and
/// greenlight-attach:N puts it in Chief's context dock. N is only an index into the list the app sent the page (`StageTargets`),
/// so a link never carries a name, a path or a command; the index is checked again against that list when it's used.
enum StageWsAction: String, CaseIterable { case open = "greenlight-ws", basement = "greenlight-basement", attach = "greenlight-attach" }
enum StageNavDecision: Equatable { case allow, cancel, open(URL), option(Int), ws(StageWsAction, Int) }
let stageOptionScheme = "greenlight-option"
/// The most workspaces the stage links to; the page drops any index at or past it too.
let stageTargetCap = 256
/// `scheme:N` with N one to three plain digits under `cap`, else nil: no sign, no space, no `//`, no query.
func stageIndex(_ u: URL, _ scheme: String, cap: Int) -> Int? {
    guard u.scheme == scheme else { return nil }
    let rest = u.absoluteString.dropFirst(scheme.count + 1)
    guard (1...3).contains(rest.count), rest.allSatisfy({ $0.isASCII && $0.isNumber }), let i = Int(rest), i < cap else { return nil }
    return i
}
func stageNavDecision(_ u: URL?, stagePath: String?, clicked: Bool, mainFrame: Bool) -> StageNavDecision {
    guard let u else { return .cancel }
    if u.scheme == "about" || (u.scheme == "file" && u.path == stagePath) { return .allow }
    guard clicked, mainFrame else { return .cancel }
    if ["http", "https"].contains(u.scheme?.lowercased() ?? ""), u.host?.isEmpty == false { return .open(u) }
    if let i = stageIndex(u, stageOptionScheme, cap: 6) { return .option(i) }
    for a in StageWsAction.allCases { if let i = stageIndex(u, a.rawValue, cap: stageTargetCap) { return .ws(a, i) } }
    return .cancel
}
/// The workspaces the stage may link to (#14), held by the app. `entries` only grows while a page lives (a new workspace takes the
/// next index, one that's gone keeps its own), so a link on a card drawn earlier still goes where it said. `keys` is what the
/// page gets: each workspace's full name, its short name and its MR ref (and host-qualified variants when a host is known), when
/// only one workspace answers to that key.
struct StageTargets: Equatable {
    struct Entry: Equatable {
        let name: String
        let host: String?
    }
    private(set) var entries = [Entry]()
    var names: [String] { entries.map(\.name) }
    func name(_ i: Int) -> String? { entries.indices.contains(i) ? entries[i].name : nil }
    func target(_ i: Int) -> Entry? { entries.indices.contains(i) ? entries[i] : nil }
    /// Matches `puckMatchesHost`: only `_runHost` identifies a puck's host.
    private static func puckHost(_ p: [String: Any]) -> String? {
        guard let raw = p["_runHost"] as? String else { return nil }
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : hostNorm(trimmed)
    }
    /// The snapshot's workspaces added (in its order, up to the cap) and the page's map for them.
    mutating func update(_ pucks: [[String: Any]]) -> [String: Int] {
        for p in pucks {
            guard let n = p["name"] as? String, !n.isEmpty else { continue }
            let e = Entry(name: n, host: Self.puckHost(p))
            if !entries.contains(e), entries.count < stageTargetCap { entries.append(e) }
        }
        var keys = [String: Int](), torn = Set<String>()
        func addKey(_ k: String, _ i: Int) { guard !k.isEmpty else { return }; if let was = keys[k], was != i { torn.insert(k) } else { keys[k] = i } }
        func addBare(_ k: String, _ i: Int) { guard !k.contains("\u{001F}") else { return }; addKey(k, i) }
        func markAmbiguous(_ k: String) { guard !k.isEmpty else { return }; torn.insert(k) }
        for p in pucks {
            guard let n = p["name"] as? String, !n.isEmpty else { continue }
            let h = Self.puckHost(p)
            let short = n.split(separator: "/").last.map(String.init)
            let ref = (p["mr"] as? [String: Any])?["ref"] as? String
            let hp = h.flatMap { !$0.isEmpty && !$0.contains("\u{001F}") ? $0.lowercased() + "\u{001F}" : nil }
            guard let i = entries.firstIndex(of: Entry(name: n, host: h)) else {
                // Past the cap: still poison bare and host-qualified aliases so an unindexed duplicate never routes to the wrong workspace.
                if !n.contains("\u{001F}") { markAmbiguous(n) }
                if let short, short != n, !short.contains("\u{001F}") { markAmbiguous(short) }
                if let ref, !ref.contains("\u{001F}") { markAmbiguous(ref) }
                if let hp {
                    if !n.contains("\u{001F}") { markAmbiguous(hp + n) }
                    if let short, short != n, !short.contains("\u{001F}") { markAmbiguous(hp + short) }
                    if let ref, !ref.contains("\u{001F}") { markAmbiguous(hp + ref) }
                }
                continue
            }
            addBare(n, i)
            if let short, short != n { addBare(short, i) }
            if let ref { addBare(ref, i) }
            if let hp {
                if !n.contains("\u{001F}") { addKey(hp + n, i) }
                if let short, short != n, !short.contains("\u{001F}") { addKey(hp + short, i) }
                if let ref, !ref.contains("\u{001F}") { addKey(hp + ref, i) }
            }
        }
        torn.forEach { keys[$0] = nil }  // two workspaces answer to it: no link, not a guess
        return keys
    }
}
/// A card as Markdown, for the canvas's Copy Markdown (#14): Chief's screen text as written, a table as a pipe table, the
/// other templates as lists. Text only, as the page draws it.
func stageMarkdown(_ f: String, _ arg: Any) -> String {
    let o = arg as? [String: Any] ?? [:], s = { (k: String) in (o[k] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines) }
    let cell = { (v: Any) in "\(v)".replacingOccurrences(of: "|", with: "\\|").replacingOccurrences(of: "\r\n", with: " ").replacingOccurrences(of: "\n", with: " ") }
    switch f {
    case "stage.text": return [s("lead"), s("md")].filter { !$0.isEmpty }.joined(separator: "\n\n")
    case "stage.html": return (arg as? String) ?? ""
    case "stage.spec", "stage.chart": break
    default: return ""
    }
    var out = [String]()
    let eye = !s("eyebrow").isEmpty ? s("eyebrow") : s("sub")
    if !eye.isEmpty { out.append("_\(eye)_") }
    if !s("title").isEmpty { out.append("## \(s("title"))") }
    if !s("stat").isEmpty { out.append("**\(s("stat"))**") }
    if let cols = o["columns"] as? [Any], !cols.isEmpty, let rows = o["rows"] as? [[Any]] {
        out.append((["| " + cols.map(cell).joined(separator: " | ") + " |", "|" + cols.map { _ in "---|" }.joined()]
                    + rows.map { r in "| " + (0..<cols.count).map { $0 < r.count ? cell(r[$0]) : "" }.joined(separator: " | ") + " |" }).joined(separator: "\n"))
    }
    let line = { (d: [String: Any], k: String, rest: [String]) -> String in
        "- **\(d[k] as? String ?? "")**" + rest.compactMap { (d[$0] as? String).flatMap { $0.isEmpty ? nil : " · " + $0 } }.joined() }
    for (key, k, rest) in [("items", "label", ["detail"]), ("stages", "label", ["state", "detail"]), ("files", "path", [])] {
        guard let xs = o[key] as? [[String: Any]], !xs.isEmpty else { continue }
        out.append(xs.map { key == "files" ? "- `\($0["path"] as? String ?? "")` +\($0["add"] ?? 0) −\($0["del"] ?? 0)" : line($0, k, rest) }.joined(separator: "\n"))
    }
    for sec in o["sections"] as? [[String: Any]] ?? [] {
        out.append("### \(sec["label"] as? String ?? "")\n" + (sec["rows"] as? [[String: Any]] ?? []).map { line($0, "ref", ["title", "age", "why"]) }.joined(separator: "\n"))
    }
    if let labels = o["labels"] as? [Any], let series = o["series"] as? [[String: Any]] {
        let fmtV = { (v: Any) -> String in v is NSNull ? "Unknown" : "\(v)" }
        out.append(series.map { sr in "- **\(sr["name"] as? String ?? "")**: " + zip(labels, sr["values"] as? [Any] ?? []).map { "\($0) \(fmtV($1))" }.joined(separator: ", ") }.joined(separator: "\n"))
    }
    if !s("note").isEmpty { out.append("_\(s("note"))_") }
    return out.joined(separator: "\n\n")
}
/// Each MR the snapshot knows, by its ref (!12, #34), as the stage's status chip (#208): a tone the page has a glyph for and a
/// short label. The tone reads as dwim.py's tables do: failed CI, conflicts or a crash are bad, CI on its way is now, merged or
/// approved with CI passing is ok. Facts only, from the snapshot: no model call.
func refStatus(_ pucks: [[String: Any]]) -> [String: [String: String]] {
    var out = [String: [String: String]](), torn = Set<String>(), quiet = Set<String>()
    for p in pucks {
        guard let mr = p["mr"] as? [String: Any], let ref = mr["ref"] as? String, !ref.isEmpty else { continue }
        let ci = mr["pipeline"] as? String ?? "", state = mr["state"] as? String ?? ""
        let got = mr["approvals"] as? Int ?? 0, need = mr["approvals_required"] as? Int ?? 0
        let chip: (String, String)
        if state == "merged" { chip = ("ok", "Merged") }
        else if state == "closed" { chip = ("", "Closed") }
        else if ci == "failed" || p["state"] as? String == "crashed" { chip = ("bad", ci == "failed" ? "CI failed" : "Crashed") }
        else if mr["conflicts"] as? Bool == true { chip = ("bad", "Conflicts") }
        else if ["running", "pending", "created", "preparing", "waiting_for_resource", "scheduled"].contains(ci) { chip = ("now", "CI running") }
        else if ci == "success" && need > 0 && got >= need { chip = ("ok", "Approved") }
        else if ci == "success" { chip = ("ok", need > 0 ? "CI passed, \(got) of \(need) approvals" : "CI passed") }
        else if ["canceled", "cancelled", "skipped", "manual"].contains(ci) { chip = ("", "CI " + (ci == "cancelled" ? "canceled" : ci)) }
        else if mr["draft"] as? Bool == true { chip = ("", "Draft") }
        else { quiet.insert(ref); continue }  // no pipeline yet: nothing to say (and no guess from another project's !12)
        let v = ["tone": chip.0, "label": chip.1]
        if let was = out[ref], was != v { torn.insert(ref) }  // !12 in two projects, saying different things: no chip, not a guess
        out[ref] = v
    }
    torn.union(quiet).forEach { out[$0] = nil }
    return out
}
/// What changed between two maps of chips: the new or different ones, and a removed ref as NSNull (its chip goes).
func refPatch(_ old: [String: [String: String]], _ new: [String: [String: String]]) -> [String: Any] {
    var out = [String: Any]()
    for (k, v) in new where old[k] != v { out[k] = v }
    for k in old.keys where new[k] == nil { out[k] = NSNull() }
    return out
}

/// Workspaces a reply names outright: its MR/PR ref (!5339, #18) or a distinctive name (mr-5339, lifecycle-advice; not a plain word).
func namedHexes(_ reply: String, _ pucks: [[String: Any]]) -> [String] {
    let low = reply.lowercased()
    let has = { (k: String) in low.range(of: "(?<![\\w!#-])" + NSRegularExpression.escapedPattern(for: k.lowercased()) + "(?![\\w-])", options: .regularExpression) != nil }
    return pucks.compactMap { p in
        guard let n = p["name"] as? String else { return nil }
        let short = String(n.split(separator: "/").last ?? Substring(n))
        let ref = (p["mr"] as? [String: Any])?["ref"] as? String
        return (ref.map(has) ?? false) || (short.count >= 5 && short.contains { !$0.isLetter } && has(short)) ? n : nil
    }
}

/// The decision model for the dashboard: which workspaces (hexes) Chief's reply is about. The ones it names outright, plus what
/// Apple's on-device model picks (local, no key; only real names, an enum of them). Without Apple Intelligence: the named ones.
/// The user asked to see workspaces ("highlight…", "show me…", "light up…", "point at…", "which ones…"): the picker assumes yes.
func asksToShow(_ s: String) -> Bool {
    s.range(of: #"\b(highlight|light (them |it |those |these )?up|show me|show (them|those|these|which)|point (me )?(at|to|out)|which (ones?|workspaces?|hex(es)?|mrs?|prs?)|where (is|are)|find)\b"#,
            options: [.regularExpression, .caseInsensitive]) != nil
}

/// How sure System One must be that a reply is about a workspace before its hex lights, and before its card opens by itself.
let lightAt = 0.70, openAt = 0.85

func hexCandidates(_ reply: String, _ pucks: [[String: Any]], named: [String]) -> [[String: Any]] {
    var seen = Set(named)
    return Array(pucks.filter { p in
        guard let n = p["name"] as? String, !seen.contains(n), grounded(reply, p) else { return false }
        seen.insert(n)
        return true
    }.prefix(12))
}

/// The hexes a reply is about, and whether the dashboard should open the one lit hex's card (`open`: it's that sure).
/// The ones it names outright are certain. The others it points at (grounded: a name, an MR number, title words) go to System One
/// (`decide.py batch` where greenlight runs, one yes/no each): P > 0.70 lights, a lone hex at P > 0.85 opens. With no System One model
/// set up there, Apple's on-device model picks as before, and only a hex named outright opens.
/// `asked`: the user asked to see some (asksToShow): the questions say so, and the on-device picker skips its "particular ones?" gate.
func pickHexes(_ reply: String, _ pucks: [[String: Any]], asked: Bool = false, done: @escaping ([String], Bool) -> Void) {
    let named = namedHexes(reply, pucks)
    let cands = hexCandidates(reply, pucks, named: named)  // ponytail: 12 at most; more is about the board
    guard !cands.isEmpty else { return done(named, named.count == 1) }
    var qs: [String: Any] = [:]
    for (i, p) in cands.enumerated() {
        let mr = p["mr"] as? [String: Any]
        let what = [p["name"] as? String, mr?["ref"] as? String, (mr?["title"] as? String).map { String($0.prefix(80)) }].compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " | ")
        qs["h\(i)"] = ["type": "bool", "question": "Is the reply about this workspace in particular (it names, recommends, asks about or acts on it): \(what)?",
                       "context": "An assistant's reply to the user, about the user's coding workspaces." + (asked ? " The user asked to be shown workspaces." : "")
                         + " A reply about all of them in general is about none in particular."]
    }
    guard let d = try? JSONSerialization.data(withJSONObject: ["state": String(reply.prefix(4000)), "questions": qs]) else { return done(named, named.count == 1) }
    var out = ""
    ssh("\(py)/decide.py batch", stdin: String(decoding: d, as: UTF8.self), onLine: { out += $0 }, onExit: { code in
        let a = code == 0 ? (try? JSONSerialization.jsonObject(with: Data(out.utf8))) as? [String: [String: Any]] : nil
        guard let a, a.values.contains(where: { $0["provider"] as? String != "local" }) else {  // no model there (or no answer): on-device
            return applePick(reply, pucks, asked: asked, named: named) { names in done(names, names.count == 1 && named.contains(names[0])) }
        }
        let probs = cands.enumerated().compactMap { i, p -> (String, Double)? in
            guard let n = p["name"] as? String, let pr = a["h\(i)"]?["prob"] as? Double, pr > lightAt else { return nil }
            return (n, pr)
        }
        let lit = named + probs.map(\.0)
        let sure = lit.count == 1 && (named.count == 1 || probs.first.map { $0.1 > openAt } == true)
        NSLog("pick: %@", probs.map { "\($0.0)=\($0.1)" }.joined(separator: " "))
        done(lit, sure)
    })
}

/// Apple's on-device model's picks (local, no key; only real names, an enum of them), grounded, after the named ones.
/// Without Apple Intelligence: the named ones.
func applePick(_ reply: String, _ pucks: [[String: Any]], asked: Bool, named: [String], done: @escaping ([String]) -> Void) {
    #if canImport(FoundationModels)
    guard #available(macOS 26.0, *) else { return done(named) }
    var seen = Set<String>()  // the same workspace twice (a stack's members, two hosts) would be a duplicate enum case
    let ws = pucks.compactMap { p -> (String, String)? in  // ponytail: the on-device context is ~4k tokens; 60 workspaces fit
        guard let n = p["name"] as? String, seen.insert(n).inserted else { return nil }
        let mr = p["mr"] as? [String: Any]
        return (n, [n, mr?["ref"] as? String, (mr?["title"] as? String).map { String($0.prefix(60)) }].compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " | "))
    }.prefix(60)
    guard !ws.isEmpty, SystemLanguageModel.default.isAvailable else { return done(named) }
    nonisolated(unsafe) let finish = done
    Task {
        var picked: [String] = []
        do {
            let root = DynamicGenerationSchema(name: "Pick", properties: [  // "specific" first: without it the small model picks every one for small talk
                .init(name: "specific", description: "does the reply name or point at particular workspaces?", schema: DynamicGenerationSchema(type: Bool.self)),
                .init(name: "hexes", description: "workspaces the reply is about; empty when none",
                schema: DynamicGenerationSchema(arrayOf: DynamicGenerationSchema(name: "Workspace", anyOf: ws.map(\.0)), maximumElements: 8))])
            let session = LanguageModelSession(instructions: "You decide which of the user's workspaces an assistant's reply is about, to highlight them "
                + "on the user's dashboard: the ones it names, recommends, asks about or acts on (by name, branch, MR/PR number or title). "
                + "Return an empty list when the reply is about none of them, or about all of them in general. Never guess.")
            let r = try await session.respond(to: "Workspaces (name | MR | title):\n" + ws.map(\.1).joined(separator: "\n") + "\n\nThe reply:\n" + String(reply.prefix(1500)),
                                              schema: try GenerationSchema(root: root, dependencies: []), options: GenerationOptions(temperature: 0))
            picked = try asked || r.content.value(Bool.self, forProperty: "specific") ? r.content.value([String].self, forProperty: "hexes") : []
            if picked.count > 3 && picked.count >= ws.count { picked = [] }  // all of them is about none in particular
        } catch { NSLog("pick: %@", "\(error)") }
        let ok = Set(picked.filter { n in pucks.contains { $0["name"] as? String == n && grounded(reply, $0) } })
        let out = (named + picked.filter(ok.contains)).reduce(into: [String]()) { if !$0.contains($1) { $0.append($1) } }
        await MainActor.run { finish(out) }
    }
    #else
    done(named)
    #endif
}


/// Above a dashboard button's prompt to Chief, so it never answers an open question (decisions.py BUTTON).
let buttonNote = "(Greenlight's button, not typed by the user: they clicked it on the dashboard, and it asks you this.)\n"
let voiceNote = "(Voice mode: the user is talking to you out loud. Your reply has two parts. First the spoken part, read aloud: the gist, "
    + "one or two short sentences, the answer first, no preamble or recap, like a person talking; no markdown, links or lists. Write it for the ear: "
    + "never read out commit hashes, MR or PR numbers, IDs, branch names, file paths, URLs or symbols; say \"the latest commit\" or \"the three reviews on the API\" "
    + "or name them by what they do; short sentences, plain words. Then a line [screen] and the full explanation as text: "
    + "whenever the answer names workspaces, MRs, numbers, steps or reasons, those go there, each MR as a markdown link with what it needs. "
    + "It's shown on their screen and in the transcript under the gist, never spoken, so the two needn't match, and it's exempt from the "
    + "few-short-lines rule (lists and bold are fine there; still no tables or headings). Put [screen] alone on its line, and an Options line last, after the text. "
    + "Leave [screen] out only when the gist says it all (a yes, a done, a single fact). "
    + "A tool call that's denied never goes in the spoken part: say only that it's blocked and what you needed it for, "
    + "then put the line blocked: <the exact call> after [screen] (in voice mode this replaces the one-line blocked reply). "
    + "Their screen shows a stage beside your voice: "
    + "the [screen] text as you write it, or else your gist. "
    + "To draw it yourself instead, or when they ask you to draw or redraw something, add one ```stage fenced block (it outranks [screen] on the stage) "
    + "holding JSON the stage draws instantly, from this catalog: "
    + "a chart or graph {\"chart\": \"bar\"|\"line\"|\"pie\", \"title\": …, \"sub\": …, \"labels\": [x labels], "
    + "\"series\": [{\"name\": …, \"values\": [numbers], \"color\": green|red|gray|blue|amber|purple|teal|pink}], \"stacked\": true, \"note\": …} "
    + "(pie: one series, a slice per label; never hand-draw a chart in SVG); "
    + "a table {\"kind\": \"table\", \"title\": …, \"columns\": [up to 5], \"rows\": [[cells], up to 10], \"tones\": [per row: bad|now|ok|\"\"]}; "
    + "a timeline {\"kind\": \"timeline\", \"title\": …, \"items\": [{\"at\": …, \"label\": …, \"detail\": …}], newest first}; "
    + "a diff {\"kind\": \"diff\", \"title\": …, \"files\": [{\"path\": …, \"add\": n, \"del\": n}], \"lines\": [{\"t\": \"+\"|\"-\"|\" \"|\"@\", \"s\": the line}]}; "
    + "an MR's lifecycle {\"kind\": \"lifecycle\", \"title\": …, \"stages\": [{\"label\": …, \"state\": done|now|todo, \"detail\": …}]}; "
    + "or a card {\"title\": …, \"items\": [short lines]}. Plain notes in the block are shown as markdown. "
    + "Only for a picture none of those can show, a self-contained HTML fragment with inline CSS or SVG and no scripts (shown as is; theme colors: "
    + "var(--text), var(--dim), var(--accent), var(--card), var(--line)). When the conversation is over (they say goodbye, thanks that's it, or ask you to stop listening "
    + "or turn voice mode off), say a short goodbye and add a line [voice: off]: voice mode ends after you finish speaking.)\n"

