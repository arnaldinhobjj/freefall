import AVFoundation
import Combine
import Foundation

/// Converts any PCM buffer to 24 kHz mono 16-bit little-endian samples.
public final class PCMConverter {
    public static let outputFormat = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 24_000, channels: 1, interleaved: true)!
    let converter: AVAudioConverter

    public init?(from input: AVAudioFormat) {
        guard let c = AVAudioConverter(from: input, to: Self.outputFormat) else { return nil }
        converter = c
    }

    public func convert(_ buffer: AVAudioPCMBuffer) -> [Int16] {
        let ratio = Self.outputFormat.sampleRate / buffer.format.sampleRate
        let capacity = AVAudioFrameCount(Double(buffer.frameLength) * ratio + 32)
        guard let out = AVAudioPCMBuffer(pcmFormat: Self.outputFormat, frameCapacity: capacity) else { return [] }
        var fed = false
        var err: NSError?
        converter.convert(to: out, error: &err) { _, status in
            if fed {
                status.pointee = .noDataNow
                return nil
            }
            fed = true
            status.pointee = .haveData
            return buffer
        }
        guard err == nil, let p = out.int16ChannelData else { return [] }
        return Array(UnsafeBufferPointer(start: p[0], count: Int(out.frameLength)))
    }
}

/// Collects samples and emits fixed-size chunks (default 40 ms at 24 kHz).
public struct PCMChunker {
    public let samplesPerChunk: Int
    var pending: [Int16] = []

    public init(chunkMs: Int = 40, sampleRate: Int = 24_000) {
        precondition((20...40).contains(chunkMs), "chunks are 20-40 ms")
        samplesPerChunk = sampleRate * chunkMs / 1000
    }

    /// Little-endian PCM16 chunks ready to send.
    public mutating func push(_ samples: [Int16]) -> [Data] {
        pending += samples
        var out: [Data] = []
        while pending.count >= samplesPerChunk {
            let chunk = pending.prefix(samplesPerChunk)
            pending.removeFirst(samplesPerChunk)
            out.append(Self.littleEndian(Array(chunk)))
        }
        return out
    }

    public mutating func flush() -> Data? {
        guard !pending.isEmpty else { return nil }
        defer { pending.removeAll() }
        return Self.littleEndian(pending)
    }

    public static func littleEndian(_ s: [Int16]) -> Data {
        var d = Data(capacity: s.count * 2)
        for v in s {
            let u = UInt16(bitPattern: v)
            d.append(UInt8(u & 0xFF))
            d.append(UInt8(u >> 8))
        }
        return d
    }
}

/// RMS level in 0...1 (dBFS -50...0 mapped linearly), drives the listening rings.
public enum AudioLevel {
    public static func rms(_ s: [Int16]) -> Double {
        guard !s.isEmpty else { return 0 }
        var sum = 0.0
        for v in s { let f = Double(v) / 32768; sum += f * f }
        return (sum / Double(s.count)).squareRoot()
    }

    public static func level(_ s: [Int16]) -> Double {
        let r = rms(s)
        guard r > 0 else { return 0 }
        let db = 20 * log10(r)
        return min(1, max(0, (db + 50) / 50))
    }
}

/// Request access without opening an audio stream.
@MainActor
public final class MicrophonePermission: ObservableObject {
    @Published public private(set) var status: AVAuthorizationStatus
    @Published public private(set) var requesting = false
    private let readStatus: () -> AVAuthorizationStatus
    private let request: () async -> Bool

    public convenience init() {
        self.init(readStatus: { MicStreamer.permission },
                  request: { await AVCaptureDevice.requestAccess(for: .audio) })
    }

    init(readStatus: @escaping () -> AVAuthorizationStatus, request: @escaping () async -> Bool) {
        self.readStatus = readStatus
        self.request = request
        status = readStatus()
    }

    public func refresh() {
        let current = readStatus()
        if current != status { status = current }
    }

    public func resolve(openSettings: () -> Void) async {
        guard !requesting else { return }
        refresh()
        guard status == .notDetermined else {
            openSettings()
            return
        }
        requesting = true
        defer { requesting = false }
        _ = await request()
        refresh()
    }
}

/// Microphone -> 24 kHz mono PCM16 chunks. Starting it opens the mic (and may
/// prompt for permission); nothing starts it until the user holds the talk key.
///
/// AVAudioEngine stops itself when the input device changes (AirPods in or
/// out). While running, that restarts the mic on the new device; `onLost`
/// says when it could not.
public final class MicStreamer {
    public enum MicError: Error { case noInput }
    var engine = AVAudioEngine()
    private var configObserver: NSObjectProtocol?
    private var restarts = 0
    private var lastRestart = Date.distantPast
    /// The mic was open and could not be reopened after a device change (main queue).
    public var onLost: (() -> Void)?
    var converter: PCMConverter?
    var chunker = PCMChunker()
    public var onChunk: ((Data) -> Void)?
    public var onLevel: ((Double) -> Void)?
    public private(set) var running = false

    public init() {}

    public static var permission: AVAuthorizationStatus { AVCaptureDevice.authorizationStatus(for: .audio) }

    public func start() throws {
        guard !running else { return }
        restarts = 0
        try open()
        running = true
    }

    private func open() throws {
        // A fresh engine: a used one can keep the old device's format.
        engine = AVAudioEngine()
        let input = engine.inputNode
        let fmt = input.outputFormat(forBus: 0)
        // No input device (a Mac mini without a mic): installTap would raise
        // an exception Swift cannot catch.
        guard fmt.sampleRate > 0, fmt.channelCount > 0 else { throw MicError.noInput }
        converter = PCMConverter(from: fmt)
        input.installTap(onBus: 0, bufferSize: 1024, format: fmt) { [weak self] buf, _ in self?.handle(buf) }
        do { try engine.start() } catch {
            input.removeTap(onBus: 0)  // a second tap on the bus would crash the next start
            throw error
        }
        configObserver = NotificationCenter.default.addObserver(
            forName: .AVAudioEngineConfigurationChange, object: engine, queue: .main) { [weak self] _ in self?.deviceChanged() }
    }

    private func shut() {
        if let o = configObserver { NotificationCenter.default.removeObserver(o) }
        configObserver = nil
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
    }

    private func deviceChanged() {
        guard running, !engine.isRunning else { return }
        shut()
        // Only changes in quick succession count: a device that keeps
        // resetting must not restart the mic forever.
        restarts = Date().timeIntervalSince(lastRestart) > 10 ? 1 : restarts + 1
        lastRestart = Date()
        reopen(triesLeft: 10)
    }

    /// The new device can take a moment to be ready.
    private func reopen(triesLeft: Int) {
        guard running else { return }
        if restarts <= 20, (try? open()) != nil { return }
        guard restarts <= 20, triesLeft > 0 else {
            running = false
            onLost?()
            return
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { [weak self] in self?.reopen(triesLeft: triesLeft - 1) }
    }

    public func stop() {
        guard running else { return }
        running = false
        if configObserver != nil { shut() }  // nil while waiting for a new device
        if let tail = chunker.flush() { onChunk?(tail) }
    }

    /// Public so tests can feed generated buffers without a microphone.
    public func handle(_ buf: AVAudioPCMBuffer) {
        if converter == nil { converter = PCMConverter(from: buf.format) }
        guard let samples = converter?.convert(buf), !samples.isEmpty else { return }
        onLevel?(AudioLevel.level(samples))
        for c in chunker.push(samples) { onChunk?(c) }
    }
}
