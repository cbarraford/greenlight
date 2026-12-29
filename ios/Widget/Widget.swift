import SwiftUI
import WidgetKit

@main struct GreenlightWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "answers", provider: Provider()) { e in
            FamilyFace(glance: e.glance)
                .widgetURL(e.glance.link)
                .containerBackground(Color.canvas, for: .widget)
        }
        .configurationDisplayName("Answers needed")
        .description("Answer the oldest waiting question, or see how many need you.")
        .supportedFamilies([.accessoryRectangular, .accessoryCircular, .accessoryInline, .systemSmall, .systemMedium])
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
    func placeholder(in _: Context) -> Entry {
        let sample = Question(
            id: "sample-1",
            seen: "sample",
            question: "The nightly job failed twice. Run it again?",
            asked: Date.now.timeIntervalSince1970 - 600,
            workspace: "nightly",
            goal: "Faster sign-in",
            options: [
                .init(label: "Retry it", does: "Runs the job again", held: nil),
                .init(label: "Leave it", does: "Nothing happens", held: nil),
            ],
            suggest: .init(choice: "Retry it", agree: 4, count: 5),
            typed_held: nil
        )
        return Entry(date: .now, glance: Glance(
            count: 2,
            about: "Faster sign-in",
            oldest: .init(device: "sample", hostName: "Mac", question: sample, reachable: true)
        ))
    }

    func getSnapshot(in context: Context, completion: @escaping @Sendable (Entry) -> Void) {
        let fallback = placeholder(in: context)
        if context.isPreview { return completion(fallback) }
        Task {
            let entries = await Glance.timeline(hosts: try? Vault().load().get())
            completion(entries.first.map { Entry(date: $0.date, glance: $0.glance) } ?? fallback)
        }
    }

    func getTimeline(in _: Context, completion: @escaping @Sendable (Timeline<Entry>) -> Void) {
        Task {
            let raw = await Glance.timeline(hosts: try? Vault().load().get())
            let entries = raw.map { Entry(date: $0.date, glance: $0.glance) }
            let next = (entries.first?.date ?? Date.now).addingTimeInterval(15 * 60)
            completion(Timeline(entries: entries, policy: .after(next)))
        }
    }
}
