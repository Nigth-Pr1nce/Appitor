import AVFoundation
import CoreMedia
import Foundation

/// Displays H.264 directly through the platform video decoder, without UIImage
/// conversion. Each packet is timestamp-us + one Annex B access unit.
@MainActor
final class H264VideoRenderer {
    let layer = AVSampleBufferDisplayLayer()
    var onFrame: ((Int, Int, Double) -> Void)?
    var onKeyframeNeeded: (() -> Void)?
    private(set) var videoSize = CGSize.zero
    private var sps: Data?
    private var pps: Data?
    private var format: CMVideoFormatDescription?
    private var waitingForKeyframe = true
    private var keyframeRequested = false
    private var minimumClockOffset: Double?

    init() {
        layer.videoGravity = .resizeAspect
        layer.isHidden = true
    }

    func reset() {
        layer.flushAndRemoveImage()
        layer.isHidden = true
        sps = nil
        pps = nil
        format = nil
        videoSize = .zero
        waitingForKeyframe = true
        keyframeRequested = false
        minimumClockOffset = nil
    }

    func discardPendingFrames() {
        if waitingForKeyframe && keyframeRequested { return }
        // Keep the last rendered picture on screen instead of flashing black
        // while waiting for the next IDR keyframe.
        layer.flush()
        minimumClockOffset = nil
        waitingForKeyframe = true
        if !keyframeRequested {
            keyframeRequested = true
            onKeyframeNeeded?()
        }
    }

    func consume(_ packet: Data) {
        guard packet.count > 8 else { return }
        let started = ProcessInfo.processInfo.systemUptime
        let timestamp = packet.prefix(8).reduce(UInt64(0)) { ($0 << 8) | UInt64($1) }
        let units = Self.nalUnits(Data(packet.dropFirst(8)))
        let idr = units.contains { ($0.first ?? 0) & 0x1f == 5 }
        // The two monotonic clocks have different epochs and slight oscillator
        // skew. Track the minimum offset with gentle drift relaxation so clock
        // skew never causes perpetual frame dropping.
        let offset = started - Double(timestamp) / 1_000_000
        let minimum = min(offset, (minimumClockOffset ?? offset) + 0.0005)
        minimumClockOffset = minimum
        if !idr && offset - minimum > 0.120 {
            discardPendingFrames()
            return
        }
        for unit in units {
            let type = (unit.first ?? 0) & 0x1f
            if type == 7, unit != sps { sps = unit; format = nil }
            if type == 8, unit != pps { pps = unit; format = nil }
        }
        if layer.status == .failed {
            discardPendingFrames()
        }
        guard !waitingForKeyframe || idr else {
            if !keyframeRequested { keyframeRequested = true; onKeyframeNeeded?() }
            return
        }
        if format == nil { format = makeFormat() }
        guard let format else { return }
        // Never enqueue an unbounded compressed backlog. A dropped reference
        // picture requires the next IDR before resuming.
        guard layer.isReadyForMoreMediaData else {
            discardPendingFrames()
            return
        }
        var avcc = Data()
        for unit in units {
            let type = (unit.first ?? 0) & 0x1f
            guard type != 7, type != 8, type != 9 else { continue }
            var length = UInt32(unit.count).bigEndian
            withUnsafeBytes(of: &length) { avcc.append(contentsOf: $0) }
            avcc.append(unit)
        }
        guard !avcc.isEmpty else { return }
        var block: CMBlockBuffer?
        guard CMBlockBufferCreateWithMemoryBlock(allocator: kCFAllocatorDefault,
            memoryBlock: nil, blockLength: avcc.count, blockAllocator: kCFAllocatorDefault,
            customBlockSource: nil, offsetToData: 0, dataLength: avcc.count,
            flags: 0, blockBufferOut: &block) == kCMBlockBufferNoErr,
            let block else { return }
        let copied = avcc.withUnsafeBytes { bytes in
            CMBlockBufferReplaceDataBytes(with: bytes.baseAddress!, blockBuffer: block,
                offsetIntoDestination: 0, dataLength: avcc.count)
        }
        guard copied == kCMBlockBufferNoErr else { return }
        var timing = CMSampleTimingInfo(duration: .invalid,
            presentationTimeStamp: CMTime(value: Int64(clamping: timestamp), timescale: 1_000_000),
            decodeTimeStamp: .invalid)
        var size = avcc.count
        var sample: CMSampleBuffer?
        guard CMSampleBufferCreateReady(allocator: kCFAllocatorDefault, dataBuffer: block,
            formatDescription: format, sampleCount: 1, sampleTimingEntryCount: 1,
            sampleTimingArray: &timing, sampleSizeEntryCount: 1,
            sampleSizeArray: &size, sampleBufferOut: &sample) == noErr,
            let sample else { return }
        if let attachments = CMSampleBufferGetSampleAttachmentsArray(sample, createIfNecessary: true) {
            let dictionary = unsafeBitCast(CFArrayGetValueAtIndex(attachments, 0), to: CFMutableDictionary.self)
            CFDictionarySetValue(dictionary, Unmanaged.passUnretained(kCMSampleAttachmentKey_DisplayImmediately).toOpaque(),
                Unmanaged.passUnretained(kCFBooleanTrue).toOpaque())
        }
        waitingForKeyframe = false
        keyframeRequested = false
        if idr { minimumClockOffset = offset }
        layer.isHidden = false
        layer.enqueue(sample)
        let dimensions = CMVideoFormatDescriptionGetDimensions(format)
        videoSize = CGSize(width: CGFloat(dimensions.width), height: CGFloat(dimensions.height))
        onFrame?(Int(dimensions.width), Int(dimensions.height),
            (ProcessInfo.processInfo.systemUptime - started) * 1000)
    }

