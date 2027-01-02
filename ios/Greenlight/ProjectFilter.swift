import SwiftUI

/// Shared project filter control and hidden-questions notice for Loft, Runway and Center.
struct ProjectFilterBar: View {
    @Environment(Store.self) private var store
    @Environment(\.dynamicTypeSize) private var size
    @State private var picking = false

    var body: some View {
        if store.showProjectPicker || picking {  // the open list stays, though unticking a project may leave nothing to pick from
            VStack(alignment: .leading, spacing: DS.Space.s8) {
                Button { picking = true } label: {
                    HStack(spacing: DS.Space.s8) {
                        Icon(store.isProjectFiltered ? "folder" : "grid", 14)
                            .foregroundStyle(store.isProjectFiltered ? Color.goInk : Color.muted)
                        Text(store.projectFilterLabel)
                            .type(DS.TypeRole.bodyCopy, 500)
                            .foregroundStyle(Color.ink)
                            .lineLimit(size.isAccessibilitySize ? nil : 1)
                            .multilineTextAlignment(.leading)
                        Icon("chevron-down", 12).foregroundStyle(Color.muted)
                    }
                    .padding(.horizontal, DS.Space.s12)
                    .padding(.vertical, DS.Space.s8)
                    .frame(minHeight: 44)
                    .background(store.isProjectFiltered ? Color.goTint : Color.surface, in: .rect(cornerRadius: DS.Radius.md))
                    .overlay(RoundedRectangle(cornerRadius: DS.Radius.md).strokeBorder(Color.edge))
                    .contentShape(.rect)
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Projects: \(store.projectFilterSummary)")
                .accessibilityHint("Choose which projects to show")
                .accessibilityIdentifier("project-filter")

                if store.isProjectFiltered, store.hiddenAskedCount > 0 {
                    HiddenQuestionsNotice(count: store.hiddenAskedCount) { store.clearProjectFilter() }
                }
            }
            .sheet(isPresented: $picking) { ProjectPickerSheet() }
        }
    }
}

/// Keeps questions in other projects from waiting unnoticed while a project filter is on.
struct HiddenQuestionsNotice: View {
    @Environment(\.dynamicTypeSize) private var size
    let count: Int
    let showAll: () -> Void

    private var words: String { count == 1 ? "1 question hidden" : "\(count) questions hidden" }

    var body: some View {
        let layout = size.isAccessibilitySize
            ? AnyLayout(VStackLayout(alignment: .leading, spacing: DS.Space.s8))
            : AnyLayout(HStackLayout(alignment: .center, spacing: DS.Space.s8))
        layout {
            HStack(alignment: .firstTextBaseline, spacing: DS.Space.s8) {
                Icon("needs-fill", 12).foregroundStyle(Color.needs)
                Text(words).type(DS.TypeRole.bodyCopy, 500).monospacedDigit().foregroundStyle(Color.ink)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .accessibilityElement(children: .combine)
            Button("Show all", action: showAll)
                .type(DS.TypeRole.bodyCopy, 600)
                .foregroundStyle(Color.needs)
                .padding(.leading, size.isAccessibilitySize ? 0 : DS.Space.s8)
                .frame(minHeight: 44)
                .contentShape(.rect)
                .buttonStyle(.plain)
                .accessibilityLabel("Show all projects")
                .accessibilityIdentifier("hidden-questions-show-all")
        }
        .padding(.horizontal, DS.Space.s12)
        .padding(.vertical, size.isAccessibilitySize ? DS.Space.s8 : DS.Space.s4)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color(DS.Palette.statusNeedsBg), in: .rect(cornerRadius: DS.Radius.md))
        .overlay(RoundedRectangle(cornerRadius: DS.Radius.md).strokeBorder(Color(DS.Palette.statusNeedsBorder)))
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("hidden-questions")
    }
}

/// Empty state when the active project filter leaves nothing to show on a tab.
struct FilteredEmpty: View {
    @Environment(Store.self) private var store
    let icon: String
    let title: String
    let detail: String

