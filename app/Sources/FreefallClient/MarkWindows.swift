import CoreGraphics
import Foundation
import FreefallCore

/// The on-screen windows, front to back, as `MarkWatch` needs them. Reads
/// only ids, owners and frames (no titles, so no permission).
enum MarkWindows {
    static func current() -> [MarkWatch.Window] {
        let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
        return list(info, own: ProcessInfo.processInfo.processIdentifier, clickThrough: OwnWindows.snapshot().clickThrough)
    }

    /// Other apps' normal windows (layer 0: no menus, banners or Dock), and
    /// Freefall's own that take the mouse. Invisible ones do not count.
    static func list(_ info: [[String: Any]], own: pid_t, clickThrough: Set<Int>) -> [MarkWatch.Window] {
        info.compactMap { w in
            guard let b = w[kCGWindowBounds as String] as? [String: CGFloat],
                  let id = (w[kCGWindowNumber as String] as? NSNumber)?.intValue else { return nil }
            if let a = (w[kCGWindowAlpha as String] as? NSNumber)?.doubleValue, a <= 0 { return nil }
            let mine = (w[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value == own
            if mine ? clickThrough.contains(id) : (w[kCGWindowLayer as String] as? NSNumber)?.intValue != 0 { return nil }
            return MarkWatch.Window(id: id, x: Double(b["X"] ?? 0), y: Double(b["Y"] ?? 0),
                                    w: Double(b["Width"] ?? 0), h: Double(b["Height"] ?? 0), own: mine)
        }
    }
}
