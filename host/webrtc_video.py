"""Low-latency 60 FPS WebRTC video transport for MonitorLink."""
from __future__ import annotations

import asyncio
import contextlib
import fractions
import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import av
import mss
from PIL import Image

from native_video import overlay_bgra_cursor
from windows_cursor import draw_system_cursor

try:
    import aiortc.codecs as aiortc_codecs
    from aiortc import (
        RTCPeerConnection,
        RTCRtpSender,
        RTCSessionDescription,
        VideoStreamTrack,
    )
    from aiortc.codecs import h264 as aiortc_h264
    from aiortc.mediastreams import MediaStreamError
    from av import CodecContext, VideoFrame
    from aiohttp import web
except ImportError as exc:  # pragma: no cover - exercised on optional install
    raise RuntimeError(
        "WebRTC support is optional. Install host/webrtc-requirements.txt first."
    ) from exc

LOG = logging.getLogger("monitorlink.webrtc")
MAX_FRAME_WIDTH = 2732
TARGET_FPS = 60
aiortc_h264.MIN_BITRATE = 2_000_000
aiortc_h264.DEFAULT_BITRATE = 15_000_000
aiortc_h264.MAX_BITRATE = 24_000_000
aiortc_h264.MAX_FRAME_RATE = TARGET_FPS
_ORIGINAL_H264_ENCODER = aiortc_codecs.H264Encoder
_PROFILE_FACTORY_QUEUE: list[dict[str, float] | None] = []


