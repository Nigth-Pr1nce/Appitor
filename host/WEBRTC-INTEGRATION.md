# Optional WebRTC video transport

`webrtc_video.py` is an optional transport prototype. The existing host keeps
serving MJPEG unless an integrator imports this module and installs its route.

## Server registration

```python
from webrtc_video import install_webrtc_routes

install_webrtc_routes(
    app,
    lambda token: token in SESSIONS,
    profile_for_token=lambda token: STREAM_PROFILES.get(token),
    enable_nvenc=True,
)
```

Install the optional dependency with:

```powershell
.venv\Scripts\python.exe -m pip install -r host\webrtc-requirements.txt
```

## Browser negotiation

The client creates an `RTCPeerConnection` with no STUN/TURN servers (same-LAN
host candidates), adds a `recvonly` video transceiver, then creates and sets a
local offer. Wait for `iceGatheringState === "complete"` before sending:

```json
{"token":"<pair token>","display":1,"sdp":"<offer SDP>","type":"offer"}
```

POST it as JSON to `/api/webrtc/offer`, then call
`pc.setRemoteDescription(await response.json())`. Render the first remote video
track in a `<video autoplay playsinline>` element. Browser support includes the
WebRTC APIs available in current Safari/iPadOS, but has not yet been verified on
the user's iPad.

## Encoder and performance caveats

- The module offers H.264 first and VP8 as fallback. With `enable_nvenc=True`,
  aiortc's H.264 encoder is replaced for this app with a low-latency NVENC-first
  implementation (`h264_nvenc`, preset p1, tune ull). If NVENC initialization or
  its first encode fails, it retries with CPU `libx264` (`zerolatency`) and uses
  that encoder for subsequent frames. Set
  `enable_nvenc=False` to leave aiortc's stock encoder in place. The installed
  PyAV/FFmpeg build and NVIDIA driver must expose a working NVENC runtime; simply
  seeing the codec in its list is not sufficient.
- Windows/Python 3.13 smoke verification on an RTX 3050 Laptop successfully
  opened NVENC and encoded a real 2360×1640 display frame. On a mostly static
  desktop, measured warm frames averaged about 14.8 ms with NVENC and 11.5 ms
  with libx264; this is a functionality check, not a performance benchmark.
- Without a profile callback, frames are resized to at most 1600 pixels wide.
  If `profile_for_token` is supplied, `DesktopVideoTrack` reads its live
  `profile["scale"]` on each frame (clamped to 0.25–1.0); scale 1.0 reaches the
  source monitor's full resolution. `max_width` never caps below the source
  width in adaptive-profile mode. The Windows virtual-display mode is unchanged.
- WebRTC uses RTP/RTCP feedback and a jitter buffer. Dynamic target resolution
  can be linked through the optional shared profile dict; bitrate and quantizer
  adaptation are not yet tied to browser receive statistics.
- `DesktopVideoTrack` captures a fresh frame for every scheduled WebRTC frame;
  it does not maintain an unbounded frame queue. A single-peer prototype is the
  intended use.
- To ship this, add `host/webrtc-requirements.txt` dependencies to the Windows
  build environment and include aiortc, PyAV's FFmpeg DLLs and their runtime
  dependencies in PyInstaller. The main executable is deliberately untouched.
