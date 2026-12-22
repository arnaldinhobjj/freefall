import Darwin
import Foundation
import FreefallCore

/// Starts the local brain when nothing listens on the brain port, and stops it
/// when the app quits. Keys come in as environment variables for the child
/// only (never arguments, files, logs or the WebSocket), and are read from the
/// Keychain only when this class starts or checks its own brain: a brain
/// someone else runs never gets them. Output goes to
/// ~/Library/Logs/Freefall/brain.log. The child exits when the app goes away
/// (its stdin closes), so a crash never leaves a brain with stale keys behind.
public final class BrainProcess {
    public enum Outcome: Equatable {
        case alreadyRunning  // someone else's brain answered (or the URL is remote); the app decides
        case started
        case failed(String)  // plain words for the UI
    }

    public private(set) var process: Process?
    public private(set) var spec: String?
    private(set) var keysPrint: Int?
    /// The token the brain we started accepts (nil when we run none). The
    /// session presents it, and checks the brain's proof of it.
    public private(set) var token: String?
    private var stdinPipe: Pipe?
    public var startTimeout: TimeInterval = 25
    /// Overrides for tests; the app uses the defaults.
    public var install: BrainLaunch.Install? = BrainProcess.readInstall()
    public var bundlePath = Bundle.main.bundlePath
    public var logURL = BrainProcess.defaultLogURL
    public var baseEnvironment = ProcessInfo.processInfo.environment
    let queue = DispatchQueue(label: "ai.freefall.brain")
    /// "host:port" the brain we started listens on.
    private(set) var endpoint: String?
    /// Set by stop() so a start that is still waiting gives up at once
    /// (quitting would otherwise hang for up to `startTimeout`).
    private let cancelLock = NSLock()
    private var stopsPending = 0
    private var isCancelled: Bool { cancelLock.withLock { stopsPending > 0 } }

