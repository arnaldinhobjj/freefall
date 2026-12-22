import Foundation

/// Decides when a mark on the overlay no longer points at what it was drawn
/// on: the window under it was scrolled, moved, resized or closed, or another
/// window came to the front. It gives back the marks to fade out. Panels
/// point at nothing and are never handed to it. Pure, unit tested.
public struct MarkWatch: Sendable {
    /// One on-screen window, Quartz global points.
    public struct Window: Equatable, Sendable {
        public var id: Int
        public var x: Double
        public var y: Double
        public var w: Double
        public var h: Double
        /// One of Freefall's own windows that takes the mouse (the notch bar, Settings).
        public var own: Bool

        public init(id: Int, x: Double, y: Double, w: Double, h: Double, own: Bool = false) {
            self.id = id
            self.x = x
            self.y = y
            self.w = w
            self.h = h
            self.own = own
        }

        func contains(_ px: Double, _ py: Double) -> Bool { px >= x && px < x + w && py >= y && py < y + h }

        func sameFrame(_ o: Window) -> Bool {
            max(abs(x - o.x), abs(y - o.y), abs(w - o.w), abs(h - o.h)) <= MarkWatch.moveSlack
        }
    }

    /// Net scroll (points) that counts; less is a finger resting on a trackpad.
    public static let scrollSlack = 12.0
    /// Scroll events further apart than this (seconds) are separate scrolls.
    public static let scrollGap = 0.5
    /// For this long after a mark is drawn, what Freefall's own command did does
    /// not count: the scroll or the window was already on its way.
    public static let grace = 1.0
    /// A window that moved by no more than this (points) did not move.
    public static let moveSlack = 2.0
    /// Smaller windows of other apps are ignored: a browser's status bubble
    /// comes and goes in front whenever the pointer passes a link.
    public static let minSide = 100.0

    struct Mark: Sendable {
        var x: Double
        var y: Double
        var drawn: Double
        /// The window it sits on; nil on the desktop, the menu bar or the Dock.
        var window: Window?
        /// The window in front since then.
        var front: Int?
    }

    private(set) var marks: [UUID: Mark] = [:]
    /// Front to back, as last seen.
    private var windows: [Window] = []
    private var scroll: (window: Int, dx: Double, dy: Double, last: Double)?

    public init() {}

    public var isEmpty: Bool { marks.isEmpty }
    public func watches(_ id: UUID) -> Bool { marks[id] != nil }

    /// A mark that points at (`x`, `y`) was just drawn. `windows`: front to back.
    public mutating func drawn(_ id: UUID, x: Double, y: Double, windows: [Window], now: Double) {
        see(windows)
        marks[id] = anchored(x: x, y: y, drawn: now)
    }

    /// Forget the marks that are gone.
    public mutating func keep(_ ids: Set<UUID>) { marks = marks.filter { ids.contains($0.key) } }

    /// A scroll at (`x`, `y`). `ours`: Freefall's own command, given once with
    /// its whole distance. Uses the windows last seen, so it is cheap enough
    /// for every scroll event.
    public mutating func scrolled(x: Double, y: Double, dx: Double, dy: Double, ours: Bool, now: Double) -> Set<UUID> {
        guard !marks.isEmpty, let hit = windows.first(where: { $0.contains(x, y) }), !hit.own else { return [] }
        var total = (dx: dx, dy: dy)
        if !ours {
            if let s = scroll, s.window == hit.id, now - s.last <= Self.scrollGap {
                total = (dx: s.dx + dx, dy: s.dy + dy)
            }
            scroll = (window: hit.id, dx: total.dx, dy: total.dy, last: now)
        }
        guard (total.dx * total.dx + total.dy * total.dy).squareRoot() >= Self.scrollSlack else { return [] }
        return drop { $0.window?.id == hit.id && !(ours && now - $0.drawn <= Self.grace) }
    }

    /// The windows now, front to back. `ours`: Freefall has just run a command
    /// that can move windows or bring one to the front.
    public mutating func windowsNow(_ list: [Window], ours: Bool, now: Double) -> Set<UUID> {
        see(list)
        let front = frontID
        for (id, m) in marks {
            if ours, now - m.drawn <= Self.grace {
                marks[id] = anchored(x: m.x, y: m.y, drawn: m.drawn)
            } else if let w = m.window, w.id == front {
                marks[id]?.front = front  // the user went to the marked window: that is what the mark is for
            }
        }
        return drop { m in
            if let w = m.window {
                guard let same = list.first(where: { $0.id == w.id }), same.sameFrame(w) else { return true }
            }
            return m.front != front
        }
    }

    private var frontID: Int? { windows.first { !$0.own }?.id }

    private mutating func see(_ list: [Window]) {
        windows = list.filter { $0.own || min($0.w, $0.h) >= Self.minSide }
    }

    private func anchored(x: Double, y: Double, drawn: Double) -> Mark {
        Mark(x: x, y: y, drawn: drawn, window: windows.first { !$0.own && $0.contains(x, y) }, front: frontID)
    }

    private mutating func drop(_ gone: (Mark) -> Bool) -> Set<UUID> {
        let ids = Set(marks.filter { gone($0.value) }.keys)
        for id in ids { marks[id] = nil }
        return ids
    }
}
