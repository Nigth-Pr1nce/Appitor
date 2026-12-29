import Combine
import Foundation
import SwiftUI
import UIKit

struct ScreenDescription: Decodable, Identifiable {
    let id: Int
    let width: Int
    let height: Int
    let name: String
    let isVirtual: Bool
}

private struct PairResponse: Decodable {
    struct DisplaySetup: Decodable {
        let configured: Bool
        let width: Int?
        let height: Int?
        let reason: String?
    }

    let token: String
    let touchEnabled: Bool
    let displaySetup: DisplaySetup?
}

private struct SessionStatusResponse: Decodable {
    let ok: Bool
    let touchEnabled: Bool
    let displays: [ScreenDescription]?
}

private enum SavedDefaultsKey {
    static let hostAddress = "monitorlink.hostAddress"
    static let pairingCode = "monitorlink.pairingCode"
    static let savedToken = "monitorlink.savedToken"
    static let inputMode = "monitorlink.inputMode"
    static let uiScale = "monitorlink.uiScale"
}

@MainActor
final class MonitorLinkModel: ObservableObject {
    @Published var hostAddress: String
    @Published var pairingCode: String
    @Published var status = "Введите адрес и код с компьютера"
    @Published var errorMessage = ""
    @Published var isConnected = false
    @Published var frame: UIImage?
    @Published var frameResolution = ""
    @Published var inputMode: String
    @Published var uiScale: Double
    @Published var appliedUIScale: Double?
    @Published var hasVideoFrame = false
    let videoRenderer = H264VideoRenderer()
    private var videoSocket: URLSessionWebSocketTask?
    private var wifiVideoMailbox: NativeVideoMailbox?

    private var token: String?
    private var selectedDisplay: Int?
    private var webSocket: URLSessionWebSocketTask?
    private var stream: MJPEGStreamClient?
    private var usbListener: USBTransportListener?
    private var usbActive = false
    private var usbModeRequested = false
    private var wantsWiFiSession = false
    private var reconnectTask: Task<Void, Never>?
    private var reconnectBackoffMs: UInt64 = 250
    private var usbStatsStartedAt: TimeInterval = 0
    private var usbStatsFrameCount = 0
    private var usbStatsDecodeMilliseconds = 0.0
    private var autoResumeAttempted = false

    init() {
        let defaults = UserDefaults.standard
        hostAddress = defaults.string(forKey: SavedDefaultsKey.hostAddress) ?? ""
        pairingCode = defaults.string(forKey: SavedDefaultsKey.pairingCode) ?? ""
        token = defaults.string(forKey: SavedDefaultsKey.savedToken)
        inputMode = defaults.string(forKey: SavedDefaultsKey.inputMode) ?? "touch"
        let storedScale = defaults.double(forKey: SavedDefaultsKey.uiScale)
        uiScale = storedScale > 0 ? storedScale : 1.25
    }

    private func persistSettings() {
        let defaults = UserDefaults.standard
        defaults.set(hostAddress, forKey: SavedDefaultsKey.hostAddress)
        defaults.set(pairingCode, forKey: SavedDefaultsKey.pairingCode)
        defaults.set(inputMode, forKey: SavedDefaultsKey.inputMode)
        defaults.set(uiScale, forKey: SavedDefaultsKey.uiScale)
        if let token, !token.isEmpty {
            defaults.set(token, forKey: SavedDefaultsKey.savedToken)
        } else {
            defaults.removeObject(forKey: SavedDefaultsKey.savedToken)
        }
    }

    func restoreIfPossible() {
        guard !autoResumeAttempted else { return }
        autoResumeAttempted = true
        guard let token, !token.isEmpty, makeBaseURL() != nil else { return }
        wantsWiFiSession = true
        isConnected = true
        status = "Восстанавливаем сессию…"
        UIApplication.shared.isIdleTimerDisabled = true
        scheduleWiFiReconnect(immediate: true)
    }

    func handleAppBecameActive() {
        if usbModeRequested {
            if usbListener == nil {
                startUSB()
            } else if !usbActive {
                status = "USB-C: ожидание подключения Windows…"
            }
            return
        }
        guard wantsWiFiSession else { return }
        reconnectBackoffMs = 250
        UIApplication.shared.isIdleTimerDisabled = true
        if webSocket == nil || videoSocket == nil {
            scheduleWiFiReconnect(immediate: true)
        } else {
            videoRenderer.discardPendingFrames()
        }
    }

