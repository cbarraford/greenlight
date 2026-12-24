import SwiftUI
import WidgetKit

@main struct GreenlightWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "answers", provider: Provider()) { e in
            FamilyFace(glance: e.glance).containerBackground(Color.canvas, for: .widget)
        }
        .configurationDisplayName("Answers needed")
        .description("How many questions are waiting for you, and what the first one holds up.")
        .supportedFamilies([.accessoryRectangular, .accessoryCircular, .accessoryInline, .systemSmall])
    }
}

private struct FamilyFace: View {
    @Environment(\.widgetFamily) private var family
    let glance: Glance
    var body: some View { Face(glance: glance, family: family) }
}

struct Entry: TimelineEntry {
    let date: Date, glance: Glance
}

/// Asks the hosts itself. The app and each push ask for a new look; between those, iOS gives a widget one about every 15 minutes.
struct Provider: TimelineProvider {
    func placeholder(in _: Context) -> Entry { Entry(date: .now, glance: Glance(count: 2, about: "Faster sign-in")) }

    func getSnapshot(in context: Context, completion: @escaping @Sendable (Entry) -> Void) {
        if context.isPreview { return completion(placeholder(in: context)) }
        Task { completion(Entry(date: .now, glance: await look())) }
    }

    func getTimeline(in _: Context, completion: @escaping @Sendable (Timeline<Entry>) -> Void) {
        Task {
            let glance = await look()
            completion(Timeline(entries: [Entry(date: .now, glance: glance)], policy: .after(.now.addingTimeInterval(15 * 60))))
        }
    }

    private func look() async -> Glance {
        let kept = URL.cachesDirectory.appending(path: "known.json")
        let was = (try? Data(contentsOf: kept)).flatMap { try? JSONDecoder().decode([String: Glance.Known].self, from: $0) } ?? [:]
        guard case .success(let hosts) = Vault().load() else { return Glance.unread(was: was) }
        let (glance, known) = Glance.look(await API.questions(hosts), was: was)
        try? JSONEncoder().encode(known).write(to: kept, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        return glance
    }
}
