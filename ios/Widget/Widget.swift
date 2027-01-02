import SwiftUI
import WidgetKit

@main struct GreenlightWidgets: WidgetBundle {
    var body: some Widget {
        AnswersWidget()
        RunwayWidget()
        CenterWidget()
    }
}

struct AnswersWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: Glance.widgetKind, provider: Provider()) { e in
            FamilyFace(glance: e.glance)
                .widgetURL(e.glance.link)
                .containerBackground(Color.canvas, for: .widget)
        }
        .configurationDisplayName("Answers needed")
        .description("Answer the oldest waiting question, or see how many need you.")
        .supportedFamilies([.accessoryRectangular, .accessoryCircular, .accessoryInline, .systemSmall, .systemMedium])
    }
}

struct RunwayWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "runway", provider: RunwayProvider()) { e in
            RunwayFamilyFace(glance: e.glance)
                .widgetURL(AppLink.loft.url)
                .containerBackground(Color.canvas, for: .widget)
        }
        .configurationDisplayName("Runway")
        .description("Does anything need you, is it moving, and what merged.")
        .supportedFamilies([.systemMedium, .systemLarge, .accessoryRectangular])
    }
}

struct CenterWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: CenterGlance.widgetKind, provider: CenterProvider()) { e in
            CenterFamilyFace(glance: e.glance)
                .widgetURL(AppLink.center.url)
                .containerBackground(Color.canvas, for: .widget)
        }
        .configurationDisplayName("Center")
        .description("Every workspace as a hex, coloured and marked by its state.")
        .supportedFamilies([.systemSmall, .systemLarge])
    }
}

private struct FamilyFace: View {
    @Environment(\.widgetFamily) private var family
    let glance: Glance
    var body: some View { Face(glance: glance, family: family) }
}

private struct RunwayFamilyFace: View {
    @Environment(\.widgetFamily) private var family
    let glance: RunwayGlance
    var body: some View { RunwayFace(glance: glance, family: family) }
}

private struct CenterFamilyFace: View {
    @Environment(\.widgetFamily) private var family
    let glance: CenterGlance
    var body: some View { CenterFace(glance: glance, family: family) }
}

struct Entry: TimelineEntry {
    let date: Date, glance: Glance
}

struct RunwayEntry: TimelineEntry {
    let date: Date, glance: RunwayGlance
}

struct CenterEntry: TimelineEntry {
    let date: Date, glance: CenterGlance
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
            let entries = await Glance.timeline()
            completion(entries.first.map { Entry(date: $0.date, glance: $0.glance) } ?? fallback)
        }
    }

    func getTimeline(in _: Context, completion: @escaping @Sendable (Timeline<Entry>) -> Void) {
        Task {
            let raw = await Glance.timeline()
            let entries = raw.map { Entry(date: $0.date, glance: $0.glance) }
            let next = (entries.first?.date ?? Date.now).addingTimeInterval(15 * 60)
            completion(Timeline(entries: entries, policy: .after(next)))
        }
    }
}

struct RunwayProvider: TimelineProvider {
    func placeholder(in _: Context) -> RunwayEntry {
        let since = Date.now.addingTimeInterval(-3600)
        let rows: [RunwayGlance.Row] = [
            .init(id: "acme/shop #1", device: "sample", workspace: "w1", pr: 1, title: "Faster sign-in", kind: .needs, stage: "Review", pos: 0.3, was: 0.1, back: false, status: "Waiting on your answer, 6m", at: 0, since: 0),
            .init(id: "acme/shop #2", device: "sample", workspace: "w2", pr: 2, title: "Export CSV", kind: .track, stage: "Check", pos: 0.5, was: 0.3, back: false, status: "Waiting on checks, 4m", at: 0, since: 0),
            .init(id: "acme/shop #3", device: "sample", workspace: "w3", pr: 3, title: "Search index", kind: .track, stage: "Try it out", pos: 0.72, was: 0.5, back: false, status: "Verifying, 12m", at: 0, since: 0),
        ]
        return RunwayEntry(date: .now, glance: RunwayGlance(questionCount: 1, rows: rows, mergedSince: 4, fullyCheckedSince: 3, since: since))
    }

    func getSnapshot(in context: Context, completion: @escaping @Sendable (RunwayEntry) -> Void) {
        let fallback = placeholder(in: context)
        if context.isPreview { return completion(fallback) }
        Task {
            let glance = await RunwayGlance.ask(try? Vault().load().get())
            completion(RunwayEntry(date: .now, glance: glance))
        }
    }

    func getTimeline(in _: Context, completion: @escaping @Sendable (Timeline<RunwayEntry>) -> Void) {
        Task {
            let now = Date.now
            let glance = await RunwayGlance.ask(try? Vault().load().get(), now: now)
            completion(Timeline(entries: [RunwayEntry(date: now, glance: glance)], policy: .after(now.addingTimeInterval(15 * 60))))
        }
    }
}

struct CenterProvider: TimelineProvider {
    func placeholder(in _: Context) -> CenterEntry {
        let items: [CenterGlance.Item] = [
            .init(device: "sample", hostName: "Mac", space: Space(id: "w1", name: "sign-in", title: "Sign-in", project: "acme/shop", ref: "#1", url: "", state: .needs, agent: "waiting", next: "Answer")),
            .init(device: "sample", hostName: "Mac", space: Space(id: "w2", name: "billing", title: "Billing", project: "acme/shop", ref: "#2", url: "", state: .crashed, agent: "stopped", next: "Check")),
            .init(device: "sample", hostName: "Mac", space: Space(id: "w3", name: "search", title: "Search", project: "acme/shop", ref: "#3", url: "", state: .working, agent: "working", next: "Build")),
            .init(device: "sample", hostName: "Mac", space: Space(id: "w4", name: "export", title: "Export", project: "acme/shop", ref: "#4", url: "", state: .ci, agent: "none", next: "CI")),
            .init(device: "sample", hostName: "Mac", space: Space(id: "w5", name: "boot", title: "Boot", project: "acme/shop", ref: "#5", url: "", state: .quiet, agent: "none", next: "Review")),
        ]
        return CenterEntry(date: .now, glance: CenterGlance(loaded: true, items: items))
    }

    func getSnapshot(in context: Context, completion: @escaping @Sendable (CenterEntry) -> Void) {
        let fallback = placeholder(in: context)
        if context.isPreview { return completion(fallback) }
        Task {
            let glance = await CenterGlance.ask(try? Vault().load().get(), currentHosts: { try? Vault().load().get() })
            completion(CenterEntry(date: .now, glance: glance))
        }
    }

    func getTimeline(in _: Context, completion: @escaping @Sendable (Timeline<CenterEntry>) -> Void) {
        Task {
            let now = Date.now
            let glance = await CenterGlance.ask(try? Vault().load().get(), now: now, currentHosts: { try? Vault().load().get() })
            completion(Timeline(entries: [CenterEntry(date: now, glance: glance)], policy: .after(now.addingTimeInterval(15 * 60))))
        }
    }
}