    func connect() {
        errorMessage = ""
        usbModeRequested = false
        wantsWiFiSession = true
        reconnectBackoffMs = 250
        status = "Подключаемся…"
        persistSettings()
        Task { await pairAndStart() }
    }

    func disconnect() {
        let oldToken = token
        let base = makeBaseURL()
        wantsWiFiSession = false
        usbModeRequested = false
        reconnectTask?.cancel()
        reconnectTask = nil
        token = nil
        selectedDisplay = nil
        appliedUIScale = nil
        persistSettings()
        usbListener?.stop()
        usbListener = nil
        usbActive = false
        isConnected = false
        frame = nil
        frameResolution = ""
        hasVideoFrame = false
        wifiVideoMailbox = nil
        videoRenderer.reset()
        videoSocket?.cancel(with: .normalClosure, reason: nil)
        videoSocket = nil
        stream?.stop()
        stream = nil
        webSocket?.cancel(with: .normalClosure, reason: nil)
        webSocket = nil
        UIApplication.shared.isIdleTimerDisabled = false
        status = "Отключено"

        if let oldToken, let base {
            var request = URLRequest(url: base.appendingPathComponent("api/session/\(oldToken)"))
            request.httpMethod = "DELETE"
            URLSession.shared.dataTask(with: request).resume()
        }
    }

    func sendTouch(type: String, id: Int, x: Double, y: Double) {
        sendInput(["type": type, "id": id, "x": x, "y": y])
    }

    func sendGesture(_ message: [String: Any]) { sendInput(message) }

    func sendSettings() {
        persistSettings()
        let screen = UIScreen.main
        sendInput(["type": "settings", "inputMode": inputMode, "uiScale": uiScale,
                   "screen": ["width": screen.bounds.width, "height": screen.bounds.height,
                              "pixelRatio": screen.scale]])
    }

    private func sendInput(_ message: [String: Any]) {
        guard let data = try? JSONSerialization.data(withJSONObject: message) else { return }
        if usbActive {
            usbListener?.send(type: 2, payload: data)
            return
        }
        guard let webSocket, let text = String(data: data, encoding: .utf8) else { return }
        webSocket.send(.string(text)) { [weak self] error in
            guard error != nil else { return }
            Task { @MainActor in self?.status = "Ошибка сенсорного канала" }
        }
    }

    func startUSB() {
        disconnect()
        usbModeRequested = true
        isConnected = true
        errorMessage = ""
        status = "Запускаем USB-C listener…"
        let listener = USBTransportListener()
        usbListener = listener
        usbStatsStartedAt = ProcessInfo.processInfo.systemUptime
        usbStatsFrameCount = 0
        usbStatsDecodeMilliseconds = 0
        listener.onState = { [weak self] message in
            Task { @MainActor in
                guard let self, self.usbListener === listener else { return }
                switch message {
                case "USB listener ready on 8766":
                    self.status = "USB-C: приёмник запущен, ожидаем Windows"
                case "Windows connected over USB":
                    self.status = "USB-C: Windows подключена"
                case "USB connection closed":
                    self.usbActive = false
                    // Keep viewer active across lock/unlock so USB reconnects seamlessly.
                    self.status = "USB-C: соединение закрыто, ожидаем Windows…"
                    self.videoRenderer.discardPendingFrames()
                default:
                    self.status = message
                }
                if message == "Windows connected over USB" {
                    self.usbActive = true
                    self.isConnected = true
                    self.sendSettings()
                    UIApplication.shared.isIdleTimerDisabled = true
                }
            }
        }
        configureVideoRenderer()
        let videoMailbox = NativeVideoMailbox(deliver: { [weak self] payload in
            guard let self, self.usbListener === listener else { return }
            self.videoRenderer.consume(payload)
        }, discontinuity: { [weak self] in
            guard let self, self.usbListener === listener else { return }
            self.videoRenderer.discardPendingFrames()
        })
        listener.onMessage = { [weak self] type, payload in
            if type == 5 {
                Task { @MainActor in
                    guard let self, self.usbListener === listener else { return }
                    self.applyHostMessage(payload)
                }
                return
            }
            if type == 4 {
                videoMailbox.submit(payload)
                return
            }
            let decodeStartedAt = ProcessInfo.processInfo.systemUptime
            guard type == 1, let sourceImage = UIImage(data: payload) else { return }
            let image = sourceImage.preparingForDisplay() ?? sourceImage
            let decodeMilliseconds = (ProcessInfo.processInfo.systemUptime - decodeStartedAt) * 1000
            Task { @MainActor in
                guard let self, self.usbListener === listener else { return }
                self.frame = image
                self.frameResolution = "\(image.cgImage?.width ?? Int(image.size.width * image.scale))×\(image.cgImage?.height ?? Int(image.size.height * image.scale))"
                self.usbStatsFrameCount += 1
                self.usbStatsDecodeMilliseconds += decodeMilliseconds
                let now = ProcessInfo.processInfo.systemUptime
                let elapsed = now - self.usbStatsStartedAt
                guard elapsed >= 1 else { return }
                let report: [String: Double] = [
                    "fps": Double(self.usbStatsFrameCount) / elapsed,
                    "decodeMs": self.usbStatsFrameCount > 0
                        ? self.usbStatsDecodeMilliseconds / Double(self.usbStatsFrameCount)
                        : 0
                ]
                if let data = try? JSONSerialization.data(withJSONObject: report) {
                    listener.send(type: 3, payload: data)
                }
                self.usbStatsStartedAt = now
                self.usbStatsFrameCount = 0
                self.usbStatsDecodeMilliseconds = 0
            }
        }
        listener.start()
    }

