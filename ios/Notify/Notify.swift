@preconcurrency import UserNotifications
import WidgetKit

/// Runs when a push arrives, before it shows: fetches the question from its host and puts it on the notification.
final class Notify: UNNotificationServiceExtension {
    nonisolated(unsafe) private var show: ((UNNotificationContent) -> Void)?
    nonisolated(unsafe) private var content: UNMutableNotificationContent?
    nonisolated(unsafe) private var work: Task<Void, Never>?

    override func didReceive(_ request: UNNotificationRequest, withContentHandler show: @escaping (UNNotificationContent) -> Void) {
        guard let c = request.content.mutableCopy() as? UNMutableNotificationContent else { return show(request.content) }
        (self.show, content) = (show, c)
        nonisolated(unsafe) let me = self
        work = Task {
            await Alerts.fill(c, hosts: (try? Vault().load().get()) ?? [])
            WidgetCenter.shared.reloadAllTimelines()
            me.finish()
        }
    }

    override func serviceExtensionTimeWillExpire() {
        work?.cancel()
        finish()
    }

    private func finish() {
        if let content { show?(content) }
        show = nil
    }
}
