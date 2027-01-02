import AppKit
import AVFoundation
import Carbon
import Combine
import CoreAudio
import CryptoKit
import Network
import Security
import Speech
import SwiftUI
import UniformTypeIdentifiers
import UserNotifications
import WebKit

// MARK: model

struct SystemOneSaveQueue {
    private var commands: [String] = []
    private(set) var busy = false
    var empty: Bool { commands.isEmpty }
    mutating func enqueue(_ command: String) -> String? {
        commands.append(command)
        return start()
    }
    mutating func finished() -> String? {
        busy = false
        return start()
    }
    private mutating func start() -> String? {
        guard !busy && !commands.isEmpty else { return nil }
        busy = true
        return commands.removeFirst()
    }
}

func fallbackAfterPrimaryChange(from old: String, to new: String, fallback: String) -> String {
    new != "local" && new == fallback ? (old == "local" ? "" : old) : fallback
}

/// An agent's screen as a step of Chief's read it (chat_norm.py's screens_read): its session, its last rows, what it asks the user.
struct AgentScreen: Codable, Equatable, Identifiable {
    let id: String, text: String, ask: String
    var opens: Bool { !id.hasPrefix("%") }  // a bare tmux pane: no page knows it by its number, so there's nothing to open
    init(id: String, text: String, ask: String = "") { self.id = id; self.text = text; self.ask = ask }
    init?(_ j: [String: Any]) {
        guard let id = j["id"] as? String, let text = j["text"] as? String else { return nil }
        self.init(id: id, text: text, ask: j["ask"] as? String ?? "")
    }
}

struct Step: Identifiable, Codable {
    enum State: Equatable {
        case running, done, failed, noResult
        var label: String {
            switch self {
            case .running: return "Running"
            case .done: return "Done"
            case .failed: return "Failed"
            case .noResult: return "No result"
            }
        }
    }

    let id: String
    var title: String, detail: String
    var out = ""
    var ok: Bool? = nil
    var start = Date()
    var end: Date? = nil
    var screens: [AgentScreen]? = nil  // the agents' screens it read; optional: transcripts saved before them still load
    var state: State {
        if let ok { return ok ? .done : .failed }
        return end == nil ? .running : .noResult
    }
    var isRunning: Bool { ok == nil && end == nil }
    var isNoResult: Bool { ok == nil && end != nil }
    /// The step once its run is over: one still going then never got its result. Under a failed or stopped run it ends failed
    /// ("interrupted"); under a successful reply it keeps `ok == nil` with `end != nil` so it shows as "no result", never "done".
    func closed(ok run: Bool, at: Date) -> Step {
        guard ok == nil else { return self }
        var s = self; s.end = end ?? at
        if !run {
            s.ok = false
            if out.isEmpty { s.out = "interrupted" }
        }
        return s
    }
}

final class Msg: ObservableObject, Identifiable {
    enum Role: String, Codable { case you, greenlight, note }
    let id = UUID()
    let role: Role
    let text: String
    var steps: [Step] = []
    var duration: TimeInterval = 0
    var options: [String] = []
    var questionExpired = false
    var asksPlainly = false  // it asked a question without options, so no card shows it
    var failed = false
    var canvas = false  // this reply drew the chat's canvas (#208): "Updated the canvas" under it
    var approvals: [Approval] = []  // calls the turn was denied: each with Approve & run (Core.approve)
    var approvalsAt: Date? = nil  // when those approvals arrived: matched against Core.approvalTTL (chat.py APPROVAL_TTL)
    var host: String? = nil  // the host this reply ran on when it differed from chatHost (rerouted inbox ping)
    @Published var decided: String?  // "approved", "denied", or "expired*" once resolved
    @Published var expanded = false
    var start: Date? = nil  // when its run began: dots that come together only as the reply lands
    var count: String?  // Chief's [count: 3 spaces need you]: drawn in dots over the reply
    init(_ role: Role, _ text: String) { self.role = role; self.text = text }

    struct Saved: Codable {
        let role: Role, text: String, steps: [Step], duration: TimeInterval, options: [String], failed: Bool; var canvas: Bool? = nil
        var approvals: [Approval]? = nil, decided: String? = nil, host: String? = nil, questionExpired: Bool? = nil, start: Date? = nil, count: String? = nil, asksPlainly: Bool? = nil  // optional: transcripts saved before them still load
    }
    var saved: Saved { Saved(role: role, text: text, steps: steps, duration: duration, options: options, failed: failed, canvas: canvas ? true : nil,
                             approvals: approvals.isEmpty ? nil : approvals, decided: decided, host: host, questionExpired: questionExpired ? true : nil, start: start, count: count,
                             asksPlainly: asksPlainly ? true : nil) }
    convenience init(_ s: Saved) {
        self.init(s.role, s.text)
        steps = s.steps.map { $0.closed(ok: !s.failed, at: $0.start) }; duration = s.duration; options = s.options; failed = s.failed; canvas = s.canvas ?? false
        questionExpired = s.questionExpired ?? false
        approvals = s.approvals ?? []; decided = s.decided ?? (approvals.isEmpty ? nil : "expired")  // chat.py's approvals don't outlive a relaunch's hour reliably
        host = s.host; start = s.start; count = s.count; asksPlainly = s.asksPlainly ?? false
    }
}

/// A tool call Chief's harness denied for permission (chat.py's `approval` event, #292). kind: "exec" (approving it,
/// Greenlight runs the exact command and hands Chief the output), "rule" (Chief's next Claude turn may make the call),
/// "blocked" (shown, never approvable). Approved with chat.py send --approve <id> [--always], once.
struct Approval: Codable, Hashable, Identifiable {
    let id: String
    let tool: String
    let what: String  // the command, or the call's input
    var kind: String? = nil  // nil: a transcript from before #292 (a rule)
    var always: [String]? = nil  // the Bash prefix rules Always allow keeps (chief_perms.always_rules)
    var engine: String? = nil  // older cards came from Claude
    var runnable: Bool { kind != "blocked" }
    var needsClaude: Bool { kind != "exec" && kind != "blocked" }  // a rule rides on claude's --allowedTools
}

/// Something greenlight asked that waits in the bell inbox: every ping, and chat replies that end with an Options line.
struct Question: Codable, Identifiable {
    var id = UUID()
    let text: String
    var options: [String]
    let ping: Bool
    var ts = Date()
    var answer: String? = nil
    var answeredAt: Date? = nil  // when the user answered this question (for mid-turn repeat checks); optional so old questions.json decodes
    var decisionID: String? = nil  // the backend record for this chat card; optional for older saved questions
    var key: String? = nil  // the workspace a ping is about; greenlight sends {"resolve": key} when it goes stale
    var ws: [String]? = nil  // workspaces it names (`greenlight.py ping --ws`): the dashboard lifts their hexes while it waits. Optional so old questions.json decodes
    var suggest: Suggest? = nil  // autonomy.py's tier 2: the option you'd likely pick, preselected with a badge
    var deadline: Deadline? = nil  // #647: default with a deadline — first option carries out at the next round unless answered first
    var auto: String? = nil  // autonomy.py's tier 1: greenlight answered it for you; the audit id Undo sends back
    var host: String? = nil  // the host whose outbox sent the ping: its reply goes to that host's Chief, wherever the chat is switched
    var rows: [String]? = nil  // a chat question's: the workspaces Chief tagged ([hexes: …]), whose dashboard rows show its answer going out
    var delivery: String? = nil  // "banner" (default), "desk" (Decision Queue + glance, no banner), "board" (workspace card/hex only)
    var deliveryPolicy: String { interrupt != nil ? "banner" : normalizeDelivery(delivery) }
    /// Why its host said to interrupt you for it (scripts/attention.py). Nil: it waits in silence. Optional so old questions.json decodes
    var interrupt: Interrupt? = nil
    var inQueue: Bool { deliveryPolicy != "board" }
    var kind: String? = nil  // ping kind token (outbox "ping_kind", or "check-in"/"watch"/"chat" for chat questions); optional so old questions.json decodes
    var openedAt: Date? = nil  // first time the user opened this ping (banner, glance, queue, inbox, board); optional so old questions.json decodes
    var awayHeldAt: Date? = nil  // when away hours held its banner (#643): presented once that window ends. Optional so old questions.json decodes
    var budgetExempt: Bool? = nil  // a ping whose custom `kind` was Always interrupt when asked (its `kind` here is "custom"): no daily budget. Optional so old questions.json decodes
    var record: String? = nil  // a ping's decisions.jsonl id (the outbox's "record"): how a relaunch finds its decision. Optional so old questions.json decodes
    /// A ping's answer on its way to its host (#643), saved so a quit before decisions.answer returns doesn't lose the question: the
    /// next launch asks that host (Core.reconcileSending) and reopens it, with its hold, if its decision is still open. Nil once settled.
    var sending: PendingAnswer? = nil
    /// True when today's daily interrupt budget held this banner for the next Desk round (#644, #650). Optional so old questions.json decodes.
    var deferredToRound: Bool? = nil
    /// Why a banner broke the "All clear until …" promise (#650), shown in the notification subtitle, Glance, and Decision Queue. Optional so old questions.json decodes.
    var bannerReason: String? = nil
    /// Compact form of `bannerReason` for the one-line Glance / Center top bar status (#650). Optional so old questions.json decodes.
    var bannerShortReason: String? = nil
    /// True when this open question is a banner-level item waiting right now (not Desk/Board policy, not held by away hours, not deferred by daily budget).
    var isBannerWaiting: Bool {
        answer == nil && deliveryPolicy == "banner" && awayHeldAt == nil && deferredToRound != true
    }
    /// All workspaces this question names (outbox `ws`, chat `[hexes:]` `rows`, or non-group `key`). Empty => belongs to no project.
    var targetWorkspaces: [String] {
        if let ws, !ws.isEmpty { return ws }
        if let rows, !rows.isEmpty { return rows }
        return about.map { [$0] } ?? []
    }
}
/// The outbox's {"interrupt": record, "why", "stuck"}: the only thing that makes a waiting question a notification.
struct Interrupt: Codable, Equatable {
    let why: String
    let stuck: Int
    init?(why: String?, stuck: Int) {
        guard let why, ["blocking", "stopped", "reminder"].contains(why) else { return nil }  // a reason this app doesn't know: silent
        self.why = why; self.stuck = max(0, stuck)
    }
    /// The notification's second line, and its short form for the glance.
    var reason: (banner: String, short: String) {
        if why == "stopped" { return ("All full-send work has stopped", "all work stopped") }
        let behind = stuck == 0 ? "Work is stuck behind this" : "\(stuck) \(stuck == 1 ? "workspace is" : "workspaces are") stuck behind this"
        return (why == "reminder" ? "Still waiting: \(behind.prefix(1).lowercased() + behind.dropFirst())" : behind,
                stuck == 0 ? "work is stuck" : "\(stuck) stuck behind it")
    }
}
struct PendingAnswer: Codable, Equatable {
    var since: Date
    var heldAt: Date?  // the awayHeldAt the answer cleared, restored when it reopens
}
func normalizeDelivery(_ raw: String?) -> String {
    TelemetryGen.normalizeDelivery(raw)
}