    private func makeFormat() -> CMVideoFormatDescription? {
        guard let sps, let pps else { return nil }
        var result: CMVideoFormatDescription?
        let status = sps.withUnsafeBytes { s in
            pps.withUnsafeBytes { p in
                let pointers = [s.bindMemory(to: UInt8.self).baseAddress!, p.bindMemory(to: UInt8.self).baseAddress!]
                let sizes = [sps.count, pps.count]
                return pointers.withUnsafeBufferPointer { ptr in
                    sizes.withUnsafeBufferPointer { lengths in
                        CMVideoFormatDescriptionCreateFromH264ParameterSets(allocator: kCFAllocatorDefault,
                            parameterSetCount: 2, parameterSetPointers: ptr.baseAddress!,
                            parameterSetSizes: lengths.baseAddress!, nalUnitHeaderLength: 4,
                            formatDescriptionOut: &result)
                    }
                }
            }
        }
        return status == noErr ? result : nil
    }

    private static func nalUnits(_ data: Data) -> [Data] {
        return data.withUnsafeBytes { raw -> [Data] in
        let bytes = raw.bindMemory(to: UInt8.self)
        var starts: [(Int, Int)] = []
        var index = 0
        while index + 2 < bytes.count {
            if bytes[index] == 0, bytes[index + 1] == 0 {
                if bytes[index + 2] == 1 { starts.append((index, 3)); index += 3; continue }
                if index + 3 < bytes.count, bytes[index + 2] == 0, bytes[index + 3] == 1 {
                    starts.append((index, 4)); index += 4; continue
                }
            }
            index += 1
        }
        return starts.enumerated().compactMap { offset, start in
            let end = offset + 1 < starts.count ? starts[offset + 1].0 : bytes.count
            let begin = start.0 + start.1
            return begin < end ? Data(bytes: bytes.baseAddress!.advanced(by: begin), count: end - begin) : nil
        }
        }
    }
}

/// Bound dispatch to the main actor without breaking the H.264 reference chain.
/// Once queued pictures are discarded, accept only a fresh IDR.
final class NativeVideoMailbox {
    private let lock = NSLock()
    private var packets: [Data] = []
    private var scheduled = false
    private var waitingForIDR = false
    private let deliver: @MainActor (Data) -> Void
    private let discontinuity: @MainActor () -> Void

    init(deliver: @escaping @MainActor (Data) -> Void,
         discontinuity: @escaping @MainActor () -> Void) {
        self.deliver = deliver
        self.discontinuity = discontinuity
    }

    func submit(_ packet: Data) {
        let idr = Self.isIDR(packet)
        lock.lock()
        if waitingForIDR && !idr { lock.unlock(); return }
        var lostReferences = false
        if packets.count >= 2 {
            packets.removeAll(keepingCapacity: true)
            waitingForIDR = true
            lostReferences = true
        }
        if !waitingForIDR || idr {
            packets.append(packet)
            if idr { waitingForIDR = false }
        }
        let needsSchedule = !scheduled && !packets.isEmpty
        if needsSchedule { scheduled = true }
        lock.unlock()
        if lostReferences { Task { @MainActor in self.discontinuity() } }
        if needsSchedule { Task { @MainActor in self.drainOne() } }
    }

    @MainActor private func drainOne() {
        lock.lock()
        guard !packets.isEmpty else { scheduled = false; lock.unlock(); return }
        let packet = packets.removeFirst()
        lock.unlock()
        deliver(packet)
        Task { @MainActor in self.drainOne() }
    }

    private static func isIDR(_ data: Data) -> Bool {
        guard data.count > 12 else { return false }
        return data.withUnsafeBytes { raw in
            let bytes = raw.bindMemory(to: UInt8.self)
            var index = 8
            while index + 3 < bytes.count {
                if bytes[index] == 0 && bytes[index + 1] == 0 {
                    var nal = index + 3
                    if bytes[index + 2] == 0 && bytes[index + 3] == 1 { nal += 1 }
                    else if bytes[index + 2] != 1 { index += 1; continue }
                    if nal < bytes.count && bytes[nal] & 31 == 5 { return true }
                }
                index += 1
            }
            return false
        }
    }
}
