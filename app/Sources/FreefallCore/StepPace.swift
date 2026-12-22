import Foundation

/// Settings > General > Careful: the next step waits until the screen has
/// settled after the last one. Pure, unit tested.
public enum StepPace {
    /// Settled: nothing has changed for this long (two frames at 4 fps).
    public static let quiet = 0.5
    /// A screen that never settles (a video, a clock) holds a step this long at most.
    public static let longest = 2.0

    /// Seconds to wait now. `acted`: when the last step was done; `changed`:
    /// the last frame that showed a change. All in session-clock seconds.
    public static func wait(now: Double, acted: Double?, changed: Double?) -> Double {
        guard let acted else { return 0 }
        let settled = max(acted, changed ?? acted) + quiet
        return max(0, min(settled, acted + longest) - now)
    }
}
