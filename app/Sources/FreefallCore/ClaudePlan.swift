import Foundation

/// "Use my Claude plan": the brain plans through the Claude Code CLI the user
/// installed and signed in to (`claude auth login`). The twin of ChatGPTPlan,
/// with the same rules: Freefall never installs the CLI, never opens its
/// credentials, and keeps only a category from its status output.
public enum ClaudePlan {
    /// The name in the provider list (BrainLaunch.providers) and in UserDefaults.
    public static let providerName = "Claude plan"

    /// The one line shown next to the option.
    public static let explainer =
        "Plans with your Claude plan through the Claude Code CLI you signed in to. No API key; Freefall only runs the CLI and never reads your Claude sign-in."

    public enum SignIn: Equatable, Sendable {
        case unchecked, missing, signedIn, signedOut, unknown

        /// One plain sentence for Settings and onboarding.
        public var summary: String {
            switch self {
            case .unchecked: return "Checking for Claude Code"
            case .missing: return "Claude Code not found. Install it, then run claude auth login in Terminal."
            case .signedIn: return "Claude Code found, signed in."
            case .signedOut: return "Claude Code found but not signed in. Run claude auth login in Terminal."
            case .unknown: return "Claude Code found; could not tell if it is signed in. Run claude update in Terminal."
            }
        }

        /// The option can be turned on only when signed in.
        public var usable: Bool { self == .signedIn }
    }

    /// The first trusted `claude`; same search as `find_claude` in the brain.
    public static func find(path: String?, home: String, explicit: String? = nil, nvmBins: [String] = [],
                            cwd: String? = FileManager.default.currentDirectoryPath,
                            isTrusted: (String) -> Bool) -> String? {
        ChatGPTPlan.find(path: path, home: home, explicit: explicit, nvmBins: nvmBins, cwd: cwd, name: "claude",
                         extraDirs: ["\(home)/.claude/local"], isTrusted: isTrusted)
    }

    /// The environment `claude auth status` gets: no keys, trusted PATH folders only.
    public static func childEnvironment(_ env: [String: String], claude: String, home: String, nvmBins: [String] = [],
                                        isSafeFolder: (String) -> Bool = { ChatGPTPlan.safeItem($0) }) -> [String: String] {
        var out = ChatGPTPlan.childEnvironment(env, codex: claude, home: home, nvmBins: nvmBins, isSafeFolder: isSafeFolder)
        out["CODEX_HOME"] = nil
        for name in ["CLAUDE_CONFIG_DIR", "NODE_EXTRA_CA_CERTS"] { out[name] = env[name] }
        return out
    }

    /// `claude auth status` (JSON) -> a category. The text, which can name the
    /// account, is never kept.
    public static func classify(output: String) -> SignIn {
        guard let object = try? JSONSerialization.jsonObject(with: Data(output.utf8)),
              let fields = object as? [String: Any], let signedIn = fields["loggedIn"] as? Bool else { return .unknown }
        return signedIn ? .signedIn : .signedOut
    }
}
