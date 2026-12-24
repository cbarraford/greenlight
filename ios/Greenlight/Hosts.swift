import SwiftUI

/// The paired hosts, and taking one off.
struct Hosts: View {
    @Environment(Store.self) private var store
    let pair: () -> Void
    @State private var leaving: Host?

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: DS.Space.s12) {
                Text("Hosts").type(DS.TypeRole.titleLg).foregroundStyle(Color.ink).accessibilityAddTraits(.isHeader)
                ForEach(store.hostNotices.sorted(by: { ($0.key.url.absoluteString, $0.key.token) < ($1.key.url.absoluteString, $1.key.token) }), id: \.key) { host, notice in
                    VStack(alignment: .leading, spacing: DS.Space.s8) {
                        Note(words: notice)
                        Button("Dismiss") { store.dismissHostNotice(host) }
                            .buttonStyle(.ds(.quiet)).padding(.leading, -DS.Space.s12).padding(.vertical, -DS.Space.s8)
                            .accessibilityLabel("Dismiss notice for \(host.name)")
                    }
                }
                ForEach(store.hosts) { row($0) }
                Button("Pair another host…", action: pair).buttonStyle(.ds(.secondary))
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, DS.Space.s16)
        }
        .background(Color.canvas)
        .toolbarTitleDisplayMode(.inline)
        .confirmationDialog("Unpair \(leaving?.name ?? "")?", isPresented: Binding { leaving != nil } set: { if !$0 { leaving = nil } }, titleVisibility: .visible, presenting: leaving) { host in
            Button("Unpair", role: .destructive) { Task { await store.unpair(host) } }
        } message: { _ in Text("This iPhone stops showing its questions. You can pair it again with a new code.") }
    }

    private func row(_ h: Store.HostState) -> some View {
        let busy = store.unpairing.contains(h.host)
        return VStack(alignment: .leading, spacing: DS.Space.s8) {
            Text(h.host.name).type(DS.TypeRole.titleSm).foregroundStyle(Color.ink)
            Text(h.host.url.host() ?? "").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
            Text(state(h)).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
            Button { leaving = h.host } label: {
                HStack(spacing: DS.Space.s8) {
                    if busy { ProgressView() }
                    Text("Unpair…")
                }
            }
            .buttonStyle(.ds(.danger))
            .disabled(busy)
            .accessibilityLabel("Unpair \(h.host.name)")
        }
        .card()
    }

    private func state(_ h: Store.HostState) -> String {
        let when = h.updated.map { "updated \(ago($0))" } ?? "not reached yet"
        return switch h.trouble {
        case nil: h.updated == nil ? "Connecting" : "Connected, \(when)"
        case .unpaired: "It no longer knows this iPhone"
        case .notRunning: "Its phone server isn't running, \(when)"
        case .unreachable: "Can't reach it, \(when)"
        case .refused(let why): why
        }
    }
}
