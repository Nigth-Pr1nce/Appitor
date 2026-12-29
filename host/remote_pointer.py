"""Explicit mouse fallback; native touch remains independent of SetCursorPos."""
import ctypes as C
import math
from ctypes import wintypes as W


class RemoteMouse:
    def __init__(self):
        self.mode = "touch"
        self.pressed = False

    def release(self):
        if self.pressed:
            self._api().mouse_event(4, 0, 0, 0, 0)
            self.pressed = False

    @staticmethod
    def _api():
        user = C.WinDLL("user32")
        user.SetCursorPos.argtypes = [C.c_int, C.c_int]
        user.GetCursorPos.argtypes = [C.POINTER(W.POINT)]
        user.mouse_event.argtypes = [W.DWORD, W.DWORD, W.DWORD, W.DWORD, C.c_size_t]
        return user

    def handle(self, item, monitor):
        kind = item.get("type")
        if kind not in {"rightClick", "scroll"} and self.mode != "mouse":
            return False
        if kind not in {"down", "move", "up", "cancel", "rightClick", "scroll"}:
            return False
        nx, ny = float(item.get("x", .5)), float(item.get("y", .5))
        if not math.isfinite(nx+ny) or not (0 <= nx <= 1 and 0 <= ny <= 1):
            return True
        x = monitor['left'] + round(nx * (monitor['width']-1))
        y = monitor['top'] + round(ny * (monitor['height']-1))
        user = self._api()
        old = W.POINT(); user.GetCursorPos(C.byref(old))
        if kind == "cancel":
            self.release(); return True
        user.SetCursorPos(x,y)
        try:
            if kind == "down" and not self.pressed:
                user.mouse_event(2,0,0,0,0); self.pressed = True
            elif kind == "up": self.release()
            elif kind == "rightClick":
                user.mouse_event(8,0,0,0,0); user.mouse_event(16,0,0,0,0)
            elif kind == "scroll":
                for key, flag in (("deltaY", 0x800), ("deltaX", 0x1000)):
                    delta = float(item.get(key,0))
                    if math.isfinite(delta) and delta:
                        user.mouse_event(flag,0,0,int(max(-1200,min(1200,delta))) & 0xffffffff,0)
        finally:
            if self.mode == "touch":
                current = W.POINT(); user.GetCursorPos(C.byref(current))
                if current.x == x and current.y == y:
                    user.SetCursorPos(old.x,old.y)
        return True
