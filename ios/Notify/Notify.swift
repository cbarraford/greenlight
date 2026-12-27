import os
@preconcurrency import UserNotifications
import WidgetKit

/// Runs when a push arrives, before it shows: fetches the question from its host and puts it on the notification.
final class Notify: UNNotificationServiceExtension {
    nonisolated(unsafe) var vault: any HostVault = Vault()
    private let show = OSAllocatedUnfairLock<((UNNotificationContent) -> Void)?>(uncheckedState: nil)
    nonisolated(unsafe) private var came: UNNotificationContent?
    nonisolated(unsafe) private var work: Task<Void, Never>?

    override func didReceive(_ request: UNNotificationRequest, withContentHandler show: @escaping (UNNotificationContent) -> Void) {
        self.show.withLockUnchecked { $0 = show }
        came = request.content
        guard let c = request.content.mutableCopy() as? UNMutableNotificationContent, case .success(let hosts) = vault.load() else { return finish(request.content) }
        nonisolated(unsafe) let me = self
        work = Task {
            await Alerts.fill(c, hosts: hosts)
            WidgetCenter.shared.reloadAllTimelines()
            me.finish(c)
        }
    }

    /// Shows the push as it came: `work` may still be writing to its own copy.
    override func serviceExtensionTimeWillExpire() {
        work?.cancel()
        if let came { finish(came) }
    }

    /// Once, whichever of the two is first.
    private func finish(_ content: UNNotificationContent) {
        let show = show.withLockUnchecked { s in defer { s = nil }; return s }
        show?(content)
    }
}
