from __future__ import annotations

import asyncio
import argparse
import ctypes
import json
import ipaddress
import math
import os
import secrets
import socket
import sys
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from ctypes import wintypes

from vdd_session import close_handle, open_process, process_exited, run_device_owner


def _configure_headless_stdio() -> None:
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        log_dir = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "MonitorLink"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "monitorlink.log"
        if log_path.exists() and log_path.stat().st_size > 2 * 1024 * 1024:
            log_path.write_text("", encoding="utf-8")
        stream = open(log_path, "a", encoding="utf-8", buffering=1)
    except OSError:
        stream = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


if __name__ == "__main__" and sys.argv[1:2] == ["--vdd-owner"]:
    try:
        raise SystemExit(run_device_owner(int(sys.argv[2]), sys.argv[3], sys.argv[4]))
    except OSError as error:
        raise SystemExit(error.winerror or 1)

_configure_headless_stdio()

from aiohttp import web
import mss
from PIL import Image
from PIL import ImageDraw
from native_video import NativeVideoSource
from remote_pointer import RemoteMouse

try:
    from webrtc_video import install_webrtc_routes
except (ImportError, RuntimeError):
    install_webrtc_routes = None

try:
    from usb_bridge import USBBridge
except ImportError:
    USBBridge = None

try:
    from display_control import (
        enumerate_displays, list_windows,
        move_window_to_display, move_windows_to_primary,
        set_display_order, set_virtual_count, set_virtual_position, set_virtual_resolution,
    )
except ImportError:
    enumerate_displays = list_windows = move_window_to_display = None
    move_windows_to_primary = set_display_order = set_virtual_count = set_virtual_position = None
    set_virtual_resolution = None


if getattr(sys, "frozen", False):
    ROOT = Path(sys._MEIPASS)
    WEB_ROOT = ROOT / "ipad"
    NATIVE_APP_ZIP = ROOT / "downloads" / "MonitorLink-iPad.swiftpm.zip"
else:
    ROOT = Path(__file__).resolve().parent
    WEB_ROOT = ROOT.parent / "ipad"
    NATIVE_APP_ZIP = ROOT.parent / "ipad-native" / "MonitorLink-iPad.swiftpm.zip"
SESSION_STATE_FILE = (
    Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "MonitorLink" / "session_state.json"
)
SESSION_TTL_SECONDS = 30 * 24 * 3600
MAX_PERSISTED_SESSIONS = 32
_session_state_lock = threading.Lock()
SESSIONS: dict[str, float] = {}
PAIR_CODE = f"{secrets.randbelow(1_000_000):06d}"
PAIR_ATTEMPTS: dict[str, list[float]] = {}
FRAME_RATE = 60
JPEG_QUALITY = 92
STREAM_PROFILES: dict[str, dict[str, float]] = {}


def _default_stream_profile(is_swift: bool = True) -> dict[str, float]:
    return {
        "scale": 1.0,
        "quality": float(JPEG_QUALITY),
        "goodSince": 0.0,
        "minScale": 1.0,
        "minQuality": 84.0 if is_swift else 72.0,
        "maxQuality": 96.0 if is_swift else 94.0,
        "preserveResolution": 1.0,
        "frameRate": float(FRAME_RATE),
        "minFrameRate": 24.0,
        "videoBitrate": 15_000_000.0,
        "minVideoBitrate": 3_000_000.0,
        "maxVideoBitrate": 24_000_000.0,
        "bitrateGoodSince": 0.0,
    }


def _save_session_state() -> None:
    try:
        with _session_state_lock:
            now = time.time()
            active = {
                tok: float(ts)
                for tok, ts in SESSIONS.items()
                if now - float(ts) < SESSION_TTL_SECONDS
            }
            if len(active) > MAX_PERSISTED_SESSIONS:
                newest = sorted(active.items(), key=lambda kv: kv[1], reverse=True)[:MAX_PERSISTED_SESSIONS]
                active = dict(newest)
            SESSIONS.clear()
            SESSIONS.update(active)
            SESSION_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = SESSION_STATE_FILE.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"pairCode": PAIR_CODE, "sessions": active}, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp, SESSION_STATE_FILE)
    except OSError as error:
        print(f"Could not save session state: {error}", flush=True)


def _load_session_state() -> None:
    global PAIR_CODE
    if not SESSION_STATE_FILE.is_file():
        return
    try:
        data = json.loads(SESSION_STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return
        code = str(data.get("pairCode", ""))
        if len(code) == 6 and code.isdigit():
            PAIR_CODE = code
        raw_sessions = data.get("sessions", {})
        if isinstance(raw_sessions, dict):
            now = time.time()
            for tok, ts in raw_sessions.items():
                if isinstance(tok, str) and tok and isinstance(ts, (int, float)):
                    if now - float(ts) < SESSION_TTL_SECONDS:
                        SESSIONS[tok] = float(ts)
                        STREAM_PROFILES.setdefault(tok, _default_stream_profile(True))
    except (OSError, ValueError, TypeError) as error:
        print(f"Could not load session state: {error}", flush=True)


def _touch_session(token: str) -> None:
    SESSIONS[token] = time.time()
    STREAM_PROFILES.setdefault(token, _default_stream_profile(True))


def _set_low_latency_socket(request: web.Request, sndbuf: int = 256 * 1024) -> None:
    transport = request.transport
    if transport is None:
        return
    sock = transport.get_extra_info("socket")
    if sock is None:
        return
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, sndbuf)
    except OSError:
        pass


def _enable_high_res_timer() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.WinDLL("winmm").timeBeginPeriod(1)
    except OSError:
        pass


def _disable_high_res_timer() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.WinDLL("winmm").timeEndPeriod(1)
    except OSError:
        pass


_load_session_state()
USB_PROFILE: dict[str, float] = {
    "scale": 1.0,
    "quality": 96.0,
    "goodSince": 0.0,
    "minScale": 1.0,
    "minQuality": 92.0,
    "maxQuality": 98.0,
    "preserveResolution": 1.0,
    "frameRate": 30.0,
    "minFrameRate": 12.0,
}
USB_ACTIVE_TOUCHES: dict[int, dict[str, int]] = {}
USB_BRIDGE = None
USB_DISPLAY_ID = 1
USB_DISPLAY_MONITOR: dict[str, int] | None = None
USB_DISPLAY_DEVICE_NAME: str | None = None
TOUCH_MAX_CONTACTS = 10
TOUCH_FEEDBACK_DEFAULT = 1
POINTER_FLAG_INRANGE = 0x00000002
POINTER_FLAG_INCONTACT = 0x00000004
POINTER_FLAG_DOWN = 0x00010000
POINTER_FLAG_UPDATE = 0x00020000
POINTER_FLAG_UP = 0x00040000
POINTER_FLAG_PRIMARY = 0x00002000
POINTER_FLAG_CONFIDENCE = 0x00004000
TOUCH_MASK_CONTACTAREA = 0x00000001
TOUCH_MASK_ORIENTATION = 0x00000002
TOUCH_MASK_PRESSURE = 0x00000004
IPAD_AIR_NATIVE_MODES = ((2360, 1640), (2732, 2048), (2224, 1668), (2048, 1536))
USB_MOUSE = RemoteMouse()
VDD_DEVICE_NAME = "Virtual Display Driver"