class PreferNvencH264Encoder(_ORIGINAL_H264_ENCODER):
    """Use NVIDIA's ultra-low-latency Constrained Baseline H.264 encoder (direct BGRA)."""

    prefer_nvenc = True

    def __init__(self, profile: dict[str, float] | None = None) -> None:
        super().__init__()
        if profile is None and _PROFILE_FACTORY_QUEUE:
            profile = _PROFILE_FACTORY_QUEUE.pop(0)
        self.profile = profile
        if self.profile is not None:
            self.target_bitrate = int(self.profile.get("videoBitrate", 15_000_000))
        else:
            self.target_bitrate = 15_000_000
        self._encoder_name: str | None = None
        self._codec_pix_fmt: str = ""
        self._nvenc_available = self.prefer_nvenc
        self._reformatter = av.video.reformatter.VideoReformatter()

    def _new_codec(self, frame: VideoFrame) -> None:
        prefer_bgra = frame.format.name == "bgra"
        candidates: list[tuple[str, str]] = []
        if self._nvenc_available:
            if prefer_bgra:
                candidates.append(("h264_nvenc", "bgra"))
            candidates.append(("h264_nvenc", "yuv420p"))
        candidates.append(("libx264", "yuv420p"))

        last_error: Exception | None = None
        width, height = frame.width & ~1, frame.height & ~1
        for name, pix_fmt in candidates:
            try:
                codec = CodecContext.create(name, "w")
                codec.width = width
                codec.height = height
                codec.bit_rate = int(self.target_bitrate)
                codec.pix_fmt = pix_fmt
                codec.framerate = fractions.Fraction(TARGET_FPS, 1)
                codec.time_base = fractions.Fraction(1, TARGET_FPS)
                codec.gop_size = TARGET_FPS * 10
                codec.max_b_frames = 0
                codec.profile = "Baseline"
                if name == "h264_nvenc":
                    maxrate = int(self.target_bitrate * 1.35)
                    bufsize = max(400_000, int(self.target_bitrate) // 20)
                    codec.options = {
                        "preset": "p1",
                        "tune": "ull",
                        "profile": "baseline",
                        "rc": "vbr",
                        "maxrate": str(maxrate),
                        "bufsize": str(bufsize),
                        "rc-lookahead": "0",
                        "zerolatency": "1",
                        "delay": "0",
                        "forced-idr": "1",
                        "multipass": "disabled",
                        "spatial-aq": "0",
                        "temporal-aq": "0",
                        "no-scenecut": "1",
                    }
                else:
                    codec.options = {
                        "preset": "ultrafast",
                        "tune": "zerolatency",
                        "x264-params": "repeat-headers=1:scenecut=0:bframes=0:rc-lookahead=0:sync-lookahead=0",
                    }
                codec.open()
                self.codec = codec
                self._encoder_name = name
                self._codec_pix_fmt = pix_fmt
                if name == "libx264":
                    self._nvenc_available = False
                    if last_error is not None:
                        LOG.warning("NVENC initialization failed; using libx264: %s", last_error)
                else:
                    LOG.info("WebRTC using low-latency NVIDIA NVENC H.264 (%s, %sx%s)", pix_fmt, width, height)
                return
            except Exception as error:
                last_error = error
                LOG.warning("Failed to open %s (%s): %s", name, pix_fmt, error)
        self._nvenc_available = False
        assert last_error is not None
        raise last_error

    def _prepare_frame(self, frame: VideoFrame) -> VideoFrame:
        codec = self.codec
        assert codec is not None
        if frame.format.name == self._codec_pix_fmt and frame.width == codec.width and frame.height == codec.height:
            return frame
        reformatted = self._reformatter.reformat(
            frame, width=codec.width, height=codec.height, format=self._codec_pix_fmt, threads=1
        )
        reformatted.pts = frame.pts
        reformatted.time_base = frame.time_base
        return reformatted

    def _encode_frame(self, frame: VideoFrame, force_keyframe: bool):
        if self.profile is not None:
            self.target_bitrate = int(self.profile.get("videoBitrate", self.target_bitrate))
        width, height = frame.width & ~1, frame.height & ~1
        codec = self.codec
        # Never tear down and recreate the encoder on minor bitrate changes;
        # only reopen when dimensions change.
        if codec and (width != codec.width or height != codec.height):
            self.codec = None
            self.buffer_data = b""
            self.buffer_pts = None
            force_keyframe = True
        if self.codec is None:
            self._new_codec(frame)

        try:
            prepared = self._prepare_frame(frame)
            prepared.pict_type = (
                av.video.frame.PictureType.I if force_keyframe else av.video.frame.PictureType.NONE
            )
            data_to_send = b"".join(bytes(packet) for packet in self.codec.encode(prepared))
            if data_to_send:
                yield from self._split_bitstream(data_to_send)
        except Exception:
            if self._encoder_name != "h264_nvenc":
                raise
            LOG.exception("NVENC frame encoding failed; retrying with libx264")
            self.codec = None
            self.buffer_data = b""
            self.buffer_pts = None
            self._nvenc_available = False
            self._new_codec(frame)
            prepared = self._prepare_frame(frame)
            prepared.pict_type = av.video.frame.PictureType.I
            data_to_send = b"".join(bytes(packet) for packet in self.codec.encode(prepared))
            if data_to_send:
                yield from self._split_bitstream(data_to_send)


class _DxgiCaptureWorker:
    """Dedicated single-thread DXGI BGRA capture with MSS fallback."""

    def __init__(self, display_id: int) -> None:
        self.display_id = display_id
        self.dxgi = None
        self.mss_capture: mss.MSS | None = None
        self.com_initialized = False
        self.geometry: tuple[int, int, int, int] | None = None
        self._desktop_bgra = None
        self._bgra_frame: VideoFrame | None = None

    def _ensure_open(self) -> dict[str, int] | None:
        if self.mss_capture is None:
            self.mss_capture = mss.MSS()
        monitors = self.mss_capture.monitors
        if self.display_id < 1 or self.display_id >= len(monitors):
            return None
        monitor = dict(monitors[self.display_id])
        geometry = (monitor["left"], monitor["top"], monitor["width"], monitor["height"])
        if geometry != self.geometry:
            if self.dxgi is not None:
                with contextlib.suppress(Exception):
                    self.dxgi.release()
                self.dxgi = None
            self.geometry = geometry
            self._desktop_bgra = None
            self._bgra_frame = None
            try:
                import comtypes

                if not self.com_initialized:
                    comtypes.CoInitialize()
                    self.com_initialized = True
                from dxcam import DXCamera
                from dxcam.core import Device, Output
                from dxcam.util.io import enum_dxgi_adapters

                try:
                    from dxcam.processor import _numpy_kernels

                    _numpy_kernels.set_parallel_pixels_threshold(1 << 60)
                except (ImportError, AttributeError):
                    pass
                for adapter in enum_dxgi_adapters():
                    device = Device(adapter)
                    for pointer in device.enum_outputs():
                        output = Output(pointer)
                        rect = output.desc.DesktopCoordinates
                        bounds = (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)
                        if output.attached_to_desktop and bounds == geometry:
                            self.dxgi = DXCamera(
                                output=output,
                                device=device,
                                region=None,
                                output_color="BGRA",
                                max_buffer_len=2,
                                backend="dxgi",
                                processor_backend="numpy",
                            )
                            break
                    if self.dxgi is not None:
                        break
            except Exception:
                LOG.warning("WebRTC DXGI unavailable; using MSS", exc_info=True)
        return monitor

    def grab_frame(self, max_width: int, profile: dict[str, float] | None) -> VideoFrame | None:
        monitor = self._ensure_open()
        if monitor is None:
            return None

        scale = 1.0
        if profile is not None:
            scale = max(0.5, min(1.0, float(profile.get("scale", 1.0))))
        if self.dxgi is not None and scale >= 0.999:
            try:
                pixels = self.dxgi.grab(new_frame_only=True)
                if pixels is not None:
                    self._desktop_bgra = pixels
                if self._desktop_bgra is not None:
                    bgra = self._desktop_bgra
                    height, width = bgra.shape[0] & ~1, bgra.shape[1] & ~1
                    restoration = overlay_bgra_cursor(bgra, monitor)
                    try:
                        src = bgra[:height, :width] if (bgra.shape[0] != height or bgra.shape[1] != width) else bgra
                        if self._bgra_frame is None or self._bgra_frame.width != width or self._bgra_frame.height != height:
                            self._bgra_frame = VideoFrame(width, height, "bgra")
                        frame = self._bgra_frame
                        if src.flags["C_CONTIGUOUS"] and frame.planes[0].line_size == width * 4:
                            frame.planes[0].update(src)
                        else:
                            import numpy as np

                            if frame.planes[0].line_size == width * 4:
                                frame.planes[0].update(np.ascontiguousarray(src))
                            else:
                                frame = VideoFrame.from_ndarray(np.ascontiguousarray(src), format="bgra")
                        return frame
                    finally:
                        if restoration is not None:
                            left, top, right, bottom, clean = restoration
                            bgra[top:bottom, left:right] = clean
            except Exception:
                LOG.warning("WebRTC DXGI capture failed; falling back to MSS", exc_info=True)
                with contextlib.suppress(Exception):
                    self.dxgi.release()
                self.dxgi = None
                self._desktop_bgra = None

        assert self.mss_capture is not None
        raw = self.mss_capture.grab(monitor)
        image = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        if profile is not None:
            effective_max_width = max(max_width, image.width)
            target_width = min(effective_max_width, max(2, round(image.width * scale)))
        else:
            target_width = min(image.width, max_width)
        used_scale = target_width / max(1, image.width)
        if image.width > target_width:
            width = max(2, target_width & ~1)
            height = max(2, round(image.height * width / image.width) & ~1)
            image = image.resize((width, height), Image.Resampling.BILINEAR)
        elif image.width % 2 or image.height % 2:
            image = image.resize((image.width & ~1, image.height & ~1), Image.Resampling.BILINEAR)
        draw_system_cursor(image, monitor, used_scale)
        return VideoFrame.from_image(image)

    def close(self) -> None:
        self._desktop_bgra = None
        self._bgra_frame = None
        if self.dxgi is not None:
            with contextlib.suppress(Exception):
                self.dxgi.release()
            self.dxgi = None
        if self.mss_capture is not None:
            with contextlib.suppress(Exception):
                self.mss_capture.close()
            self.mss_capture = None
        if self.com_initialized:
            import comtypes

            with contextlib.suppress(Exception):
                comtypes.CoUninitialize()
            self.com_initialized = False


class DesktopVideoTrack(VideoStreamTrack):
    """Capture the selected Windows monitor at 60 FPS using DXGI BGRA + cursor."""

    def __init__(
        self,
        display_id: int,
        max_width: int = MAX_FRAME_WIDTH,
        profile: dict[str, float] | None = None,
    ) -> None:
        super().__init__()
        self.display_id = display_id
        self.max_width = max_width
        self.profile = profile
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="WebRTCCapture")
        self._capturer = _DxgiCaptureWorker(display_id)
        self._start_time: float | None = None
        self._frame_index = 0
        self._stopped = False

    async def next_timestamp(self) -> tuple[int, fractions.Fraction]:
        if self.readyState != "live":
            raise MediaStreamError
        now = time.monotonic()
        if self._start_time is None:
            self._start_time = now
            self._frame_index = 0
        else:
            self._frame_index += 1
            target = self._start_time + (self._frame_index / TARGET_FPS)
            wait = target - now
            if wait > 0:
                await asyncio.sleep(wait)
            elif wait < -0.1:
                # Re-sync pacing after stalls instead of bursting catch-up frames.
                self._start_time = time.monotonic()
                self._frame_index = 0
        pts = self._frame_index * (90_000 // TARGET_FPS)
        return pts, fractions.Fraction(1, 90_000)

    async def recv(self) -> VideoFrame:
        if self.readyState != "live" or self._stopped:
            raise MediaStreamError
        pts, time_base = await self.next_timestamp()
        loop = asyncio.get_running_loop()
        frame = await loop.run_in_executor(
            self._worker, self._capturer.grab_frame, self.max_width, self.profile
        )
        if frame is None:
            raise MediaStreamError
        frame.pts = pts
        frame.time_base = time_base
        return frame

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        try:
            self._worker.submit(self._capturer.close)
        except RuntimeError:
            pass
        self._worker.shutdown(wait=False)
        super().stop()


def install_webrtc_routes(
    app: web.Application,
    token_is_valid: Callable[[str], bool],
    *,
    max_width: int = MAX_FRAME_WIDTH,
    profile_for_token: Callable[[str], dict[str, float] | None] | None = None,
    enable_nvenc: bool = True,
) -> None:
    """Register offer and cleanup routes on MonitorLink's aiohttp app."""
    peers: set[RTCPeerConnection] = set()
    tracks: dict[RTCPeerConnection, DesktopVideoTrack] = {}
    app["monitorlink_webrtc_peers"] = peers
    if enable_nvenc:
        PreferNvencH264Encoder.prefer_nvenc = True
        aiortc_codecs.H264Encoder = PreferNvencH264Encoder

    async def offer(request: web.Request) -> web.Response:
        try:
            data = await request.json()
            token = str(data.get("token", ""))
            display_id = int(data.get("display", 1))
            sdp = str(data["sdp"])
            description_type = str(data.get("type", "offer"))
        except (ValueError, TypeError, KeyError):
            raise web.HTTPBadRequest(text="Expected JSON offer with token, display, sdp and type")
        if not token_is_valid(token):
            raise web.HTTPUnauthorized(text="Invalid session")
        if description_type != "offer" or len(sdp) > 128_000:
            raise web.HTTPBadRequest(text="Invalid or oversized SDP offer")
        if display_id < 1:
            raise web.HTTPBadRequest(text="Invalid display")

        pc = RTCPeerConnection()
        profile = profile_for_token(token) if profile_for_token is not None else None
        _PROFILE_FACTORY_QUEUE.append(profile)
        track = DesktopVideoTrack(display_id, max_width=max_width, profile=profile)
        peers.add(pc)
        tracks[pc] = track

        @pc.on("connectionstatechange")
        async def on_connection_state_change() -> None:
            if pc.connectionState in {"failed", "closed"}:
                await close_peer(pc, track)

        try:
            await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type="offer"))
            pc.addTrack(track)
            for transceiver in pc.getTransceivers():
                if transceiver.kind == "video":
                    codecs = RTCRtpSender.getCapabilities("video").codecs
                    h264 = [codec for codec in codecs if codec.mimeType.lower() == "video/h264"]
                    vp8 = [codec for codec in codecs if codec.mimeType.lower() == "video/vp8"]
                    if h264 or vp8:
                        transceiver.setCodecPreferences(h264 + vp8)
            answer = await pc.createAnswer()
            await pc.setLocalDescription(answer)
            return web.json_response({"sdp": pc.localDescription.sdp, "type": pc.localDescription.type})
        except Exception:
            LOG.exception("WebRTC offer setup failed")
            await close_peer(pc, track)
            raise web.HTTPBadRequest(text="Could not establish WebRTC session")

    async def close_peer(pc: RTCPeerConnection, track: DesktopVideoTrack | None = None) -> None:
        if pc not in peers:
            return
        peers.discard(pc)
        owned_track = track or tracks.pop(pc, None)
        tracks.pop(pc, None)
        if owned_track is not None:
            with contextlib.suppress(ValueError):
                _PROFILE_FACTORY_QUEUE.remove(owned_track.profile)
            with contextlib.suppress(Exception):
                owned_track.stop()
        with contextlib.suppress(Exception):
            await pc.close()

    async def close_all(_: web.Application) -> None:
        await asyncio.gather(
            *(close_peer(pc, tracks.get(pc)) for pc in tuple(peers)),
            return_exceptions=True,
        )
        _PROFILE_FACTORY_QUEUE.clear()
        if enable_nvenc and aiortc_codecs.H264Encoder is PreferNvencH264Encoder:
            aiortc_codecs.H264Encoder = _ORIGINAL_H264_ENCODER

    app.router.add_post("/api/webrtc/offer", offer)
    app.on_shutdown.append(close_all)