    private func pairAndStart() async {
        guard let base = makeBaseURL() else {
            errorMessage = "Введите адрес компьютера в формате http://192.168.1.10:8765"
            status = "Не удалось подключиться"
            return
        }
        guard pairingCode.count == 6, pairingCode.allSatisfy(\.isNumber) else {
            errorMessage = "Код должен состоять из шести цифр"
            status = "Не удалось подключиться"
            return
        }

        do {
            let screen = UIScreen.main
            let bounds = screen.bounds
            let requestBody: [String: Any] = [
                "code": pairingCode,
                "client": "swift",
                "screen": [
                    "width": bounds.width,
                    "height": bounds.height,
                    "pixelRatio": screen.scale
                ]
            ]
            var request = URLRequest(url: base.appendingPathComponent("api/pair"))
            request.httpMethod = "POST"
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try JSONSerialization.data(withJSONObject: requestBody)

            let (pairData, pairResponse) = try await URLSession.shared.data(for: request)
            guard let http = pairResponse as? HTTPURLResponse else {
                throw MonitorLinkError.invalidResponse
            }
            guard http.statusCode == 200 else {
                if http.statusCode == 401 { throw MonitorLinkError.wrongCode }
                throw MonitorLinkError.httpStatus(http.statusCode)
            }

            let paired = try JSONDecoder().decode(PairResponse.self, from: pairData)
            token = paired.token
            persistSettings()

            var displaysRequest = URLRequest(url: base.appendingPathComponent("api/displays"))
            displaysRequest.timeoutInterval = 8
            let (displayData, displayResponse) = try await URLSession.shared.data(for: displaysRequest)
            guard (displayResponse as? HTTPURLResponse)?.statusCode == 200 else {
                throw MonitorLinkError.invalidResponse
            }
            let displays = try JSONDecoder().decode([ScreenDescription].self, from: displayData)
            guard let display = displays.first(where: \.isVirtual) else {
                throw MonitorLinkError.noVirtualDisplay
            }
            selectedDisplay = display.id

            openWiFiChannels(base: base, token: paired.token, display: display.id)
            reconnectBackoffMs = 250
            isConnected = true
            sendSettings()
            UIApplication.shared.isIdleTimerDisabled = true
            if let setup = paired.displaySetup, setup.configured,
               let width = setup.width, let height = setup.height {
                status = "Экран настроен: \(width)×\(height)"
            } else if paired.touchEnabled {
                status = "Экран подключён · сенсор готов"
            } else {
                status = "Экран подключён · сенсор недоступен"
            }
        } catch {
            if let token {
                var request = URLRequest(url: base.appendingPathComponent("api/session/\(token)"))
                request.httpMethod = "DELETE"
                URLSession.shared.dataTask(with: request).resume()
            }
            token = nil
            wantsWiFiSession = false
            persistSettings()
            errorMessage = error.localizedDescription
            status = "Не удалось подключиться"
        }
    }