class PointerInfo(ctypes.Structure):
    _fields_ = [
        ("pointerType", ctypes.c_int),
        ("pointerId", wintypes.UINT),
        ("frameId", wintypes.UINT),
        ("pointerFlags", wintypes.UINT),
        ("sourceDevice", wintypes.HANDLE),
        ("hwndTarget", wintypes.HWND),
        ("ptPixelLocation", wintypes.POINT),
        ("ptHimetricLocation", wintypes.POINT),
        ("ptPixelLocationRaw", wintypes.POINT),
        ("ptHimetricLocationRaw", wintypes.POINT),
        ("dwTime", wintypes.DWORD),
        ("historyCount", wintypes.UINT),
        ("InputData", wintypes.LONG),
        ("dwKeyStates", wintypes.DWORD),
        ("PerformanceCount", ctypes.c_uint64),
        ("ButtonChangeType", ctypes.c_int),
    ]


class PointerTouchInfo(ctypes.Structure):
    _fields_ = [
        ("pointerInfo", PointerInfo),
        ("touchFlags", wintypes.DWORD),
        ("touchMask", wintypes.DWORD),
        ("rcContact", wintypes.RECT),
        ("rcContactRaw", wintypes.RECT),
        ("orientation", wintypes.UINT),
        ("pressure", wintypes.UINT),
    ]


class CursorInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hCursor", wintypes.HANDLE),
        ("ptScreenPos", wintypes.POINT),
    ]


_touch_api = None
_touch_error = None
_touch_lock = asyncio.Lock()
_display_config_lock = asyncio.Lock()


class DisplayDevice(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("DeviceName", wintypes.WCHAR * 32),
        ("DeviceString", wintypes.WCHAR * 128),
        ("StateFlags", wintypes.DWORD),
        ("DeviceID", wintypes.WCHAR * 128),
        ("DeviceKey", wintypes.WCHAR * 128),
    ]


class MonitorInfoEx(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


_display_metadata_cache = []
_display_metadata_time = 0.0
_display_metadata_lock = threading.Lock()
NATIVE_STREAMS = {}


def invalidate_display_metadata() -> None:
    global _display_metadata_time
    with _display_metadata_lock:
        _display_metadata_time = 0.0


def windows_display_metadata() -> list[dict[str, str | bool | int]]:
    global _display_metadata_cache, _display_metadata_time
    with _display_metadata_lock:
        if time.monotonic() - _display_metadata_time >= .25:
            _display_metadata_cache = _uncached_windows_display_metadata()
            _display_metadata_time = time.monotonic()
        return [dict(item) for item in _display_metadata_cache]


def _uncached_windows_display_metadata() -> list[dict[str, str | bool | int]]:
    if sys.platform != "win32":
        return []
    if enumerate_displays is not None:
        return [dict(item) for item in enumerate_displays()]
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    enum_devices = user32.EnumDisplayDevicesW
    enum_devices.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(DisplayDevice), wintypes.DWORD)
    enum_devices.restype = wintypes.BOOL
    adapters: dict[str, dict[str, str | bool | int]] = {}
    for index in range(32):
        device = DisplayDevice()
        device.cb = ctypes.sizeof(device)
        if not enum_devices(None, index, ctypes.byref(device), 0):
            break
        name = device.DeviceString
        adapters[device.DeviceName.casefold()] = {
            "deviceName": device.DeviceName,
            "name": name,
            "isVirtual": name.casefold() == VDD_DEVICE_NAME.casefold() or device.DeviceID.casefold().startswith("root\\mttvdd"),
        }
    get_monitor_info = user32.GetMonitorInfoW
    get_monitor_info.argtypes = (wintypes.HANDLE, ctypes.POINTER(MonitorInfoEx))
    get_monitor_info.restype = wintypes.BOOL
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HANDLE, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)
    results: list[dict[str, str | bool]] = []

    @callback_type
    def collect(handle: wintypes.HANDLE, _dc: wintypes.HDC, _rect: ctypes.POINTER(wintypes.RECT), _data: wintypes.LPARAM) -> bool:
        info = MonitorInfoEx()
        info.cbSize = ctypes.sizeof(info)
        if not get_monitor_info(handle, ctypes.byref(info)):
            return True
        device = adapters.get(info.szDevice.casefold())
        if device:
            rect = info.rcMonitor
            results.append({
                **device,
                "left": int(rect.left),
                "top": int(rect.top),
                "width": int(rect.right - rect.left),
                "height": int(rect.bottom - rect.top),
            })
        return True

    enum_monitors = user32.EnumDisplayMonitors
    enum_monitors.argtypes = (wintypes.HDC, ctypes.POINTER(wintypes.RECT), callback_type, wintypes.LPARAM)
    enum_monitors.restype = wintypes.BOOL
    enum_monitors(None, None, collect, 0)
    return results


def capture_monitor_metadata(
    monitor: dict[str, object], metadata: list[dict[str, str | bool | int]],
) -> dict[str, str | bool | int] | None:
    """Match an MSS capture region to its Windows display by geometry, not enumeration order."""
    try:
        rect = tuple(int(monitor[key]) for key in ("left", "top", "width", "height"))
    except (KeyError, TypeError, ValueError):
        return None
    for item in metadata:
        item_rect = tuple(int(item[key]) for key in ("left", "top", "width", "height"))
        if item_rect == rect:
            return item
    # mss includes the PnP path on Windows; this fallback keeps the virtual
    # display identifiable if a driver reports slightly different bounds.
    unique_id = str(monitor.get("unique_id", "")).casefold()
    name = str(monitor.get("name", "")).casefold()
    if "mtt1337" in unique_id or "virtual display driver" in name or "vdd by mtt" in name:
        return next((item for item in metadata if item.get("isVirtual")), None)
    return None


def refresh_capture_monitor_bounds(monitor: dict[str, object], device_name: str) -> bool:
    """Refresh a capture rectangle after Windows changes monitor placement."""
    current = next(
        (item for item in windows_display_metadata()
         if str(item.get("deviceName", "")).casefold() == device_name.casefold()),
        None,
    )
    if current is None:
        return False
    for key in ("left", "top", "width", "height"):
        monitor[key] = int(current[key])
    return True


def choose_ipad_air_mode(screen: object) -> tuple[int, int] | None:
    if not isinstance(screen, dict):
        return None
    try:
        width = float(screen.get("width", 0))
        height = float(screen.get("height", 0))
        pixel_ratio = float(screen.get("pixelRatio", 2))
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(value) for value in (width, height, pixel_ratio)):
        return None
    if not (200 <= width <= 5000 and 200 <= height <= 5000 and 0.5 <= pixel_ratio <= 4):
        return None
    # iPadOS screen dimensions are CSS pixels. A Retina Air normally reports 2x.
    if pixel_ratio < 1.5:
        pixel_ratio = 2
    observed = sorted((width * pixel_ratio, height * pixel_ratio), reverse=True)
    observed_long, observed_short = observed
    observed_area = observed_long * observed_short
    observed_ratio = observed_long / observed_short

    def score(mode: tuple[int, int]) -> float:
        mode_long, mode_short = sorted(mode, reverse=True)
        ratio_cost = abs(math.log(observed_ratio / (mode_long / mode_short)))
        area_cost = abs(math.log(observed_area / (mode_long * mode_short)))
        return ratio_cost * 2.0 + area_cost

    return min(IPAD_AIR_NATIVE_MODES, key=score)


