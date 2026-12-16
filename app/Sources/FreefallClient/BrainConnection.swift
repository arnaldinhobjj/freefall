import Foundation
import FreefallCore

/// One WebSocket to the brain (`/v1/session`). Text frames are JSON
/// envelopes, binary frames are media. Callbacks arrive on the main queue.
public final class BrainConnection: NSObject, URLSessionWebSocketDelegate {
    public let url: URL
    public var onEvent: ((Envelope) -> Void)?
    public var onMedia: ((MediaFrame) -> Void)?
    public var onOpen: (() -> Void)?
    public var onClose: ((String) -> Void)?
    var task: URLSessionWebSocketTask?
    lazy var session = URLSession(configuration: .ephemeral, delegate: self, delegateQueue: nil)
    public private(set) var isOpen = false
    public private(set) var sentFrames = 0
    public private(set) var sentEvents = 0

    /// The token of the brain the app started; nil for a brain someone else runs.
    public let token: String?
    var nonce = ""

    public init(url: URL, token: String? = nil) {
        self.url = url
        self.token = token
    }

    public func connect() {
        var request = URLRequest(url: url)
        if let token {
            nonce = BrainLaunch.newToken()
            request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
            request.setValue(nonce, forHTTPHeaderField: BrainLaunch.nonceHeader)
        }
        let t = session.webSocketTask(with: request)
        t.maximumMessageSize = 16 << 20
        task = t
        t.resume()
        receive()
    }

    public func close() {
        task?.cancel(with: .normalClosure, reason: nil)
        isOpen = false
    }

    public func send(_ env: Envelope) {
        guard let text = try? env.encoded() else { return }
        sentEvents += 1
        task?.send(.string(text)) { [weak self] err in
            if let err { self?.closed("send failed: \(err.localizedDescription)") }
        }
    }

    /// `done` runs on the main queue once the socket has taken the frame (or failed).
    public func send(media: MediaFrame, done: (() -> Void)? = nil) {
        sentFrames += 1
        task?.send(.data(media.encoded())) { [weak self] err in
            if let err { self?.closed("send failed: \(err.localizedDescription)") }
            if let done { DispatchQueue.main.async(execute: done) }
        }
    }

    func receive() {
        task?.receive { [weak self] result in
            guard let self else { return }
            switch result {
            case .failure(let e):
                self.closed(e.localizedDescription)
            case .success(let msg):
                if case .string(let s) = msg, let env = try? Envelope.decode(s) {
                    DispatchQueue.main.async { self.onEvent?(env) }
                } else if case .data(let d) = msg, let m = try? MediaFrame.decode(d) {
                    DispatchQueue.main.async { self.onMedia?(m) }
                }
                self.receive()
            }
        }
    }

    func closed(_ why: String) {
        guard isOpen || task != nil else { return }
        isOpen = false
        task = nil
        DispatchQueue.main.async { self.onClose?(why) }
    }

    /// True when no proof is needed, or the brain answered our nonce correctly.
    func brainProved(_ response: URLResponse?) -> Bool {
        guard let token else { return true }
        let got = (response as? HTTPURLResponse)?.value(forHTTPHeaderField: BrainLaunch.proofHeader)
        return got == BrainLaunch.proof(token: token, nonce: nonce)
    }

    public func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask, didOpenWithProtocol protocol: String?) {
        guard brainProved(webSocketTask.response) else {
            // Something else took the brain's port: send it nothing.
            webSocketTask.cancel(with: .policyViolation, reason: nil)
            closed("the program at \(url.absoluteString) is not the brain Freefall started")
            return
        }
        isOpen = true
        DispatchQueue.main.async { self.onOpen?() }
    }

    public func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask,
                           didCloseWith closeCode: URLSessionWebSocketTask.CloseCode, reason: Data?)
    {
        let r = reason.map { String(decoding: $0, as: UTF8.self) } ?? ""
        closed("closed (\(closeCode.rawValue))\(r.isEmpty ? "" : ": " + r)")
    }
}