/// Away hours (#643): hold banners during a local time window (default 03:00–08:00),
/// except for always-interrupt ping kinds. Questions wait in the Decision Queue and are presented
/// when away hours end. Backend automation keeps running overnight. Shared with the hosts and your iPhone (AwaySync.swift).
struct AwayHours: Equatable {
    static let enabledKey = "awayHoursEnabled"
    static let startKey = "awayStartMinutes"
    static let endKey = "awayEndMinutes"
    static let interruptKey = "awayInterruptKinds"
    static let migratedKey = "awayInterruptKindsMigrated"  // #643: the earlier builds' default list, saved untouched, became the new default

    static let defaultStartMinutes = 3 * 60   // 03:00 local
    static let defaultEndMinutes = 8 * 60     // 08:00 local
    /// Crashed automation only. #643 asked for CI or forge outages "on a release branch" too, but there is no release-branch notion
    /// (a ci-outage groups many workspaces, a forge-outage often names none), so matching the kind alone would wake you for any branch.
    /// Both stay one switch away in Settings.
    static let defaultInterruptKinds = TelemetryGen.awayDefaultInterruptKinds
    /// The list this PR's first builds defaulted to: saved untouched (any order), it reads as the current default.
    static let legacyDefaultInterruptKinds: Set<String> = Set(TelemetryGen.defaultAlwaysInterrupt)
    static let interruptChoices: [(kind: String, title: String, hint: String)] = [
        ("ci-outage", "CI outage", "Shared CI infrastructure failure or broken base branch"),
        ("forge-outage", "Forge outage", "GitHub or GitLab is unreachable or auth failed"),
        ("automation-failed", "Crashed automation", "A scheduled automation exited with an error"),
        ("auth-outage", "Auth outage", "System One model login failed"),
        ("trust-prompt", "Trust prompt", "An agent stopped on a trust confirmation"),
        ("agent-stuck", "Agent stuck", "An agent needs input before it can continue"),
    ]

    var enabled: Bool
    var startMinutes: Int   // 0..<1440 (minutes since local midnight)
    var endMinutes: Int     // 0..<1440 (minutes since local midnight)
    var interruptKinds: [String]

    static func clampMinutes(_ raw: Int) -> Int {
        let m = raw % 1440
        return m < 0 ? m + 1440 : m
    }

    static func normalizeKinds(_ raw: [String]) -> [String] {
        var seen = Set<String>(), out = [String]()
        for item in raw {
            let k = Core.normalizePingKind(item)
            if k != "other", seen.insert(k).inserted { out.append(k) }
        }
        return out
    }

    /// The saved always-interrupt list, or the default when none is saved or it is the earlier builds' default unchanged.
    /// Migrated once (`migratedKey`), so choosing those three again later is kept.
    static func savedKinds(_ defaults: UserDefaults = ud) -> [String] {
        if !defaults.bool(forKey: migratedKey) {
            defaults.set(true, forKey: migratedKey)
            if let raw = defaults.stringArray(forKey: interruptKey), Set(normalizeKinds(raw)) == legacyDefaultInterruptKinds {
                defaults.removeObject(forKey: interruptKey)
            }
        }
        return defaults.stringArray(forKey: interruptKey).map(normalizeKinds) ?? defaultInterruptKinds
    }

    static func load(from defaults: UserDefaults = ud) -> AwayHours {
        let enabled = defaults.object(forKey: enabledKey) as? Bool ?? true
        let start = (defaults.object(forKey: startKey) as? Int).map(clampMinutes) ?? defaultStartMinutes
        let end = (defaults.object(forKey: endKey) as? Int).map(clampMinutes) ?? defaultEndMinutes
        let kinds = savedKinds(defaults)
        return AwayHours(enabled: enabled, startMinutes: start, endMinutes: end, interruptKinds: kinds)
    }

    /// True when away hours are enabled with a non-empty window (`start != end`).
    var isActive: Bool { enabled && Self.clampMinutes(startMinutes) != Self.clampMinutes(endMinutes) }

    /// True when `minutes` (0..<1440) falls in `[start, end)`. Equal start and end never hold banners.
    func isAway(minutes raw: Int) -> Bool {
        guard isActive else { return false }
        let s = Self.clampMinutes(startMinutes), e = Self.clampMinutes(endMinutes)
        let m = Self.clampMinutes(raw)
        return s < e ? (m >= s && m < e) : (m >= s || m < e)
    }

    /// True when `now` falls in `[start, end)` in `calendar`'s local timezone.
    /// Wraps past midnight when `start > end` (e.g. 23:00–07:00). Equal start and end never hold banners.
    func isAway(at now: Date = Date(), calendar: Calendar = .current) -> Bool {
        let comps = calendar.dateComponents([.hour, .minute], from: now)
        return isAway(minutes: (comps.hour ?? 0) * 60 + (comps.minute ?? 0))
    }

    /// True when this ping kind bypasses away hours and banners immediately.
    func interrupts(_ pingKind: String) -> Bool {
        let pk = Core.normalizePingKind(pingKind)
        return interruptKinds.contains(pk)
    }

    /// True when a banner for `pingKind` should be held right now.
    func shouldHold(pingKind: String, at now: Date = Date(), calendar: Calendar = .current) -> Bool {
        isAway(at: now, calendar: calendar) && !interrupts(pingKind)
    }

    static func formatMinutes(_ minutes: Int) -> String {
        let m = clampMinutes(minutes)
        return String(format: "%02d:%02d", m / 60, m % 60)
    }

    static var timeStops: [Int] { Array(stride(from: 0, to: 1440, by: 30)) }

    /// True when an item held at `heldAt` should be presented at `now`: away hours are over (or off), its kind interrupts now,
    /// or the window it was held in has ended since (a Mac asleep from 07:30 to 04:30 the next day still presents it on waking).
    func isDue(heldAt: Date, pingKind: String, at now: Date, calendar: Calendar) -> Bool {
        guard shouldHold(pingKind: pingKind, at: now, calendar: calendar) else { return true }
        let e = Self.clampMinutes(endMinutes)
        guard let end = calendar.nextDate(after: heldAt, matching: DateComponents(hour: e / 60, minute: e % 60), matchingPolicy: .nextTime) else { return true }
        return end <= now
    }
}

/// A banner held during away hours, kept as notify was asked to post it so the morning shows the same title, subtitle and body.
/// A question's also sets `Question.awayHeldAt`, which survives a restart (this list doesn't: the question's banner is rebuilt then).
struct HeldBanner {
    var questionID: UUID?
    let heldAt: Date
    let title: String
    let body: String
    let subtitle: String?
    let reply: Bool
    let id: String
    let freeform: Bool
    let pane: [String: Any]?
    let pingKind: String
    let ts: Date
    var budget = false  // a decision banner: spends the daily budget when it's finally shown, as it would have then (#644)
    var roundMeta: [String: Any]? = nil  // a Desk round's {slot, settled}, so a replayed banner opens #dq on that round (#688)
    var workspaces: [String]? = nil  // workspace names or paths for project-scoped replay (#664)
    var pingHost: String? = nil  // host whose workspaces `workspaces` belong to (#664)
    var openChat = false  // a brief banner: clicking opens Center's chat (#645)
}

/// Chief's morning brief or end-of-day handoff returned by scripts/brief.py (#645).
struct BriefPayload: Codable, Equatable {
    let kind: String
    let headline: String
    let markdown: String
    let spoken: String
    let empty: Bool
}
/// An answer on its way (Core.answer): the dashboard's rows hear when it lands or fails.
struct Answering { let q: Question; let text: String; var recorded = false; weak var owner: Core? = nil }  // recorded: decisions.py already holds this answer (its record id); owner: Core holding `q` when another window's Chief runs the reply

/// autonomy.py's guess at a ping's answer: the option, how likely, and how many past answers of its kind (agree: picked it).
struct Suggest: Codable { let choice: String; let prob: Double; let count: Int; let agree: Int }

/// A ping opted in to defaults with a deadline (#647): carries out `choice` at `at` (local time `label`) unless answered first.
struct Deadline: Codable, Equatable { let at: Double; let label: String; let choice: String }

/// `autonomy.py settings --json`: which kinds greenlight may answer for you, how its guesses did, and what it answered lately.
struct AutonomyReport: Decodable {
    struct Kind: Decodable { let kind: String; let eligible: Bool; let opted: Bool; let n: Int?; let right: Int?; let acc: Double? }
    struct DeadlineKind: Decodable, Equatable { let kind: String; let eligible: Bool; let opted: Bool }
    struct Candidate: Decodable { let kind: String; let n: Int; let right: Int }
    struct Act: Decodable, Identifiable { let id: String; let ts: Double; let kind: String; let choice: String; let prob: Double?; let act: String?; let text: String?; let undone: Double? }
    struct Delivery: Decodable, Equatable {
        let kind: String
        let policy: String
    }
    /// Of your answers in a scope with the writer's confidence from `lo` to `hi`, how many took its recommendation (autonomy.bar_evidence).
    struct Evidence: Decodable, Equatable { let lo: Double; let hi: Double; let n: Int; let took: Int }
    /// One `written_bar` entry: Full send's own answers in its scope need the writer this sure (`min`). nil scope: any.
    struct Bar: Decodable, Equatable, Identifiable {
        let repo: String?, kinds: [String]?, answers: [String]?, min: Double
        let evidence: Evidence?
        var id: String { [repo ?? "*", kinds?.joined(separator: ",") ?? "*", answers?.joined(separator: ",") ?? "*"].joined(separator: "|") }
    }
    let auto: [String], gate: Double, kinds: [Kind], candidates: [Candidate], recent: [Act]
    let delivery: [Delivery]?
    // Defaults with a deadline (#647; absent from an older host)
    let deadline: [String]?, deadlineKinds: [DeadlineKind]?, roundTimes: [String]?, roundTz: String?
    // Full send answers (absent from a host older than #682: the box isn't shown)
    let writtenBar: [Bar]?, barDefault: Double?, barDefaultEvidence: Evidence?, barKinds: [String]?, barRepos: [String]?, barIgnored: Int?
    enum CodingKeys: String, CodingKey {
        case auto, gate, kinds, candidates, recent, delivery, deadline
        case deadlineKinds = "deadline_kinds", roundTimes = "round_times", roundTz = "round_tz"
        case writtenBar = "written_bar", barDefault = "bar_default", barDefaultEvidence = "bar_default_evidence", barKinds = "bar_kinds", barRepos = "bar_repos", barIgnored = "bar_ignored"
    }
}

