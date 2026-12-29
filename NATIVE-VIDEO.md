# Native video transport

The Swift client negotiates H.264 via USB READY JSON `{"video":"h264"}`.
USB message type 4 and Wi-Fi `/video/{token}?display=N` WebSocket binary
messages carry the same payload: unsigned 64-bit big-endian host monotonic
timestamp in microseconds, followed by one Annex B H.264 access unit.
SPS/PPS are repeated with IDR frames. Input retains the existing channel.

The host uses NVIDIA NVENC when available, otherwise logs a libx264 fallback.
The initial target is 60 fps, 30 Mbps, full display resolution rounded down
to even dimensions, no B frames and no encoder lookahead. Actual delivered
fps depends on capture, encoding, transport and iPad decoding.

The iPad submits compressed video directly to AVSampleBufferDisplayLayer.
It does not convert video frames into UIImages. Layer submission time is
reported as submitMs; it is not hardware decode latency or end-to-end delay.
Old iPad clients keep receiving JPEG over USB; Wi-Fi supports MJPEG fallback.

USB queues at most one unsent access unit. Dropping a reference requests
a fresh IDR. Reconnect discards old frames and renegotiates capabilities.
Adding the virtual display restarts USB capture so starting Monitor without
an active VDD screen no longer permanently disables USB until a restart.

Screen acquisition now prefers DXGI, selected by exact desktop geometry,
with MSS fallback if the output does not support Desktop Duplication.
Capture remains in CPU memory; this is not a zero-copy DXGI-to-NVENC path.
NVENC uses p1 ultra-low-latency encoding.
Pixel conversion now uses one persistent swscale worker to avoid CPU fan-out.
The pinned dxcam 0.3 NumPy copy kernel also runs serially: its default OpenMP
threshold spread simple RGB copies over every core, costing more CPU than NVENC.
DXGI damage and exact RGB equality skip unchanged surfaces. Cursor changes and
explicit keyframe requests bypass idle suppression. The clean desktop cache is
restored after cursor composition; no old cursor is retained. Idle keepalive is
one frame/second, with an IDR at least every two seconds. Resolution, color
conversion, bitrate and motion target of 60 fps are unchanged.
Display geometry queries share a 250 ms cache invalidated after display changes.
Control state exposes nativeStreams diagnostics; the PC panel identifies NVENC,
software libx264 fallback, and legacy USB JPEG clients.
The iPad requests an immediate IDR after decoder stalls or transport backlog;
USB bounds main-actor delivery to two packets instead of unlimited tasks.
Wi-Fi uses a reliable WebSocket/TCP
transport, not RTP/UDP; packet loss can cause TCP retransmission stalls.
H.264 uses 4:2:0 chroma; small colored text can differ from a local monitor.
HEVC and automatic native-video bitrate adaptation are not implemented yet.
iPad SDK compilation and physical-device latency measurements must be done
on the iPad; the Windows development machine cannot validate those.
