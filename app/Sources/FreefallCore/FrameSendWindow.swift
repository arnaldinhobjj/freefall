import Foundation

/// Backpressure for screen frames on the brain socket. The socket's send
/// queue has no bound: when the brain (or the link) is slow, frames would
/// queue and the brain would plan on a screen seconds old. At most `limit`
/// frames are in flight; a frame offered while the window is full waits as
/// the one pending frame, and a newer offer replaces it (the older one is
/// dropped, counted in `dropped`). When a send completes, the pending frame,
/// now the newest, goes next.
public struct FrameSendWindow<Frame> {
    public let limit: Int
    public private(set) var inFlight = 0
    public private(set) var pending: Frame?
    public private(set) var dropped = 0

    public init(limit: Int = 2) { self.limit = max(1, limit) }

    /// The frame to send now, or nil when it waits (or replaced one waiting).
    public mutating func offer(_ f: Frame) -> Frame? {
        if inFlight < limit {
            inFlight += 1
            return f
        }
        if pending != nil { dropped += 1 }
        pending = f
        return nil
    }

    /// A send finished (sent or failed): the frame to send next, if any.
    public mutating func completed() -> Frame? {
        inFlight = max(0, inFlight - 1)
        guard let next = pending else { return nil }
        pending = nil
        inFlight += 1
        return next
    }

    /// The connection closed: nothing is in flight or waiting any more.
    public mutating func reset() {
        inFlight = 0
        pending = nil
    }
}