/// The transcript survives restarts; the conversation itself lives in chat.py's session file on greenlight's host.
let support: URL = {
    // --unittest gets a per-process dir: its fixed-session transcripts outlived cancelled CI runs and failed the next one
    let dir = unittest ? FileManager.default.temporaryDirectory.appendingPathComponent("greenlight-unittest-\(ProcessInfo.processInfo.processIdentifier)")
        : uitest
        ? URL(fileURLWithPath: (greenlightHome as NSString).expandingTildeInPath).appendingPathComponent("app-support")
        : FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support/\(appName)")
    try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    return dir
}()  // a copy's own: its tabs' tmux sessions die with its tabs
let transcript = support.appendingPathComponent(selftest ? "transcript-test.json" : "transcript.json")
let questionsFile = support.appendingPathComponent(selftest ? "questions-test.json" : "questions.json")

/// Splits a trailing "Options: a | b" line off greenlight's text (matching decisions.split_options).
func splitOptions(_ text: String) -> (String, [String]) {
    let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
    var lines = trimmed.components(separatedBy: "\n")
    guard let last = lines.last?.trimmingCharacters(in: .whitespacesAndNewlines).trimmingCharacters(in: CharacterSet(charactersIn: "`")),
          last.lowercased().hasPrefix("options:") else { return (trimmed, []) }
    lines.removeLast()
    return (lines.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines),
            last.dropFirst(8).split(separator: "|").map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }.filter { !$0.isEmpty })
}

