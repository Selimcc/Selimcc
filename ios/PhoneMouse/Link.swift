import Foundation

/// WebSocket link to phone_mouse.py on the computer.
final class Link: NSObject, URLSessionWebSocketDelegate {
    var onStatus: ((String, Bool) -> Void)?
    var onOpen: (() -> Void)?            // connected (again): time to say hello and send the settings

    private var session: URLSession!
    private var socket: URLSessionWebSocketTask?
    private var endpoint: URL?
    private var host: String?
    private var isOpen = false
    private var unsentReleases: [[String: Any]] = []
    private var unsentLogs: [[String: Any]] = []

    var isConnected: Bool { isOpen }

    override init() {
        super.init()
        session = URLSession(configuration: .default, delegate: self, delegateQueue: .main)
        _ = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in
            self?.send(["t": "p"])    // keep-alive: the computer releases held buttons if the phone goes quiet
        }
    }

    /// `page` is the link printed by phone_mouse.py: https://<computer>:<port>/?k=<key>
    func connect(to page: URL) {
        guard var parts = URLComponents(url: page, resolvingAgainstBaseURL: false), parts.scheme == "https"
        else { return }
        parts.scheme = "wss"
        parts.path = "/ws"
        endpoint = parts.url
        host = parts.host
        open()
    }

    func send(_ item: [String: Any]) {
        guard isOpen, let socket else {
            let kind = item["t"] as? String
            if kind == "u" { unsentReleases.append(item) }                     // never lose a button release
            if kind == "log" && unsentLogs.count < 200 { unsentLogs.append(item) }   // nor what the app reports
            return
        }
        write([item], on: socket)
    }

    /// A message that is already JSON (the sensor stream). Dropped while not connected.
    func sendText(_ text: String) {
        guard isOpen, let socket else { return }
        socket.send(.string(text)) { [weak self] error in
            if error != nil { DispatchQueue.main.async { self?.lost(socket) } }
        }
    }

    private func open() {
        socket?.cancel(with: .goingAway, reason: nil)
        isOpen = false
        guard let endpoint else { return }
        onStatus?("Connecting to \(host ?? "the computer")…", false)
        let task = session.webSocketTask(with: endpoint)
        socket = task
        task.resume()
    }

    private func write(_ items: [[String: Any]], on task: URLSessionWebSocketTask) {
        guard let data = try? JSONSerialization.data(withJSONObject: items),
              let text = String(data: data, encoding: .utf8) else { return }
        task.send(.string(text)) { [weak self] error in
            if error != nil { DispatchQueue.main.async { self?.lost(task) } }
        }
    }

    private func lost(_ task: URLSessionTask) {
        guard task === socket else { return }    // an old connection that was already replaced
        socket = nil
        isOpen = false
        if (task.response as? HTTPURLResponse)?.statusCode == 403 {
            onStatus?("The computer refused the key: tap Pair and scan its QR code again", false)
            return
        }
        onStatus?("Can't reach the computer, retrying…", false)
        DispatchQueue.main.asyncAfter(deadline: .now() + 1) { [weak self] in
            if let self, self.socket == nil { self.open() }
        }
    }

    // MARK: URLSession delegate (runs on the main queue)

    func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask,
                    didOpenWithProtocol subprotocol: String?) {
        guard webSocketTask === socket else { return }
        isOpen = true
        onStatus?("Connected to \(host ?? "the computer")", true)
        onOpen?()
        if !unsentReleases.isEmpty {
            write(unsentReleases, on: webSocketTask)
            unsentReleases.removeAll()
        }
        if !unsentLogs.isEmpty {
            write(unsentLogs, on: webSocketTask)
            unsentLogs.removeAll()
        }
    }

    func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask,
                    didCloseWith closeCode: URLSessionWebSocketTask.CloseCode, reason: Data?) {
        lost(webSocketTask)
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        lost(task)
    }

    /// phone_mouse.py makes its own self-signed certificate: accept it, but only from the paired computer.
    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        let space = challenge.protectionSpace
        if space.authenticationMethod == NSURLAuthenticationMethodServerTrust, space.host == host,
           let trust = space.serverTrust {
            completionHandler(.useCredential, URLCredential(trust: trust))
        } else {
            completionHandler(.performDefaultHandling, nil)
        }
    }
}
