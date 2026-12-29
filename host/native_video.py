"""Shared ultra-low-latency H.264 access units for native Wi-Fi and USB clients."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import fractions
import logging
import re
import time

import av
import mss
from PIL import Image

LOG = logging.getLogger(__name__)


def overlay_bgra_cursor(pixels, monitor: dict[str, int]):
    """Composite the Windows cursor directly onto a BGRA ndarray slice.

    Returns (left, top, right, bottom, clean_patch) so the caller can restore
    the clean desktop cache immediately after encoding, or None if nothing drew.
    """
    from windows_cursor import Bitmap, BitmapHeader, CursorInfo, IconInfo

    user = ctypes.WinDLL("user32")
    gdi = ctypes.WinDLL("gdi32")
    user.GetCursorInfo.argtypes = [ctypes.POINTER(CursorInfo)]
    user.GetCursorInfo.restype = wintypes.BOOL
    user.GetIconInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(IconInfo)]
    user.GetIconInfo.restype = wintypes.BOOL
    user.DrawIconEx.argtypes = [
        wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.HANDLE,
        ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.HBRUSH, wintypes.UINT,
    ]
    user.DrawIconEx.restype = wintypes.BOOL
    gdi.GetObjectW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p]
    gdi.GetObjectW.restype = ctypes.c_int
    gdi.DeleteObject.argtypes = [wintypes.HANDLE]
    gdi.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi.CreateCompatibleDC.restype = wintypes.HDC
    gdi.CreateDIBSection.argtypes = [
        wintypes.HDC, ctypes.c_void_p, wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
    ]
    gdi.CreateDIBSection.restype = wintypes.HBITMAP
    gdi.SelectObject.argtypes = [wintypes.HDC, wintypes.HANDLE]
    gdi.SelectObject.restype = wintypes.HANDLE
    gdi.DeleteDC.argtypes = [wintypes.HDC]
    gdi.GdiFlush.argtypes = []
    gdi.GdiFlush.restype = wintypes.BOOL

    cursor = CursorInfo()
    cursor.cbSize = ctypes.sizeof(cursor)
    if not user.GetCursorInfo(ctypes.byref(cursor)) or not (cursor.flags & 1):
        return None
    cx, cy = cursor.position.x - monitor["left"], cursor.position.y - monitor["top"]
    height_total, width_total = pixels.shape[0], pixels.shape[1]
    if not (0 <= cx < width_total and 0 <= cy < height_total):
        return None

    icon = IconInfo()
    if not user.GetIconInfo(cursor.handle, ctypes.byref(icon)):
        return None
    dc = dib = old = None
    try:
        bitmap = Bitmap()
        if not gdi.GetObjectW(icon.color or icon.mask, ctypes.sizeof(bitmap), ctypes.byref(bitmap)):
            return None
        icon_w = max(1, int(bitmap.width))
        icon_h = max(1, int(bitmap.height // (1 if icon.color else 2)))
        draw_x = cx - int(icon.hotX)
        draw_y = cy - int(icon.hotY)
        left, top = max(0, draw_x), max(0, draw_y)
        right, bottom = min(width_total, draw_x + icon_w), min(height_total, draw_y + icon_h)
        if right <= left or bottom <= top:
            return None

        import numpy as np

        w, h = right - left, bottom - top
        region = pixels[top:bottom, left:right]
        clean = region.copy()
        contiguous = np.ascontiguousarray(clean, dtype=np.uint8)
        byte_count = w * h * 4

        header = BitmapHeader(ctypes.sizeof(BitmapHeader), w, -h, 1, 32, 0, byte_count, 0, 0, 0, 0)
        dc = gdi.CreateCompatibleDC(None)
        dib_bits = ctypes.c_void_p()
        dib = gdi.CreateDIBSection(dc, ctypes.byref(header), 0, ctypes.byref(dib_bits), None, 0)
        if not dc or not dib or not dib_bits.value:
            return None
        old = gdi.SelectObject(dc, dib)
        ctypes.memmove(dib_bits, contiguous.ctypes.data, byte_count)
        if user.DrawIconEx(dc, draw_x - left, draw_y - top, cursor.handle, icon_w, icon_h, 0, None, 3):
            gdi.GdiFlush()
            composed = np.ctypeslib.as_array(
                (ctypes.c_uint8 * byte_count).from_address(dib_bits.value)
            ).reshape((h, w, 4))
            region[...] = composed
            region[:, :, 3] = 255
            return left, top, right, bottom, clean
        return None
    finally:
        if old:
            gdi.SelectObject(dc, old)
        if dib:
            gdi.DeleteObject(dib)
        if dc:
            gdi.DeleteDC(dc)
        if icon.color:
            gdi.DeleteObject(icon.color)
        if icon.mask:
            gdi.DeleteObject(icon.mask)


class NativeVideoSource:
    """Use from one dedicated worker thread; capture handles stay on that thread."""

    def __init__(self, cursor_overlay):
        self.capture = None
        self.encoder = NativeVideoEncoder()
        self.cursor_overlay = cursor_overlay
        self.dxgi = None
        self.capture_geometry = None
        self.com_initialized = False
        self._desktop_bgra = None
        self._last_cursor_state = None
        self._last_encoded_at = 0.0
        self._last_keyframe_at = 0.0
        self.stats = {
            "captureBackend": "initializing",
            "encoder": "",
            "encodedFrames": 0,
            "skippedFrames": 0,
            "width": 0,
            "height": 0,
            "bitrateMbps": round(self.encoder.bitrate / 1_000_000, 1),
        }

    def _open_capture(self, monitor):
        geometry = tuple(monitor[k] for k in ("left", "top", "width", "height"))
        if geometry == self.capture_geometry:
            return
        if self.dxgi is not None:
            try:
                self.dxgi.release()
            except Exception:
                pass
            self.dxgi = None
        self.capture_geometry = geometry
        self._desktop_bgra = None
        self._last_cursor_state = None
        self._last_encoded_at = 0.0
        self._last_keyframe_at = 0.0
        self.stats.update(width=geometry[2], height=geometry[3], captureBackend="MSS")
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
                        LOG.warning("Native capture: DXGI BGRA %s", output.devicename)
                        self.stats["captureBackend"] = "DXGI"
                        return
            LOG.warning("No matching DXGI output; using MSS for %s", geometry)
        except Exception:
            LOG.warning("DXGI unavailable; using MSS", exc_info=True)

    def frame(self, monitor, force_keyframe=False):
        self._open_capture(monitor)
        if self.dxgi is not None:
            try:
                pixels = self.dxgi.grab(new_frame_only=True)
                desktop_changed = pixels is not None
                if desktop_changed:
                    import numpy as np

                    if (
                        self._desktop_bgra is None
                        or self._desktop_bgra.shape != pixels.shape
                        or not np.array_equal(self._desktop_bgra[::16, ::16], pixels[::16, ::16])
                        or not np.array_equal(self._desktop_bgra, pixels)
                    ):
                        self._desktop_bgra = pixels
                    else:
                        desktop_changed = False
                cursor_state = self._cursor_state(monitor)
                cursor_changed = cursor_state != self._last_cursor_state
                now = time.monotonic()
                force_keyframe = force_keyframe or (now - self._last_keyframe_at >= 10.0)
                if self._desktop_bgra is not None and (
                    desktop_changed
                    or cursor_changed
                    or force_keyframe
                    or (now - self._last_encoded_at >= 1.0)
                ):
                    pixels = self._desktop_bgra
                    restoration = overlay_bgra_cursor(pixels, monitor)
                    try:
                        result = self.encoder.encode_bgra(pixels, force_keyframe)
                    finally:
                        if restoration is not None:
                            left, top, right, bottom, clean = restoration
                            pixels[top:bottom, left:right] = clean
                    self._last_cursor_state = cursor_state
                    return self._record_result(result)
                self.stats["skippedFrames"] += 1
                return None
            except Exception:
                LOG.warning("DXGI capture failed; reverting to MSS", exc_info=True)
                try:
                    self.dxgi.release()
                except Exception:
                    pass
                self.dxgi = None
                self._desktop_bgra = None
                self.stats["captureBackend"] = "MSS"

        if self.capture is None:
            self.capture = mss.MSS()
        raw = self.capture.grab(monitor)
        image = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        self.cursor_overlay(image, monitor, 1.0)
        force_keyframe = force_keyframe or (time.monotonic() - self._last_keyframe_at >= 10.0)
        return self._record_result(self.encoder.encode(image, force_keyframe))

    def _record_result(self, result):
        self.stats["encoder"] = self.encoder.name
        self.stats["bitrateMbps"] = round(self.encoder.bitrate / 1_000_000, 1)
        if result is not None:
            self.stats["encodedFrames"] += 1
            self._last_encoded_at = time.monotonic()
            if result[1]:
                self._last_keyframe_at = self._last_encoded_at
        return result

    @staticmethod
    def _cursor_state(monitor):
        from windows_cursor import CursorInfo

        user = ctypes.WinDLL("user32")
        user.GetCursorInfo.argtypes = [ctypes.POINTER(CursorInfo)]
        user.GetCursorInfo.restype = wintypes.BOOL
        cursor = CursorInfo()
        cursor.cbSize = ctypes.sizeof(cursor)
        if not user.GetCursorInfo(ctypes.byref(cursor)) or not (cursor.flags & 1):
            return (False,)
        x, y = cursor.position.x, cursor.position.y
        if not (
            monitor["left"] <= x < monitor["left"] + monitor["width"]
            and monitor["top"] <= y < monitor["top"] + monitor["height"]
        ):
            return (False,)
        return (True, cursor.handle, x, y)

    def close(self):
        self._desktop_bgra = None
        if self.dxgi is not None:
            try:
                self.dxgi.release()
            except Exception:
                pass
            self.dxgi = None
        if self.capture is not None:
            self.capture.close()
            self.capture = None
        if self.com_initialized:
            import comtypes

            comtypes.CoUninitialize()
            self.com_initialized = False


class NativeVideoEncoder:
    def __init__(self, fps: int = 60, bitrate: int = 18_000_000):
        self.fps = fps
        self.bitrate = bitrate
        self.codec = None
        self.codec_pix_fmt = ""
        self.sequence = 0
        self.headers = b""
        self.name = ""
        self._bgra_frame = None
        self._last_reopen_at = 0.0
        self._pending_bitrate: int | None = None
        self.reformatter = av.video.reformatter.VideoReformatter()

    def set_bitrate(self, bitrate: int) -> None:
        clamped = max(3_000_000, min(28_000_000, int(bitrate)))
        self._pending_bitrate = clamped

    def _apply_pending_bitrate(self) -> None:
        target = self._pending_bitrate
        if target is None:
            return
        self._pending_bitrate = None
        if target == self.bitrate:
            return
        old = self.bitrate
        self.bitrate = target
        now = time.monotonic()
        if (
            self.codec is not None
            and abs(target - old) / max(1, old) > 0.45
            and now - self._last_reopen_at >= 2.0
        ):
            self._open(self.codec.width, self.codec.height, prefer_bgra=(self.codec_pix_fmt == "bgra"))

    def _open(self, width: int, height: int, prefer_bgra: bool = True):
        width, height = width & ~1, height & ~1
        candidates = (
            [("h264_nvenc", "bgra"), ("h264_nvenc", "yuv420p"), ("libx264", "yuv420p")]
            if prefer_bgra
            else [("h264_nvenc", "yuv420p"), ("libx264", "yuv420p")]
        )
        for name, pix_fmt in candidates:
            try:
                codec = av.CodecContext.create(name, "w")
                codec.width, codec.height = width, height
                codec.pix_fmt = pix_fmt
                codec.time_base = fractions.Fraction(1, self.fps)
                codec.framerate = fractions.Fraction(self.fps, 1)
                codec.bit_rate = self.bitrate
                codec.gop_size = self.fps * 10
                codec.max_b_frames = 0
                codec.profile = "Baseline"
                if name == "h264_nvenc":
                    maxrate = int(self.bitrate * 1.35)
                    bufsize = max(400_000, self.bitrate // 20)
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
                self.name = name
                self.codec_pix_fmt = pix_fmt
                self.sequence = 0
                self.headers = b""
                self._bgra_frame = av.VideoFrame(width, height, "bgra") if pix_fmt == "bgra" else None
                self._last_reopen_at = time.monotonic()
                LOG.warning(
                    "Native video encoder: %s (%s baseline), %sx%s, %s fps, %.1f Mbps",
                    name, pix_fmt, width, height, self.fps, self.bitrate / 1_000_000,
                )
                return
            except Exception:
                LOG.warning("Cannot initialize %s (%s)", name, pix_fmt, exc_info=True)
        raise RuntimeError("Neither NVENC nor software H.264 encoder could start")

    def encode(self, image, force_keyframe: bool = False) -> tuple[bytes, bool] | None:
        return self._encode_frame(av.VideoFrame.from_image(image), force_keyframe, prefer_bgra=False)

    def encode_rgb(self, pixels, force_keyframe: bool = False) -> tuple[bytes, bool] | None:
        return self._encode_frame(
            av.VideoFrame.from_ndarray(pixels, format="rgb24"), force_keyframe, prefer_bgra=False
        )

    def encode_bgra(self, pixels, force_keyframe: bool = False) -> tuple[bytes, bool] | None:
        self._apply_pending_bitrate()
        height, width = pixels.shape[0] & ~1, pixels.shape[1] & ~1
        if (
            self.codec is None
            or (self.codec.width, self.codec.height) != (width, height)
            or self.codec_pix_fmt not in ("bgra", "yuv420p")
        ):
            self._open(width, height, prefer_bgra=True)
            force_keyframe = True

        src = pixels[:height, :width] if (pixels.shape[0] != height or pixels.shape[1] != width) else pixels
        if self.codec_pix_fmt == "bgra" and self._bgra_frame is not None:
            import numpy as np

            frame = self._bgra_frame
            if src.flags["C_CONTIGUOUS"] and frame.planes[0].line_size == width * 4:
                frame.planes[0].update(src)
            elif frame.planes[0].line_size == width * 4:
                frame.planes[0].update(np.ascontiguousarray(src))
            else:
                frame = av.VideoFrame.from_ndarray(np.ascontiguousarray(src), format="bgra")
            return self._submit_frame(frame, force_keyframe)

        import numpy as np

        raw_frame = av.VideoFrame.from_ndarray(
            src if src.flags["C_CONTIGUOUS"] else np.ascontiguousarray(src), format="bgra"
        )
        return self._encode_frame(raw_frame, force_keyframe, prefer_bgra=False)

    def _encode_frame(self, frame, force_keyframe: bool, prefer_bgra: bool = False):
        self._apply_pending_bitrate()
        width, height = frame.width & ~1, frame.height & ~1
        if self.codec is None or (self.codec.width, self.codec.height) != (width, height):
            self._open(width, height, prefer_bgra=prefer_bgra)
            force_keyframe = True
        if frame.format.name != self.codec_pix_fmt or frame.width != width or frame.height != height:
            frame = self.reformatter.reformat(
                frame, width=width, height=height, format=self.codec_pix_fmt, threads=1
            )
        return self._submit_frame(frame, force_keyframe)

    def _submit_frame(self, frame, force_keyframe: bool) -> tuple[bytes, bool] | None:
        frame.pts = self.sequence
        frame.time_base = self.codec.time_base
        self.sequence += 1
        frame.pict_type = (
            av.video.frame.PictureType.I if force_keyframe else av.video.frame.PictureType.NONE
        )
        packets = list(self.codec.encode(frame))
        if not packets:
            return None
        access_unit = b"".join(bytes(packet) for packet in packets)
        keyframe = any(packet.is_keyframe for packet in packets)
        nals = [nal for nal in re.split(b"\x00\x00\x00?\x01", access_unit) if nal]
        headers = [nal for nal in nals if (nal[0] & 31) in (7, 8)]
        if headers:
            self.headers = b"".join(b"\x00\x00\x00\x01" + nal for nal in headers)
        if keyframe and not headers:
            access_unit = self.headers + access_unit
        timestamp = time.monotonic_ns() // 1000
        return timestamp.to_bytes(8, "big") + access_unit, keyframe
