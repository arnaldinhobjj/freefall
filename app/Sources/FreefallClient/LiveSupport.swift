import AVFoundation
import AppKit
import FreefallCore

/// Answers `ax.query`: the actionable elements of the target app (or, only
/// in a session without a target, the frontmost app) with their frames in
/// screenshot pixels. The brain matches spoken targets ("the search field",
/// "the second result") against these before it pays for a grounding model.
public enum AXSearch {
    static let roles: Set<String> = AXNode.textRoles.union(AXNode.pressRoles).union([
        "AXStaticText", "AXCell", "AXRow", "AXImage", "AXLink", "AXDisclosureTriangle",
    ])

    /// The app AX may read. With a target set, only that target: the process
    /// instance the capture is bound to (pid plus start time) when there is
    /// one, else the target by name, bundle id or pid; nil when it is not
    /// running. Never another app then, not even the frontmost one. Only a
    /// session without a target falls back to the frontmost app.
    public static func app(target: String?, bound: ProcessIdentity? = nil) -> NSRunningApplication? {
        if let t = target {
            if let b = bound {
                guard ProcessIdentity.stillBound(b, current: ProcessIdentity.of(b.pid)) else { return nil }
                return NSRunningApplication(processIdentifier: b.pid)
            }
            return ScreenCapturer.targetProcess(t)
        }
        let own = ProcessInfo.processInfo.processIdentifier
        if let f = Apps.frontmost, f.processIdentifier != own { return f }
        return nil
    }

    /// Password fields (NSSecureTextField reports role AXTextField with
    /// subrole AXSecureTextField) are never listed, so their values never leave.
    public static func isSecure(role: String, subrole: String) -> Bool {
        role == "AXSecureTextField" || subrole == "AXSecureTextField"
    }

    public static func elements(of a: NSRunningApplication?, mapping: Mapping?, limit: Int = 300, maxNodes: Int = 4000) -> (String?, [AXElementInfo]) {
        let (name, found) = collect(of: a, mapping: mapping, limit: limit, maxNodes: maxNodes)
        return (name, found.map(\.1))
    }

    /// The walk behind `elements` and the element table (`ElementReader`):
    /// each listed element with its AX handle.
    ///
    /// `front`: the whole screen is shared and this is the app in front. Only
    /// what the frame shows then counts: its focused window and its menu bar
    /// (with an open menu), without elements another app's window covers.
    static func collect(of a: NSRunningApplication?, mapping: Mapping?, limit: Int, maxNodes: Int,
                        front: Bool = false) -> (String?, [(AXNode, AXElementInfo)]) {
        guard let a, let m = mapping else { return (nil, []) }
        let pid = a.processIdentifier
        let root = AXNode.application(pid: pid)
        var out: [(AXNode, AXElementInfo)] = []
        var stack = front ? frontRoots(root) : root.allWindows
        let windows = front ? layerZeroWindows() : []
        var seen = 0
        while let n = stack.popLast(), seen < maxNodes, out.count < limit {
            seen += 1
            let role = n.role
            if isSecure(role: role, subrole: n.subrole) { continue }  // and nothing under it
            if role == "AXMenuBarItem", front, (n.attr(kAXSelectedAttribute) as? Bool) != true {
                // A closed menu: its name is on screen, its items are not.
                if let f = n.frame, f.width > 1, f.height > 1, let p = m.toShot(f.minX, f.minY), let q = m.toShot(f.maxX - 0.5, f.maxY - 0.5),
                   let title = n.title.nilIfEmpty {
                    out.append((n, AXElementInfo(role: role, title: title, x: p.x, y: p.y, w: max(1, q.x - p.x), h: max(1, q.y - p.y))))
                }
                continue
            }
            if roles.contains(role), let f = n.frame, f.width > 1, f.height > 1,
               !front || inMenu(role) || visible(CGPoint(x: f.midX, y: f.midY), pid: pid, windows: windows),
               let p0 = m.toShot(f.minX, f.minY), let p1 = m.toShot(min(f.maxX, m.display.x + m.display.widthPt - 0.5),
                                                                     min(f.maxY, m.display.y + m.display.heightPt - 0.5))
            {
                let title = n.title, label = n.label, id = n.identifier
                let placeholder = n.string("AXPlaceholderValue") ?? ""
                let value = String((n.value ?? "").prefix(120))
                if !(title.isEmpty && label.isEmpty && id.isEmpty && placeholder.isEmpty && value.isEmpty) {
                    out.append((n, AXElementInfo(role: role, title: title.nilIfEmpty, label: label.nilIfEmpty, placeholder: placeholder.nilIfEmpty,
                                                 id: id.nilIfEmpty, value: value.nilIfEmpty,
                                                 x: p0.x, y: p0.y, w: max(1, p1.x - p0.x), h: max(1, p1.y - p0.y))))
                }
            }
            // Text fields and buttons rarely hold more actionable children.
            // A closed submenu lists its items too, but they are not on the screen.
            if front, role == "AXMenuItem", (n.attr(kAXSelectedAttribute) as? Bool) != true { continue }
            if !AXNode.textRoles.contains(role) { stack.append(contentsOf: n.children.reversed()) }
        }
        return (a.localizedName, out)
    }

