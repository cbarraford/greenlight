import SwiftUI
import WidgetKit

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
