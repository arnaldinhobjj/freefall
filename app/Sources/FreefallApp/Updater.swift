import AppKit

#if canImport(Sparkle)
import Sparkle
#endif

/// Auto-update through Sparkle in release builds (FREEFALL_SPARKLE=1).
/// The feed is the newest GitHub release's appcast.xml (SUFeedURL in
/// Info.plist); every update is checked against SUPublicEDKey. Builds
/// without Sparkle (make app) have no updater and show no menu item.
final class Updater: NSObject {
    static let shared = Updater()

    #if canImport(Sparkle)
    private lazy var controller = SPUStandardUpdaterController(
        startingUpdater: Updater.configured, updaterDelegate: nil, userDriverDelegate: nil)
    #endif

    /// Sparkle refuses to run without a public key; a local build has none.
    static var configured: Bool {
        let key = Bundle.main.object(forInfoDictionaryKey: "SUPublicEDKey") as? String ?? ""
        return available && !key.isEmpty
    }

    static var available: Bool {
        #if canImport(Sparkle)
        return true
        #else
        return false
        #endif
    }

    func start() {
        #if canImport(Sparkle)
        if Self.configured { _ = controller }
        #endif
    }

    /// "Check for Updates..." for the app menu and the popover, or nil.
    func menuItem() -> NSMenuItem? {
        guard Self.configured else { return nil }
        let item = NSMenuItem(title: "Check for Updates...", action: #selector(checkForUpdates(_:)), keyEquivalent: "")
        item.target = self
        return item
    }

    @objc func checkForUpdates(_ sender: Any?) {
        #if canImport(Sparkle)
        controller.checkForUpdates(sender)
        #endif
    }
}