def active_virtual_display_sizes() -> list[tuple[int, int]]:
    with mss.MSS() as capture:
        metadata = windows_display_metadata()
        return [
            (int(monitor["width"]), int(monitor["height"]))
            for monitor in capture.monitors[1:]
            if (matched := capture_monitor_metadata(monitor, metadata)) is not None
            and matched.get("isVirtual")
        ]


def ensure_ipad_air_display(screen: object) -> dict[str, object]:
    mode = choose_ipad_air_mode(screen)
    if sys.platform != "win32" or set_virtual_count is None or set_virtual_resolution is None:
        return {"configured": False, "reason": "Управление экраном iPad доступно в Windows."}
    set_virtual_count(1)
    invalidate_display_metadata()
    if mode is None:
        return {"configured": False, "reason": "iPad screen dimensions were unavailable"}

    active_virtual = active_virtual_display_sizes()
    if len(active_virtual) == 1 and active_virtual[0] == mode:
        return {"configured": True, "changed": False, "width": mode[0], "height": mode[1]}

    display_changed = set_virtual_resolution(mode)
    invalidate_display_metadata()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        active_virtual = active_virtual_display_sizes()
        if len(active_virtual) == 1 and active_virtual[0] == mode:
            break
        time.sleep(0.25)

    configured = len(active_virtual) == 1 and active_virtual[0] == mode
    result: dict[str, object] = {
        "configured": configured,
        "changed": display_changed,
        "width": mode[0],
        "height": mode[1],
    }
    if not configured:
        result["reason"] = f"Active VDD modes: {active_virtual}"
    return result


def initialize_touch_injection() -> None:
    global _touch_api, _touch_error
    if sys.platform != "win32":
        _touch_error = "Touch injection is available on Windows only"
        return
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    try:
        user32.SetProcessDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # Per-monitor DPI aware V2.
    except AttributeError:
        pass
    user32.InitializeTouchInjection.argtypes = (wintypes.UINT, wintypes.DWORD)
    user32.InitializeTouchInjection.restype = wintypes.BOOL
    user32.InjectTouchInput.argtypes = (wintypes.UINT, ctypes.POINTER(PointerTouchInfo))
    user32.InjectTouchInput.restype = wintypes.BOOL
    if not user32.InitializeTouchInjection(TOUCH_MAX_CONTACTS, TOUCH_FEEDBACK_DEFAULT):
        _touch_error = ctypes.WinError(ctypes.get_last_error()).strerror
        return
    _touch_api = user32


def make_touch_info(pointer_id: int, x: int, y: int, phase: str, primary: bool) -> PointerTouchInfo:
    if phase == "down":
        flags = POINTER_FLAG_DOWN | POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT
    elif phase in {"up", "cancel"}:
        flags = POINTER_FLAG_UP | (0x8000 if phase == "cancel" else 0)
    else:
        flags = POINTER_FLAG_UPDATE | POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT
    if primary:
        flags |= POINTER_FLAG_PRIMARY
    if phase == "down":
        flags |= POINTER_FLAG_CONFIDENCE
    info = PointerTouchInfo()
    info.pointerInfo.pointerType = 2  # PT_TOUCH
    info.pointerInfo.pointerId = pointer_id
    info.pointerInfo.pointerFlags = flags
    info.pointerInfo.ptPixelLocation = wintypes.POINT(x, y)
    info.touchMask = TOUCH_MASK_CONTACTAREA | TOUCH_MASK_ORIENTATION | TOUCH_MASK_PRESSURE
    info.rcContact = wintypes.RECT(x - 3, y - 3, x + 3, y + 3)
    info.rcContactRaw = info.rcContact
    info.orientation = 0
    info.pressure = 512
    return info


def inject_contacts(contacts: list[PointerTouchInfo]) -> None:
    if not contacts:
        return
    if _touch_api is None:
        raise RuntimeError(_touch_error or "Touch injection is not initialized")
    array = (PointerTouchInfo * len(contacts))(*contacts)
    if not _touch_api.InjectTouchInput(len(contacts), array):
        raise ctypes.WinError(ctypes.get_last_error())


def lan_address() -> tuple[str, str]:
    try:
        resolved = {
            result[4][0]
            for result in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
            if result[4][0] and not result[4][0].startswith(("127.", "169.254."))
        }
        addresses = [ipaddress.IPv4Address(value) for value in resolved]
        virtual_range = ipaddress.ip_network("172.16.0.0/12")
        non_virtual = [value for value in addresses if value not in virtual_range]
        # Avoid the common 172.16/12 WSL, container and virtual-switch routes
        # when a real Wi-Fi/Ethernet address is also registered.
        candidates = non_virtual or addresses
        if candidates:
            selected = min(candidates, key=lambda value: (
                0 if value.is_private and (value in ipaddress.ip_network("192.168.0.0/16") or value in ipaddress.ip_network("10.0.0.0/8")) else 1,
                int(value),
            ))
            return "локальная сеть", str(selected)
    except (OSError, ValueError):
        pass

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 80))
        return "проверить сетевой адаптер", sock.getsockname()[0]
    except OSError:
        return "локальный адрес", "127.0.0.1"
    finally:
        sock.close()


async def index(_: web.Request) -> web.FileResponse:
    return web.FileResponse(WEB_ROOT / "index.html")


async def static_file(request: web.Request) -> web.FileResponse:
    name = Path(request.path).name
    if name not in {"app.js", "style.css"}:
        raise web.HTTPNotFound()
    return web.FileResponse(WEB_ROOT / name)


async def native_app_download(_: web.Request) -> web.FileResponse:
    if not NATIVE_APP_ZIP.is_file():
        raise web.HTTPNotFound(text="The iPad app package is not included in this build.")
    return web.FileResponse(
        NATIVE_APP_ZIP,
        headers={"Content-Disposition": 'attachment; filename="MonitorLink-iPad.swiftpm.zip"'},
    )


async def pair(request: web.Request) -> web.Response:
    remote = request.remote or "unknown"
    now = time.monotonic()
    attempts = [stamp for stamp in PAIR_ATTEMPTS.get(remote, []) if now - stamp < 60]
    if len(attempts) >= 5:
        PAIR_ATTEMPTS[remote] = attempts
        raise web.HTTPTooManyRequests(text="Too many pairing attempts. Try again in one minute.")
    try:
        payload = await request.json()
    except (ValueError, TypeError):
        raise web.HTTPBadRequest(text="Invalid request")
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text="Invalid request")
    if not secrets.compare_digest(str(payload.get("code", "")), PAIR_CODE):
        attempts.append(now)
        PAIR_ATTEMPTS[remote] = attempts
        raise web.HTTPUnauthorized(text="Incorrect pairing code")
    display_setup: dict[str, object] = {"configured": False, "reason": "iPad size was not sent"}
    async with _display_config_lock:
        try:
            display_setup = await asyncio.to_thread(ensure_ipad_air_display, payload.get("screen"))
        except (OSError, RuntimeError, ValueError) as error:
            display_setup = {"configured": False, "reason": str(error)}
            print(f"Could not apply iPad display mode: {error}", flush=True)
        if USB_BRIDGE is None and await asyncio.to_thread(active_virtual_display_sizes):
            await start_usb(request.app)
    token = secrets.token_urlsafe(24)
    _touch_session(token)
    STREAM_PROFILES[token] = _default_stream_profile(payload.get("client") == "swift")
    _save_session_state()
    return web.json_response({
        "token": token,
        "touchEnabled": _touch_api is not None,
        "touchMessage": _touch_error,
        "displaySetup": display_setup,
    })


