from __future__ import annotations

import ctypes
from pathlib import Path
import time
from ctypes import wintypes

from vdd_session import VirtualDevice

VDD_NAME = "virtual display driver"
QDC_ALL_PATHS = 0x1
QDC_ONLY_ACTIVE_PATHS = 0x2
PATH_ACTIVE = 0x1
MODE_INDEX_INVALID = 0xFFFFFFFF
APPLY_CONFIG = 0x20 | 0x80 | 0x400  # supplied config, apply, allow adjustments
_ipad_device = VirtualDevice()


class Luid(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class Rational(ctypes.Structure):
    _fields_ = [("Numerator", wintypes.UINT), ("Denominator", wintypes.UINT)]


class Size(ctypes.Structure):
    _fields_ = [("cx", wintypes.UINT), ("cy", wintypes.UINT)]


class Point(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class SourceMode(ctypes.Structure):
    _fields_ = [
        ("width", wintypes.UINT),
        ("height", wintypes.UINT),
        ("pixelFormat", wintypes.UINT),
        ("position", Point),
    ]


class SignalInfo(ctypes.Structure):
    _fields_ = [
        ("pixelRate", ctypes.c_ulonglong),
        ("hSyncFreq", Rational),
        ("vSyncFreq", Rational),
        ("activeSize", Size),
        ("totalSize", Size),
        ("videoStandard", wintypes.UINT),
        ("scanLineOrdering", wintypes.UINT),
    ]


class TargetMode(ctypes.Structure):
    _fields_ = [("videoSignalInfo", SignalInfo)]


class DesktopImageInfo(ctypes.Structure):
    _fields_ = [
        ("PathSourceSize", Size),
        ("DesktopImageRegion", wintypes.RECT),
        ("DesktopImageClip", wintypes.RECT),
    ]


class ModeUnion(ctypes.Union):
    _fields_ = [
        ("targetMode", TargetMode),
        ("sourceMode", SourceMode),
        ("desktopImageInfo", DesktopImageInfo),
    ]


class ModeInfo(ctypes.Structure):
    _fields_ = [
        ("infoType", wintypes.UINT),
        ("id", wintypes.UINT),
        ("adapterId", Luid),
        ("mode", ModeUnion),
    ]


class PathSourceInfo(ctypes.Structure):
    _fields_ = [
        ("adapterId", Luid),
        ("id", wintypes.UINT),
        ("modeInfoIdx", wintypes.UINT),
        ("statusFlags", wintypes.UINT),
    ]


class PathTargetInfo(ctypes.Structure):
    _fields_ = [
        ("adapterId", Luid),
        ("id", wintypes.UINT),
        ("modeInfoIdx", wintypes.UINT),
        ("outputTechnology", wintypes.UINT),
        ("rotation", wintypes.UINT),
        ("scaling", wintypes.UINT),
        ("refreshRate", Rational),
        ("scanLineOrdering", wintypes.UINT),
        ("targetAvailable", wintypes.BOOL),
        ("statusFlags", wintypes.UINT),
    ]


class PathInfo(ctypes.Structure):
    _fields_ = [
        ("sourceInfo", PathSourceInfo),
        ("targetInfo", PathTargetInfo),
        ("flags", wintypes.UINT),
    ]


class DeviceInfoHeader(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.UINT),
        ("size", wintypes.UINT),
        ("adapterId", Luid),
        ("id", wintypes.UINT),
    ]


class SourceDeviceName(ctypes.Structure):
    _fields_ = [
        ("header", DeviceInfoHeader),
        ("viewGdiDeviceName", wintypes.WCHAR * 32),
    ]


class TargetDeviceName(ctypes.Structure):
    _fields_ = [
        ("header", DeviceInfoHeader),
        ("flags", wintypes.UINT),
        ("outputTechnology", wintypes.UINT),
        ("edidManufactureId", wintypes.USHORT),
        ("edidProductCodeId", wintypes.USHORT),
        ("connectorInstance", wintypes.UINT),
        ("monitorFriendlyDeviceName", wintypes.WCHAR * 64),
        ("monitorDevicePath", wintypes.WCHAR * 128),
    ]


class AdapterDeviceName(ctypes.Structure):
    _fields_ = [("header", DeviceInfoHeader), ("adapterDevicePath", wintypes.WCHAR * 128)]


class MonitorInfoEx(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


class WindowPlacement(ctypes.Structure):
    _fields_ = [
        ("length", wintypes.UINT), ("flags", wintypes.UINT), ("showCmd", wintypes.UINT),
        ("ptMinPosition", wintypes.POINT), ("ptMaxPosition", wintypes.POINT),
        ("rcNormalPosition", wintypes.RECT),
    ]


class DisplayDevice(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("DeviceName", wintypes.WCHAR * 32),
        ("DeviceString", wintypes.WCHAR * 128),
        ("StateFlags", wintypes.DWORD),
        ("DeviceID", wintypes.WCHAR * 128),
        ("DeviceKey", wintypes.WCHAR * 128),
    ]


def _is_virtual(name: str, device_id: str) -> bool:
    name = name.casefold()
    device_id = device_id.casefold()
    return (
        name == VDD_NAME or "vdd by mtt" in name or "mtt1337" in device_id
        or device_id.startswith("root\\mttvdd") or _ipad_device.owns_adapter(device_id)
    )


def _device_info_reader(user32):
    get_info = user32.DisplayConfigGetDeviceInfo
    get_info.argtypes = (ctypes.POINTER(DeviceInfoHeader),)
    get_info.restype = wintypes.LONG
    return get_info


def _read_target(get_info, path: PathInfo) -> TargetDeviceName:
    target = TargetDeviceName()
    target.header = DeviceInfoHeader(2, ctypes.sizeof(target), path.targetInfo.adapterId, path.targetInfo.id)
    get_info(ctypes.byref(target.header))
    return target


def _path_details(user32, paths):
    get_info = _device_info_reader(user32)
    ipad_adapters: dict[tuple[int, int], bool] = {}
    for path in paths:
        luid = path.targetInfo.adapterId
        key = (luid.LowPart, luid.HighPart)
        if key not in ipad_adapters:
            adapter = AdapterDeviceName()
            adapter.header = DeviceInfoHeader(4, ctypes.sizeof(adapter), luid, 0)
            ipad_adapters[key] = (
                get_info(ctypes.byref(adapter.header)) == 0 and _ipad_device.owns_adapter(adapter.adapterDevicePath)
            )
        target = _read_target(get_info, path)
        name = target.monitorFriendlyDeviceName.strip()
        owned = ipad_adapters[key]
        yield path, name, owned or _is_virtual(name, target.monitorDevicePath), owned


def enumerate_displays() -> list[dict[str, object]]:
    if ctypes.sizeof(ctypes.c_void_p) != 8 or not hasattr(ctypes, "WinDLL"):
        raise RuntimeError("Панель управления мониторами работает только в Windows 64-bit")
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    enum_devices = user32.EnumDisplayDevicesW
    enum_devices.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(DisplayDevice), wintypes.DWORD)
    enum_devices.restype = wintypes.BOOL
    adapters: dict[str, dict[str, object]] = {}
    for index in range(32):
        device = DisplayDevice()
        device.cb = ctypes.sizeof(device)
        if not enum_devices(None, index, ctypes.byref(device), 0):
            break
        adapters[device.DeviceName.casefold()] = {
            "name": device.DeviceString,
            "isVirtual": _is_virtual(device.DeviceString, device.DeviceID),
        }
    # EnumDisplayDevices(None, ...) reports graphics adapters, not the actual
    # monitor attached to each output. Resolve active GDI sources to targets
    # through DisplayConfig so physical monitor names and VDD are identified.
    targets_by_source: dict[str, dict[str, object]] = {}
    try:
        config_user32, paths, path_count, _modes, _mode_count = _display_config_arrays()
        get_config_info = _device_info_reader(config_user32)
        for path, friendly_name, is_virtual, _ in _path_details(config_user32, paths[:path_count]):
            source = SourceDeviceName()
            source.header = DeviceInfoHeader(1, ctypes.sizeof(source), path.sourceInfo.adapterId, path.sourceInfo.id)
            if get_config_info(ctypes.byref(source.header)) != 0:
                continue
            key = source.viewGdiDeviceName.casefold()
            is_virtual |= bool(adapters.get(key, {}).get("isVirtual"))
            # A mirrored physical path and iPad path can share a GDI source.
            if is_virtual and key in targets_by_source:
                continue
            targets_by_source[key] = {
                "name": friendly_name or source.viewGdiDeviceName,
                "isVirtual": is_virtual,
            }
    except (OSError, RuntimeError, ValueError):
        # Keep adapter-based information as a fallback on systems where
        # DisplayConfig does not expose monitor target metadata.
        targets_by_source = {}
    get_info = user32.GetMonitorInfoW
    get_info.argtypes = (wintypes.HANDLE, ctypes.POINTER(MonitorInfoEx))
    get_info.restype = wintypes.BOOL
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HANDLE, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)
    results: list[dict[str, object]] = []

    @callback_type
    def collect(handle: wintypes.HANDLE, _dc: wintypes.HDC, _rect: ctypes.POINTER(wintypes.RECT), _data: wintypes.LPARAM) -> bool:
        info = MonitorInfoEx()
        info.cbSize = ctypes.sizeof(info)
        if not get_info(handle, ctypes.byref(info)):
            return True
        adapter = targets_by_source.get(info.szDevice.casefold()) or adapters.get(info.szDevice.casefold(), {})
        rect = info.rcMonitor
        results.append({
            "deviceName": info.szDevice,
            "name": adapter.get("name", info.szDevice),
            "isVirtual": bool(adapter.get("isVirtual", False)),
            "primary": bool(info.dwFlags & 1),
            "left": rect.left,
            "top": rect.top,
            "width": rect.right - rect.left,
            "height": rect.bottom - rect.top,
        })
        return True

    enum_monitors = user32.EnumDisplayMonitors
    enum_monitors.argtypes = (wintypes.HDC, ctypes.POINTER(wintypes.RECT), callback_type, wintypes.LPARAM)
    enum_monitors.restype = wintypes.BOOL
    if not enum_monitors(None, None, collect, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    return results


def _display_config_arrays(flags: int = QDC_ONLY_ACTIVE_PATHS):
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    get_sizes = user32.GetDisplayConfigBufferSizes
    get_sizes.argtypes = (wintypes.UINT, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT))
    get_sizes.restype = wintypes.LONG
    query = user32.QueryDisplayConfig
    query.argtypes = (
        wintypes.UINT,
        ctypes.POINTER(wintypes.UINT),
        ctypes.POINTER(PathInfo),
        ctypes.POINTER(wintypes.UINT),
        ctypes.POINTER(ModeInfo),
        ctypes.c_void_p,
    )
    query.restype = wintypes.LONG
    for _ in range(5):
        path_count, mode_count = wintypes.UINT(), wintypes.UINT()
        result = get_sizes(flags, ctypes.byref(path_count), ctypes.byref(mode_count))
        if result:
            raise ctypes.WinError(result)
        paths = (PathInfo * path_count.value)()
        modes = (ModeInfo * mode_count.value)()
        result = query(flags, ctypes.byref(path_count), paths, ctypes.byref(mode_count), modes, None)
        if result != 122:  # ERROR_INSUFFICIENT_BUFFER when the topology changes mid-query
            break
    if result:
        raise ctypes.WinError(result)
    return user32, paths, path_count.value, modes, mode_count.value