    private func openWiFiChannels(base: URL, token: String, display: Int) {
        stream?.stop()
        stream = nil
        webSocket?.cancel(with: .normalClosure, reason: nil)
        webSocket = nil
        if let socketURL = try? makeSocketURL(base: base, token: token, display: display) {
            let socket = URLSession.shared.webSocketTask(with: socketURL)
            webSocket = socket
            socket.resume()
            receiveSocketMessages(socket)
        }

        configureVideoRenderer()
        videoSocket?.cancel(with: .normalClosure, reason: nil)
        videoSocket = nil
        guard var videoParts = URLComponents(url: base, resolvingAgainstBaseURL: false) else {
            status = "Неверный адрес видеопотока"
            return
        }
        videoParts.scheme = base.scheme == "https" ? "wss" : "ws"
        videoParts.path = "/video/\(token)"
        videoParts.queryItems = [URLQueryItem(name: "display", value: String(display))]
        guard let videoURL = videoParts.url else {
            status = "Неверный адрес видеопотока"
            return
        }
        let video = URLSession.shared.webSocketTask(with: videoURL)
        video.maximumMessageSize = 16 * 1024 * 1024
        videoSocket = video
        let mailbox = NativeVideoMailbox(deliver: { [weak self] payload in
            guard let self, self.videoSocket === video else { return }
            self.videoRenderer.consume(payload)
        }, discontinuity: { [weak self] in
            guard let self, self.videoSocket === video else { return }
            self.videoRenderer.discardPendingFrames()
        })
        wifiVideoMailbox = mailbox
        video.resume()
        receiveVideo(video, mailbox: mailbox, base: base, token: token, display: display)
    }

    private func scheduleWiFiReconnect(immediate: Bool = false) {
        guard wantsWiFiSession, !usbModeRequested else { return }
        if reconnectTask != nil {
            if immediate {
                reconnectTask?.cancel()
                reconnectTask = nil
            } else {
                return
            }
        }
        let delayMs = immediate ? 0 : reconnectBackoffMs
        if !immediate {
            reconnectBackoffMs = min(3000, UInt64(Double(reconnectBackoffMs) * 1.9))
        }
        reconnectTask = Task { [weak self] in
            if delayMs > 0 {
                try? await Task.sleep(nanoseconds: delayMs * 1_000_000)
            }
            guard !Task.isCancelled else { return }
            await self?.attemptWiFiReconnect()
        }
    }

    private func attemptWiFiReconnect() async {
        defer { reconnectTask = nil }
        guard wantsWiFiSession, !usbModeRequested, let base = makeBaseURL() else { return }

        var activeToken = token
        var resolvedDisplay: ScreenDescription?

        if let current = activeToken, !current.isEmpty {
            do {
                var check = URLRequest(url: base.appendingPathComponent("api/session/\(current)"))
                check.timeoutInterval = 5
                let (data, response) = try await URLSession.shared.data(for: check)
                if let http = response as? HTTPURLResponse {
                    if http.statusCode == 200 {
                        let parsed = try JSONDecoder().decode(SessionStatusResponse.self, from: data)
                        resolvedDisplay = parsed.displays?.first(where: \.isVirtual)
                            ?? parsed.displays?.first(where: { $0.id == selectedDisplay })
                            ?? parsed.displays?.first
                    } else if http.statusCode == 401 || http.statusCode == 403 {
                        activeToken = nil
                    } else {
                        status = "Ожидаем компьютер (HTTP \(http.statusCode))…"
                        scheduleWiFiReconnect()
                        return
                    }
                }
            } catch {
                status = "Переподключение к компьютеру…"
                scheduleWiFiReconnect()
                return
            }
        }

        if activeToken == nil {
            guard pairingCode.count == 6, pairingCode.allSatisfy(\.isNumber) else {
                disconnect()
                errorMessage = "Сессия завершена. Введите код подключения."
                return
            }
            await pairAndStart()
            return
        }

        if resolvedDisplay == nil {
            status = "Ожидаем виртуальный экран Windows…"
            scheduleWiFiReconnect()
            return
        }

        guard let display = resolvedDisplay, let validToken = activeToken else { return }
        selectedDisplay = display.id
        openWiFiChannels(base: base, token: validToken, display: display.id)
        reconnectBackoffMs = 250
        isConnected = true
        sendSettings()
        status = "Соединение восстановлено"
    }