    public static var defaultLogURL: URL {
        let dir = FileManager.default.urls(for: .libraryDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Logs/Freefall")
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir.appendingPathComponent("brain.log")
    }

    /// ~/Library/Application Support/Freefall/brain.json, written by `make app`.
    public static var installURL: URL {
        FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Freefall/brain.json")
    }

    public static func readInstall() -> BrainLaunch.Install? {
        guard let d = try? Data(contentsOf: installURL) else { return nil }
        return try? JSONDecoder().decode(BrainLaunch.Install.self, from: d)
    }

    static var uvCandidates: [String] {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        return [home + "/.local/bin/uv", "/opt/homebrew/bin/uv", "/usr/local/bin/uv", home + "/.cargo/bin/uv"]
    }

    public init() {}

    public var running: Bool { process?.isRunning == true }

    /// True when something accepts TCP connections on host:port.
    public static func listening(host: String, port: Int) -> Bool {
        if host == "::1" { return listening6(port: port) }
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { return false }
        defer { close(fd) }
        var addr = sockaddr_in()
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = in_port_t(UInt16(port).bigEndian)
        addr.sin_addr.s_addr = inet_addr(host)
        let r = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size)) }
        }
        return r == 0
    }

    /// The same for the IPv6 loopback address.
    private static func listening6(port: Int) -> Bool {
        let fd = socket(AF_INET6, SOCK_STREAM, 0)
        guard fd >= 0 else { return false }
        defer { close(fd) }
        var addr = sockaddr_in6()
        addr.sin6_family = sa_family_t(AF_INET6)
        addr.sin6_port = in_port_t(UInt16(port).bigEndian)
        addr.sin6_addr = in6addr_loopback
        let r = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(fd, $0, socklen_t(MemoryLayout<sockaddr_in6>.size)) }
        }
        return r == 0
    }

    /// Make sure a brain answers at `brainURL`. Starts one with `providerSpec`
    /// when the URL is local and nothing listens; restarts our own child when
    /// the address, the spec or a key changed. `keys` (the Keychain read) is called only for
    /// a brain this object starts or already owns. Calls `done` on the main queue.
    public func ensure(brainURL: String, providerSpec: String, keys: @escaping () -> [String: String],
                       done: @escaping (Outcome) -> Void) {
        guard let ep = BrainLaunch.localEndpoint(brainURL) else {
            DispatchQueue.main.async { done(.alreadyRunning) }  // remote brain: not ours to start
            return
        }
        queue.async { [self] in
            var current: [String: String]?
            if running {
                let k = keys()
                current = k
                if endpoint != Self.endpoint(ep.host, ep.port) || spec != providerSpec || keysPrint != BrainLaunch.fingerprint(k) { stopNow() }
            }
            if Self.listening(host: ep.host, port: ep.port) {
                let mine = running
                DispatchQueue.main.async { done(mine ? .started : .alreadyRunning) }
                return
            }
            let outcome = start(host: ep.host, port: ep.port, providerSpec: providerSpec, keys: current ?? keys())
            DispatchQueue.main.async { done(outcome) }
        }
    }

    static func endpoint(_ host: String, _ port: Int) -> String { "\(host):\(port)" }

    func start(host: String, port: Int, providerSpec: String, keys: [String: String]) -> Outcome {
        guard !isCancelled else { return .failed(Self.cancelledMessage) }
        let cmd: BrainLaunch.Command
        do {
            cmd = try BrainLaunch.command(
                install: install ?? Self.readInstall(), bundlePath: bundlePath, uvCandidates: Self.uvCandidates,
                host: host, port: port, providerSpec: providerSpec,
                exists: { FileManager.default.fileExists(atPath: $0) })
        } catch {
            return .failed(BrainLaunch.notInstalledMessage)
        }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: cmd.executable)
        p.arguments = cmd.arguments
        let token = BrainLaunch.newToken()
        var env = BrainLaunch.childEnvironment(base: baseEnvironment, keys: keys, token: token)
        // Settings > Privacy > Zero retention (HistoryStore.zeroRetentionKey in the app).
        if UserDefaults.standard.bool(forKey: "zeroRetention") { env["FREEFALL_ZERO_RETENTION"] = "1" }
        // Settings > Privacy > Learn from my tasks (AppState.learnFromTasks, on unless turned off).
        if UserDefaults.standard.object(forKey: "learnFromTasks") as? Bool == false { env["FREEFALL_LEARN"] = "0" }
        // Settings > Safety > Countdown (AppState.countdown; stored once changed).
        if let pause = BrainLaunch.reviewPause(countdown: UserDefaults.standard.object(forKey: "countdown") as? Int) {
            env[BrainLaunch.reviewPauseEnv] = pause
        }
        p.environment = env
        let log = logURL
        // Owner-only log (0600): it never holds keys, but it holds what the brain said.
        FileManager.default.createFile(atPath: log.path, contents: nil, attributes: [.posixPermissions: 0o600])
        if let h = try? FileHandle(forWritingTo: log) {
            p.standardOutput = h
            p.standardError = h
        }
        let pipe = Pipe()  // we keep the write end; it closes when this app exits
        p.standardInput = pipe
        do {
            try p.run()
        } catch {
            return .failed("Could not start the brain (\(cmd.executable)): \(error.localizedDescription)")
        }
        process = p
        endpoint = Self.endpoint(host, port)
        self.token = token
        spec = providerSpec
        keysPrint = BrainLaunch.fingerprint(keys)
        stdinPipe = pipe
        let deadline = Date().addingTimeInterval(startTimeout)
        while Date() < deadline {
            if Self.listening(host: host, port: port) { return .started }
            if !p.isRunning { break }
            if isCancelled {
                stopNow()
                return .failed(Self.cancelledMessage)
            }
            Thread.sleep(forTimeInterval: 0.2)
        }
        let tail = BrainLaunch.redact(logTail(), secrets: Array(keys.values))
        stopNow()
        return .failed(BrainLaunch.explain(logTail: tail, port: port))
    }

    /// The app went away without quitting cleanly (tests only): close the
    /// brain's stdin as a crash would, and forget the child.
    func simulateAppExit() {
        try? stdinPipe?.fileHandleForWriting.close()
        stdinPipe = nil
    }

    func logTail(bytes: Int = 4000) -> String {
        guard let d = try? Data(contentsOf: logURL) else { return "" }
        return String(decoding: d.suffix(bytes), as: UTF8.self)
    }

    func stopNow() {
        guard let p = process else { return }
        if p.isRunning {
            p.terminate()
            let deadline = Date().addingTimeInterval(3)
            while p.isRunning, Date() < deadline { Thread.sleep(forTimeInterval: 0.05) }
            if p.isRunning { kill(p.processIdentifier, SIGKILL) }
        }
        try? stdinPipe?.fileHandleForWriting.close()
        stdinPipe = nil
        process = nil
        endpoint = nil
        token = nil
        spec = nil
        keysPrint = nil
    }

    /// Stop the brain we started (no-op for a brain someone else runs).
    /// A start still in progress is given up, not waited for.
    public func stop() {
        cancelLock.withLock { stopsPending += 1 }
        queue.sync {
            stopNow()
            cancelLock.withLock { stopsPending -= 1 }
        }
    }

    static let cancelledMessage = "The brain was stopped while it was starting."

}
