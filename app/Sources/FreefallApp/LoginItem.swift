import ServiceManagement

/// Open Freefall at login (Settings > General), through SMAppService. The
/// system keeps the setting and shows it in System Settings > General >
/// Login Items, where the user can also turn it off.
enum LoginItem {
    static var isOn: Bool { SMAppService.mainApp.status == .enabled }

    /// True when the system asks the user to approve it in System Settings.
    static var needsApproval: Bool { SMAppService.mainApp.status == .requiresApproval }

    /// Turn it on or off; false when the system refused (for example when
    /// the app is not in /Applications or is not signed).
    @discardableResult
    static func set(_ on: Bool) -> Bool {
        do {
            if on { try SMAppService.mainApp.register() } else { try SMAppService.mainApp.unregister() }
            return true
        } catch {
            return false
        }
    }
}