    private func configureVideoRenderer() {
        usbStatsStartedAt = ProcessInfo.processInfo.systemUptime
        usbStatsFrameCount = 0
        usbStatsDecodeMilliseconds = 0
        videoRenderer.onKeyframeNeeded = { [weak self] in
            guard let self else { return }
            let request = Data("{\"requestKeyframe\":1}".utf8)
            if self.usbActive {
                self.usbListener?.send(type: 3, payload: request)
            } else {
                self.videoSocket?.send(.string("{\"requestKeyframe\":1}")) { _ in }
            }
        }
        videoRenderer.onFrame = { [weak self] width, height, submitMs in
            guard let self else { return }
            if !self.hasVideoFrame { self.hasVideoFrame = true }
            if self.frame != nil { self.frame = nil }
            let newResolution = "\(width)×\(height) · H.264"
            if self.frameResolution != newResolution { self.frameResolution = newResolution }
            self.usbStatsFrameCount += 1
            self.usbStatsDecodeMilliseconds += submitMs
            let now = ProcessInfo.processInfo.systemUptime
            if self.usbStatsStartedAt == 0 { self.usbStatsStartedAt = now }
            let elapsed = now - self.usbStatsStartedAt
            if elapsed >= 1 {
                // AVSampleBufferDisplayLayer decodes asynchronously. submitMs
                // measures parsing/enqueue cost, not hardware decoding latency.
                let stats: [String: Double] = ["fps": Double(self.usbStatsFrameCount) / elapsed,
                    "submitMs": self.usbStatsDecodeMilliseconds / Double(max(1, self.usbStatsFrameCount))]
                if self.usbActive, let data = try? JSONSerialization.data(withJSONObject: stats) {
                    self.usbListener?.send(type: 3, payload: data)
                } else { self.sendStreamStats(stats) }
                self.usbStatsStartedAt = now
                self.usbStatsFrameCount = 0
                self.usbStatsDecodeMilliseconds = 0
            }
        }
    }

    nonisolated private func receiveVideo(
        _ socket: URLSessionWebSocketTask,
        mailbox: NativeVideoMailbox,
        base: URL,
        token: String,
        display: Int
    ) {
        socket.receive { [weak self] result in
            guard let self else { return }
            switch result {
            case .success(.data(let data)):
                // Submit into bounded mailbox before hopping to @MainActor and
                // immediately arm the next socket read to minimize latency.
                mailbox.submit(data)
                self.receiveVideo(socket, mailbox: mailbox, base: base, token: token, display: display)
            case .success(.string(let message)):
                Task { @MainActor in
                    guard self.videoSocket === socket else { return }
                    self.status = message
                }
                self.receiveVideo(socket, mailbox: mailbox, base: base, token: token, display: display)
            case .failure:
                Task { @MainActor in
                    guard self.videoSocket === socket else { return }
                    self.videoSocket = nil
                    self.wifiVideoMailbox = nil
                    // Keep last frame visible while auto-reconnecting H.264.
                    self.videoRenderer.discardPendingFrames()
                    if self.wantsWiFiSession {
                        self.status = "Видеопоток прерван · переподключение…"
                        self.scheduleWiFiReconnect()
                    }
                }
            @unknown default: break
            }
        }
    }

    private func applyHostMessage(_ data: Data) {
        guard let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
        if let scale = json["uiScaleApplied"] as? NSNumber { appliedUIScale = scale.doubleValue }
        if let error = json["error"] as? String {
            errorMessage = error
            status = error
        } else if let message = json["status"] as? String {
            errorMessage = ""
            status = message
        }
    }

    private func receiveSocketMessages(_ socket: URLSessionWebSocketTask) {
        socket.receive { [weak self] result in
            Task { @MainActor [weak self] in
                guard let self, self.webSocket === socket else { return }
                switch result {
                case .success(let message):
                    if case .string(let text) = message, let data = text.data(using: .utf8) {
                        self.applyHostMessage(data)
                    }
                    self.receiveSocketMessages(socket)
                case .failure:
                    self.webSocket = nil
                    guard self.wantsWiFiSession else { return }
                    self.status = "Сенсорный канал отключён · переподключение…"
                    self.scheduleWiFiReconnect()
                }
            }
        }
    }

    private func sendStreamStats(_ stats: [String: Double]) {
        guard let webSocket else { return }
        var message = stats.mapValues { $0 as Any }
        message["type"] = "stats"
        guard let data = try? JSONSerialization.data(withJSONObject: message),
              let text = String(data: data, encoding: .utf8) else { return }
        webSocket.send(.string(text)) { [weak self] error in
            guard error != nil else { return }
            Task { @MainActor in self?.status = "Ошибка канала статистики" }
        }
    }

    private func makeBaseURL() -> URL? {
        guard var components = URLComponents(string: hostAddress.trimmingCharacters(in: .whitespacesAndNewlines)),
              components.scheme == "http" || components.scheme == "https",
              components.host != nil else { return nil }
        components.path = ""
        components.query = nil
        components.fragment = nil
        return components.url
    }

