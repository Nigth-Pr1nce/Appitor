"""Enable one VDD adapter for the host session and keep it disabled at boot."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import uuid
from contextlib import ExitStack
from ctypes import wintypes
from functools import cache
from pathlib import Path

if sys.platform == "win32":
    import winreg

EVENT_PREFIX = r"Local\MonitorLink-VDD-"
SYNCHRONIZE = 0x00100000
EVENT_MODIFY_STATE = 0x2
WAIT_TIMEOUT = 258
HANDLE = wintypes.HANDLE
VDD_ENUM_KEY = r"SYSTEM\CurrentControlSet\Enum\ROOT\DISPLAY"
CM_DRP_CONFIGFLAGS = 0xB
CONFIGFLAG_DISABLED = 0x1
CM_DISABLE_PERSIST = 0x8


class ShellExecuteInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("mask", wintypes.ULONG), ("window", wintypes.HWND),
        ("verb", wintypes.LPCWSTR), ("file", wintypes.LPCWSTR), ("parameters", wintypes.LPCWSTR),
        ("directory", wintypes.LPCWSTR), ("show", ctypes.c_int), ("instance", wintypes.HINSTANCE),
        ("idList", ctypes.c_void_p), ("className", wintypes.LPCWSTR), ("classKey", wintypes.HKEY),
        ("hotKey", wintypes.DWORD), ("iconOrMonitor", HANDLE), ("process", HANDLE),
    ]


def vdd_instances() -> list[str]:
    try:
        devices = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, VDD_ENUM_KEY)
    except FileNotFoundError:
        return []
    result = []
    with devices:
        for index in range(winreg.QueryInfoKey(devices)[0]):
            name = winreg.EnumKey(devices, index)
            try:
                with winreg.OpenKey(devices, name) as device:
                    hardware_ids, _ = winreg.QueryValueEx(device, "HardwareID")
            except FileNotFoundError:
                continue
            if r"root\mttvdd" in {hardware_id.casefold() for hardware_id in hardware_ids}:
                result.append("ROOT\\DISPLAY\\" + name)
    return sorted(result)


@cache
def _kernel32():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    functions = [
        (kernel.CreateEventW, (ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR), HANDLE),
        (kernel.OpenEventW, (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR), HANDLE),
        (kernel.SetEvent, (HANDLE,), wintypes.BOOL),
        (kernel.OpenProcess, (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD), HANDLE),
        (kernel.GetExitCodeProcess, (HANDLE, ctypes.POINTER(wintypes.DWORD)), wintypes.BOOL),
        (kernel.WaitForSingleObject, (HANDLE, wintypes.DWORD), wintypes.DWORD),
        (kernel.WaitForMultipleObjects,
         (wintypes.DWORD, ctypes.POINTER(HANDLE), wintypes.BOOL, wintypes.DWORD), wintypes.DWORD),
        (kernel.CloseHandle, (HANDLE,), wintypes.BOOL),
    ]
    for function, arguments, result in functions:
        function.argtypes = arguments
        function.restype = result
    return kernel


def _checked(handle: int | None) -> int:
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


def _wait_result(result: int) -> int:
    if result == 0xFFFFFFFF:
        raise ctypes.WinError(ctypes.get_last_error())
    return result


def open_process(pid: int) -> int:
    return _checked(_kernel32().OpenProcess(SYNCHRONIZE, False, pid))


def process_exited(handle: int, timeout_ms: int = 0) -> bool:
    return _wait_result(_kernel32().WaitForSingleObject(handle, timeout_ms)) == 0


def close_handle(handle: int) -> None:
    _kernel32().CloseHandle(handle)


class VirtualDevice:
    def __init__(self) -> None:
        self._stop_event: int | None = None
        self._ready_event: int | None = None
        self._process: int | None = None
        self.instance_id: str | None = None

    def owns_adapter(self, device_path: str) -> bool:
        if self.instance_id is None:
            return False
        instance = self.instance_id.casefold().replace("\\", "#")
        return f"\\\\?\\{instance}#" in device_path.casefold()

    def start(self) -> None:
        if self._process is not None:
            if not process_exited(self._process):
                return
            self.close()

        instances = vdd_instances()
        if not instances:
            raise RuntimeError("Устройство VDD отсутствует. Запустите install-vdd-driver.bat.")
        instance = instances[0]
        name = EVENT_PREFIX + uuid.uuid4().hex
        kernel = _kernel32()
        stop_event = _checked(kernel.CreateEventW(None, True, False, name))
        ready_event = kernel.CreateEventW(None, True, False, name + "-ready")
        if not ready_event:
            error = ctypes.get_last_error()
            close_handle(stop_event)
            raise ctypes.WinError(error)
        if getattr(sys, "frozen", False):
            executable = sys.executable
            parameters = subprocess.list2cmdline(["--vdd-owner", str(os.getpid()), name, instance])
        else:
            pythonw = Path(sys.executable).with_name("pythonw.exe")
            executable = str(pythonw if pythonw.is_file() else sys.executable)
            parameters = subprocess.list2cmdline(
                ["-E", "-s", os.path.abspath(sys.argv[0]), "--vdd-owner", str(os.getpid()), name, instance]
            )
        launch = ShellExecuteInfo()
        launch.cbSize = ctypes.sizeof(launch)
        launch.mask = 0x40 | 0x100 | 0x400  # NOCLOSEPROCESS | NOASYNC | FLAG_NO_UI
        launch.verb = "runas"
        launch.file = executable
        launch.parameters = parameters
        launch.show = 0  # SW_HIDE
        shell_execute = ctypes.WinDLL("shell32", use_last_error=True).ShellExecuteExW
        shell_execute.argtypes = (ctypes.POINTER(ShellExecuteInfo),)
        shell_execute.restype = wintypes.BOOL
        previous_reset = os.environ.get("PYINSTALLER_RESET_ENVIRONMENT")
        os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        try:
            ok = shell_execute(ctypes.byref(launch))
            error = ctypes.get_last_error() if not ok else 0
        finally:
            if previous_reset is None:
                os.environ.pop("PYINSTALLER_RESET_ENVIRONMENT", None)
            else:
                os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = previous_reset
        if not ok:
            close_handle(stop_event)
            close_handle(ready_event)
            if error == 1223:
                raise RuntimeError("Подтвердите запрос Windows, чтобы подключить экран iPad.")
            raise ctypes.WinError(error)
        self._stop_event, self._ready_event, self._process = stop_event, ready_event, launch.process
        self.instance_id = instance

    def ready(self) -> bool:
        return self._ready_event is not None and _wait_result(
            _kernel32().WaitForSingleObject(self._ready_event, 0)
        ) == 0

    def check_running(self) -> None:
        if self._process is None or not process_exited(self._process):
            return
        code = self._release()
        raise RuntimeError(
            f"Windows не запустила устройство iPad (0x{code:08X}). "
            "Запустите install-vdd-driver.bat и повторите."
        )

    def _release(self) -> int:
        code = wintypes.DWORD()
        try:
            _checked(_kernel32().GetExitCodeProcess(self._process, ctypes.byref(code)))
        finally:
            close_handle(self._process)
            close_handle(self._stop_event)
            close_handle(self._ready_event)
            self._process = self._stop_event = self._ready_event = None
            self.instance_id = None
        return code.value

    def close(self) -> None:
        if self._process is None:
            return
        _checked(_kernel32().SetEvent(self._stop_event))
        if not process_exited(self._process, 12000):
            raise RuntimeError("Windows ещё отключает устройство iPad. Повторите через несколько секунд.")
        code = self._release()
        if code:
            raise RuntimeError(f"Windows не отключила устройство iPad (0x{code:08X}).")


def _device_manager():
    cm = ctypes.WinDLL("cfgmgr32")
    cm.CM_Locate_DevNodeW.argtypes = (ctypes.POINTER(wintypes.DWORD), wintypes.LPCWSTR, wintypes.ULONG)
    cm.CM_Enable_DevNode.argtypes = (wintypes.DWORD, wintypes.ULONG)
    cm.CM_Disable_DevNode.argtypes = (wintypes.DWORD, wintypes.ULONG)
    cm.CM_Get_DevNode_Registry_PropertyW.argtypes = (
        wintypes.DWORD, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG), ctypes.c_void_p,
        ctypes.POINTER(wintypes.ULONG), wintypes.ULONG,
    )
    cm.CM_Set_DevNode_Registry_PropertyW.argtypes = (
        wintypes.DWORD, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG, wintypes.ULONG,
    )
    cm.CM_MapCrToWin32Err.argtypes = (wintypes.DWORD, wintypes.DWORD)
    cm.CM_MapCrToWin32Err.restype = wintypes.DWORD
    return cm


def _check_config_result(cm, result: int) -> None:
    if result:
        raise ctypes.WinError(cm.CM_MapCrToWin32Err(result, 31))


def run_device_owner(parent_pid: int, event_name: str, instance: str) -> int:
    """Elevated entry point. Hold the selected adapter until the host or screen closes."""
    if not event_name.startswith(EVENT_PREFIX) or instance not in vdd_instances():
        return 87
    kernel = _kernel32()
    with ExitStack() as cleanup:
        parent = open_process(parent_pid)
        cleanup.callback(close_handle, parent)
        stop = _checked(kernel.OpenEventW(SYNCHRONIZE, False, event_name))
        cleanup.callback(close_handle, stop)
        ready = _checked(kernel.OpenEventW(EVENT_MODIFY_STATE, False, event_name + "-ready"))
        cleanup.callback(close_handle, ready)
        stopped = (HANDLE * 2)(parent, stop)
        if _wait_result(kernel.WaitForMultipleObjects(2, stopped, False, 0)) != WAIT_TIMEOUT:
            return 0

        cm = _device_manager()
        node = wintypes.DWORD()
        _check_config_result(cm, cm.CM_Locate_DevNodeW(ctypes.byref(node), instance, 0))
        _check_config_result(cm, cm.CM_Enable_DevNode(node, 0))
        try:
            # Record the disabled boot state without stopping the running adapter.
            flags = wintypes.ULONG()
            size = wintypes.ULONG(ctypes.sizeof(flags))
            _check_config_result(cm, cm.CM_Get_DevNode_Registry_PropertyW(
                node, CM_DRP_CONFIGFLAGS, None, ctypes.byref(flags), ctypes.byref(size), 0,
            ))
            flags.value |= CONFIGFLAG_DISABLED
            _check_config_result(cm, cm.CM_Set_DevNode_Registry_PropertyW(
                node, CM_DRP_CONFIGFLAGS, ctypes.byref(flags), size, 0,
            ))
            _checked(kernel.SetEvent(ready))
            _wait_result(kernel.WaitForMultipleObjects(2, stopped, False, 0xFFFFFFFF))
        finally:
            _check_config_result(cm, cm.CM_Disable_DevNode(node, CM_DISABLE_PERSIST))
    return 0