    var body: some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            Icon(icon, 20).foregroundStyle(Color(DS.Palette.fgFaint))
            Text(title).type(DS.TypeRole.titleSm).foregroundStyle(Color.ink)
            Text(detail).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
            Button("Show all projects") { store.clearProjectFilter() }
                .buttonStyle(.ds(.secondary))
                .padding(.top, DS.Space.s4)
                .accessibilityIdentifier("project-filter-clear")
        }
        .padding(.top, DS.Space.s12)
    }
}

/// Multi-select project picker covering Loft, Runway and Center across all paired hosts.
private struct ProjectPickerSheet: View {
    @Environment(Store.self) private var store
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        let projects = store.pickerProjects
        let resolver = store.makeProjectResolver()
        let legacyKeys = store.legacyRawKeys(using: resolver)
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: DS.Space.s16) {
                    VStack(alignment: .leading, spacing: DS.Space.s4) {
                        Text("Projects").type(DS.TypeRole.titleLg).foregroundStyle(Color.ink).accessibilityAddTraits(.isHeader)
                        Text("Applies to Loft, Runway and Center across your hosts. Chief, notifications and widgets stay unfiltered.")
                            .type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
                    }

                    VStack(alignment: .leading, spacing: 0) {
                        row(
                            icon: "grid",
                            title: "All projects",
                            subtitle: "Everything, and new projects as you add them",
                            subtitleColor: .muted,
                            selected: !store.isProjectFiltered,
                            identifier: "project-option-all"
                        ) { store.clearProjectFilter() }

                        ForEach(projects, id: \.self) { project in
                            let on = store.isProjectSelected(project)
                            let note = store.projectNote(for: project, resolver: resolver, legacyKeys: legacyKeys)
                            Rectangle().fill(Color.hairline).frame(height: 1)
                            row(
                                icon: "folder",
                                title: project,
                                subtitle: note.text,
                                subtitleColor: note.urgent ? .needs : .muted,
                                selected: on,
                                identifier: "project-option"
                            ) { store.toggleProject(project) }
                        }
                    }
                    .background(Color.surface, in: .rect(cornerRadius: DS.Radius.lg))
                    .overlay(RoundedRectangle(cornerRadius: DS.Radius.lg).strokeBorder(Color.hairline))
                }
                .padding(DS.Space.s16)
            }
            .background(Color.canvas)
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    Button("Done") { dismiss() }.foregroundStyle(Color.goInk)
                }
                .sharedBackgroundVisibility(.hidden)
            }
        }
    }

    private func row(
        icon: String,
        title: String,
        subtitle: String?,
        subtitleColor: Color,
        selected: Bool,
        identifier: String,
        action: @escaping () -> Void
    ) -> some View {
        Button(action: action) {
            HStack(alignment: .center, spacing: DS.Space.s12) {
                Icon(icon, 16).foregroundStyle(selected ? Color.goInk : Color.muted)
                VStack(alignment: .leading, spacing: DS.Space.s2) {
                    Text(title).type(DS.TypeRole.titleSm, 500).foregroundStyle(Color.ink)
                        .multilineTextAlignment(.leading)
                        .fixedSize(horizontal: false, vertical: true)
                    if let subtitle {
                        Text(subtitle).type(DS.TypeRole.bodyCopy).foregroundStyle(subtitleColor)
                            .multilineTextAlignment(.leading)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                if selected {
                    Icon("check", 16).foregroundStyle(Color.goInk)
                }
            }
            .padding(.horizontal, DS.Space.s16)
            .padding(.vertical, DS.Space.s12)
            .frame(maxWidth: .infinity, minHeight: 44, alignment: .leading)
            .contentShape(.rect)
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(selected ? .isSelected : [])
        .accessibilityIdentifier(identifier)
    }
}
