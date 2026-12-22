import CryptoKit
import Foundation
import Security

/// Pure logic for starting the local brain from the app: which provider spec,
/// which keys, which command, and what to tell the user when it fails.
/// The process itself lives in FreefallClient/BrainProcess.swift.
public enum BrainLaunch {
    /// A provider the app offers, with the brain's vendor prefix and key name.
    public struct Provider: Equatable, Sendable {
        public let name: String  // shown in the UI and stored in UserDefaults
        public let vendor: String  // brain spec prefix
        public let keyAccount: String?  // Keychain account = env var name
        public let defaultModel: String
        public let keyHint: String  // where to get a key, plain words
        /// Replays a fixed script without looking at the screen: dry run only.
        public var scripted: Bool { vendor == "fake" }
    }

    /// The mode a session really gets. The Demo model is always a dry run (its
    /// script would click and type blindly) or Guide (which never acts), and
    /// Drive needs consent.
    public static func effectiveMode(requested: InputMode, provider name: String, driveConsent: Bool) -> InputMode {
        if provider(named: name).scripted { return requested == .guide ? .guide : .dryRun }
        if requested == .drive && !driveConsent { return .background }
        return requested
    }

    public static let providers: [Provider] = [
        Provider(name: "OpenRouter", vendor: "openrouter", keyAccount: "OPENROUTER_API_KEY",
                 defaultModel: "google/gemini-3.1-flash-lite", keyHint: "One key for many models: openrouter.ai/keys"),
        Provider(name: "OpenAI", vendor: "openai", keyAccount: "OPENAI_API_KEY",
                 defaultModel: "gpt-6-luna", keyHint: "platform.openai.com/api-keys"),
        Provider(name: "Anthropic", vendor: "anthropic", keyAccount: "ANTHROPIC_API_KEY",
                 defaultModel: "claude-haiku-5-5", keyHint: "console.anthropic.com/settings/keys"),
        Provider(name: "Gemini", vendor: "gemini", keyAccount: "GEMINI_API_KEY",
                 defaultModel: "gemini-3.1-flash-lite", keyHint: "aistudio.google.com/apikey"),
        Provider(name: "Local", vendor: "ollama", keyAccount: nil,
                 defaultModel: "qwen2.5vl:7b", keyHint: "Runs on this Mac with Ollama, no key needed"),
        Provider(name: ChatGPTPlan.providerName, vendor: "chatgpt", keyAccount: nil,
                 defaultModel: "default", keyHint: "Uses your own Codex CLI (codex login), no API key"),
        Provider(name: ClaudePlan.providerName, vendor: "claude-code", keyAccount: nil,
                 defaultModel: "default", keyHint: "Uses your own Claude Code (claude auth login), no API key"),
        Provider(name: "Demo", vendor: "fake", keyAccount: nil,
                 defaultModel: "demo", keyHint: "A scripted model for a first look: no key, no network"),
    ]

    /// Every Keychain account the app can store (Settings > Models > API keys).
    public static var keyAccounts: [String] { providers.compactMap(\.keyAccount) }

    /// The accounts handed to the brain the app starts: the selected
    /// provider's key, the Live model's key, and the OpenAI key, which the
    /// brain uses for push-to-talk speech-to-text and the safety checker (it
    /// falls back to an offline checker without one). Other saved keys stay
    /// in the Keychain.
    /// The Keychain account of the key a live provider needs, or nil.
    public static func liveKeyAccount(_ liveProvider: String) -> String? {
        let liveVendor = liveProvider.split(separator: ":").first.map { $0.lowercased() } ?? ""
        return ["gemini-live": "GEMINI_API_KEY", "gemini": "GEMINI_API_KEY",
                "openai-realtime": "OPENAI_API_KEY", "realtime": "OPENAI_API_KEY",
                "openai": "OPENAI_API_KEY"][liveVendor]
    }

    public static func brainKeyAccounts(provider name: String, liveProvider: String) -> [String] {
        let liveKey = liveKeyAccount(liveProvider)
        var out: [String] = []
        for a in [provider(named: name).keyAccount, liveKey, "OPENAI_API_KEY"].compactMap({ $0 }) where !out.contains(a) {
            out.append(a)
        }
        return out
    }