/// The option a typed message is, whatever its case, spacing or closing punctuation (decisions.py chat_pick), else nil. "Merge it?" asks back.
func pickedOption(_ options: [String], _ text: String) -> String? {
    let plain = { (s: String) in
        s.lowercased().split(whereSeparator: \.isWhitespace).joined(separator: " ").replacingOccurrences(of: #"[ .!,;:]+$"#, with: "", options: .regularExpression)
    }
    let t = plain(text)
    return t.isEmpty ? nil : options.first { plain($0) == t }
}

/// The watch's diff: workspaces (name -> why) needing the user in this snapshot, and those that weren't in the last one.
/// No last snapshot (launch) = nothing new: what already needed you isn't news.
func newNeeds(_ old: [String: String]?, _ pucks: [[String: Any]]) -> (now: [String: String], new: [String: String]) {
    var now = [String: String]()
    for p in pucks where p["state"] as? String == "needs" { if let n = p["name"] as? String { now[n] = p["why"] as? String ?? "" } }
    return (now, old.map { o in now.filter { o[$0.key] == nil } } ?? [:])
}

/// Chief's [console: …] on an agent waiting on the user (Core.point), by the host whose Chief said it: `typed`, when they last
/// typed in that workspace's terminal; `moved` (the agent's state) once the board sees it working or done soon after.
struct Pointed { let path: String, name: String, host: String; var at = Date(), typed: Date? = nil, moved: String? = nil }
func wsPath(_ p: String) -> String { p.count > 1 && p.hasSuffix("/") ? String(p.dropLast()) : p }
func agentState(_ p: [String: Any]) -> String { (p["agent"] as? [String: Any])?["state"] as? String ?? "none" }
/// The board's workspace a [console: …] names, much as terminal.html's term.ws finds its tab (not in lockstep): an agent's tmux
/// session, the worktree's path or its last part, or the workspace's name. Two that match: none, so nothing is armed.
func consolePuck(_ w: String, _ pucks: [[String: Any]]) -> [String: Any]? {
    let k = wsPath(w.trimmingCharacters(in: .whitespaces))
    guard !k.isEmpty else { return nil }
    let hits = pucks.filter { p in
        let path = wsPath(p["path"] as? String ?? "")
        return (p["agentSessions"] as? [String] ?? []).contains(k) || (p["resume"] as? [String: Any])?["session"] as? String == k
            || (!path.isEmpty && (path == k || path.hasSuffix("/" + k))) || p["name"] as? String == k
    }
    return hits.count == 1 ? hits[0] : nil
}
/// The pointed agent after a board snapshot: nil lets it go (off the board, 10 minutes old, or out of waiting without the user
/// typing there in the last minute: a prompt that timed out isn't their answer); else it, `moved` once it works or is done.
/// ponytail: the worktree's agent, as the board shows it: a second agent started there within that minute could stand in for it;
/// a 5 s snapshot can miss a quick answer-and-ask-again (waiting both times). Chief reads the agent's screen before it says so.
func pointedStep(_ pt: Pointed, _ pucks: [[String: Any]], now: Date = Date()) -> Pointed? {
    guard now.timeIntervalSince(pt.at) < 600, let p = pucks.first(where: { wsPath($0["path"] as? String ?? "") == pt.path }) else { return nil }
    let st = agentState(p)
    if pt.moved != nil || st == "waiting" { return pt }
    guard let t = pt.typed, now.timeIntervalSince(t) < 60, ["working", "done"].contains(st) else { return nil }
    // done: maybe still typing (Esc, or a menu's "No, tell it what to do", leaves a draft box that reads done): a quiet pane first.
    // Which key sends what is each agent's own (a digit, y, \ then Enter, ⌥↵), so it waits on quiet, not on keys.
    if st == "done" && now.timeIntervalSince(t) < 8 { return pt }
    var out = pt; out.moved = st
    return out
}
/// Whether a terminal pane's input ("in") is the user typing or pasting: not the wheel or copy mode's exit (SGR mouse reports),
/// nor a focus report, terminal reply or arrow key alone, CSI or SS3 (an arrow picks an option; the Enter after it answers).
func typedKeys(_ d: String) -> Bool {
    let k = d.replacingOccurrences(of: "\u{1b}\\[<[0-9;]*[Mm]", with: "", options: .regularExpression)
    guard !k.trimmingCharacters(in: CharacterSet(charactersIn: "\u{7f}\u{8}")).isEmpty else { return false }  // Backspace alone answers nothing
    if k.hasPrefix("\u{1b}]") || k.hasPrefix("\u{1b}P") { return false }  // an OSC or DCS reply (none today: ghostty-web answers CSI only)
    return !(k.hasPrefix("\u{1b}[") || k.hasPrefix("\u{1b}O")) || k.hasPrefix("\u{1b}[200~")  // a bracketed paste is an answer
}

/// One dashboard button for Chief (Core.acted): what, on which workspace, the MR and head commit (dash.py's answer, else the
/// board's row for it, as a failure names none), and how it ended. why: nil when it worked, else the error (cut short: a
/// forge's refusal can run long).
func actedLine(_ who: String, _ what: String, _ why: String?, _ o: [String: Any]?, _ mr: [String: Any]? = nil) -> String {
    let ref = o?["ref"] as? String ?? mr?["ref"] as? String, sha = o?["sha"] as? String ?? mr?["sha"] as? String
    let at = [ref.flatMap { $0.isEmpty ? nil : $0 }, sha.flatMap { $0.isEmpty ? nil : "head " + $0.prefix(12) }].compactMap { $0 }
    let cut = { (t: String) in t.split(whereSeparator: \.isNewline).joined(separator: " ").prefix(300) }
    let waitEnd = o?["waiting"] as? String == "trust" ? (o?["status"] as? String).map { String(cut($0)) } : nil
    let end = why.map { "failed: " + cut($0) } ?? waitEnd ?? (o?["warn"] as? String).map { "done, but: " + cut($0) } ?? "done"  // warn: "no agent started"
    return "- \(what) on \(who)" + (at.isEmpty ? "" : " (\(at.joined(separator: ", ")))") + ": " + end
}

/// The sidebar menu's dash.py tree ops (App's "tree" message): all but info, diff and preview change board state, so actedVerb names them.
let sidebarOps = TelemetryGen.sidebarOps
/// The Center workspace page's dash.py tree ops (the dashboard's "tree" message, answered with mc.tree): its Diff, goal, Hold and Delete.
let pageTreeOps = TelemetryGen.pageTreeOps
/// The buttons Chief hears about (Core.acted), by dash.py's op: the dashboard's and the sidebar's say the same.
let actedVerb = TelemetryGen.actedVerb

/// The watch's news split by the window you're in (focusScope's JSON, the same rule as dash.py's board): `ask` is about its
/// worktrees or repos, `hold` is another project's and waits until you're in a window that shows it. nil scope: every project's.
func inScope(_ fresh: [String: String], _ pucks: [[String: Any]], _ scope: String?) -> (ask: [String: String], hold: [String: String]) {
    guard let scope, let o = (try? JSONSerialization.jsonObject(with: Data(scope.utf8))) as? [String: Any] else { return (fresh, [:]) }
    let paths = Set(o["paths"] as? [String] ?? []), repos = Set(o["repos"] as? [String] ?? [])
    let shown = Set(pucks.filter { p in  // a needing one: a same-named workspace elsewhere that's fine doesn't let another project's in
        p["state"] as? String == "needs"
            && ((p["path"] as? String).map(paths.contains) == true || (p["repo"] as? String).map { !$0.isEmpty && repos.contains($0) } == true)
    }.compactMap { $0["name"] as? String })
    return (fresh.filter { shown.contains($0.key) }, fresh.filter { !shown.contains($0.key) })
}

// MARK: per-window project scoping for notifications (#664)

/// A window's effective project filter for scoping notifications, pings, inbox, and glance.
/// `paths == nil && repos == nil` means "All projects" (no filter: behaviour unchanged).
struct ProjectScope: Equatable {
    let paths: Set<String>?
    let repos: Set<String>?
    let dirs: [String]
    var isAll: Bool { paths == nil && repos == nil }
    static let all = ProjectScope(paths: nil, repos: nil, dirs: [])

    func matches(path: String?, repo: String?) -> Bool {
        if isAll { return true }
        if let p = path, !p.isEmpty {
            let norm = wsPath(p)
            if let paths, paths.contains(norm) || paths.contains(p) { return true }
            if dirs.contains(where: { d in let nd = wsPath(d); return !nd.isEmpty && (norm == nd || norm.hasPrefix(nd + "/")) }) { return true }
        }
        if let r = repo, !r.isEmpty, let repos, repos.contains(r) { return true }
        return false
    }
}

/// Builds a window's `ProjectScope` from its raw `only` pick, `projList`, and `savedProjects` (#664).
/// Unions configured `savedProjects` repos/dirs so a pending host never wipes a saved project's scope, and falls open to
/// `.all` while trees are unloaded/incomplete for No Man's Land (`""`) or entries whose paths/repos/dirs are still empty.
func resolveProjectScope(only: [String]?, projList: [[String: Any]], savedProjects: [[String: Any]] = [],
                         treesLoaded: Bool, hostsPending: Bool = false) -> ProjectScope {
    guard !projList.isEmpty, let o = livePick(only, known: projList.compactMap { $0["id"] as? String }) else { return .all }
    let ps = o.compactMap { id in projList.first { $0["id"] as? String == id } }
    var savedByID = [String: [String: Any]]()
    for p in savedProjects {
        if let id = p["id"] as? String, !id.isEmpty, savedByID[id] == nil { savedByID[id] = p }
    }
    let paths = Set(ps.flatMap { ($0["paths"] as? [String] ?? []).map(wsPath) }.filter { !$0.isEmpty })
    var repos = Set(ps.flatMap { $0["repos"] as? [String] ?? [] }.filter { !$0.isEmpty })
    var dirSet = Set(ps.flatMap { ($0["dirs"] as? [String] ?? []).map(wsPath) }.filter { !$0.isEmpty })
    for id in o where !id.isEmpty {
        guard let sp = savedByID[id] else { continue }
        for r in sp["repos"] as? [String] ?? [] where !r.isEmpty { repos.insert(r) }
        for d in sp["dirs"] as? [String] ?? [] {
            let nd = wsPath(d)
            if !nd.isEmpty { dirSet.insert(nd) }
        }
    }
    let dirs = dirSet.sorted()
    let treesIncomplete = !treesLoaded || hostsPending
    if treesIncomplete && (o.contains("") || (paths.isEmpty && repos.isEmpty && dirs.isEmpty)) { return .all }
    return ProjectScope(paths: paths, repos: repos, dirs: dirs)
}

/// True when at least one active host's tree list is still missing or pending, so No Man's Land / empty scopes stay open (#664).
func scopeHostsPending(treesObjPending: Bool, macSide: Bool, serverTrees: Bool, localTrees: Bool) -> Bool {
    treesObjPending || !serverTrees || (macSide && !localTrees)
}

/// True once every active host has loaded board/tree facts (or the startup wait timed out),
/// preventing cold-start away-hours leaks and premature suppression without deadlocking on an offline host (#664).
func scopeInputsReady(hasNarrowed: Bool, projectsLoaded: Bool, macSide: Bool,
                      serverBoard: Bool, serverTrees: Bool, serverTreesDone: Bool,
                      localBoard: Bool, localTrees: Bool, localTreesDone: Bool,
                      timedOut: Bool = false) -> Bool {
    guard hasNarrowed else { return true }
    if timedOut { return true }
    let serverReady = serverTrees || (serverBoard && serverTreesDone)
    let localReady = !macSide || localTrees || (localBoard && localTreesDone)
    return projectsLoaded && serverReady && localReady
}

/// An open window and its project scope, used to decide whether app-wide banners post and which window opens on click.
struct OpenWindowScope: Equatable {
    enum Target: Equatable {
        case mainCenter
        case l1(Int)
        case terminal(Int)
    }
    let target: Target
    let scope: ProjectScope
}

/// True when a puck or tree row lives on `pingHost` (matches `askedHere` in dashboard.html and `askedKey` in MenuBarPopover.swift).
func puckMatchesHost(_ row: [String: Any], pingHost: String?, defaultHost: String = host) -> Bool {
    guard let ph = pingHost, !ph.isEmpty else { return true }
    if let rh = row["_runHost"] as? String, !rh.isEmpty { return sameHost(rh, ph) }
    return sameHost(ph, defaultHost)
}

/// Maps normalized worktree paths to their ADE repo name from `trees`, filtered by `pingHost` when specified.
func treeRepoMap(_ trees: [[String: Any]], pingHost: String? = nil, defaultHost: String = host) -> [String: String] {
    var out = [String: String]()
    for t in trees {
        guard puckMatchesHost(t, pingHost: pingHost, defaultHost: defaultHost),
              let p = t["path"] as? String, !p.isEmpty,
              let r = t["project"] as? String, !r.isEmpty else { continue }
        out[wsPath(p)] = r
    }
    return out
}

/// Resolves workspace names or POSIX paths against snapshot pucks and trees on `pingHost`.
/// Empty result means the ping belongs to no known project ("show everywhere").
func resolvePingWorkspaces(ws: [String]?, pingHost: String? = nil, pucks: [[String: Any]], trees: [[String: Any]] = [],
                           defaultHost: String = host) -> [(path: String?, repo: String?)] {
    guard let ws, !ws.isEmpty else { return [] }
    lazy var treeRepoByPath = treeRepoMap(trees, pingHost: pingHost, defaultHost: defaultHost)  // only for a row with no repo of its own: this runs per question, on main
    var out = [(path: String?, repo: String?)]()
    for raw in ws {
        let name = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !name.isEmpty else { continue }
        if name.hasPrefix("/") {
            let norm = wsPath(name)
            let pMatch = pucks.first { wsPath($0["path"] as? String ?? "") == norm && puckMatchesHost($0, pingHost: pingHost, defaultHost: defaultHost) }
            let repo = (pMatch?["repo"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? treeRepoByPath[norm]
            out.append((norm, repo))
            continue
        }
        let matchedPucks = pucks.filter { ($0["name"] as? String) == name && puckMatchesHost($0, pingHost: pingHost, defaultHost: defaultHost) }
        if !matchedPucks.isEmpty {
            for p in matchedPucks {
                let path = (p["path"] as? String).flatMap { $0.isEmpty ? nil : wsPath($0) }
                let repo = (p["repo"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? path.flatMap { treeRepoByPath[$0] }
                if path != nil || repo != nil { out.append((path, repo)) }
            }
            continue
        }
        let matchedTrees = trees.filter { ($0["name"] as? String) == name && puckMatchesHost($0, pingHost: pingHost, defaultHost: defaultHost) }
        for t in matchedTrees {
            let path = (t["path"] as? String).flatMap { $0.isEmpty ? nil : wsPath($0) }
            let repo = (t["project"] as? String).flatMap { $0.isEmpty ? nil : $0 }
            if path != nil || repo != nil { out.append((path, repo)) }
        }
    }
    return out
}

/// True when a ping for `ws` on `pingHost` belongs to `scope`. Pings with no resolvable workspace/project show everywhere.
func scopeMatchesPing(ws: [String]?, pingHost: String? = nil, in scope: ProjectScope, pucks: [[String: Any]], trees: [[String: Any]] = [],
                      defaultHost: String = host) -> Bool {
    anyScopeMatchesPing(ws: ws, pingHost: pingHost, in: [scope], pucks: pucks, trees: trees, defaultHost: defaultHost)
}

/// True when at least one scope in `scopes` includes the ping (empty `scopes` falls open to avoid silent drops when unconfigured).
func anyScopeMatchesPing(ws: [String]?, pingHost: String? = nil, in scopes: [ProjectScope], pucks: [[String: Any]], trees: [[String: Any]] = [],
                         defaultHost: String = host) -> Bool {
    if scopes.isEmpty || scopes.contains(where: \.isAll) { return true }
    let targets = resolvePingWorkspaces(ws: ws, pingHost: pingHost, pucks: pucks, trees: trees, defaultHost: defaultHost)
    if targets.isEmpty { return true }
    return scopes.contains { scope in targets.contains { scope.matches(path: $0.path, repo: $0.repo) } }
}

private func treeRepoByHostPath(_ trees: [[String: Any]], defaultHost: String) -> [String: String] {
    var out = [String: String]()
    for t in trees {
        guard let p = t["path"] as? String, !p.isEmpty, let r = t["project"] as? String, !r.isEmpty else { continue }
        let h = hostNorm((t["_runHost"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? defaultHost)
        out["\(h)\n\(wsPath(p))"] = r
    }
    return out
}

private func puckRepo(_ p: [String: Any], path: String?, treeRepos: [String: String], defaultHost: String) -> String? {
    let h = hostNorm((p["_runHost"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? defaultHost)
    return (p["repo"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? path.flatMap { treeRepos["\(h)\n\($0)"] }
}

/// Filters board pucks to the union of open windows' scopes (for app-wide Glance and Desk rounds).
func appScopedPucks(_ pucks: [[String: Any]], scopes: [ProjectScope], trees: [[String: Any]] = [], defaultHost: String = host) -> [[String: Any]] {
    if scopes.isEmpty || scopes.contains(where: \.isAll) { return pucks }
    let treeRepos = treeRepoByHostPath(trees, defaultHost: defaultHost)
    return pucks.filter { p in
        let path = (p["path"] as? String).flatMap { $0.isEmpty ? nil : wsPath($0) }
        return scopes.contains { $0.matches(path: path, repo: puckRepo(p, path: path, treeRepos: treeRepos, defaultHost: defaultHost)) }
    }
}

private func openCenterWindows(_ openWindows: [OpenWindowScope]) -> [OpenWindowScope] {
    openWindows.filter {
        switch $0.target {
        case .mainCenter, .l1: return true
        case .terminal: return false
        }
    }
}

private func pickCenterTarget(from pool: [OpenWindowScope], keyTarget: OpenWindowScope.Target?) -> OpenWindowScope.Target? {
    if let k = keyTarget, pool.contains(where: { $0.target == k }) { return k }
    if pool.contains(where: { $0.target == .mainCenter }) { return .mainCenter }
    return pool.first?.target
}

/// Picks which open Center window should open on a clicked notification banner (or take an inline banner reply).
/// For project-bound pings: prefers a specifically-scoped matching Center window (key first, then main, then lowest L1 id),
/// then an all-projects Center window (key first, then main, then lowest L1 id). For project-less pings: key, main, then lowest L1 id.
func selectBannerTarget(ws: [String]?, pingHost: String? = nil, openWindows: [OpenWindowScope], keyTarget: OpenWindowScope.Target? = nil,
                        pucks: [[String: Any]], trees: [[String: Any]] = [], defaultHost: String = host) -> OpenWindowScope.Target? {
    let centers = openCenterWindows(openWindows)
    let targets = resolvePingWorkspaces(ws: ws, pingHost: pingHost, pucks: pucks, trees: trees, defaultHost: defaultHost)
    let matching: [OpenWindowScope] = targets.isEmpty ? centers : centers.filter { w in
        w.scope.isAll || targets.contains { w.scope.matches(path: $0.path, repo: $0.repo) }
    }
    guard !matching.isEmpty else { return nil }
    if !targets.isEmpty {
        let specific = matching.filter { !$0.scope.isAll }
        if !specific.isEmpty { return pickCenterTarget(from: specific, keyTarget: keyTarget) }
    }
    return pickCenterTarget(from: matching, keyTarget: keyTarget)
}

/// Picks which open Center window should open a clicked Desk round banner: prefers a window that actually has
/// decisions waiting (key first, then main Center, then lowest L1 id), falling back to key / main / first L1.
func selectRoundTarget(openWindows: [OpenWindowScope], keyTarget: OpenWindowScope.Target? = nil,
                       decisionCountFor: (OpenWindowScope) -> Int) -> OpenWindowScope.Target? {
    let centers = openCenterWindows(openWindows)
    guard !centers.isEmpty else { return nil }
    let withDecisions = centers.filter { decisionCountFor($0) > 0 }
    return pickCenterTarget(from: withDecisions.isEmpty ? centers : withDecisions, keyTarget: keyTarget)
}

func ago(_ d: Date) -> String {
    let s = Int(Date().timeIntervalSince(d))
    return s < 60 ? "now" : s < 3600 ? "\(s / 60)m ago" : s < 86400 ? "\(s / 3600)h ago" : "\(s / 86400)d ago"
}

/// A prompt you sent: ↑↓ walk them, ⌃R fuzzy-searches them.
struct Sent: Codable, Equatable { let t: String; let at: Date }

/// ⌃R matching: the query's letters in order, spaces ignored; runs and word starts score higher. Tries each start, keeps the best.
func fuzzy(_ q: String, _ t: String) -> (pos: [Int], score: Int)? {
    let lq = q.lowercased().filter { !$0.isWhitespace }.map(String.init), lt = t.map { $0.lowercased() }
    guard let first = lq.first else { return nil }
    var best: (pos: [Int], score: Int)?
    for s in lt.indices where lt[s] == first {  // ponytail: O(n²) per prompt, fine for 500 short ones
        var pos: [Int] = [], score = 0, prev = -2
        for j in s..<lt.count where pos.count < lq.count && lt[j] == lq[pos.count] {
            score += (j == prev + 1 ? 5 : 1) + (j == 0 || " \n\t/-_.!:".contains(lt[j - 1]) ? 3 : 0)
            pos.append(j); prev = j
        }
        if pos.count == lq.count, score > best?.score ?? -1 { best = (pos, score) }
    }
    return best
}

/// !! is the previous prompt, !$ its last word; only as whole words, so "now!!" and !4521 stay as typed.
func expandBang(_ v: String, _ last: String) -> String {
    let re = try! NSRegularExpression(pattern: #"(?<=^|\s)!([!$])(?=\s|$)"#), word = last.split(whereSeparator: \.isWhitespace).last.map(String.init) ?? ""
    var out = v as NSString
    for m in re.matches(in: v, range: NSRange(location: 0, length: out.length)).reversed() {
        out = out.replacingCharacters(in: m.range, with: out.substring(with: m.range(at: 1)) == "!" ? last : word) as NSString
    }
    return out as String
}

final class Run: ObservableObject {
    let id = UUID()
    let question: String
    let runHost: String
    var start = Date()  // var: the UI tests' runDemo backdates it
    @Published var picked: Int?  // the step shown under its line map
    @Published var status: String
    @Published var steps: [Step] = []
    @Published var live = ""
    @Published var stopping = false
    @Published var call = ""  // the latest tool call, Claude Code style: Bash(git status)
    @Published var thinking = false  // the status is a thinking phrase (Mulling…), not something the agent did
    @Published var plan: Plan?  // the agent's own task list, when it keeps one (TodoWrite, codex's todo list)
    var thinks: Bool { steps.isEmpty && live.isEmpty }  // nothing to show for it yet
    var approvals: [Approval] = []  // calls it was denied (chat.py's approval event), shown under its reply
    var pendingApproval: (card: Msg, decision: String)?
    var gotDone = false, checkIn = false, watch = false
    var delivery = "banner"  // check-in/watch delivery policy from autonomy.py gate ("banner" | "desk" | "board")
    var handOff: String?  // Gemini Live: the hand-off this spoken turn answers (its lines are read under it)
    /// Core.carryOn's turn, from the agent it carries on from. Its [console: …] doesn't open after a Basement key since their answer
    /// (`typed`: it'd take their keys), nor after a move to done (also what a draft after Esc or "No, tell it…" reads): named instead.
    var carry: Pointed?
    var superseded = false  // a newer message came in while it ran: its [console: …] opens, but arms nothing (Core.newerMessage)
    var answering: Answering?  // the chat question this turn answers: Sent once its reply came, else back with the reason
    var told: [String] = []  // the buttons this turn told Chief about (Core.acted, chat.py --done): back in the queue if it fails
    var meterStale = false  // Clear or a harness change mid-turn: its usage is the old conversation's, not the meter's
    var files: [ChatFile] = [], text = ""  // what it sent; a failed turn puts them back in the composer
    var spoken = false  // said out loud in voice mode: its files went with it from the stage's tray
    var model = ""  // the --model it was sent with: the picker can change mid-turn
    var fellBack = false  // a fallback event just set r.status: keep it visible across the immediate start event
    var open: URL?  // an [open: URL] from a reply block a later one replaced (text_reset)
    var textAt = Date.distantPast  // when its text last streamed: a step started since means the block was commentary, not the reply
    var turnId: String?  // chat.py's id for it (its "turn" event): followed again after a dropped connection or a relaunch
    var refollows = 0  // times followed again since the connection dropped, without a new event since
    var applied = 0, seen = 0  // the turn's events handled so far, and those the current follow has sent: a refollow skips what's applied
    var resumed = false  // picked up at launch, not sent from this one
    let startUptime = ProcessInfo.processInfo.systemUptime
    var turnMs: Int?, firstTokenMs: Int?, firstTtsMs: Int?
    var voiceVia = "typed"
    init(_ q: String, on h: String = host) { question = q; runHost = h; status = "Connecting to \(hostDisplayName(h))" }
    /// Its reply's message, with the record of what it did: the steps, all of them over, and when it ran.
    func reply(_ body: String, ok: Bool) -> Msg {
        let m = Msg(.greenlight, body), now = Date()
        m.steps = steps.map { $0.closed(ok: ok && !stopping, at: now) }
        m.start = start; m.duration = now.timeIntervalSince(start); m.failed = !ok
        return m
    }
}

/// The agent's task list as chat.py's plan event has it: eta is seconds left at `at`, from this turn's own pace (nil without one).
struct Plan: Equatable {
    var done: Int, total: Int, title: String, eta: Double?, at: Date
}

/// Time left, coarse: never seconds (a pace from a few items isn't that precise), nothing once it's run out.
func timeLeft(_ s: Double) -> String? {
    guard s > 0 else { return nil }
    return s < 45 ? "under a minute left" : s < 90 ? "about a minute left" : s < 1200 ? "about \(Int((s / 60).rounded())) min left" : "over 20 min left"
}

/// The live byline under a run's status: the plan's progress, its time left, and what just finished (✓ or ✗ and its title).
/// lead (voice mode's stage, whose title is only a wait word): first what's happening now, the steps done when there's no plan,
/// and no time left (the stage only redraws on events).
/// Only what the agent's events say: no filler, no time left without a plan that's paced itself.
func byline(_ r: Run, now: Date, lead: Bool) -> String {
    let fin = r.steps.filter { !$0.isRunning }, failed = fin.filter { $0.ok == false }.count
    var parts = [String]()
    if lead {
        let plan = r.plan.flatMap { $0.title.isEmpty || $0.done >= $0.total ? nil : $0.title }
        parts.append(r.steps.last { $0.isRunning }?.title ?? (r.thinking ? plan ?? "Thinking" : r.status))  // parallel calls: the newest still going
    }
    if let p = r.plan, p.total > 0 { parts.append("\(p.done) of \(p.total) tasks done") }
    else if lead && !fin.isEmpty { parts.append("\(fin.count) step\(fin.count == 1 ? "" : "s") done" + (failed > 0 ? ", \(failed) failed" : "")) }
    // the time left only where the clock redraws it (the card); the stage changes only on events, where it would go stale
    if !lead, let p = r.plan, let e = p.eta, let left = timeLeft(e - now.timeIntervalSince(p.at)) { parts.append(left) }
    if let l = fin.max(by: { ($0.end ?? $0.start) < ($1.end ?? $1.start) }), !(lead && parts.first == l.title) {
        let mark = l.ok == true ? "✓" : l.ok == false ? "✗" : "·"
        parts.append("\(mark) \(l.title.count > 40 ? l.title.prefix(39) + "…" : l.title)")
    }
    return parts.filter { !$0.isEmpty }.joined(separator: " · ")
}

// MARK: verbose activity

/// One line of verbose activity (Settings › Chat & voice › Verbose activity).
struct FeedLine: Identifiable {
    enum Kind { case status, call, input, output, failed, think, said, agent, move, action }
    /// Who it's from, for the log's filter: Chief's own turn, the workspaces' agents, or Greenlight's moves and buttons.
    enum Src: String, CaseIterable { case chief = "Chief", agents = "Agents", greenlight = "Greenlight" }
    let id = UUID()
    let ts: Date, src: Src, who: String, kind: Kind
    var text: String
}

/// The verbose live log: what's actually happening, newest last. Chief's turn in full (every call's whole input and output, its
/// thinking), each workspace agent's state, tool and last words (from the 5s snapshot), and Greenlight's moves (a workspace's
/// lifecycle step moving, the dashboard's buttons). In memory only; Core fills it only while the setting is on.
final class Feed: ObservableObject {
    static let cap = 400, thinkCap = 4000
    @Published private(set) var lines: [FeedLine] = []
    @Published var only: FeedLine.Src? = nil  // the log's filter; nil: everything
    @Published var open = true  // the chat's log expanded, or just its header and newest line
    @Published var paused = false  // the log stops following the newest line, to read (no @State: see the top of the file)
    @Published var unfolded = Set<UUID>()  // long lines clicked open in full
    var shown: [FeedLine] { only.map { o in lines.filter { $0.src == o } } ?? lines }
    func add(_ src: FeedLine.Src, _ who: String, _ kind: FeedLine.Kind, _ text: String, at: Date = Date()) {
        if let l = lines.last, l.src == src, l.who == who, l.kind == kind {
            if kind == .think { lines[lines.count - 1].text = String((l.text + text).suffix(Self.thinkCap)); return }  // thinking streams in deltas: one line per stretch
            if kind == .status && l.text == text { return }
        }
        let t = kind == .think ? text : text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
        lines.append(FeedLine(ts: at, src: src, who: who, kind: kind, text: t))
        if lines.count > Self.cap { lines.removeFirst(lines.count - Self.cap) }
    }
    func clear() { lines = []; unfolded = [] }
}

/// What the feed watches in one workspace from dash.py's snapshot: its agent, and its place in the lifecycle.
struct Watched: Equatable { var agent = "", type = "", tool = "", input = "", last = "", state = "", step = "", owner = "", action = "" }
func watchedOf(_ p: [String: Any]) -> Watched {
    let a = p["agent"] as? [String: Any] ?? [:], s = { (d: [String: Any], k: String) in d[k] as? String ?? "" }
    return Watched(agent: s(a, "state"), type: s(a, "type"), tool: s(a, "tool"), input: s(a, "input"), last: s(a, "last"),
                   state: s(p, "state"), step: s(p, "step"), owner: s(p, "owner"), action: s(p, "action"))
}
/// One snapshot against the last, as feed lines (src, who, kind, text). No last snapshot (launch, or the setting just turned on):
/// nothing, what's already so isn't news.
func feedDiff(_ old: [String: Watched]?, _ pucks: [[String: Any]]) -> (now: [String: Watched], lines: [(FeedLine.Src, String, FeedLine.Kind, String)]) {
    var now = [String: Watched]()
    for p in pucks { if let n = p["name"] as? String { now[n] = watchedOf(p) } }
    guard let old else { return (now, []) }
    var out = [(FeedLine.Src, String, FeedLine.Kind, String)]()
    let word = ["working": "working", "waiting": "waiting on you", "done": "finished", "idle": "idle", "none": "no agent"]
    for n in now.keys.sorted() {
        let w = now[n]!, agent = w.type.isEmpty ? "agent" : w.type
        guard let o = old[n] else {
            out.append((.greenlight, n, .move, "on the board: \(w.state), \(w.step) (waits on \(w.owner))" + (w.action.isEmpty ? "" : " · \(w.action)")))
            continue
        }
        if (o.state, o.step, o.owner) != (w.state, w.step, w.owner) {
            out.append((.greenlight, n, .move, "\(o.state) → \(w.state), \(o.step == w.step ? w.step : "\(o.step) → \(w.step)") (waits on \(w.owner))" + (w.action.isEmpty ? "" : " · \(w.action)")))
        }
        if o.agent != w.agent, !w.agent.isEmpty { out.append((.agents, n, .agent, "\(agent) \(word[w.agent] ?? w.agent)")) }
        if w.agent == "working", !w.tool.isEmpty, (o.tool, o.input) != (w.tool, w.input) { out.append((.agents, n, .call, "\(w.tool)(\(w.input))")) }
        if o.last != w.last, !w.last.isEmpty { out.append((.agents, n, .said, String(w.last.suffix(300)))) }
    }
    for n in old.keys.sorted() where now[n] == nil { out.append((.greenlight, n, .move, "off the board")) }
    return (now, out)
}

func fmt(_ t: TimeInterval) -> String {
    let s = Int(t.rounded())
    return s < 60 ? "\(s)s" : String(format: "%d:%02d", s / 60, s % 60)
}

func shellQuote(_ s: String) -> String {
    var out = "'"
    for scalar in s.unicodeScalars {
        if scalar == "'" { out += "'\\''" } else { out.unicodeScalars.append(scalar) }
    }
    out += "'"
    return out
}

/// Open in editor's way into a workspace: the folder itself on this Mac; on a remote host Zed's cli takes ssh://host/path,
/// VS Code and Cursor their vscode-remote URL (VS Code asks once whether to let it open), the path percent-encoded.
enum EditorOpen: Equatable { case folder(String), zedCLI(String), url(URL) }
func editorOpen(bid: String, host: String, cwd: String) -> EditorOpen? {
    guard !cwd.isEmpty else { return nil }
    if host.isEmpty || host == "local" { return .folder(cwd) }
    guard let path = cwd.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) else { return nil }
    if bid == "dev.zed.Zed" { return .zedCLI("ssh://\(host)\(path)") }
    return URL(string: "\(bid == "com.microsoft.VSCode" ? "vscode" : "cursor")://vscode-remote/ssh-remote+\(host)\(path)").map(EditorOpen.url)
}
/// Lexical POSIX path normalizer (never touches the local Mac filesystem, so remote Linux paths like /tmp stay /tmp).
/// Expands leading `~/` only when `localHome` is non-nil (local host). Rejects `..` segments and control characters.
func normalizePosixPath(_ raw: String, cwd: String = "", localHome: String? = nil) -> String? {
    guard !raw.isEmpty, raw.count <= 500, !raw.unicodeScalars.contains(where: { $0.value < 0x20 || $0.value == 0x7f }) else { return nil }
    var p = raw
    if p == "~" || p.hasPrefix("~/") {
        guard let home = localHome, !home.isEmpty else { return nil }
        p = p == "~" ? home : (home.hasSuffix("/") ? home + p.dropFirst(2) : home + "/" + p.dropFirst(2))
    } else if !p.hasPrefix("/") {
        guard cwd.hasPrefix("/") else { return nil }
        p = cwd.hasSuffix("/") ? cwd + p : cwd + "/" + p
    }
    var parts = [Substring]()
    for seg in p.split(separator: "/", omittingEmptySubsequences: true) {
        if seg == "." { continue }
        if seg == ".." { return nil }
        parts.append(seg)
    }
    return "/" + parts.joined(separator: "/")
}
/// Local machine hostnames (lowercased: full, short, and `<short>.local`) used to match RFC 8089 `file://<host>/path` URIs on local panes.
func currentLocalHostNames() -> Set<String> {
    var buf = [CChar](repeating: 0, count: 256)
    guard gethostname(&buf, 255) == 0 else { return [] }
    return normalizedFileHostAliases([String(cString: buf)])
}
private func stripTrailingHostDot(_ s: String) -> String {
    s.hasSuffix(".") && !s.hasSuffix("..") ? String(s.dropLast()) : s
}
private func isIPv4HostLiteral(_ s: String) -> Bool {
    let parts = s.split(separator: ".", omittingEmptySubsequences: false)
    return parts.count == 4 && parts.allSatisfy { p in
        !p.isEmpty && p.count <= 3 && p.allSatisfy(\.isASCII) && p.allSatisfy(\.isNumber) && (Int(p).map { (0...255).contains($0) } ?? false)
    }
}
private func normalizedFileHostAliases(_ names: [String]) -> Set<String> {
    var out = Set<String>()
    for name in names {
        let h = stripTrailingHostDot(name.trimmingCharacters(in: .whitespacesAndNewlines).lowercased())
        guard !h.isEmpty else { continue }
        out.insert(h)
        if !isIPv4HostLiteral(h), let short = h.split(separator: ".").first.map(String.init), !short.isEmpty {
            out.insert(short)
            out.insert(short + ".local")
        }
    }
    return out
}
private func isValidFileURIHost(_ host: String) -> Bool {
    guard !host.isEmpty, host.count <= 255, !host.contains(".."),
          !host.hasPrefix("."), !host.hasSuffix("."),
          !host.hasPrefix("-"), !host.hasSuffix("-"),
          !host.hasPrefix("_"), !host.hasSuffix("_") else { return false }
    return host.unicodeScalars.allSatisfy { s in
        (s.value >= 0x30 && s.value <= 0x39)
        || (s.value >= 0x61 && s.value <= 0x7a)
        || s.value == 0x2d || s.value == 0x2e || s.value == 0x5f
    }
}
private func isAllowedFileURIHost(_ uriHost: String, paneHost: String, localHosts: Set<String>?) -> Bool {
    if uriHost.isEmpty || uriHost == "localhost" || uriHost == "localhost.localdomain" || uriHost == "127.0.0.1" { return true }
    if isLocalHost(paneHost) { return normalizedFileHostAliases(Array(localHosts ?? currentLocalHostNames())).contains(uriHost) }
    var target = paneHost.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if let at = target.lastIndex(of: "@") { target = String(target[target.index(after: at)...]) }
    if let colon = target.firstIndex(of: ":") { target = String(target[..<colon]) }
    target = stripTrailingHostDot(target)
    guard !target.isEmpty else { return false }
    if uriHost == target { return true }
    guard !isIPv4HostLiteral(target), !isIPv4HostLiteral(uriHost),
          let tShort = target.split(separator: ".").first,
          let uShort = uriHost.split(separator: ".").first,
          tShort == uShort else { return false }
    return !target.contains(".") || !uriHost.contains(".") || target == "\(tShort).local" || uriHost == "\(uShort).local"
}
/// Validates and extracts a POSIX path from a standard RFC 8089 `file://` URI for `.openFile`.
/// Accepts empty host, `localhost`/`127.0.0.1`, this Mac's hostname (local panes), or the pane's remote host
/// (exact match, or short-name / `<short>.local` match for non-IP hostnames). Rejects non-`file:` schemes,
/// userinfo, ports, backslashes, UNC `file:////...` paths, traversal (`..` / `%2e%2e`), encoded slashes (`%2f` / `%5c`), and control bytes.
func parseOpenFileURI(_ raw: String, paneHost: String, localHosts: Set<String>? = nil) -> String? {
    guard raw.lowercased().hasPrefix("file://"), !raw.contains("\\") else { return nil }
    let afterScheme = raw.dropFirst(7)
    let endOfPath = afterScheme.firstIndex(where: { $0 == "?" || $0 == "#" }) ?? afterScheme.endIndex
    let authorityAndPath = afterScheme[..<endOfPath]
    guard let firstSlash = authorityAndPath.firstIndex(of: "/") else { return nil }
    let rawHost = String(authorityAndPath[..<firstSlash])
    let rawPath = String(authorityAndPath[firstSlash...])
    guard !rawPath.hasPrefix("//") else { return nil }
    if !rawHost.isEmpty {
        let hostNorm = stripTrailingHostDot(rawHost.lowercased())
        guard isValidFileURIHost(hostNorm), isAllowedFileURIHost(hostNorm, paneHost: paneHost, localHosts: localHosts) else { return nil }
    }
    var segments = [String]()
    for seg in rawPath.dropFirst().split(separator: "/", omittingEmptySubsequences: false) {
        guard let dec = String(seg).removingPercentEncoding else { return nil }
        if dec == ".." || dec.contains("/") || dec.contains("\\")
            || dec.unicodeScalars.contains(where: { $0.value < 0x20 || $0.value == 0x7f }) { return nil }
        segments.append(dec)
    }
    return "/" + segments.joined(separator: "/")
}
/// Open a specific file (and optional line/col) in Zed, VS Code or Cursor, locally or over SSH.
func editorOpenFile(bid: String, host: String, path: String, line: Int? = nil, col: Int? = nil) -> EditorOpen? {
    guard let norm = normalizePosixPath(path) else { return nil }
    let ln = line.flatMap { (1...1_000_000).contains($0) ? $0 : nil }
    let cl = ln != nil ? col.flatMap { (1...10_000).contains($0) ? $0 : nil } : nil
    let loc = ln.map { cl != nil ? ":\($0):\(cl!)" : ":\($0)" } ?? ""
    if host.isEmpty || host == "local" {
        if bid == "dev.zed.Zed" { return .zedCLI(norm + loc) }
        guard let enc = norm.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) else { return nil }
        return URL(string: "\(bid == "com.microsoft.VSCode" ? "vscode" : "cursor")://file\(enc)\(loc)").map(EditorOpen.url)
    }
    guard let enc = norm.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) else { return nil }
    if bid == "dev.zed.Zed" { return .zedCLI("ssh://\(host)\(enc)\(loc)") }
    return URL(string: "\(bid == "com.microsoft.VSCode" ? "vscode" : "cursor")://vscode-remote/ssh-remote+\(host)\(enc)\(loc)").map(EditorOpen.url)
}
/// A dropped or pasted file's name where the pane's shell runs: a fresh tag first, plain characters only, never a dotfile.
func droppedFileName(_ raw: String, tag: String = String(UUID().uuidString.prefix(8))) -> String {
    let name = String(raw.replacingOccurrences(of: #"[^\w.-]"#, with: "_", options: .regularExpression).prefix(80))
    return "\(tag)-\(name.isEmpty || name.hasPrefix(".") ? "file" + name : name)"
}

func kfmt(_ n: Int) -> String { n >= 1_000_000 ? String(format: "%.1fM", Double(n) / 1e6) : n >= 1000 ? "\(n / 1000)k" : "\(n)" }

/// Greenlight's markdown → AttributedString, with bare URLs made clickable (bounded NSCache avoids re-running regex
/// and markdown parsing across up to 300 chat messages on every keystroke/tick).
private final class MDAttrBox { let value: AttributedString; init(_ v: AttributedString) { value = v } }
private let mdLinkRegex = try! NSRegularExpression(pattern: #"(?<![(<\[])(https?://[^\s)>\]]+)"#)
nonisolated(unsafe) private let mdCache: NSCache<NSString, MDAttrBox> = {
    let c = NSCache<NSString, MDAttrBox>()
    c.countLimit = 512
    return c
}()

func md(_ s: String, cache: Bool = true) -> AttributedString {
    if s.isEmpty { return AttributedString() }
    let key = s as NSString
    if cache, let hit = mdCache.object(forKey: key) { return hit.value }
    let linked: String
    if s.contains("http://") || s.contains("https://") {
        let range = NSRange(s.startIndex..., in: s)
        linked = mdLinkRegex.stringByReplacingMatches(in: s, range: range, withTemplate: "<$1>")
    } else {
        linked = s
    }
    let out = (try? AttributedString(markdown: linked, options: .init(interpretedSyntax: .inlineOnlyPreservingWhitespace))) ?? AttributedString(s)
    if cache && s.utf8.count <= 16_384 { mdCache.setObject(MDAttrBox(out), forKey: key) }
    return out
}

/// Incremental markdown for streaming Chief replies: freezes completed paragraphs in `mdCache`
/// and parses only the active trailing paragraph without polluting `mdCache`.
func mdStreaming(_ s: String) -> AttributedString {
    if s.isEmpty { return AttributedString() }
    guard let split = s.range(of: "\n\n", options: .backwards) else {
        return md(s, cache: false)
    }
    var head = md(String(s[..<split.upperBound]), cache: true)
    let tail = s[split.upperBound...]
    if !tail.isEmpty { head.append(md(String(tail), cache: false)) }
    return head
}

// MARK: "All clear until …" Desk status, menu bar mark & check-in telemetry (#650)

/// One-line Desk status state shown in the menu bar glance and Center's top bar.
enum DeskStatusState: String, Equatable {
    case clear
    case roundPending = "round"
    case bannerWaiting = "banner"
}

/// Summary of when Chief will next need you, driven by the Desk's next round, interrupt budget, and open banners.
struct DeskStatus: Equatable {
    let state: DeskStatusState
    let line: String
    let detail: String
    let nextRound: String?
    let awayUntil: String?
    let workingCount: Int
    let roundDecisions: Int
    let bannerWaiting: Int
    let budgetLeft: Int?
    let budgetTotal: Int

    static let empty = DeskStatus(state: .clear, line: "All clear", detail: "", nextRound: nil, awayUntil: nil,
                                  workingCount: 0, roundDecisions: 0, bannerWaiting: 0, budgetLeft: nil, budgetTotal: -1)
}

/// Human-readable label for a ping kind token, used when a banner explains why it couldn't wait (#650).
func pingKindPhrase(_ kind: String) -> String? {
    let k = kind.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    switch k {
    case "", "other", "custom": return nil
    case "ci-outage": return "CI outage"
    case "forge-outage": return "forge outage"
    case "automation-failed": return "automation failed"
    case "auth-outage": return "auth outage"
    case "agent-stuck": return "agent stuck"
    case "agent-stalled": return "agent stalled"
    case "agent-waiting": return "agent waiting"
    case "agent-finished": return "agent finished"
    case "audit-blocked": return "audit blocked"
    case "merge-held": return "merge held"
    case "task-due": return "task due"
    case "task-stalled": return "task stalled"
    case "review-verdict": return "review verdict"
    case "review-request": return "review request"
    case "keep-draft": return "draft check"
    case "check-in": return "check-in"
    case "watch": return "watch check"
    case "terminal": return "terminal alert"
    case "auto-run": return "auto-run alert"
    default:
        let words = k.replacingOccurrences(of: "_", with: " ").replacingOccurrences(of: "-", with: " ")
        return words.isEmpty ? nil : words
    }
}

/// Builds the full and short reason why a banner couldn't wait for the next Desk round (#650).
/// Returns nil for scheduled rounds, briefs, away summaries, reply receipts, or when no Desk promise is active.
func bannerBreakReason(pingKind: String, subtitle: String?, alwaysInterrupt: Bool, budgetUsed: Int?,
                       budgetTotal: Int, isPane: Bool, nextRound: String?, hasRounds: Bool) -> (banner: String, short: String)? {
    if let subtitle, !subtitle.isEmpty { return nil }
    let excluded: Set<String> = ["round", "morning-brief", "eod-handoff", "away-summary", "expired"]
    if excluded.contains(pingKind) { return nil }
    let phrase = pingKindPhrase(pingKind)
    if alwaysInterrupt {
        let banner = phrase.map { "Couldn’t wait: \($0) (always interrupts)" } ?? "Couldn’t wait: always interrupts"
        let short = phrase ?? "always interrupts"
        return (banner, short)
    }
    if let used = budgetUsed, budgetTotal > 0 {
        let countTag = "\(used)/\(budgetTotal) today"
        let until = nextRound.map { " for \($0)" } ?? ""
        let banner = phrase.map { "Couldn’t wait\(until): \($0) (\(countTag))" } ?? "Couldn’t wait\(until) (\(countTag))"
        let short = phrase ?? "interrupt \(countTag)"
        return (banner, short)
    }
    guard hasRounds, let nextRound else { return nil }
    if isPane {
        let label = phrase ?? "terminal alert"
        return ("Couldn’t wait for \(nextRound): \(label)", label)
    }
    if let phrase {
        return ("Couldn’t wait for \(nextRound): \(phrase)", phrase)
    }
    return ("Couldn’t wait for the \(nextRound) round", "urgent banner")
}

/// Computes the one-line "All clear until …" / "N decisions in the HH:MM round" / banner waiting status (#650).
func deskStatus(workingCount: Int, bannerWaiting: Int, topBannerShortReason: String?, topBannerReason: String?,
                roundDecisions: Int, pendingRoundSlot: String?, pendingRoundSettled: Int,
                nextRound: String?, budgetLeft: Int?, budgetTotal: Int, awayUntil: String?, quiet: Bool) -> DeskStatus {
    let working = max(0, workingCount)
    let banners = max(0, bannerWaiting)
    let pendingDecisions = max(0, roundDecisions)
    let workingSuffix = working > 0 ? " · \(working) working" : ""

    let budgetDetail: String = {
        if quiet { return "Quiet is on — banners are silenced, items wait in the queue." }
        if let away = awayUntil { return "Away hours until \(away) — only always-interrupt alerts can break in." }
        if budgetTotal == 0 { return "Rounds only — only always-interrupt alerts can break in." }
        if let left = budgetLeft, budgetTotal > 0 {
            if left == 0 {
                return "Daily interrupt budget used (\(budgetTotal)/\(budgetTotal)) — only always-interrupt alerts until \(nextRound ?? "tomorrow")."
            }
            return "\(left) of \(budgetTotal) urgent \(left == 1 ? "interrupt" : "interrupts") left today."
        }
        return nextRound.map { "Next Desk round at \($0)." } ?? "Scheduled Desk rounds are off."
    }()

    if banners > 0 {
        let short = topBannerShortReason?.trimmingCharacters(in: .whitespacesAndNewlines)
        let hasShort = short.map { !$0.isEmpty } ?? false
        let head = banners == 1 ? "Needs you" : "\(banners) need you"
        let line = hasShort ? "\(head) · \(short!)" : "\(head)\(workingSuffix)"
        let full = topBannerReason?.trimmingCharacters(in: .whitespacesAndNewlines)
        let detail = (full.map { !$0.isEmpty } == true ? full! : budgetDetail)
        return DeskStatus(state: .bannerWaiting, line: line, detail: detail, nextRound: nextRound, awayUntil: awayUntil,
                          workingCount: working, roundDecisions: pendingDecisions, bannerWaiting: banners,
                          budgetLeft: budgetLeft, budgetTotal: budgetTotal)
    }

    if let slot = pendingRoundSlot, !slot.isEmpty {
        let slotTime = slot.split(separator: " ").last.map(String.init) ?? slot
        if pendingDecisions > 0 {
            let line = "\(pendingDecisions) \(pendingDecisions == 1 ? "decision" : "decisions") in the \(slotTime) round"
            return DeskStatus(state: .roundPending, line: line, detail: budgetDetail, nextRound: slotTime, awayUntil: awayUntil,
                              workingCount: working, roundDecisions: pendingDecisions, bannerWaiting: 0,
                              budgetLeft: budgetLeft, budgetTotal: budgetTotal)
        }
        if pendingRoundSettled > 0 {
            let line = "\(slotTime) round · \(pendingRoundSettled) settled without you"
            return DeskStatus(state: .roundPending, line: line, detail: budgetDetail, nextRound: slotTime, awayUntil: awayUntil,
                              workingCount: working, roundDecisions: 0, bannerWaiting: 0,
                              budgetLeft: budgetLeft, budgetTotal: budgetTotal)
        }
    }

    if pendingDecisions > 0 {
        let noun = pendingDecisions == 1 ? "decision" : "decisions"
        let line: String
        if let next = nextRound {
            line = "\(pendingDecisions) \(noun) in the \(next) round"
        } else if let away = awayUntil {
            line = "\(pendingDecisions) \(noun) waiting · away until \(away)"
        } else {
            line = "\(pendingDecisions) \(noun) on the Desk\(workingSuffix)"
        }
        return DeskStatus(state: .roundPending, line: line, detail: budgetDetail, nextRound: nextRound, awayUntil: awayUntil,
                          workingCount: working, roundDecisions: pendingDecisions, bannerWaiting: 0,
                          budgetLeft: budgetLeft, budgetTotal: budgetTotal)
    }

    let until = nextRound ?? awayUntil
    let line = until.map { "All clear until \($0)\(workingSuffix)" } ?? "All clear\(workingSuffix)"
    return DeskStatus(state: .clear, line: line, detail: budgetDetail, nextRound: until, awayUntil: awayUntil,
                      workingCount: working, roundDecisions: 0, bannerWaiting: 0,
                      budgetLeft: budgetLeft, budgetTotal: budgetTotal)
}

/// A machine that stopped answering: what its agents ask can't reach you, so silence proves nothing until it's back.
struct LostHost: Equatable { let key: String; let name: String; let since: Date; let working: Int }
/// A machine we haven't confirmed answering yet (connecting at launch, after wake, or during a brief drop).
struct HostRef: Equatable { let key: String; let name: String }

/// Something you asked to be told about, and your note (a snapshot's `asked`).
struct AskedTell: Equatable, Identifiable {
    let id: String, text: String, note: String, path: String, host: String, mr: String, mrHost: String
    var key: String { "\(hostNorm(host))|\(id)" }
    init?(_ o: [String: Any], host h: String) {
        guard let id = o["id"] as? String, !id.isEmpty, let text = o["text"] as? String else { return nil }
        self.id = id; note = o["note"] as? String ?? ""; path = o["path"] as? String ?? ""
        mr = o["mr"] as? String ?? ""; mrHost = o["mr_host"] as? String ?? ""
        let what = text.hasPrefix("Tell me when ") ? String(text.dropFirst(13)) : text
        self.text = what
        host = (o["_runHost"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? h
    }

    static func shortMR(_ mr: String) -> String {
        guard let idx = mr.lastIndex(where: { $0 == "#" || $0 == "!" }),
              idx < mr.endIndex,
              mr[mr.index(after: idx)...].allSatisfy(\.isNumber),
              mr.distance(from: idx, to: mr.endIndex) > 1 else { return "" }
        return String(mr[idx...])
    }

    /// Disambiguates same-text asks (e.g. a reused workspace with active watches on two PRs) by appending their PR ref (and forge host when the ref collides).
    static func displayLabels(for rows: [AskedTell]) -> [String: String] {
        var textCounts: [String: Int] = [:]
        var shortCounts: [String: Int] = [:]
        var mrCounts: [String: Int] = [:]
        for r in rows {
            textCounts[r.text, default: 0] += 1
            let s = shortMR(r.mr)
            if !s.isEmpty { shortCounts["\(r.text)\0\(s)", default: 0] += 1 }
            if !r.mr.isEmpty { mrCounts["\(r.text)\0\(r.mr)", default: 0] += 1 }
        }
        var out: [String: String] = [:]
        for r in rows {
            if (textCounts[r.text] ?? 0) > 1, !r.mr.isEmpty {
                let s = shortMR(r.mr)
                let tag: String
                if !s.isEmpty && (shortCounts["\(r.text)\0\(s)"] ?? 0) == 1 { tag = s }
                else if !r.mrHost.isEmpty && (mrCounts["\(r.text)\0\(r.mr)"] ?? 0) > 1 { tag = "\(r.mr) · \(r.mrHost)" }
                else { tag = r.mr }
                out[r.key] = "\(r.text) (\(tag))"
            } else {
                out[r.key] = r.text
            }
        }
        return out
    }
}

/// What the notification of a question says: the question as its title when it fits there, its workspace/MR scope, and what greenlight would pick.
func bannerWords(_ q: Question, name: String) -> (title: String, body: String) {
    let (mr, text) = q.label, pick = q.suggest.map { "I’d say “\($0.choice)”." }
    guard let pick else { return (name, q.text) }
    let scope: String? = q.about.map { ws in mr.map { "\(ws) \($0)" } ?? ws }
        ?? q.ws.flatMap { $0.isEmpty ? nil : $0.joined(separator: ", ") }
    let fits = text.count <= 48 && !text.contains(where: \.isNewline)
    return fits
        ? (text, scope.map { "\($0) · \(pick)" } ?? pick)
        : (scope ?? q.title(name), "\(text)\n\(pick)")
}

/// The answers a question's notification offers itself, the suggested one first. macOS shows two at most, so three or more get none:
/// a click shows them all.
func bannerAnswers(_ q: Question) -> [String] {
    guard (1...2).contains(q.options.count) else { return [] }
    guard let s = q.suggest?.choice, q.options.contains(s) else { return q.options }
    return [s] + q.options.filter { $0 != s }
}

/// One meaning per menu bar mark state (#650): lit means agents are working; needs-you appears only when a banner-level item waits;
/// lost means a machine stopped answering, and wins over both (the count still says how many need you).
enum MenuBarMarkState: Equatable {
    case idle
    case lit
    case needs(working: Bool)
    case lost

    var token: String {
        switch self {
        case .idle: return "idle"
        case .lit: return "lit"
        case .needs: return "needs"
        case .lost: return "lost"
        }
    }
    var isWorking: Bool {
        switch self {
        case .idle, .lost: return false
        case .lit: return true
        case .needs(let working): return working
        }
    }
    var needsYou: Bool {
        if case .needs = self { return true }
        return false
    }
}

func menuBarMarkState(agentsWorking: Bool, bannerWaiting: Int, lost: Bool = false) -> MenuBarMarkState {
    if lost { return .lost }
    if bannerWaiting > 0 { return .needs(working: agentsWorking) }
    return agentsWorking ? .lit : .idle
}

func menuBarTitle(devName: String?, chiefElapsed: String?, bannerWaiting: Int) -> String {
    let dev = devName.map { " " + ($0.count > 18 ? String($0.prefix(17)) + "…" : $0) } ?? ""
    if let elapsed = chiefElapsed {
        return dev + (bannerWaiting > 0 ? " \(elapsed) · \(bannerWaiting)" : " \(elapsed)")
    }
    return dev + (bannerWaiting > 0 ? " \(bannerWaiting)" : "")
}

/// Change-detection key for the status bar icon and fixed/variable width; includes whether `badgeCount` is zero even when `.lost` masks `.needs`.
func menuBarStatusKey(markState: MenuBarMarkState, chiefRunning: Bool, badgeCount: Int) -> String {
    "\(markState)|\(chiefRunning)|\(badgeCount == 0)"
}

/// Tracks user check-ins (glance opens and app activations) to measure check-ins per day and short no-action checks (#650).
struct CheckInSession: Equatable {
    let via: String
    let state: String
    let startedAt: Date
    var acted: Bool = false
}

struct CheckInRecord: Equatable {
    let via: String
    let state: String
    let secs: Double
    let acted: Bool
}

struct CheckInTracker {
    private(set) var current: CheckInSession?

    mutating func begin(via: String, state: DeskStatusState, at now: Date = Date()) -> CheckInRecord? {
        // Opening Glance activates the app immediately after; keep the glance session instead of splitting into a duplicate app session.
        if via == "app", let cur = current, cur.via == "glance" { return nil }
        let previous = end(at: now)
        current = CheckInSession(via: via, state: state.rawValue, startedAt: now)
        return previous
    }

    mutating func noteAction() {
        current?.acted = true
    }

    mutating func end(via: String? = nil, at now: Date = Date()) -> CheckInRecord? {
        guard let cur = current else { return nil }
        if let via, cur.via != via { return nil }
        current = nil
        let raw = max(0.0, min(86_400.0, now.timeIntervalSince(cur.startedAt)))
        let secs = (raw * 10).rounded() / 10
        return CheckInRecord(via: cur.via, state: cur.state, secs: secs, acted: cur.acted)
    }
}


