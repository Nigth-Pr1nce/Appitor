import Foundation
import Network

/// Accepts the USB-forwarded TCP connection made by iproxy on Windows.
/// Messages use: 1-byte type, 4-byte unsigned big-endian payload length, payload.
/// Type 0 is the "ready" handshake; type 1 is JPEG (Windows -> iPad);
/// type 2 is touch JSON and type 3 is stream stats (iPad -> Windows).
/// Type 4 is timestamp-us (uint64 BE) + H.264 Annex B access unit.
/// Ready JSON advertises {"video":"h264"}; legacy hosts may still send JPEG.
final class USBTransportListener {
    static let defaultPort: NWEndpoint.Port = 8766
    static let maximumPayloadLength = 16 * 1024 * 1024

    var onMessage: ((UInt8, Data) -> Void)?
    var onState: ((String) -> Void)?

    private let queue = DispatchQueue(label: "local.monitorlink.usb")
    private var listener: NWListener?
    private var connection: NWConnection?
    private var inputBuffer = Data()

    func start(port: NWEndpoint.Port = USBTransportListener.defaultPort) {
        guard listener == nil else { return }
        do {
            let newListener = try NWListener(using: .tcp, on: port)
            newListener.stateUpdateHandler = { [weak self] state in
                switch state {
                case .ready: self?.onState?("USB listener ready on \(port)")
                case .failed(let error): self?.onState?("USB listener failed: \(error.localizedDescription)")
                case .cancelled: self?.onState?("USB listener stopped")
                default: break
                }
            }
            newListener.newConnectionHandler = { [weak self] incoming in
                self?.accept(incoming)
            }
            listener = newListener
            newListener.start(queue: queue)
        } catch {
            onState?("Could not start USB listener: \(error.localizedDescription)")
        }
    }

    func stop() {
        listener?.cancel()
        listener = nil
        connection?.cancel()
        connection = nil
        inputBuffer.removeAll(keepingCapacity: false)
    }

    func send(type: UInt8, payload: Data) {
        guard payload.count <= Self.maximumPayloadLength, let connection else { return }
        var message = Data([type])
        var length = UInt32(payload.count).bigEndian
        withUnsafeBytes(of: &length) { message.append(contentsOf: $0) }
        message.append(payload)
        connection.send(content: message, completion: .contentProcessed { [weak self] error in
            if let error { self?.onState?("USB send failed: \(error.localizedDescription)") }
        })
    }

    private func accept(_ incoming: NWConnection) {
        connection?.cancel()
        connection = incoming
        inputBuffer.removeAll(keepingCapacity: true)
        incoming.stateUpdateHandler = { [weak self, weak incoming] state in
            guard let self, let incoming, self.connection === incoming else { return }
            if case .failed(let error) = state {
                self.onState?("USB connection failed: \(error.localizedDescription)")
            } else if case .ready = state {
                self.send(type: 0, payload: Data("{\"video\":\"h264\"}".utf8))
                self.onState?("Windows connected over USB")
            }
        }
        incoming.start(queue: queue)
        receiveNext(from: incoming)
    }

    private func receiveNext(from incoming: NWConnection) {
        incoming.receive(minimumIncompleteLength: 1, maximumLength: 65_536) { [weak self] data, _, complete, error in
            guard let self, self.connection === incoming else { return }
            if let data { self.inputBuffer.append(data) }
            self.parseMessages()
            if complete || error != nil {
                self.onState?("USB connection closed")
                if self.connection === incoming { self.connection = nil }
                return
            }
            self.receiveNext(from: incoming)
        }
    }

    private func parseMessages() {
        while inputBuffer.count >= 5 {
            let type = inputBuffer[inputBuffer.startIndex]
            let lengthBytes = inputBuffer[inputBuffer.startIndex + 1..<inputBuffer.startIndex + 5]
            let length = lengthBytes.reduce(UInt32(0)) { ($0 << 8) | UInt32($1) }
            guard length <= Self.maximumPayloadLength else {
                onState?("USB protocol rejected an oversized message")
                connection?.cancel()
                connection = nil
                inputBuffer.removeAll()
                return
            }
            let total = 5 + Int(length)
            guard inputBuffer.count >= total else { return }
            let payload = inputBuffer.subdata(in: 5..<total)
            inputBuffer.removeSubrange(0..<total)
            onMessage?(type, payload)
        }
    }
}