    /// Environment for the brain the app starts: the app's own environment,
    /// plus the Keychain keys (child process only; never arguments, files or
    /// the WebSocket), plus the key names (never values) so the brain can say
    /// where its key came from, plus the exit-with-app switch: the brain quits
    /// when the app closes its stdin, so a crashed app never leaves a brain
    /// with stale keys behind.
    /// `token`, when given, locks the brain's WebSocket to this app (see `proof`).
    public static func childEnvironment(base: [String: String], keys: [String: String],
                                        token: String? = nil) -> [String: String] {
        var env = base
        env[tokenEnv] = token  // never pass on a token the app itself inherited
        let given = keys.filter { !$0.value.isEmpty }
        for (k, v) in given { env[k] = v }
        env["FREEFALL_APP_KEYS"] = given.keys.sorted().joined(separator: ",")
        env["FREEFALL_EXIT_WITH_APP"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        return env
    }

    /// The brain's `review_pause_s`: how long it waits before a send or a
    /// delete that it does not ask about, so the user can stop it.
    public static let reviewPauseEnv = "FREEFALL_REVIEW_PAUSE_S"

    /// Its value for Settings > Safety > Countdown. Nil until the user picks
    /// one, so the brain's own config still counts. Never 0: that is no pause.
    public static func reviewPause(countdown: Int?) -> String? {
        countdown.map { String(min(max($0, 1), 10)) }
    }

    // MARK: - Brain token

    /// The brain reads its client token from this variable (and drops it).
    public static let tokenEnv = "FREEFALL_BRAIN_TOKEN"
    public static let nonceHeader = "X-Freefall-Nonce"
    public static let proofHeader = "X-Freefall-Proof"

    /// 32 random bytes as hex: a fresh token for every brain the app starts.
    public static func newToken() -> String {
        var bytes = [UInt8](repeating: 0, count: 32)
        if SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes) != errSecSuccess {
            bytes = bytes.map { _ in UInt8.random(in: 0...255) }
        }
        return bytes.map { String(format: "%02x", $0) }.joined()
    }

    /// What the brain answers to the app's nonce: hex HMAC-SHA256(key: token, nonce).
    /// Only the brain the app started knows the token, so a program that took
    /// the brain's port first cannot produce it.
    public static func proof(token: String, nonce: String) -> String {
        let mac = HMAC<SHA256>.authenticationCode(for: Data(nonce.utf8), using: SymmetricKey(data: Data(token.utf8)))
        return Data(mac).map { String(format: "%02x", $0) }.joined()
    }

    /// Plain words when something the app did not start answers at the local brain URL.
    public static func foreignBrainMessage(brainURL: String) -> String {
        "Another program is answering at \(brainURL), and Freefall did not start it, so Freefall will not "
            + "send it your screen. Quit that program and retry. To use a brain you started yourself, "
            + "turn off Settings > Brain > Start the brain automatically."
    }

    /// In-memory fingerprint of the keys a brain was started with, so a
    /// changed key restarts it. Hasher is seeded per process; never persisted.
    public static func fingerprint(_ keys: [String: String]) -> Int {
        var h = Hasher()
        for (k, v) in keys.filter({ !$0.value.isEmpty }).sorted(by: { $0.key < $1.key }) {
            h.combine(k)
            h.combine(v)
        }
        return h.finalize()
    }

    /// Plain words when the app talks to a brain it did not start: keys saved
    /// in the app are not pushed to it.
    public static func externalBrainNote(brainURL: String, provider name: String, keySaved: Bool) -> String {
        let p = provider(named: name)
        var note = "Using the brain already running at \(brainURL)."
        if let account = p.keyAccount, keySaved {
            note += " Your \(p.name) key is saved in Freefall, but this brain was started outside the app and uses its own environment (\(account))."
        }
        return note
    }

