import SwiftUI

/// The paired hosts, taking one off, and when they may interrupt you.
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
                if store.muted { muted }
                if let away = store.away { AwayHours(hours: away, base: away) }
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

    private var muted: some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            Text("Notifications are off").type(DS.TypeRole.titleSm).foregroundStyle(Color.ink)
            Text("Greenlight can't tell you when an answer is needed.").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
            Button("Open Settings") { if let url = URL(string: UIApplication.openNotificationSettingsURLString) { UIApplication.shared.open(url) } }.buttonStyle(.ds(.secondary))
        }
        .card()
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

/// Away hours, which the Mac app and every host use too.
private struct AwayHours: View {
    @Environment(Store.self) private var store
    @State var hours: Away
    @State var base: Away  // what a host last said or was last told: hours that differ are an edit still to send
    @State private var saving = false

    var body: some View {
        VStack(alignment: .leading, spacing: DS.Space.s12) {
            Toggle(isOn: $hours.enabled) { Text("Away hours").type(DS.TypeRole.titleSm).foregroundStyle(Color.ink) }.tint(.go)
            if hours.enabled {
                time("From", $hours.start)
                time("To", $hours.end)
            }
            Text("Greenlight holds what can wait until they end. Your Mac and all your hosts use the same hours.").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
            if store.awayUnsaved { Note(words: "No host could be reached, so this isn't saved. Greenlight tries again for as long as it's open.") }
        }
        .card()
        .onDisappear {  // left before the pause below was over
            guard hours != base else { return }
            let new = hours
            Task { await store.setAway(new) }
        }
        .onChange(of: store.away) { _, now in
            guard let now, hours == base, !saving else { return }  // an edit made here is still to be sent, or on its way
            (hours, base) = (now, now)
        }
        .task(id: hours) {  // once a picker has stopped moving
            guard hours != base, (try? await Task.sleep(for: .milliseconds(600))) != nil else { return }
            let new = hours
            (base, saving) = (new, true)
            await Task { await store.setAway(new) }.value  // its own task: the next edit cancels this one, not the save
            guard base == new else { return }  // a later edit is on its way
            saving = false
            if hours == new, let now = store.away { (hours, base) = (now, now) }
        }
        .onDisappear {  // left before the picker had been still for long enough
            guard hours != base else { return }
            Task { [hours, store] in await store.setAway(hours) }
        }
    }

    private func time(_ name: String, _ minutes: Binding<Int>) -> some View {
        let day = Calendar.current.startOfDay(for: .now)
        let date = Binding {
            Calendar.current.date(bySettingHour: minutes.wrappedValue / 60, minute: minutes.wrappedValue % 60, second: 0, of: day) ?? day
        } set: {
            let c = Calendar.current.dateComponents([.hour, .minute], from: $0)
            minutes.wrappedValue = (c.hour ?? 0) * 60 + (c.minute ?? 0)
        }
        return DatePicker(selection: date, displayedComponents: .hourAndMinute) { Text(name).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.ink) }
    }
}