    private func makeSocketURL(base: URL, token: String, display: Int) throws -> URL {
        guard var parts = URLComponents(url: base, resolvingAgainstBaseURL: false) else {
            throw MonitorLinkError.invalidAddress
        }
        parts.scheme = base.scheme == "https" ? "wss" : "ws"
        parts.path = "/api/input/\(token)"
        parts.queryItems = [URLQueryItem(name: "display", value: String(display))]
        guard let url = parts.url else { throw MonitorLinkError.invalidAddress }
        return url
    }

    private func makeStreamURL(base: URL, token: String, display: Int) -> URL {
        var parts = URLComponents(url: base, resolvingAgainstBaseURL: false)!
        parts.path = "/stream/\(token)"
        parts.queryItems = [URLQueryItem(name: "display", value: String(display))]
        return parts.url!
    }
}

private enum MonitorLinkError: LocalizedError {
    case invalidAddress
    case invalidResponse
    case wrongCode
    case noVirtualDisplay
    case httpStatus(Int)

    var errorDescription: String? {
        switch self {
        case .invalidAddress: return "Неверный адрес компьютера"
        case .invalidResponse: return "Компьютер вернул некорректный ответ"
        case .wrongCode: return "Неверный код подключения"
        case .noVirtualDisplay: return "Windows не нашла виртуальный экран VDD"
        case .httpStatus(let code): return "Ошибка соединения: HTTP \(code)"
        }
    }
}

private final class MJPEGStreamClient: NSObject, URLSessionDataDelegate {
    private let onFrame: (UIImage) -> Void
    private let onStats: ([String: Double]) -> Void
    private let onStatus: (String) -> Void
    private var session: URLSession?
    private var task: URLSessionDataTask?
    private var buffer = Data()
    private let separator = Data("\r\n\r\n".utf8)
    private var statsStartedAt = ProcessInfo.processInfo.systemUptime
    private var statsFrameCount = 0
    private var statsDecodeMilliseconds = 0.0

    init(onFrame: @escaping (UIImage) -> Void, onStats: @escaping ([String: Double]) -> Void, onStatus: @escaping (String) -> Void) {
        self.onFrame = onFrame
        self.onStats = onStats
        self.onStatus = onStatus
    }

    func start(url: URL) {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.timeoutIntervalForRequest = 0
        configuration.timeoutIntervalForResource = 0
        session = URLSession(configuration: configuration, delegate: self, delegateQueue: nil)
        task = session?.dataTask(with: url)
        task?.resume()
    }

    func stop() {
        task?.cancel()
        session?.invalidateAndCancel()
        task = nil
        session = nil
        buffer.removeAll(keepingCapacity: false)
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive response: URLResponse, completionHandler: @escaping (URLSession.ResponseDisposition) -> Void) {
        guard let response = response as? HTTPURLResponse, response.statusCode == 200 else {
            onStatus("Windows не передаёт изображение")
            completionHandler(.cancel)
            return
        }
        completionHandler(.allow)
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        buffer.append(data)
        guard buffer.count < 12_000_000 else {
            buffer.removeAll(keepingCapacity: true)
            onStatus("Поток изображения повреждён")
            return
        }

        while let headerEnd = buffer.range(of: separator) {
            let header = String(data: buffer[..<headerEnd.lowerBound], encoding: .utf8) ?? ""
            guard let lengthLine = header.split(separator: "\r\n").first(where: { $0.lowercased().hasPrefix("content-length:") }),
                  let length = Int(lengthLine.split(separator: ":", maxSplits: 1).last?.trimmingCharacters(in: .whitespaces) ?? ""),
                  length > 0,
                  length <= 10_000_000 else {
                if let boundary = buffer.range(of: Data("\r\n--frame".utf8)), boundary.lowerBound > 0 {
                    buffer.removeSubrange(0..<boundary.lowerBound)
                } else if buffer.count > 64_000 {
                    buffer.removeAll(keepingCapacity: true)
                }
                return
            }

            let payloadStart = headerEnd.upperBound
            let payloadEnd = payloadStart + length
            guard buffer.count >= payloadEnd + 2 else { return }
            let jpeg = buffer.subdata(in: payloadStart..<payloadEnd)
            buffer.removeSubrange(0..<(payloadEnd + 2))
            let decodeStartedAt = ProcessInfo.processInfo.systemUptime
            if let decodedImage = UIImage(data: jpeg) {
                let image = decodedImage.preparingForDisplay() ?? decodedImage
                statsDecodeMilliseconds += (ProcessInfo.processInfo.systemUptime - decodeStartedAt) * 1000
                statsFrameCount += 1
                onFrame(image)
                let now = ProcessInfo.processInfo.systemUptime
                let elapsed = now - statsStartedAt
                if elapsed >= 1 {
                    onStats([
                        "fps": Double(statsFrameCount) / elapsed,
                        "decodeMs": statsFrameCount > 0 ? statsDecodeMilliseconds / Double(statsFrameCount) : 0
                    ])
                    statsStartedAt = now
                    statsFrameCount = 0
                    statsDecodeMilliseconds = 0
                }
            }
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        if error != nil {
            onStatus("Поток изображения отключён")
        }
    }
}

struct StreamSurface: UIViewRepresentable {
    let image: UIImage?
    let videoRenderer: H264VideoRenderer
    let zoom: CGFloat
    let onZoom: (CGFloat) -> Void
    let onTouch: (String, Int, Double, Double) -> Void
    let onGesture: ([String: Any]) -> Void