def _enumerate_capture_displays() -> list[dict[str, object]]:
    metadata = windows_display_metadata()
    with mss.MSS() as capture:
        items = []
        for i, monitor in enumerate(capture.monitors[1:], start=1):
            matched = capture_monitor_metadata(monitor, metadata)
            items.append({
                "id": i,
                "width": monitor["width"],
                "height": monitor["height"],
                "name": (matched or {}).get("name", monitor.get("name", f"Display {i}")),
                "deviceName": (matched or {}).get("deviceName", ""),
                "isVirtual": bool((matched or {}).get("isVirtual", False)),
            })
        return items


async def session_status(request: web.Request) -> web.Response:
    token = request.match_info["token"]
    if token not in SESSIONS:
        raise web.HTTPUnauthorized(text="Session expired or invalid")
    _touch_session(token)
    _save_session_state()
    items = await asyncio.to_thread(_enumerate_capture_displays)
    return web.json_response({
        "ok": True,
        "touchEnabled": _touch_api is not None,
        "touchMessage": _touch_error,
        "displays": items,
    })


async def disconnect(request: web.Request) -> web.Response:
    token = request.match_info["token"]
    SESSIONS.pop(token, None)
    STREAM_PROFILES.pop(token, None)
    _save_session_state()
    return web.Response(status=204)


async def displays(_: web.Request) -> web.Response:
    return web.json_response(await asyncio.to_thread(_enumerate_capture_displays))


def require_local_control(request: web.Request) -> None:
    peer = request.remote
    try:
        address = ipaddress.ip_address(peer or "")
        address = getattr(address, "ipv4_mapped", None) or address
    except ValueError:
        raise web.HTTPForbidden(text="Control API is local-only")
    if not address.is_loopback or request.headers.get("X-MonitorLink-Control") != "local-panel":
        raise web.HTTPForbidden(text="Control API is local-only")


async def control_state(request: web.Request) -> web.Response:
    require_local_control(request)
    if enumerate_displays is None:
        raise web.HTTPServiceUnavailable(text="Windows display controls are unavailable")
    _, address = await asyncio.to_thread(lan_address)
    monitors = await asyncio.to_thread(enumerate_displays)
    return web.json_response({
        "url": f"http://{address}:8765",
        "pairCode": PAIR_CODE,
        "displays": monitors,
        "nativeStreams": [dict(source.stats) for source in list(NATIVE_STREAMS.values())],
        "usbTransport": {"connected": bool(USB_BRIDGE and USB_BRIDGE.connected),
                         "codec": USB_BRIDGE.video_codec if USB_BRIDGE else "disconnected"},
    })


async def control_display(request: web.Request) -> web.Response:
    require_local_control(request)
    if set_virtual_count is None or set_virtual_position is None or set_display_order is None:
        raise web.HTTPServiceUnavailable(text="Windows display controls are unavailable")
    try:
        payload = await request.json()
    except (ValueError, json.JSONDecodeError):
        raise web.HTTPBadRequest(text="Invalid JSON")
    action = payload.get("action") if isinstance(payload, dict) else None
    try:
        async with _display_config_lock:
            if action == "add":
                message = await asyncio.to_thread(set_virtual_count, 1)
                invalidate_display_metadata()
                if USB_BRIDGE is None:
                    await start_usb(request.app)
            elif action == "close":
                message = await stop_ipad_display(request.app)
            elif action == "position" and payload.get("side") in {"left", "right"}:
                message = await asyncio.to_thread(set_virtual_position, payload["side"])
            elif action == "order" and isinstance(payload.get("deviceNames"), list):
                message = await asyncio.to_thread(set_display_order, payload["deviceNames"])
            else:
                raise web.HTTPBadRequest(text="Unknown display action")
            invalidate_display_metadata()
    except (OSError, RuntimeError, ValueError) as error:
        raise web.HTTPInternalServerError(text=str(error))
    return web.json_response({"ok": True, "message": message})


def restore_disconnected_windows() -> None:
    try:
        _, failed = move_windows_to_primary()
        if failed:
            print(f"Could not restore {failed} app window(s)", flush=True)
    except (OSError, RuntimeError, ValueError) as error:
        print(f"Could not move all windows off the iPad: {error}", flush=True)


def close_ipad_display() -> str:
    had_ipad = False
    try:
        had_ipad = any(item["isVirtual"] for item in enumerate_displays())
        if had_ipad:
            restore_disconnected_windows()
    except (OSError, RuntimeError) as error:
        print(f"Could not check for an iPad display: {error}", flush=True)
    try:
        message = set_virtual_count(0)
        if had_ipad:
            restore_disconnected_windows()
        return message
    finally:
        invalidate_display_metadata()


async def stop_ipad_display(app: web.Application) -> str:
    try:
        await stop_usb(app)
    except (OSError, RuntimeError) as error:
        print(f"Could not stop USB capture: {error}", flush=True)
    return await asyncio.to_thread(close_ipad_display)


async def close_display_on_shutdown(app: web.Application) -> None:
    if sys.platform == "win32" and set_virtual_count is not None:
        async with _display_config_lock:
            try:
                await stop_ipad_display(app)
            except (OSError, RuntimeError) as error:
                print(f"Could not close the iPad display during shutdown: {error}", flush=True)


async def control_windows(request: web.Request) -> web.Response:
    require_local_control(request)
    if list_windows is None:
        raise web.HTTPServiceUnavailable(text="Window management is available on Windows only")
    return web.json_response(await asyncio.to_thread(list_windows))


async def control_window(request: web.Request) -> web.Response:
    require_local_control(request)
    if list_windows is None or move_window_to_display is None or move_windows_to_primary is None:
        raise web.HTTPServiceUnavailable(text="Window management is available on Windows only")
    try:
        payload = await request.json()
    except (ValueError, json.JSONDecodeError):
        raise web.HTTPBadRequest(text="Invalid JSON")
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text="Invalid JSON")
    try:
        if payload.get("action") == "move":
            message = await asyncio.to_thread(
                move_window_to_display, int(payload.get("handle", 0)), str(payload.get("deviceName", "")),
            )
            return web.json_response({"ok": True, "message": message})
        if payload.get("action") in {"restore", "move_all_to_primary"}:
            async with _display_config_lock:
                moved, failed = await asyncio.to_thread(
                    move_windows_to_primary, include_secondary=payload["action"] == "move_all_to_primary",
                )
            message = f"Перенесено окон: {moved}"
            if failed:
                message += f" · Не удалось: {failed}"
            return web.json_response({"ok": True, "moved": moved, "failed": failed, "message": message})
        raise web.HTTPBadRequest(text="Unknown window action")
    except (OSError, RuntimeError, ValueError) as error:
        raise web.HTTPBadRequest(text=str(error))