    /// Scrub key values and common token shapes from text shown in the UI.
    public static func redact(_ text: String, secrets: [String]) -> String {
        var t = text
        for s in secrets where s.count >= 8 { t = t.replacingOccurrences(of: s, with: "[redacted]") }
        let patterns = [(#"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=\-]{6,}"#, "$1 [redacted]"),
                        (#"\bsk-[A-Za-z0-9_\-]{8,}"#, "[redacted]"),
                        (#"\bAIza[0-9A-Za-z_\-]{30,}"#, "[redacted]"),
                        (#"([?&](?:key|api[_-]?key|access[_-]?token|token)=)[^&\s"']+"#, "$1[redacted]")]
        for (p, r) in patterns {
            t = t.replacingOccurrences(of: p, with: r, options: [.regularExpression, .caseInsensitive])
        }
        return t
    }

    public static func provider(named name: String) -> Provider {
        providers.first { $0.name.lowercased() == name.lowercased() } ?? providers[0]
    }

    /// "OpenRouter" + "google/gemini-3.1-flash-lite" -> "openrouter:google/gemini-3.1-flash-lite".
    public static func spec(provider name: String, model: String) -> String {
        let p = provider(named: name)
        let m = model.trimmingCharacters(in: .whitespacesAndNewlines)
        return "\(p.vendor):\(m.isEmpty ? p.defaultModel : m)"
    }

    /// An absolute WebSocket endpoint from the app's Brain settings.
    public static func sessionURL(_ value: String) -> URL? {
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let components = URLComponents(string: trimmed),
              let scheme = components.scheme?.lowercased(), ["ws", "wss"].contains(scheme),
              let host = components.host, !host.isEmpty,
              components.fragment == nil,
              components.port.map({ (1...65535).contains($0) }) ?? true
        else { return nil }
        return components.url
    }

    /// Host and port when the brain URL points at this Mac (the only case the app starts a brain).
    public static func localEndpoint(_ urlString: String) -> (host: String, port: Int)? {
        guard let u = URL(string: urlString), let host = u.host?.lowercased(),
              ["127.0.0.1", "localhost", "::1"].contains(host) else { return nil }
        return (host == "localhost" ? "127.0.0.1" : host, u.port ?? 8765)
    }

    /// Where `make app` / `scripts/install.sh` recorded the brain.
    public struct Install: Codable, Equatable, Sendable {
        public var python: String?
        public var root: String?
        public init(python: String? = nil, root: String? = nil) {
            self.python = python
            self.root = root
        }
    }

    public struct Command: Equatable, Sendable {
        public var executable: String
        public var arguments: [String]
    }

    public enum LaunchError: Error, Equatable {
        case notInstalled
    }

    /// The repo root when the app runs from `<root>/app/build/Freefall.app`.
    public static func rootNextTo(bundlePath: String) -> String {
        URL(fileURLWithPath: bundlePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().path
    }

    /// The Python the release build ships inside the app (app/scripts/bundle-brain.sh).
    public static func bundledPython(bundlePath: String) -> String {
        bundlePath + "/Contents/Resources/brain/bin/python3"
    }

    /// Pick the command: the brain bundled in the app (release builds), then
    /// the recorded venv Python, then the venv next to the app, then `uv run`
    /// in the repo. `exists` is injected for tests.
    public static func command(install: Install?, bundlePath: String, uvCandidates: [String],
                               host: String, port: Int, providerSpec: String,
                               exists: (String) -> Bool) throws -> Command {
        let serve = ["-m", "freefall.cli", "serve", "--host", host, "--port", String(port), "--provider", providerSpec]
        let bundled = bundledPython(bundlePath: bundlePath)
        if exists(bundled) {
            // -I: isolated, so PYTHONPATH, user site-packages and the working
            // folder cannot put other code in front of the bundled brain.
            return Command(executable: bundled, arguments: ["-I"] + serve)
        }
        let nearRoot = rootNextTo(bundlePath: bundlePath)
        let roots = [install?.root, nearRoot].compactMap { $0 }.filter { exists($0 + "/pyproject.toml") }
        let pythons = [install?.python] + roots.map { $0 + "/.venv/bin/python" }
        if let py = pythons.compactMap({ $0 }).first(where: exists) {
            return Command(executable: py, arguments: serve)
        }
        if let root = roots.first, let uv = uvCandidates.first(where: exists) {
            return Command(executable: uv, arguments: ["run", "--quiet", "--project", root, "python"] + serve)
        }
        throw LaunchError.notInstalled
    }

    public static let notInstalledMessage =
        "Freefall could not find its brain. In the Freefall folder, run: make app"

    /// Turn the tail of the brain's log into one plain sentence.
    public static func explain(logTail: String, port: Int) -> String {
        let t = logTail
        if t.contains("No module named") || t.contains("ModuleNotFoundError") {
            return "The brain's Python setup is incomplete. In the Freefall folder, run: make app"
        }
        if t.contains("already in use") || t.contains("Address already in use") || t.contains("Errno 48") {
            return "Port \(port) is taken by another program. Quit it, or change the brain URL in Settings."
        }
        if t.contains("must be private") {
            return "The folder ~/.freefall is shared with other users. Run: chmod 700 ~/.freefall"
        }
        if t.contains("requires a different Python") || t.contains("SyntaxError") {
            return "The brain needs Python 3.11 or newer. Run: make app"
        }
        let last = t.split(separator: "\n").map { $0.trimmingCharacters(in: .whitespaces) }.last { !$0.isEmpty }
        if let last, !last.isEmpty {
            return "The brain stopped: \(last.prefix(160))"
        }
        return "The brain did not start. See ~/Library/Logs/Freefall/brain.log"
    }
}
