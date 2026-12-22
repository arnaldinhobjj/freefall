import Foundation

/// Decides when capture moves to another display. It follows whichever
/// changed display last, the pointer or the window in front, once it has
/// stayed there for `settle` seconds, and only while Freefall is idle: the
/// user may work on one display while a task runs on another. Pure, unit tested.
public struct DisplayFollow: Sendable {
    public var settle: Double
    private var pointer: UInt32?
    private var front: UInt32?
    private var wanted: (id: UInt32, since: Double)?

    public init(settle: Double = 1.5) { self.settle = settle }

    /// The display to capture now, or nil to stay. `pointer` and `front` are
    /// the displays they are on, nil when unknown (they then count as not
    /// moved); `now` is in seconds.
    public mutating func next(current: UInt32, pointer p: UInt32?, front f: UInt32?, idle: Bool, now: Double) -> UInt32? {
        // The first sight of each is where things stand, not a move. When both
        // move at once the pointer wins.
        if let f, f != front {
            if front != nil { want(f, now) }
            front = f
        }
        if let p, p != pointer {
            if pointer != nil { want(p, now) }
            pointer = p
        }
        guard let w = wanted else { return nil }
        if w.id == current {
            wanted = nil
            return nil
        }
        guard idle, now - w.since >= settle else { return nil }
        wanted = nil
        return w.id
    }

    private mutating func want(_ id: UInt32, _ now: Double) {
        if wanted?.id != id { wanted = (id: id, since: now) }
    }
}