def capture_display_preview(device_name: str) -> bytes:
    metadata = windows_display_metadata()
    target = next((item for item in metadata if str(item.get("deviceName", "")).casefold() == device_name.casefold()), None)
    if target is None:
        raise ValueError("Экран больше не активен")
    with mss.MSS() as capture:
        monitor = next((item for item in capture.monitors[1:]
                        if (matched := capture_monitor_metadata(item, metadata)) is not None
                        and str(matched.get("deviceName", "")).casefold() == device_name.casefold()), None)
        if monitor is None:
            raise ValueError("Не удалось найти экран для предпросмотра")
        raw = capture.grab(monitor)
    image = Image.frombytes("RGB", raw.size, raw.rgb)
    image.thumbnail((1000, 640), Image.Resampling.LANCZOS)
    from io import BytesIO
    output = BytesIO()
    image.save(output, format="JPEG", quality=78, optimize=True)
    return output.getvalue()


async def control_preview(request: web.Request) -> web.Response:
    require_local_control(request)
    device_name = request.query.get("deviceName", "")
    if not device_name:
        raise web.HTTPBadRequest(text="Missing deviceName")
    try:
        image = await asyncio.to_thread(capture_display_preview, device_name)
    except (OSError, RuntimeError, ValueError) as error:
        raise web.HTTPBadRequest(text=str(error))
    return web.Response(body=image, content_type="image/jpeg", headers={"Cache-Control": "no-store"})


async def apply_remote_settings(item: dict, mouse: RemoteMouse) -> dict:
    mode = item.get('inputMode', mouse.mode)
    if mode not in {'touch','mouse'}:
        raise ValueError('Неизвестный режим ввода')
    await asyncio.to_thread(mouse.release)
    mouse.mode = mode
    scale = float(item.get('uiScale',1))
    if scale not in (1,1.25,1.5,2):
        raise ValueError('Допустимый размер интерфейса: 100%, 125%, 150%, 200%')
    native = choose_ipad_air_mode(item.get('screen'))
    if native is None:
        raise ValueError('Не удалось определить размер iPad. Переподключите экран.')
    desired = tuple(round(value/scale/2)*2 for value in native)
    async with _display_config_lock:
        if await asyncio.to_thread(active_virtual_display_sizes) != [desired]:
            if set_virtual_resolution is None or not await asyncio.to_thread(set_virtual_resolution, desired):
                raise RuntimeError('Виртуальный экран не найден. Добавьте экран в Monitor.')
            invalidate_display_metadata()
    label = 'Сенсорный ввод' if mode == 'touch' else 'Управление мышью'
    return {'status': f'{label} · интерфейс {round(scale*100)}% · {desired[0]}×{desired[1]}',
            'uiScaleApplied': scale, 'inputMode': mode}


async def input_channel(request: web.Request) -> web.WebSocketResponse:
    token = request.match_info["token"]
    if token not in SESSIONS:
        raise web.HTTPUnauthorized()
    try:
        monitor_id = int(request.query.get("display", "1"))
    except ValueError:
        raise web.HTTPBadRequest(text="Invalid display")
    with mss.MSS() as capture:
        if monitor_id < 1 or monitor_id >= len(capture.monitors):
            raise web.HTTPBadRequest(text="Display not found")
        monitor = capture.monitors[monitor_id]
        matched = capture_monitor_metadata(monitor, windows_display_metadata())
        device_name = str((matched or {}).get("deviceName", ""))

    _set_low_latency_socket(request, sndbuf=64 * 1024)
    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=2048)
    await ws.prepare(request)
    _touch_session(token)
    browser_to_windows: dict[int, int] = {}
    active: dict[int, dict[str, int]] = {}
    mouse = RemoteMouse()

    async def send_frame() -> None:
        contacts = []
        for pointer_id, point in active.items():
            contacts.append(make_touch_info(pointer_id, point["x"], point["y"], point["phase"], point["primary"]))
        async with _touch_lock:
            await asyncio.to_thread(inject_contacts, contacts)

    try:
        async for message in ws:
            if message.type != web.WSMsgType.TEXT:
                continue
            try:
                item = json.loads(message.data)
                kind = item.get("type")
                if kind == "settings":
                    for point in active.values(): point['phase'] = 'cancel'
                    if active: await send_frame()
                    active.clear(); browser_to_windows.clear()
                    try:
                        await ws.send_json(await apply_remote_settings(item, mouse))
                    except (OSError, RuntimeError, ValueError) as error:
                        await ws.send_json({'error': str(error)})
                    continue
                if kind in {"rightClick", "scroll"} or mouse.mode == "mouse":
                    if device_name:
                        await asyncio.to_thread(refresh_capture_monitor_bounds, monitor, device_name)
                    if await asyncio.to_thread(mouse.handle, item, monitor): continue
                if kind == "stats":
                    fps = float(item.get("fps", 0))
                    raw_decode = item.get("decodeMs", item.get("submitMs", 0))
                    decode_ms = float(raw_decode)
                    packet_loss = float(item.get("packetLoss", 0))
                    if math.isfinite(fps) and math.isfinite(decode_ms):
                        profile = STREAM_PROFILES.get(token)
                        if profile is not None:
                            now = time.monotonic()
                            adapt_profile(profile, fps, decode_ms, now, packet_loss)
                    continue
                browser_id = int(item.get("id", -1))
                nx = float(item.get("x", 0))
                ny = float(item.get("y", 0))
            except (ValueError, TypeError, json.JSONDecodeError):
                continue
            if kind not in {"down", "move", "up", "cancel"} or not math.isfinite(nx + ny):
                continue
            if not (0 <= nx <= 1 and 0 <= ny <= 1):
                continue
            if browser_id not in browser_to_windows:
                if kind != "down" or len(active) >= TOUCH_MAX_CONTACTS:
                    continue
                free_ids = set(range(1, TOUCH_MAX_CONTACTS + 1)) - set(active)
                browser_to_windows[browser_id] = min(free_ids)
            pointer_id = browser_to_windows[browser_id]
            if device_name:
                if time.monotonic() - _display_metadata_time < 0.25:
                    bounds_ok = refresh_capture_monitor_bounds(monitor, device_name)
                else:
                    bounds_ok = await asyncio.to_thread(refresh_capture_monitor_bounds, monitor, device_name)
                if not bounds_ok:
                    continue
            px = monitor["left"] + min(monitor["width"] - 1, round(nx * monitor["width"]))
            py = monitor["top"] + min(monitor["height"] - 1, round(ny * monitor["height"]))

            if kind == "down":
                active[pointer_id] = {"x": px, "y": py, "phase": "down", "primary": int(not active)}
            elif pointer_id in active and kind == "move":
                active[pointer_id].update({"x": px, "y": py, "phase": "update"})
            elif pointer_id in active and kind in {"up", "cancel"}:
                active[pointer_id].update({"x": px, "y": py, "phase": "cancel" if kind == "cancel" else "up"})
            else:
                continue
            try:
                await send_frame()
            except (OSError, RuntimeError) as error:
                await ws.send_json({"error": f'{error}. Попробуйте режим «Мышь» в верхней панели.'})
                active.clear(); browser_to_windows.clear()
                continue
            if kind in {"up", "cancel"}:
                active.pop(pointer_id, None)
                browser_to_windows.pop(browser_id, None)
            for point in active.values():
                if point["phase"] != "up":
                    point["phase"] = "update"
    finally:
        await asyncio.to_thread(mouse.release)
        if active:
            for point in active.values():
                point["phase"] = "cancel"
            try:
                await send_frame()
            except (OSError, RuntimeError):
                pass
    return ws


