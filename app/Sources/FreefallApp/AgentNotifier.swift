import Foundation
import FreefallCore
import UserNotifications

/// Tells the user, with a system notification, when another program (an MCP
/// client such as a coding agent) asks Freefall to act. The brain sends
/// `agent.notice` for every task such a client starts and for its first act
/// after a quiet minute.
@MainActor
enum AgentNotifier {
    private static var asked = false

    static func post(_ n: AgentNotice) {
        // UNUserNotificationCenter needs a bundled app (not `swift run`).
        guard Bundle.main.bundleIdentifier != nil else {
            NSLog("Freefall: an agent asked to act: %@", n.text)
            return
        }
        let center = UNUserNotificationCenter.current()
        let content = UNMutableNotificationContent()
        content.title = n.op == "run_task" ? "An agent started a task" : "An agent is using your Mac"
        content.body = String(n.text.prefix(200))
        let request = UNNotificationRequest(identifier: "agent-\(UUID().uuidString)", content: content, trigger: nil)
        let send = { center.add(request) { _ in } }
        if asked {
            send()
            return
        }
        asked = true
        center.requestAuthorization(options: [.alert]) { granted, _ in
            if granted { send() }
        }
    }
}