    func makeUIView(context: Context) -> MonitorTouchImageView {
        let view = MonitorTouchImageView()
        view.videoRenderer = videoRenderer
        return view
    }

    func updateUIView(_ view: MonitorTouchImageView, context: Context) {
        view.image = image
        view.onTouch = onTouch
        view.onGesture = onGesture
        view.onZoom = onZoom
        view.setZoom(zoom)
    }
}

struct ContentView: View {
    @Environment(\.scenePhase) private var scenePhase
    @StateObject private var model = MonitorLinkModel()
    @State private var editingConnectionField: ConnectionInputField?
    @State private var controlsVisible = false
    @State private var zoom: CGFloat = 1
    @State private var gesturesHelpVisible = false

    var body: some View {
        Group {
            if model.isConnected {
                ZStack {
                    Color.black.ignoresSafeArea()
                    StreamSurface(image: model.frame, videoRenderer: model.videoRenderer,
                        zoom: zoom, onZoom: { zoom = $0 }, onTouch: model.sendTouch,
                        onGesture: model.sendGesture)
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                    if model.frame == nil && !model.hasVideoFrame {
                        VStack(spacing: 14) {
                            ProgressView().tint(.white)
                            Text(model.status).font(.headline)
                            Text("Ждём первый кадр от Windows").font(.footnote)
                        }
                        .multilineTextAlignment(.center)
                        .padding(24)
                        .background(.ultraThinMaterial, in: RoundedRectangle(cornerRadius: 18))
                        .allowsHitTesting(false)
                    }
                }
                .background(.black)
                .safeAreaInset(edge: .top, spacing: 0) { controlBrow }
            } else {
                connectionForm
            }
        }
        .preferredColorScheme(.dark)
        .statusBarHidden(model.isConnected)
        .sheet(isPresented: $gesturesHelpVisible) { GestureHelpView() }
        .onAppear { model.restoreIfPossible() }
        .onChange(of: scenePhase) { phase in
            if phase == .active { model.handleAppBecameActive() }
        }
        .onReceive(NotificationCenter.default.publisher(for: UIApplication.willEnterForegroundNotification)) { _ in
            model.handleAppBecameActive()
        }
        .onChange(of: model.inputMode) { _ in model.sendSettings() }
        .onChange(of: model.uiScale) { _ in model.sendSettings() }
        .sheet(item: $editingConnectionField) { field in
            ConnectionKeyboard(
                title: field == .code ? "Код подключения" : "Адрес компьютера",
                text: field == .code ? $model.pairingCode : $model.hostAddress,
                numeric: field == .code
            )
        }
    }