def adapt_profile(
    profile: dict[str, float], fps: float, decode_ms: float, now: float | None = None,
    packet_loss: float = 0.0,
) -> None:
    """Adapt bitrate/quality ONLY on real overload or loss, never on an idle desktop."""
    now = time.monotonic() if now is None else now
    min_scale = profile.get("minScale", 1.0)
    min_quality = profile.get("minQuality", 72.0)
    max_quality = profile.get("maxQuality", 96.0)
    bitrate = profile.get("videoBitrate")

    # On a static Windows desktop DXGI legitimately skips unchanged frames so fps
    # drops to 0-5 while decode_ms stays tiny and packet_loss stays 0. Never
    # treat low idle fps as congestion.
    overloaded = decode_ms > 45.0 or packet_loss > 0.02
    healthy = decode_ms < 25.0 and packet_loss < 0.005

    if bitrate is not None:
        if overloaded:
            profile["videoBitrate"] = max(profile.get("minVideoBitrate", 3_000_000.0), bitrate * 0.78)
            profile["bitrateGoodSince"] = 0.0
        elif healthy and fps >= 15.0:
            if not profile.get("bitrateGoodSince"):
                profile["bitrateGoodSince"] = now
            elif now - profile["bitrateGoodSince"] >= 4.0:
                profile["videoBitrate"] = min(
                    profile.get("maxVideoBitrate", 24_000_000.0),
                    bitrate + max(1_000_000.0, bitrate * 0.15),
                )
                profile["bitrateGoodSince"] = now
        else:
            profile["bitrateGoodSince"] = 0.0

    if profile.get("preserveResolution", 1.0) >= 0.5:
        frame_rate = profile.get("frameRate", float(FRAME_RATE))
        min_frame_rate = profile.get("minFrameRate", 24.0)
        if overloaded:
            profile["frameRate"] = max(min_frame_rate, frame_rate - 6.0)
            profile["scale"] = 1.0
            profile["quality"] = max(min_quality, profile["quality"] - 2.0)
            profile["goodSince"] = 0.0
        elif healthy:
            if not profile["goodSince"]:
                profile["goodSince"] = now
            elif now - profile["goodSince"] >= 4.0:
                profile["frameRate"] = min(float(FRAME_RATE), frame_rate + 6.0)
                profile["scale"] = 1.0
                profile["quality"] = min(max_quality, profile["quality"] + 2.0)
                profile["goodSince"] = now
        else:
            profile["goodSince"] = 0.0
        return

    if overloaded:
        profile["scale"] = max(min_scale, profile["scale"] - 0.08)
        profile["quality"] = max(min_quality, profile["quality"] - 4.0)
        profile["goodSince"] = 0.0
    elif healthy:
        if not profile["goodSince"]:
            profile["goodSince"] = now
        elif now - profile["goodSince"] >= 4.0:
            profile["scale"] = min(1.0, profile["scale"] + 0.08)
            profile["quality"] = min(max_quality, profile["quality"] + 3.0)
            profile["goodSince"] = now
    else:
        profile["goodSince"] = 0.0


def draw_cursor_overlay(image: Image.Image, monitor: dict[str, int], scale: float) -> None:
    from windows_cursor import draw_system_cursor
    draw_system_cursor(image, monitor, scale)


async def reset_usb_input() -> None:
    await asyncio.to_thread(USB_MOUSE.release)
    if USB_ACTIVE_TOUCHES:
        contacts = [make_touch_info(i,p['x'],p['y'],'cancel',p['primary']) for i,p in USB_ACTIVE_TOUCHES.items()]
        USB_ACTIVE_TOUCHES.clear()
        try:
            async with _touch_lock: await asyncio.to_thread(inject_contacts, contacts)
        except (OSError, RuntimeError):
            pass


async def inject_usb_touch(item: dict[str, object], monitor: dict[str, int]) -> None:
    if item.get('type') == 'settings':
        try:
            if USB_ACTIVE_TOUCHES:
                contacts = [make_touch_info(i,p['x'],p['y'],'cancel',p['primary']) for i,p in USB_ACTIVE_TOUCHES.items()]
                async with _touch_lock: await asyncio.to_thread(inject_contacts, contacts)
                USB_ACTIVE_TOUCHES.clear()
            result = await apply_remote_settings(item, USB_MOUSE)
            if USB_DISPLAY_DEVICE_NAME:
                await asyncio.to_thread(refresh_capture_monitor_bounds, monitor, USB_DISPLAY_DEVICE_NAME)
        except (OSError, RuntimeError, ValueError) as error:
            result = {'error': str(error)}
        if USB_BRIDGE: await asyncio.to_thread(USB_BRIDGE.send_control, result)
        return
    if not monitor or "width" not in monitor or "height" not in monitor:
        return
    if item.get('type') in {'rightClick','scroll'} or USB_MOUSE.mode == 'mouse':
        if await asyncio.to_thread(USB_MOUSE.handle, item, monitor): return
    try:
        kind = str(item.get("type", ""))
        touch_id = int(item.get("id", -1))
        nx = float(item.get("x", 0))
        ny = float(item.get("y", 0))
    except (ValueError, TypeError):
        return
    if kind not in {"down", "move", "up", "cancel"} or not math.isfinite(nx + ny):
        return
    if not (1 <= touch_id <= TOUCH_MAX_CONTACTS and 0 <= nx <= 1 and 0 <= ny <= 1):
        return
    if _touch_api is None:
        if kind == 'down' and USB_BRIDGE:
            await asyncio.to_thread(USB_BRIDGE.send_control, {'error': 'Сенсор Windows недоступен. Выберите «Мышь» в верхней панели.'})
        return
    px = monitor["left"] + min(monitor["width"] - 1, round(nx * monitor["width"]))
    py = monitor["top"] + min(monitor["height"] - 1, round(ny * monitor["height"]))
    if kind == "down":
        if touch_id not in USB_ACTIVE_TOUCHES and len(USB_ACTIVE_TOUCHES) >= TOUCH_MAX_CONTACTS:
            return
        USB_ACTIVE_TOUCHES[touch_id] = {"x": px, "y": py, "phase": "down", "primary": int(not USB_ACTIVE_TOUCHES)}
    elif touch_id in USB_ACTIVE_TOUCHES and kind == "move":
        USB_ACTIVE_TOUCHES[touch_id].update({"x": px, "y": py, "phase": "update"})
    elif touch_id in USB_ACTIVE_TOUCHES and kind in {"up", "cancel"}:
        USB_ACTIVE_TOUCHES[touch_id].update({"x": px, "y": py, "phase": "cancel" if kind == "cancel" else "up"})
    else:
        return
    contacts = [
        make_touch_info(pointer_id, point["x"], point["y"], point["phase"], point["primary"])
        for pointer_id, point in USB_ACTIVE_TOUCHES.items()
    ]
    try:
        async with _touch_lock:
            await asyncio.to_thread(inject_contacts, contacts)
    except (OSError, RuntimeError) as error:
        print(f"USB touch injection failed: {error}", flush=True)
        USB_ACTIVE_TOUCHES.clear()
        return
    if kind in {"up", "cancel"}:
        USB_ACTIVE_TOUCHES.pop(touch_id, None)
    for point in USB_ACTIVE_TOUCHES.values():
        point["phase"] = "update"


