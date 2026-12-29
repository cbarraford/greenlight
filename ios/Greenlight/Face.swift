import SwiftUI
import WidgetKit

/// What the widget knows: how many answers are needed, and what the longest-waiting one holds up.
struct Glance: Hashable {
    /// One host's part of it, kept for when that host isn't answering.
    struct Known: Codable, Hashable { var count: Int, about: String?, asked: Double, at: Date }

    var paired = true
    var count: Int?     // nil: no host has ever answered
    var about: String?
    var asOf: Date?     // the oldest part's time, when a host isn't answering now

    /// `was`: what each host last said. `now`: the hosts asked just now, nil for one that didn't answer.
    static func look(_ now: [(host: Host, questions: [Question]?)], was: [String: Known], at: Date = .now) -> (glance: Glance, known: [String: Known]) {
        var known: [String: Known] = [:], glance = Glance(paired: !now.isEmpty)
        for (host, open) in now {
            if let open {
                let first = open.min { $0.asked < $1.asked }
                known[host.device] = Known(count: open.count, about: first?.about, asked: first?.asked ?? 0, at: at)  // not .infinity: JSON has none, and the widget keeps this in a file
            } else if let old = was[host.device] {
                known[host.device] = old
                glance.asOf = min(glance.asOf ?? old.at, old.at)
            } else {
                glance.asOf = glance.asOf ?? at
            }
        }
        glance.add(known)
        return (glance, known)
    }

    /// The pairings can't be read, as before the first unlock: that isn't having none. What was known, as of then.
    static func unread(was: [String: Known]) -> Glance {
        var glance = Glance(asOf: was.values.map(\.at).min())
        glance.add(was)
        return glance
    }

    /// Asks the hosts, and keeps what they say for next time. `hosts` is nil when the pairings can't be read.
    static func ask(_ hosts: [Host]?, file: URL = .cachesDirectory.appending(path: "known.json")) async -> Glance {
        let was = (try? Data(contentsOf: file)).flatMap { try? JSONDecoder().decode([String: Known].self, from: $0) } ?? [:]
        guard let hosts else { return unread(was: was) }
        let (glance, known) = look(await API.questions(hosts), was: was)
        try? JSONEncoder().encode(known).write(to: file, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        return glance
    }

    private mutating func add(_ known: [String: Known]) {
        if !known.isEmpty { count = known.values.reduce(0) { $0 + $1.count } }
        about = known.values.filter { $0.count > 0 }.min { $0.asked < $1.asked }?.about
    }

    var words: String {
        guard paired else { return "Pair a host" }
        guard let count else { return "Can't reach your host" }
        return count == 0 ? "Nothing needs you" : count == 1 ? "1 answer needed" : "\(count) answers needed"
    }
    var detail: String? {
        if !paired { return "Open Greenlight to start" }
        if count == nil { return "Check that Tailscale is on" }
        if let asOf { return "As of \(asOf.formatted(date: Calendar.current.isDateInToday(asOf) ? .omitted : .abbreviated, time: .shortened))" }
        return about.map { "\($0) is waiting" }
    }
}

/// The widget at each size it comes in.
struct Face: View {
    let glance: Glance, family: WidgetFamily

    var body: some View {
        switch family {
        case .accessoryInline: Text(glance.words)
        case .accessoryCircular:
            ZStack {
                AccessoryWidgetBackground()
                if let n = glance.count, n > 0 { Text("\(n)").type(DS.TypeRole.titleLg) } else { Icon(glance.count == 0 ? "check" : "alert", 20) }
            }
            .accessibilityElement()
            .accessibilityLabel(glance.words)
        case .accessoryRectangular: lines(DS.Space.s2).frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
        default: lines(DS.Space.s8).frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        }
    }

    private func lines(_ gap: CGFloat) -> some View {
        VStack(alignment: .leading, spacing: gap) {
            if family == .systemSmall {
                Icon(glance.count == 0 ? "check" : glance.count == nil ? "alert" : "needs-fill").foregroundStyle(glance.count == 0 ? Color.goInk : glance.count == nil ? .muted : .needs)
            }
            Text(glance.words).type(DS.TypeRole.titleSm).foregroundStyle(family == .systemSmall ? Color.ink : .primary)
            if let detail = glance.detail {
                Text(detail).type(DS.TypeRole.bodyCopy).foregroundStyle(family == .systemSmall ? Color.muted : .secondary).lineLimit(3).privacySensitive()
            }
        }
        .accessibilityElement(children: .combine)
    }
}
