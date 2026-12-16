import AppKit

/// Stops automation when nobody can be watching: the screen locks, the
/// display or the Mac goes to sleep, the screen saver starts, or another
/// user takes over the console (fast user switching). `onPause` runs on the
/// main queue with a short reason; the caller stops the run and Live.
public final class SessionGuard {
    public var onPause: ((String) -> Void)?
    private var tokens: [(NotificationCenter, NSObjectProtocol)] = []

    public init() {
        let ws = NSWorkspace.shared.notificationCenter
        watch(ws, NSWorkspace.willSleepNotification, "the Mac is going to sleep")
        watch(ws, NSWorkspace.screensDidSleepNotification, "the display went to sleep")
        watch(ws, NSWorkspace.sessionDidResignActiveNotification, "another user took over the screen")
        let dist = DistributedNotificationCenter.default()
        watch(dist, Notification.Name("com.apple.screenIsLocked"), "the screen locked")
        watch(dist, Notification.Name("com.apple.screensaver.didstart"), "the screen saver started")
    }

    deinit {
        for (center, token) in tokens { center.removeObserver(token) }
    }

    private func watch(_ center: NotificationCenter, _ name: Notification.Name, _ reason: String) {
        let token = center.addObserver(forName: name, object: nil, queue: .main) { [weak self] _ in
            self?.onPause?(reason)
        }
        tokens.append((center, token))
    }

    /// For tests: act as if `name` was posted.
    public func simulate(_ reason: String) { onPause?(reason) }
}