def _apply_display_config(user32, paths, modes, flags: int) -> None:
    path_array = (PathInfo * len(paths))(*paths)
    used_modes = {}
    for path in path_array:
        for endpoint in (path.sourceInfo, path.targetInfo):
            index = endpoint.modeInfoIdx
            if index != MODE_INDEX_INVALID:
                endpoint.modeInfoIdx = used_modes.setdefault(index, len(used_modes))
    mode_array = (ModeInfo * len(used_modes))(*(modes[index] for index in used_modes)) if used_modes else None
    set_config = user32.SetDisplayConfig
    set_config.argtypes = (
        wintypes.UINT, ctypes.POINTER(PathInfo), wintypes.UINT,
        ctypes.POINTER(ModeInfo), wintypes.UINT,
    )
    set_config.restype = wintypes.LONG
    result = set_config(len(path_array), path_array if paths else None, len(used_modes), mode_array, flags)
    if result:
        raise ctypes.WinError(result)


def list_windows(*, include_hidden_app_windows: bool = False) -> list[dict[str, object]]:
    """List app windows and the connected monitor with the greatest overlap."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    enum_windows = user32.EnumWindows
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    get_rect = user32.GetWindowRect
    get_rect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
    get_rect.restype = wintypes.BOOL
    get_text_length = user32.GetWindowTextLengthW
    get_text = user32.GetWindowTextW
    get_pid = user32.GetWindowThreadProcessId
    is_visible = user32.IsWindowVisible
    is_iconic = user32.IsIconic
    get_style = user32.GetWindowLongW
    get_style.argtypes = (wintypes.HWND, ctypes.c_int)
    get_style.restype = wintypes.LONG
    get_window = user32.GetWindow
    get_window.argtypes = (wintypes.HWND, wintypes.UINT)
    get_window.restype = wintypes.HWND
    get_class_name = user32.GetClassNameW
    get_class_name.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    get_class_name.restype = ctypes.c_int
    get_attribute = ctypes.WinDLL("dwmapi").DwmGetWindowAttribute
    get_attribute.argtypes = (wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)
    get_attribute.restype = wintypes.LONG
    monitor_from_window = user32.MonitorFromWindow
    monitor_from_window.argtypes = (wintypes.HWND, wintypes.DWORD)
    monitor_from_window.restype = wintypes.HANDLE
    get_monitor = user32.GetMonitorInfoW
    get_monitor.argtypes = (wintypes.HANDLE, ctypes.POINTER(MonitorInfoEx))
    get_monitor.restype = wintypes.BOOL
    get_placement = user32.GetWindowPlacement
    get_placement.argtypes = (wintypes.HWND, ctypes.POINTER(WindowPlacement))
    get_placement.restype = wintypes.BOOL
    get_text_length.argtypes = (wintypes.HWND,)
    get_text_length.restype = ctypes.c_int
    get_text.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    get_text.restype = ctypes.c_int
    get_pid.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    get_pid.restype = wintypes.DWORD
    is_visible.argtypes = (wintypes.HWND,)
    is_visible.restype = wintypes.BOOL
    is_iconic.argtypes = (wintypes.HWND,)
    is_iconic.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD,
                                                    wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    displays = {item["deviceName"]: item for item in enumerate_displays()}
    result: list[dict[str, object]] = []

    @callback_type
    def collect(hwnd: wintypes.HWND, _data: wintypes.LPARAM) -> bool:
        ex_style = int(get_style(hwnd, -20)) & 0xFFFFFFFF
        is_app_window = bool(ex_style & 0x40000)  # WS_EX_APPWINDOW
        if not is_visible(hwnd) and not (include_hidden_app_windows and is_app_window):
            # WS_EX_APPWINDOW also identifies taskbar windows temporarily hidden to the tray.
            return True
        if not include_hidden_app_windows and not is_app_window:
            if (ex_style & 0x80) or (ex_style & 0x08000000):  # WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
                return True
            if get_window(hwnd, 4):  # GW_OWNER — skip owned popups/dialogs without WS_EX_APPWINDOW
                return True
        class_buffer = ctypes.create_unicode_buffer(128)
        get_class_name(hwnd, class_buffer, len(class_buffer))
        class_name = class_buffer.value.casefold()
        if class_name in {"progman", "workerw", "shell_traywnd", "shell_secondarytraywnd"}:
            return True
        length = get_text_length(hwnd)
        if length <= 0:
            return True
        title_buffer = ctypes.create_unicode_buffer(min(length + 1, 2048))
        get_text(hwnd, title_buffer, len(title_buffer))
        title = title_buffer.value.strip()
        if not title or title.casefold() == "program manager":
            return True
        cloaked = wintypes.DWORD()
        if get_attribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0 and cloaked.value:
            return True  # DWMWA_CLOAKED, including windows on another virtual desktop.
        rect = wintypes.RECT()
        if not get_rect(hwnd, ctypes.byref(rect)):
            return True
        minimized = bool(is_iconic(hwnd))
        if minimized:
            placement = WindowPlacement()
            placement.length = ctypes.sizeof(placement)
            if get_placement(hwnd, ctypes.byref(placement)):
                normal = placement.rcNormalPosition
                if normal.right > normal.left and normal.bottom > normal.top:
                    rect = normal
        else:
            frame_rect = wintypes.RECT()
            if (
                get_attribute(hwnd, 9, ctypes.byref(frame_rect), ctypes.sizeof(frame_rect)) == 0
                and frame_rect.right > frame_rect.left
                and frame_rect.bottom > frame_rect.top
            ):
                rect = frame_rect
        monitor = monitor_from_window(hwnd, 0)  # MONITOR_DEFAULTTONULL
        info = MonitorInfoEx()
        info.cbSize = ctypes.sizeof(info)
        display = displays.get(info.szDevice) if monitor and get_monitor(monitor, ctypes.byref(info)) else None
        pid = wintypes.DWORD()
        get_pid(hwnd, ctypes.byref(pid))
        process_name = ""
        exe_path = ""
        process = kernel32.OpenProcess(0x1000, False, pid.value)
        if process:
            try:
                path_buffer = ctypes.create_unicode_buffer(32768)
                path_length = wintypes.DWORD(len(path_buffer))
                if kernel32.QueryFullProcessImageNameW(process, 0, path_buffer, ctypes.byref(path_length)):
                    exe_path = path_buffer.value
                    process_name = Path(exe_path).name
            finally:
                kernel32.CloseHandle(process)
        if not include_hidden_app_windows and process_name.casefold() == "windowsterminal.exe" and title.casefold() == "monitor":
            return True
        if not include_hidden_app_windows and process_name.casefold() == "nvidia overlay.exe":
            return True
        handle_value = ctypes.cast(hwnd, ctypes.c_void_p).value or 0
        result.append({
            "handle": int(handle_value), "title": title, "process": process_name, "exePath": exe_path,
            "deviceName": str(display["deviceName"]) if display else "",
            "displayName": str(display["name"]) if display else "Окно вне экранов",
            "isVirtual": bool(display and display.get("isVirtual")),
            "minimized": minimized,
            "left": int(rect.left), "top": int(rect.top),
            "width": int(rect.right - rect.left), "height": int(rect.bottom - rect.top),
        })
        return True

    enum_windows.argtypes = (callback_type, wintypes.LPARAM)
    enum_windows.restype = wintypes.BOOL
    if not enum_windows(collect, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    return sorted(result, key=lambda item: (not bool(item["isVirtual"]), str(item["title"]).casefold()))


def move_window_to_display(handle: int, device_name: str, *, preserve_state: bool = False) -> str:
    """Move an app window to the center of an active display."""
    if not user32_is_window(handle):
        raise ValueError("Окно уже закрыто")
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    hwnd = wintypes.HWND(handle)
    get_placement = user32.GetWindowPlacement
    placement = WindowPlacement()
    placement.length = ctypes.sizeof(placement)
    get_placement.argtypes = (wintypes.HWND, ctypes.POINTER(WindowPlacement))
    get_placement.restype = wintypes.BOOL
    user32.ShowWindowAsync.argtypes = (wintypes.HWND, ctypes.c_int)
    user32.ShowWindowAsync.restype = wintypes.BOOL
    user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
    user32.GetWindowRect.restype = wintypes.BOOL
    has_placement = bool(get_placement(hwnd, ctypes.byref(placement)))
    was_maximized = has_placement and placement.showCmd == 3
    was_minimized = has_placement and placement.showCmd == 2
    normal_rect = placement.rcNormalPosition if has_placement else wintypes.RECT()
    monitors = user32.EnumDisplayMonitors
    get_info = user32.GetMonitorInfoW
    get_info.argtypes = (wintypes.HANDLE, ctypes.POINTER(MonitorInfoEx))
    get_info.restype = wintypes.BOOL
    target_info: MonitorInfoEx | None = None
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HANDLE, wintypes.HDC,
                                       ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)

    @callback_type
    def find_target(monitor: wintypes.HANDLE, _dc: wintypes.HDC,
                    _rect: ctypes.POINTER(wintypes.RECT), _data: wintypes.LPARAM) -> bool:
        nonlocal target_info
        info = MonitorInfoEx()
        info.cbSize = ctypes.sizeof(info)
        if get_info(monitor, ctypes.byref(info)) and info.szDevice.casefold() == device_name.casefold():
            target_info = info
            return False
        return True

    monitors.argtypes = (wintypes.HDC, ctypes.POINTER(wintypes.RECT), callback_type, wintypes.LPARAM)
    monitors.restype = wintypes.BOOL
    monitors(None, None, find_target, 0)
    if target_info is None:
        raise ValueError("Не удалось получить рабочую область выбранного экрана")
    user32.IsWindowVisible.argtypes = (wintypes.HWND,)
    user32.IsWindowVisible.restype = wintypes.BOOL
    hidden = not user32.IsWindowVisible(hwnd)
    use_placement = preserve_state and (hidden or (has_placement and placement.showCmd in (2, 3)))
    if use_placement:
        if not has_placement:
            raise ValueError("Не удалось получить положение окна")
        rect = normal_rect
    else:
        if not preserve_state and (was_minimized or was_maximized):
            user32.ShowWindowAsync(hwnd, 9)  # SW_RESTORE
            time.sleep(0.06)
        if (was_minimized or was_maximized) and normal_rect.right > normal_rect.left and normal_rect.bottom > normal_rect.top:
            rect = normal_rect
        else:
            rect = wintypes.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                raise ctypes.WinError(ctypes.get_last_error())
    width, height = max(320, rect.right - rect.left), max(240, rect.bottom - rect.top)
    area = target_info.rcWork
    area_width, area_height = area.right - area.left, area.bottom - area.top
    width = min(width, max(320, area_width - 48))
    height = min(height, max(240, area_height - 48))
    x = area.left + max(0, (area_width - width) // 2)
    y = area.top + max(0, (area_height - height) // 2)
    if use_placement:
        if hidden:
            placement.showCmd = 0  # SW_HIDE
        elif placement.showCmd == 2:
            placement.showCmd = 7  # SW_SHOWMINNOACTIVE
        get_style = user32.GetWindowLongW
        get_style.argtypes = (wintypes.HWND, ctypes.c_int)
        get_style.restype = wintypes.LONG
        if not get_style(hwnd, -20) & 0x80:  # WS_EX_TOOLWINDOW uses screen coordinates.
            x -= area.left - target_info.rcMonitor.left
            y -= area.top - target_info.rcMonitor.top
        placement.rcNormalPosition = wintypes.RECT(x, y, x + width, y + height)
        placement.flags |= 0x4  # WPF_ASYNCWINDOWPLACEMENT
        set_placement = user32.SetWindowPlacement
        set_placement.argtypes = (wintypes.HWND, ctypes.POINTER(WindowPlacement))
        set_placement.restype = wintypes.BOOL
        if not set_placement(hwnd, ctypes.byref(placement)):
            raise ctypes.WinError(ctypes.get_last_error())
        return f"Окно перемещено на {device_name}"

    set_pos = user32.SetWindowPos
    set_pos.argtypes = (wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                        ctypes.c_int, ctypes.c_int, wintypes.UINT)
    set_pos.restype = wintypes.BOOL
    flags = 0x0004 | 0x0010 | 0x4000  # NOZORDER | NOACTIVATE | ASYNCWINDOWPOS
    if not set_pos(hwnd, None, x, y, width, height, flags):
        raise ctypes.WinError(ctypes.get_last_error())
    if was_maximized:
        user32.ShowWindowAsync(hwnd, 3)  # Restore its maximized state on destination.
    return f"Окно перемещено на {device_name}"


def user32_is_window(handle: int) -> bool:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsWindow.argtypes = (wintypes.HWND,)
    user32.IsWindow.restype = wintypes.BOOL
    return bool(user32.IsWindow(wintypes.HWND(handle)))


def move_windows_to_primary(*, include_secondary: bool = False) -> tuple[int, int]:
    """Return the number of submitted moves and failures for app windows."""
    displays = enumerate_displays()
    physical = [item for item in displays if not item["isVirtual"]]
    primary = next((item for item in physical if item["primary"]), physical[0] if physical else None)
    if primary is None:
        raise RuntimeError("Не удалось определить основной монитор")
    moved = 0
    failed = 0
    for item in list_windows(include_hidden_app_windows=True):
        if item["deviceName"] == primary["deviceName"]:
            continue
        if not include_secondary and item["deviceName"] and not item["isVirtual"]:
            continue
        try:
            move_window_to_display(int(item["handle"]), str(primary["deviceName"]), preserve_state=True)
        except (OSError, ValueError):
            failed += 1
        else:
            moved += 1
    return moved, failed


def set_virtual_position(side: str) -> str:
    if side not in {"left", "right"}:
        raise ValueError("Положение должно быть left или right")
    user32, paths, path_count, modes, mode_count = _display_config_arrays()
    get_info = _device_info_reader(user32)
    monitors = enumerate_displays()
    primary_monitor = next((item for item in monitors if item.get("primary")), None)
    virtual_monitor = next((item for item in monitors if item.get("isVirtual")), None)
    if primary_monitor is None:
        raise RuntimeError("Не удалось определить основной экран Windows.")
    if virtual_monitor is None:
        raise RuntimeError("Виртуальный экран VDD не активен. Сначала нажмите «Добавить экран».")
    primary_name = str(primary_monitor["deviceName"]).casefold()
    virtual = None
    primary = None
    for path, _, is_vdd, _ in _path_details(user32, paths[:path_count]):
        mode_index = path.sourceInfo.modeInfoIdx
        if mode_index == 0xFFFFFFFF or mode_index >= mode_count or modes[mode_index].infoType != 1:
            continue
        source = modes[mode_index].mode.sourceMode
        if is_vdd:
            if virtual is None:
                virtual = (mode_index, source)
        else:
            source_name = SourceDeviceName()
            source_name.header = DeviceInfoHeader(1, ctypes.sizeof(SourceDeviceName), path.sourceInfo.adapterId, path.sourceInfo.id)
            if get_info(ctypes.byref(source_name.header)) == 0 and source_name.viewGdiDeviceName.casefold() == primary_name:
                primary = source
    if virtual is None:
        raise RuntimeError("Виртуальный экран VDD не активен. Сначала нажмите «Добавить экран».")
    if primary is None:
        raise RuntimeError("Не удалось сопоставить основной экран с активной конфигурацией Windows.")
    virtual_index, virtual_mode = virtual
    adjusted = virtual_mode
    # SetDisplayConfig source positions are desktop coordinates after Windows
    # scaling; use EnumDisplayMonitors bounds rather than native mode pixels.
    virtual_width = int(virtual_monitor["width"])
    virtual_height = int(virtual_monitor["height"])
    primary_left = int(primary_monitor["left"])
    primary_top = int(primary_monitor["top"])
    primary_width = int(primary_monitor["width"])
    primary_height = int(primary_monitor["height"])
    adjusted.position.x = primary_left - virtual_width if side == "left" else primary_left + primary_width
    adjusted.position.y = primary_top + (primary_height - virtual_height) // 2
    modes[virtual_index].mode.sourceMode = adjusted

    _apply_display_config(user32, paths[:path_count], modes[:mode_count], APPLY_CONFIG | 0x200)
    return "Слева от основного экрана" if side == "left" else "Справа от основного экрана"


def set_display_order(device_names: list[str]) -> str:
    """Lay out all active displays in the requested left-to-right order."""
    if not device_names or len(set(device_names)) != len(device_names):
        raise ValueError("Укажите каждый активный экран ровно один раз")
    monitors = enumerate_displays()
    by_name = {str(item["deviceName"]): item for item in monitors}
    if set(device_names) != set(by_name):
        raise ValueError("Список экранов устарел. Обновите состояние и повторите.")

    user32, paths, path_count, modes, mode_count = _display_config_arrays()
    get_info = user32.DisplayConfigGetDeviceInfo
    get_info.argtypes = (ctypes.POINTER(DeviceInfoHeader),)
    get_info.restype = wintypes.LONG
    source_modes: dict[str, int] = {}
    for index in range(path_count):
        path = paths[index]
        mode_index = path.sourceInfo.modeInfoIdx
        if mode_index == 0xFFFFFFFF or mode_index >= mode_count or modes[mode_index].infoType != 1:
            continue
        source = SourceDeviceName()
        source.header = DeviceInfoHeader(1, ctypes.sizeof(SourceDeviceName), path.sourceInfo.adapterId, path.sourceInfo.id)
        if get_info(ctypes.byref(source.header)) == 0:
            source_modes[source.viewGdiDeviceName] = mode_index
    if set(source_modes) != set(by_name):
        raise RuntimeError("Не удалось сопоставить активные экраны с конфигурацией Windows")

    # Keep the primary display anchored at (0, 0); monitors before it use
    # negative X coordinates. Center shorter panels vertically.
    primary_index = next((i for i, name in enumerate(device_names) if by_name[name]["primary"]), None)
    if primary_index is None:
        raise RuntimeError("Не удалось определить основной экран Windows")
    widths = [int(by_name[name]["width"]) for name in device_names]
    heights = [int(by_name[name]["height"]) for name in device_names]
    offsets = [0]
    for width in widths[:-1]:
        offsets.append(offsets[-1] + width)
    primary_origin = offsets[primary_index]
    for index, name in enumerate(device_names):
        mode_index = source_modes[name]
        source_mode = modes[mode_index].mode.sourceMode
        source_mode.position.x = offsets[index] - primary_origin
        source_mode.position.y = (heights[primary_index] - heights[index]) // 2
        modes[mode_index].mode.sourceMode = source_mode

    _apply_display_config(user32, paths[:path_count], modes[:mode_count], APPLY_CONFIG | 0x200)
    return "Порядок экранов применён"


def _source_key(path: PathInfo) -> tuple[int, int, int]:
    source = path.sourceInfo
    return source.adapterId.LowPart, source.adapterId.HighPart, source.id


def set_virtual_resolution(resolution: tuple[int, int]) -> bool:
    user32, paths, path_count, modes, mode_count = _display_config_arrays()
    active = paths[:path_count]
    ipad = next((path for path, _, _, owned in _path_details(user32, active) if owned), None)
    if ipad is None:
        return False
    if any(path is not ipad and _source_key(path) == _source_key(ipad) for path in active):
        raise RuntimeError("Экран iPad должен работать в режиме расширения рабочего стола.")
    index = ipad.sourceInfo.modeInfoIdx
    if index >= mode_count or modes[index].infoType != 1:
        raise RuntimeError("Windows ещё не выбрала видеорежим экрана iPad.")
    source = modes[index].mode.sourceMode
    source.width, source.height = resolution
    ipad.targetInfo.modeInfoIdx = MODE_INDEX_INVALID
    _apply_display_config(user32, active, modes[:mode_count], APPLY_CONFIG)
    return True


def _with_default_modes(path: PathInfo) -> PathInfo:
    result = PathInfo.from_buffer_copy(path)
    result.flags |= PATH_ACTIVE
    result.sourceInfo.modeInfoIdx = MODE_INDEX_INVALID
    result.targetInfo.modeInfoIdx = MODE_INDEX_INVALID
    return result


def _extend_to_ipad() -> bool:
    user32, paths, path_count, modes, mode_count = _display_config_arrays(QDC_ALL_PATHS)
    details = list(_path_details(user32, paths[:path_count]))
    physical = [path for path, _, virtual, _ in details if not virtual and path.flags & PATH_ACTIVE]
    active_ipad = [path for path, _, _, owned in details if owned and path.flags & PATH_ACTIVE]
    active_vdd_count = sum(1 for path, _, virtual, _ in details if virtual and path.flags & PATH_ACTIVE)
    sources = {_source_key(path) for path in physical}
    physical_primary = any(
        path.sourceInfo.modeInfoIdx < mode_count
        and modes[path.sourceInfo.modeInfoIdx].mode.sourceMode.position.x == 0
        and modes[path.sourceInfo.modeInfoIdx].mode.sourceMode.position.y == 0
        for path in physical
    )
    if (physical_primary and active_vdd_count == len(active_ipad) == 1
            and _source_key(active_ipad[0]) not in sources):
        return True

    if not physical:
        # Recover a connected physical target if Windows had enabled only the virtual screen.
        fallback = next((path for path, _, virtual, _ in details if not virtual and path.targetInfo.targetAvailable), None)
        if fallback is None:
            raise RuntimeError("Windows не видит подключённый физический монитор.")
        physical = [_with_default_modes(fallback)]
        sources.add(_source_key(fallback))

    ipad = next((path for path, _, _, owned in details if owned
                 and path.targetInfo.targetAvailable and _source_key(path) not in sources), None)
    if ipad is None:
        if any(virtual and path.targetInfo.targetAvailable for path, _, virtual, _ in details):
            # In clone mode Windows can report the VDD target on the GPU's
            # adapter and omit the VDD adapter's separate desktop source.
            _apply_display_config(user32, [], [], 0x80 | 0x4)  # APPLY | TOPOLOGY_EXTEND
        return False

    if not physical_primary:
        primary_index = physical[0].sourceInfo.modeInfoIdx
        if primary_index < mode_count:
            origin = modes[primary_index].mode.sourceMode.position
            x, y = origin.x, origin.y
            for index in {path.sourceInfo.modeInfoIdx for path in physical}:
                if index < mode_count:
                    position = modes[index].mode.sourceMode.position
                    position.x -= x
                    position.y -= y

    _apply_display_config(user32, physical + [_with_default_modes(ipad)], modes[:mode_count], APPLY_CONFIG)
    return False


def set_virtual_count(count: int) -> str:
    if count not in (0, 1):
        raise ValueError("Поддерживается один виртуальный экран для iPad")
    if count == 0:
        if _ipad_device.instance_id is None:
            return "Виртуальный экран закрыт"
        try:
            _detach_ipad_from_desktop()
        finally:
            _ipad_device.close()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            user32, paths, path_count, _, _ = _display_config_arrays(QDC_ALL_PATHS)
            if not any(virtual and path.targetInfo.targetAvailable
                       for path, _, virtual, _ in _path_details(user32, paths[:path_count])):
                return "Виртуальный экран закрыт"
            time.sleep(0.25)
        raise RuntimeError("Windows ещё видит виртуальный экран iPad.")

    if _ipad_device.instance_id is None:
        user32, paths, path_count, _, _ = _display_config_arrays(QDC_ALL_PATHS)
        if any(virtual and path.targetInfo.targetAvailable
               for path, _, virtual, _ in _path_details(user32, paths[:path_count])):
            raise RuntimeError("Обнаружены старые экраны VDD. Запустите install-vdd-driver.bat, затем снова добавьте экран.")

    _ipad_device.start()
    deadline = time.monotonic() + 18
    last_error = None
    try:
        while time.monotonic() < deadline:
            _ipad_device.check_running()
            try:
                if _ipad_device.ready() and _extend_to_ipad():
                    return "Виртуальный экран iPad добавлен"
            except OSError as error:
                last_error = error
            time.sleep(0.25)
        raise RuntimeError(
            "Windows не включила экран iPad. Проверьте установку через install-vdd-driver.bat."
        ) from last_error
    except (RuntimeError, OSError):
        _ipad_device.close()
        raise


def _detach_ipad_from_desktop() -> None:
    user32, paths, path_count, modes, mode_count = _display_config_arrays()
    physical = [path for path, _, virtual, _ in _path_details(user32, paths[:path_count]) if not virtual]
    if physical and len(physical) < path_count:
        _apply_display_config(user32, physical, modes[:mode_count], APPLY_CONFIG)
