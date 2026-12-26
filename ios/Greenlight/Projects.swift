import SwiftUI

/// Which project Loft and Center show: one tap on a chip flips both. Drawn once there's a project; the badge still counts every question.
struct Projects: View {
    static let key = "project"
    @Environment(Store.self) private var store
    @AppStorage(key) private var saved = ""

    var body: some View {
        let all = store.projects, on = store.project(saved)
        if !all.isEmpty {
            ScrollViewReader { row in
                ScrollView(.horizontal) {
                    HStack(spacing: DS.Space.s8) {
                        chip("All projects", "", on)
                        ForEach(all, id: \.self) { chip(Projects.name($0, among: all), $0, on) }
                    }
                }
                .scrollIndicators(.hidden)
                .contentMargins(.horizontal, DS.Space.s16, for: .scrollContent)
                .padding(.horizontal, -DS.Space.s16)
                .onAppear { row.scrollTo(on) }
            }
            .accessibilityElement(children: .contain).accessibilityLabel("Project")
        }
    }

    private func chip(_ words: String, _ project: String, _ on: String) -> some View {
        let picked = project == on
        return Button { saved = project } label: {
            HStack(spacing: DS.Space.s4) {
                if picked { Icon("check", 12) }
                Text(words).type(DS.TypeRole.bodyCopy, 500).lineLimit(1)
            }
            .foregroundStyle(picked ? Color(DS.Palette.accentFg) : .muted)
            .padding(.horizontal, DS.Space.s12).padding(.vertical, DS.Space.s8)
            .background(picked ? Color(DS.Palette.accentSubtle) : Color(DS.Palette.elementRest), in: .rect(cornerRadius: DS.Radius.sm))
            .frame(minHeight: 44).contentShape(.rect)
        }
        .buttonStyle(.plain).id(project)
        .accessibilityAddTraits(picked ? .isSelected : [])
    }

    /// What has no project, or comes from a host that doesn't say, shows under every one: nothing that waits for you is hidden by accident.
    nonisolated static func shows(_ project: String?, in chosen: String) -> Bool { shows(project.map { [$0] }, in: chosen) }
    nonisolated static func shows(_ projects: [String]?, in chosen: String) -> Bool {
        let of = (projects ?? []).filter { !$0.isEmpty }
        return chosen.isEmpty || of.isEmpty || of.contains(chosen)
    }

    /// "shop" for "acme/shop", unless two projects end the same.
    nonisolated static func name(_ project: String, among all: [String]) -> String {
        func last(_ p: String) -> Substring { p.split(separator: "/").last ?? Substring(p) }
        return all.count { last($0) == last(project) } > 1 ? project : String(last(project))
    }
}

extension Store {
    var projects: [String] {
        let named = spots.map(\.space.project) + asked.compactMap(\.q.project) + goals.flatMap { $0.projects ?? [] } + shipped.compactMap(\.project)
        return Set(named).subtracting([""]).sorted { $0.localizedStandardCompare($1) == .orderedAscending }
    }
    /// The one you picked, or all of them ("") while it isn't there.
    func project(_ saved: String) -> String { projects.contains(saved) ? saved : "" }
}