async def usb_capture_loop(bridge: USBBridge, monitor: dict[str, int]) -> None:
    capture = mss.MSS()
    video_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="USBVideo")
    video_source = NativeVideoSource(draw_cursor_overlay)
    NATIVE_STREAMS[id(video_source)] = video_source
    next_bounds_refresh = 0.0
    display_active = True
    try:
        while True:
            started = asyncio.get_running_loop().time()
            if not bridge.connected:
                await asyncio.sleep(.25)
                continue
            if started >= next_bounds_refresh and USB_DISPLAY_DEVICE_NAME:
                display_active = await asyncio.to_thread(
                    refresh_capture_monitor_bounds, monitor, USB_DISPLAY_DEVICE_NAME,
                )
                next_bounds_refresh = started + 0.5
            if bridge.connected and display_active:
                if getattr(bridge, "video_codec", "jpeg") == "h264":
                    encoded = await asyncio.get_running_loop().run_in_executor(
                        video_worker, video_source.frame, dict(monitor), bridge.video_keyframe_needed,
                    )
                    if encoded:
                        bridge.send_video(*encoded)
                    elapsed = asyncio.get_running_loop().time() - started
                    await asyncio.sleep(max(0, 1 / 60 - elapsed))
                    continue
                try:
                    raw = await asyncio.to_thread(capture.grab, monitor)
                except (OSError, mss.exception.ScreenShotError):
                    display_active = False
                    continue
                image = Image.frombytes("RGB", raw.size, raw.rgb)
                scale = max(0.5, min(1.0, USB_PROFILE["scale"]))
                if scale < 0.999:
                    image = image.resize(
                        (max(1, round(image.width * scale)), max(1, round(image.height * scale))),
                        Image.Resampling.BILINEAR,
                    )
                draw_cursor_overlay(image, monitor, scale)
                from io import BytesIO

                output = BytesIO()
                image.save(output, format="JPEG", quality=round(USB_PROFILE["quality"]), optimize=False)
                bridge.send_frame(output.getvalue())
            elapsed = asyncio.get_running_loop().time() - started
            frame_delay = 1 / max(12.0, min(float(FRAME_RATE), USB_PROFILE.get("frameRate", float(FRAME_RATE))))
            await asyncio.sleep(max(0.01, frame_delay - elapsed) if bridge.connected else 0.25)
    except asyncio.CancelledError:
        raise
    finally:
        capture.close()

        await asyncio.get_running_loop().run_in_executor(video_worker, video_source.close)
        video_worker.shutdown(wait=False)
        NATIVE_STREAMS.pop(id(video_source), None)


async def start_usb(app: web.Application) -> None:
    global USB_BRIDGE, USB_DISPLAY_ID, USB_DISPLAY_MONITOR, USB_DISPLAY_DEVICE_NAME
    if USBBridge is None:
        return
    vendor_root = ROOT / "libimobiledevice-windows" if getattr(sys, "frozen", False) else ROOT.parent / "vendor" / "iproxy"
    iproxy_path = vendor_root / "iproxy.exe"
    if not iproxy_path.is_file():
        print("USB-C bridge disabled: iproxy.exe is missing", flush=True)
        return
    with mss.MSS() as capture:
        metadata = windows_display_metadata()
        virtual = next(
            ((i, capture_monitor_metadata(monitor, metadata))
             for i, monitor in enumerate(capture.monitors[1:], start=1)
             if (capture_monitor_metadata(monitor, metadata) or {}).get("isVirtual")),
            None,
        )
        if virtual is None:
            print("USB-C capture disabled: active virtual display was not found", flush=True)
            return
        USB_DISPLAY_ID, virtual_info = virtual
        USB_DISPLAY_MONITOR = dict(capture.monitors[USB_DISPLAY_ID])
        USB_DISPLAY_DEVICE_NAME = str(virtual_info["deviceName"])
    loop = asyncio.get_running_loop()

    def on_touch(item: dict[str, object]) -> None:
        loop.call_soon_threadsafe(lambda: asyncio.create_task(inject_usb_touch(item, USB_DISPLAY_MONITOR or {})))

    def on_stats(stats: dict[str, object]) -> None:
        if stats.get("requestKeyframe"):
            bridge.request_keyframe()
            return
        try:
            fps = float(stats.get("fps", 0))
            decode_ms = float(stats.get("decodeMs", stats.get("submitMs", 0)))
        except (TypeError, ValueError):
            return
        if math.isfinite(fps) and math.isfinite(decode_ms):
            loop.call_soon_threadsafe(adapt_profile, USB_PROFILE, fps, decode_ms)

    def on_usb_state(message: str) -> None:
        print(message, flush=True)
        if 'соединение закрыто' in message and not loop.is_closed():
            loop.call_soon_threadsafe(lambda: asyncio.create_task(reset_usb_input()))

    bridge = USBBridge(
        iproxy_path=iproxy_path,
        on_touch=on_touch,
        on_stats=on_stats,
        on_state=on_usb_state,
    )
    bridge.start()
    USB_BRIDGE = bridge
    app["monitorlink_usb_capture"] = asyncio.create_task(usb_capture_loop(bridge, USB_DISPLAY_MONITOR))
    app["monitorlink_usb_bridge"] = bridge


async def stop_usb(app: web.Application) -> None:
    global USB_BRIDGE
    capture_task = app.pop("monitorlink_usb_capture", None)
    if capture_task is not None:
        capture_task.cancel()
        await asyncio.gather(capture_task, return_exceptions=True)
    bridge = app.pop("monitorlink_usb_bridge", None)
    if bridge is not None:
        await asyncio.to_thread(bridge.close)
    USB_BRIDGE = None
    await reset_usb_input()