    private var controlBrow: some View {
        VStack(spacing: 10) {
            Button {
                withAnimation(.easeInOut(duration: 0.18)) { controlsVisible.toggle() }
            } label: {
                HStack(spacing: 10) {
                    Circle().fill(model.hasVideoFrame || model.frame != nil ? Color.green : Color.orange)
                        .frame(width: 8, height: 8)
                    Text("MonitorLink · \(Int(zoom * 100))%").font(.subheadline.weight(.semibold))
                    Image(systemName: controlsVisible ? "chevron.up" : "chevron.down")
                }
                .padding(.horizontal, 20).frame(minHeight: 44)
                .background(.ultraThinMaterial, in: Capsule())
                .contentShape(Capsule())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(controlsVisible ? "Скрыть управление" : "Показать управление")
            if controlsVisible {
                VStack(spacing: 12) {
                    Text(model.errorMessage.isEmpty ? model.status : model.errorMessage)
                        .font(.footnote).multilineTextAlignment(.center)
                        .foregroundStyle(model.errorMessage.isEmpty ? Color.primary : Color.red)
                    Text(model.frameResolution).font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                    HStack {
                        Text("Зум")
                        Button { zoom = max(1, zoom - 0.25) } label: { Image(systemName: "minus.magnifyingglass") }
                        Text("\(Int(zoom * 100))%").monospacedDigit().frame(minWidth: 56)
                        Button { zoom = min(3, zoom + 0.25) } label: { Image(systemName: "plus.magnifyingglass") }
                        Button("Весь экран") { zoom = 1 }
                    }
                    .buttonStyle(.bordered)
                    Picker("Управление", selection: $model.inputMode) {
                        Text("Сенсор Windows").tag("touch")
                        Text("Мышь").tag("mouse")
                    }
                    .pickerStyle(.segmented)
                    HStack {
                        Text("Текст и интерфейс")
                        Spacer()
                        Picker("Размер интерфейса", selection: $model.uiScale) {
                            Text("100%").tag(1.0)
                            Text("125%").tag(1.25)
                            Text("150%").tag(1.5)
                            Text("200%").tag(2.0)
                        }
                        .pickerStyle(.menu)
                    }
                    if let applied = model.appliedUIScale {
                        Text("Применено Windows: \(Int(applied * 100))%")
                            .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                    }
                    Text("Размер интерфейса уменьшает разрешение Windows и увеличивает текст. Зум увеличивает только область просмотра.")
                        .font(.caption).foregroundStyle(.secondary)
                    HStack {
                        Button { gesturesHelpVisible = true } label: { Label("Жесты", systemImage: "hand.draw") }
                        Spacer()
                        Button("Отключить", role: .destructive) {
                            model.disconnect(); controlsVisible = false; zoom = 1
                        }
                    }
                    .buttonStyle(.bordered)
                }
                .padding(16)
                .frame(maxWidth: 560)
                .background(.ultraThinMaterial, in: RoundedRectangle(cornerRadius: 20))
            }
        }
        .padding(.horizontal, 12).padding(.vertical, 6)
        .frame(maxWidth: .infinity)
    }

    private var connectionForm: some View {
        VStack(spacing: 20) {
            Image(systemName: "display.2")
                .font(.system(size: 44, weight: .medium))
                .foregroundStyle(.cyan)
            Text("MonitorLink")
                .font(.largeTitle.bold())
            Text("Подключите iPad как второй экран Windows по локальной Wi‑Fi сети.")
                .multilineTextAlignment(.center)
                .foregroundStyle(.secondary)
                .frame(maxWidth: 460)

            VStack(spacing: 12) {
                connectionInput(model.hostAddress, placeholder: "Адрес ПК, например http://192.168.1.10:8765", field: .address)
                HStack(spacing: 8) {
                    connectionInput(model.pairingCode, placeholder: "Код из окна MonitorLink на ПК", field: .code)
                    Button {
                        editingConnectionField = .code
                    } label: {
                        Image(systemName: "keyboard")
                    }
                    .buttonStyle(.bordered)
                    .accessibilityLabel("Показать клавиатуру")
                }
                Button("Подключить экран") { model.connect() }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.large)
                    .disabled(model.pairingCode.count != 6)
                Button("Режим USB-C") { model.startUSB() }
                    .buttonStyle(.bordered)
                    .controlSize(.large)
                Text("В режиме USB-C код вводить не нужно")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            .frame(maxWidth: 460)

            Text(model.errorMessage.isEmpty ? model.status : model.errorMessage)
                .font(.footnote)
                .foregroundStyle(model.errorMessage.isEmpty ? Color.secondary : Color.red)
                .multilineTextAlignment(.center)
                .frame(maxWidth: 460)
        }
        .padding(32)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Color(uiColor: .systemBackground))
    }

    private func connectionInput(_ value: String, placeholder: String, field: ConnectionInputField) -> some View {
        Button { editingConnectionField = field } label: {
            HStack {
                Text(value.isEmpty ? placeholder : value)
                    .foregroundStyle(value.isEmpty ? Color.secondary : Color.primary)
                    .lineLimit(1)
                Spacer(minLength: 4)
            }
            .padding(12)
            .background(Color(uiColor: .secondarySystemBackground))
            .clipShape(RoundedRectangle(cornerRadius: 8))
            .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.secondary.opacity(0.4)))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(placeholder)
        .accessibilityValue(value)
        .accessibilityHint("Открыть клавиатуру")
    }
}
