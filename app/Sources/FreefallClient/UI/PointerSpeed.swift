import Foundation

/// How fast the companion flies to a target before Freefall acts there.
/// The action fires on landing (ClientSession.pump), so a slower flight is
/// easier to follow and a faster one finishes sooner. Skydive lets you slow
/// its pointer down to track clicks or speed it up; this is the same choice
/// (Settings > General > Pointer speed).
public enum PointerSpeed: String, CaseIterable, Identifiable, Sendable {
    case slow, normal, fast, instant

    public static let defaultsKey = "pointerSpeed"

    public var id: String { rawValue }

    public var label: String {
        switch self {
        case .slow: return "Slow"
        case .normal: return "Normal"
        case .fast: return "Fast"
        case .instant: return "Instant"
        }
    }

    public var help: String {
        switch self {
        case .slow: return "Easy to follow every click."
        case .normal: return "Fast, still easy to see where it goes."
        case .fast: return "Short hops; acts sooner."
        case .instant: return "Acts at once; the companion jumps."
        }
    }

    /// Multiplier on the flight time. Never zero: Flight divides by it.
    public var scale: Double {
        switch self {
        case .slow: return 1.8
        case .normal: return 1
        case .fast: return 0.45
        case .instant: return 0.08
        }
    }

    /// The choice saved in the app's defaults, Normal when unset or unknown.
    public static var current: PointerSpeed {
        UserDefaults.standard.string(forKey: defaultsKey).flatMap(PointerSpeed.init(rawValue:)) ?? .normal
    }
}
