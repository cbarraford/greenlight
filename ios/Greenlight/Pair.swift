import SwiftUI

/// Pairs this phone with a host: a link to confirm, or its address and code typed in.
struct Pair: View {
    @Environment(Store.self) private var store
    @Environment(\.dismiss) private var dismiss
    @State private var address: String
    @State private var code: String
    @State private var busy = false
    @State private var problem: String?
    private let fromLink: Bool

    init(link: PairLink?) {
        fromLink = link != nil
        _address = State(initialValue: link?.url.absoluteString ?? "")
        _code = State(initialValue: link?.code ?? "")
    }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: DS.Space.s16) {
                    Text("Pair a host").type(DS.TypeRole.titleLg).foregroundStyle(Color.ink).accessibilityAddTraits(.isHeader)
                    VStack(alignment: .leading, spacing: DS.Space.s8) {
                        if fromLink, problem == nil {
                            Text("Your link filled this in. Check the address, then tap Pair.").type(DS.TypeRole.titleSm, 400)
                        } else {
                            Text("On the host, in Greenlight's folder, run:").type(DS.TypeRole.titleSm, 400)
                            Text("python3 scripts/phone_api.py pair").type(DS.TypeRole.bodyCopy).monospaced().textSelection(.enabled)
                            Text("Then open the link it prints on this iPhone, or type in the address and code.").type(DS.TypeRole.titleSm, 400)
                        }
                    }
                    .foregroundStyle(Color.muted)
                    PasteButton(payloadType: String.self) { paste($0.first ?? "") }.tint(.go).accessibilityLabel("Paste link").disabled(busy)
                    field("Address", "https://host.your-tailnet.ts.net:8443", $address, .URL)
                    field("Code", "ABCDE-FGHJK", $code, .asciiCapable)
                    Text("Only pair with a computer that's yours. This iPhone will show its questions and send it your answers.")
                        .type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
                }
                .padding(DS.Space.s16)
            }
            .scrollDismissesKeyboard(.interactively)
            .background(Color.canvas)
            .safeAreaInset(edge: .bottom) { confirm }
            .toolbar { ToolbarItem(placement: .cancellationAction) { Button("Cancel") { dismiss() }.disabled(busy) } }
        }
        .interactiveDismissDisabled(busy)
    }

    private var confirm: some View {
        VStack(alignment: .leading, spacing: DS.Space.s12) {
            if let problem { Note(words: problem) }  // here, not in the form, where the keyboard can cover it
            button
        }
        .padding(DS.Space.s16)
        .background(Color.canvas)
    }

    private var button: some View {
        Button { Task { await pair() } } label: {
            HStack(spacing: DS.Space.s8) {
                if busy { ProgressView() }
                Text("Pair")
            }
        }
        .buttonStyle(.ds(.primary))
        .disabled(busy || address.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || code.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
        .accessibilityIdentifier("pair")
    }

    private func field(_ name: String, _ example: String, _ text: Binding<String>, _ keyboard: UIKeyboardType) -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s4) {
            Text(name).type(DS.TypeRole.bodyCopy, 500).foregroundStyle(Color.ink).accessibilityHidden(true)
            TextField(name, text: text, prompt: Text(example).foregroundStyle(Color.muted))
                .accessibilityLabel(name)  // the prompt takes the place of the name above
                .type(DS.TypeRole.titleSm, 400)
                .foregroundStyle(Color.ink)
                .keyboardType(keyboard).textInputAutocapitalization(.never).autocorrectionDisabled()
                .disabled(busy)
                .padding(.horizontal, DS.Space.s12)
                .frame(minHeight: 44)
                .background(Color.sunken, in: .rect(cornerRadius: DS.Radius.md))
                .overlay(RoundedRectangle(cornerRadius: DS.Radius.md).strokeBorder(Color.edge))
        }
    }

    private func paste(_ text: String) {
        guard let link = PairLink(in: text) else {
            problem = "There's no pairing link in what you copied."
            return
        }
        (address, code, problem) = (link.url.absoluteString, link.code, nil)
    }

    private func pair() async {
        guard let url = HostAddress.parse(address) else {
            problem = "That address won't work. It starts with https://, like the one the host prints."
            return
        }
        guard let link = PairLink(url: url, code: code) else {
            problem = "Enter the pairing code the host printed."
            return
        }
        (busy, problem) = (true, nil)
        defer { busy = false }
        do throws(Trouble) {
            try await store.pair(link, phone: UIDevice.current.name)
            dismiss()
        } catch {
            problem = switch error {
            case .unreachable: "Can't reach that address. Check that Tailscale is on here and on the host."
            case .notRunning: "That host answers, but Greenlight's phone server isn't running on it."
            case .unpaired: "The host turned this iPhone away. Make a new code there."
            case .refused(let why): why
            }
        }
    }
}