    /// Where the walk of the front app starts, last first (it is a stack):
    /// the menu bar, then the window that has the keyboard. Without one (the
    /// desktop, for Finder) every window, or what the app has instead.
    static func frontRoots(_ app: AXNode) -> [AXNode] {
        let main = [app.node(kAXFocusedWindowAttribute), app.node(kAXMainWindowAttribute)].compactMap { $0 }.first
        var roots = main.map { [$0] } ?? Array(app.allWindows.reversed())
        if roots.isEmpty { roots = app.children.filter { $0.role != "AXMenuBar" } }
        if let bar = app.node(kAXMenuBarAttribute) { roots.append(bar) }
        return roots
    }

    /// Ordinary windows on screen, front to back, without Freefall's own.
    static func layerZeroWindows() -> [(pid: pid_t, frame: CGRect)] {
        let own = ProcessInfo.processInfo.processIdentifier
        let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
        return info.compactMap { w in
            guard (w[kCGWindowLayer as String] as? Int) == 0, let pid = w[kCGWindowOwnerPID as String] as? pid_t, pid != own,
                  let b = w[kCGWindowBounds as String] as? [String: CGFloat] else { return nil }
            return (pid, CGRect(x: b["X"] ?? 0, y: b["Y"] ?? 0, width: b["Width"] ?? 0, height: b["Height"] ?? 0))
        }
    }

    /// Part of a menu: an open one lies over every ordinary window.
    static func inMenu(_ role: String) -> Bool { ["AXMenu", "AXMenuItem", "AXMenuBar", "AXMenuBarItem"].contains(role) }

    /// Whether the app `pid` shows this point: false when another app's window is on top there.
    static func visible(_ p: CGPoint, pid: pid_t, windows: [(pid: pid_t, frame: CGRect)]) -> Bool {
        guard let top = windows.first(where: { $0.frame.contains(p) }) else { return true }  // the desktop, or a menu
        return top.pid == pid
    }

    /// The app's on-screen window rectangles in frame pixels (the same
    /// rectangles the capture mask keeps), so the brain can check that a
    /// frame shows nothing outside them.
    public static func windowRects(of a: NSRunningApplication?, mapping: Mapping?) -> [[Int]] {
        guard let a, let m = mapping else { return [] }
        return CaptureSource.maskRects(windows: ScreenCapturer.windowBounds(pid: a.processIdentifier), mapping: m)
    }
}

extension String {
    var nilIfEmpty: String? { isEmpty ? nil : self }
}

/// Plays the live agent's voice (PCM16 24 kHz mono chunks) as it streams in.
public final class VoicePlayer {
    let engine = AVAudioEngine()
    let node = AVAudioPlayerNode()
    let format = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 24_000, channels: 1, interleaved: false)!
    public var onLevel: ((Double) -> Void)?

    public init() {}

    public func play(_ pcm: Data) {
        let n = pcm.count / 2
        guard n > 0, let buf = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(n)) else { return }
        buf.frameLength = AVAudioFrameCount(n)
        var samples = [Int16](repeating: 0, count: n)
        _ = samples.withUnsafeMutableBytes { pcm.copyBytes(to: $0) }
        let dst = buf.floatChannelData![0]
        for i in 0..<n { dst[i] = Float(Int16(littleEndian: samples[i])) / 32768 }
        onLevel?(AudioLevel.level(samples))
        guard ensureRunning() else { return }
        node.scheduleBuffer(buf)
    }

    /// macOS stops the engine when the output device changes (AirPods, a
    /// monitor), and `node.play()` on a stopped engine raises an exception
    /// Swift cannot catch. So ask the engine itself, and start it again.
    private func ensureRunning() -> Bool {
        if engine.isRunning { return true }
        if node.engine == nil { engine.attach(node) }
        engine.connect(node, to: engine.mainMixerNode, format: format)
        do { try engine.start() } catch { return false }
        guard engine.isRunning else { return false }
        node.stop()  // whatever was queued before the change is old
        node.play()
        return true
    }

    /// Barge-in: drop whatever is still queued.
    public func flush() {
        guard engine.isRunning else { return }  // stopped: ensureRunning drops the old queue
        node.stop()
        node.play()
    }

    public func stop() {
        guard node.engine != nil else { return }
        node.stop()
        engine.stop()
    }
}