async def stream(request: web.Request) -> web.StreamResponse:
    token = request.match_info["token"]
    if token not in SESSIONS:
        raise web.HTTPUnauthorized()
    try:
        monitor_id = int(request.query.get("display", "1"))
    except ValueError:
        raise web.HTTPBadRequest(text="Invalid display")

    capture = mss.MSS()
    if monitor_id < 1 or monitor_id >= len(capture.monitors):
        capture.close()
        raise web.HTTPBadRequest(text="Display not found")
    monitor = capture.monitors[monitor_id]
    matched = capture_monitor_metadata(monitor, windows_display_metadata())
    device_name = str((matched or {}).get("deviceName", ""))
    if not device_name:
        capture.close()
        raise web.HTTPBadRequest(text="Selected display is no longer active; reconnect to refresh the display list")
    profile = STREAM_PROFILES.setdefault(token, _default_stream_profile(True))
    _set_low_latency_socket(request, sndbuf=256 * 1024)
    response = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "multipart/x-mixed-replace; boundary=frame",
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "X-Content-Type-Options": "nosniff",
        },
    )
    await response.prepare(request)
    try:
        next_bounds_refresh = 0.0
        while True:
            started = asyncio.get_running_loop().time()
            if started >= next_bounds_refresh:
                if not await asyncio.to_thread(refresh_capture_monitor_bounds, monitor, device_name):
                    break
                next_bounds_refresh = started + 0.5
            raw = await asyncio.to_thread(capture.grab, monitor)
            image = Image.frombytes("RGB", raw.size, raw.rgb)
            scale = max(0.5, min(1.0, profile["scale"]))
            if scale < 0.999:
                target = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
                image = image.resize(target, Image.Resampling.BILINEAR)
            draw_cursor_overlay(image, monitor, scale)
            from io import BytesIO

            output = BytesIO()
            image.save(output, format="JPEG", quality=round(profile["quality"]), optimize=False)
            jpeg = output.getvalue()
            await response.write(
                b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                + str(len(jpeg)).encode("ascii")
                + b"\r\n\r\n"
                + jpeg
                + b"\r\n"
            )
            elapsed = asyncio.get_running_loop().time() - started
            frame_delay = 1 / max(12.0, min(float(FRAME_RATE), profile.get("frameRate", float(FRAME_RATE))))
            await asyncio.sleep(max(0, frame_delay - elapsed))
    except (ConnectionResetError, ConnectionError, asyncio.CancelledError, OSError, mss.exception.ScreenShotError):
        pass
    finally:
        capture.close()
    return response


async def native_video(request: web.Request) -> web.WebSocketResponse:
    """Native client H.264, same access units as USB type 4."""
    token = request.match_info["token"]
    if token not in SESSIONS:
        raise web.HTTPUnauthorized()
    try:
        monitor_id = int(request.query.get("display", "1"))
    except ValueError:
        raise web.HTTPBadRequest(text="Invalid display")
    with mss.MSS() as capture:
        if not 1 <= monitor_id < len(capture.monitors):
            raise web.HTTPBadRequest(text="Display not found")
        monitor = dict(capture.monitors[monitor_id])
    matched = capture_monitor_metadata(monitor, windows_display_metadata())
    device_name = str((matched or {}).get("deviceName", ""))
    if not device_name:
        raise web.HTTPBadRequest(text="Display disconnected; reconnect")
    _set_low_latency_socket(request, sndbuf=256 * 1024)
    ws = web.WebSocketResponse(compress=False, heartbeat=15)
    await ws.prepare(request)
    _touch_session(token)
    worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="WiFiVideo")
    source = NativeVideoSource(draw_cursor_overlay)
    NATIVE_STREAMS[id(source)] = source
    keyframe_requested = asyncio.Event()
    keyframe_requested.set()
    profile = STREAM_PROFILES.setdefault(token, _default_stream_profile(True))
    source.encoder.set_bitrate(int(profile.get("videoBitrate", 18_000_000)))

    async def receive_control():
        async for message in ws:
            if message.type == web.WSMsgType.TEXT:
                try:
                    payload = json.loads(message.data)
                    if isinstance(payload, dict) and payload.get("requestKeyframe"):
                        keyframe_requested.set()
                except (ValueError, TypeError):
                    pass

    receiver = asyncio.create_task(receive_control())
    next_refresh = 0.0
    congested_ticks = 0
    clean_ticks = 0
    try:
        while not ws.closed and token in SESSIONS:
            started = time.monotonic()
            if started >= next_refresh:
                if not await asyncio.to_thread(refresh_capture_monitor_bounds, monitor, device_name):
                    break
                next_refresh = started + 0.5
            transport = request.transport
            write_buffered = transport.get_write_buffer_size() if transport is not None else 0
            if write_buffered > 128 * 1024:
                # Never pile H.264 frames into TCP send buffers over Wi-Fi.
                congested_ticks += 1
                clean_ticks = 0
                if congested_ticks >= 12:
                    source.encoder.set_bitrate(int(source.encoder.bitrate * 0.8))
                    congested_ticks = 0
                await asyncio.sleep(0.003)
                continue
            if write_buffered < 16 * 1024:
                clean_ticks += 1
                congested_ticks = 0
                if clean_ticks >= 240 and source.encoder.bitrate < 18_000_000:
                    source.encoder.set_bitrate(int(source.encoder.bitrate * 1.15))
                    clean_ticks = 0
            force_keyframe = keyframe_requested.is_set()
            keyframe_requested.clear()
            encoded = await asyncio.get_running_loop().run_in_executor(
                worker, source.frame, dict(monitor), force_keyframe
            )
            if encoded:
                await ws.send_bytes(encoded[0])
            await asyncio.sleep(max(0, 1 / 60 - (time.monotonic() - started)))
    except (ConnectionError, RuntimeError):
        pass
    finally:
        receiver.cancel()
        await asyncio.gather(receiver, return_exceptions=True)
        await asyncio.get_running_loop().run_in_executor(worker, source.close)
        worker.shutdown(wait=False)
        NATIVE_STREAMS.pop(id(source), None)
        await ws.close()
    return ws


def create_app() -> web.Application:
    app = web.Application(client_max_size=256 * 1024)
    app.router.add_get("/", index)
    for name in ("app.js", "style.css"):
        app.router.add_get(f"/{name}", static_file)
    app.router.add_get("/download/MonitorLink-iPad.swiftpm.zip", native_app_download)
    app.router.add_post("/api/pair", pair)
    app.router.add_get("/api/session/{token}", session_status)
    app.router.add_delete("/api/session/{token}", disconnect)
    app.router.add_get("/api/displays", displays)
    app.router.add_get("/api/control/state", control_state)
    app.router.add_post("/api/control/display", control_display)
    app.router.add_get("/api/control/windows", control_windows)
    app.router.add_post("/api/control/window", control_window)
    app.router.add_get("/api/control/preview", control_preview)
    app.router.add_get("/api/input/{token}", input_channel)
    app.router.add_get("/stream/{token}", stream)
    app.router.add_get("/video/{token}", native_video)
    app.on_shutdown.append(close_display_on_shutdown)
    app.on_cleanup.append(stop_usb)
    app.on_cleanup.append(lambda _app: asyncio.sleep(0, result=_disable_high_res_timer()))
    if install_webrtc_routes is not None:
        install_webrtc_routes(
            app,
            lambda token: token in SESSIONS,
            profile_for_token=lambda token: STREAM_PROFILES.get(token),
        )
    return app


async def run_panel_host(panel_pid: int) -> None:
    panel = open_process(panel_pid)
    runner = web.AppRunner(create_app(), access_log=None, shutdown_timeout=2)
    try:
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", 8765).start()
        while not process_exited(panel):
            await asyncio.sleep(0.25)
    finally:
        try:
            await runner.cleanup()
        finally:
            close_handle(panel)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--panel-pid", type=int)
    args = parser.parse_args()
    _enable_high_res_timer()
    initialize_touch_injection()
    _, address = lan_address()
    print(f"Open on iPad: http://{address}:8765", flush=True)
    print(f"Pairing code: {PAIR_CODE}", flush=True)
    print(f"Touch input: {'ready' if _touch_api else _touch_error}", flush=True)
    if args.panel_pid is None:
        web.run_app(create_app(), host="0.0.0.0", port=8765, access_log=None, shutdown_timeout=2, print=None)
    else:
        asyncio.run(run_panel_host(args.panel_pid))


