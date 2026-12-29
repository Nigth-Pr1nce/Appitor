"""Composite the current Windows cursor with GDI, including alpha/XOR masks."""
import ctypes as C
from ctypes import wintypes as W
from PIL import Image


class CursorInfo(C.Structure):
    _fields_ = [("cbSize", W.DWORD), ("flags", W.DWORD), ("handle", W.HANDLE), ("position", W.POINT)]


class IconInfo(C.Structure):
    _fields_ = [("icon", W.BOOL), ("hotX", W.DWORD), ("hotY", W.DWORD), ("mask", W.HBITMAP), ("color", W.HBITMAP)]


class Bitmap(C.Structure):
    _fields_ = [("type", W.LONG), ("width", W.LONG), ("height", W.LONG), ("stride", W.LONG),
                ("planes", W.WORD), ("bits", W.WORD), ("data", C.c_void_p)]


class BitmapHeader(C.Structure):
    _fields_ = [("size", W.DWORD), ("width", W.LONG), ("height", W.LONG),
                ("planes", W.WORD), ("bits", W.WORD), ("compression", W.DWORD),
                ("imageSize", W.DWORD), ("xppm", W.LONG), ("yppm", W.LONG),
                ("used", W.DWORD), ("important", W.DWORD)]


def draw_system_cursor(image, monitor, scale=1.0):
    user, gdi = C.WinDLL("user32"), C.WinDLL("gdi32")
    user.GetCursorInfo.argtypes = [C.POINTER(CursorInfo)]
    user.GetIconInfo.argtypes = [W.HANDLE, C.POINTER(IconInfo)]
    gdi.GetObjectW.argtypes = [W.HANDLE, C.c_int, C.c_void_p]
    gdi.DeleteObject.argtypes = [W.HANDLE]
    gdi.CreateCompatibleDC.argtypes = [W.HDC]; gdi.CreateCompatibleDC.restype = W.HDC
    gdi.CreateDIBSection.argtypes = [W.HDC, C.c_void_p, W.UINT, C.POINTER(C.c_void_p), W.HANDLE, W.DWORD]
    gdi.CreateDIBSection.restype = W.HBITMAP
    gdi.SelectObject.argtypes = [W.HDC, W.HANDLE]; gdi.SelectObject.restype = W.HANDLE
    gdi.DeleteDC.argtypes = [W.HDC]
    user.DrawIconEx.argtypes = [W.HDC, C.c_int, C.c_int, W.HANDLE, C.c_int, C.c_int, W.UINT, W.HBRUSH, W.UINT]
    cursor = CursorInfo(); cursor.cbSize = C.sizeof(cursor)
    if not user.GetCursorInfo(C.byref(cursor)) or not cursor.flags & 1:
        return
    if not (monitor['left'] <= cursor.position.x < monitor['left'] + monitor['width'] and
            monitor['top'] <= cursor.position.y < monitor['top'] + monitor['height']):
        return
    icon = IconInfo()
    if not user.GetIconInfo(cursor.handle, C.byref(icon)):
        return
    dc = dib = old = None
    try:
        bitmap = Bitmap()
        if not gdi.GetObjectW(icon.color or icon.mask, C.sizeof(bitmap), C.byref(bitmap)):
            return
        width = max(1, round(bitmap.width * scale))
        height = max(1, round(bitmap.height * scale / (1 if icon.color else 2)))
        x = round((cursor.position.x - monitor['left'] - icon.hotX) * scale)
        y = round((cursor.position.y - monitor['top'] - icon.hotY) * scale)
        left, top = max(0, x), max(0, y)
        right, bottom = min(image.width, x + width), min(image.height, y + height)
        if right <= left or bottom <= top:
            return
        background = image.crop((left, top, right, bottom)).convert('RGB')
        w, h = background.size
        header = BitmapHeader(C.sizeof(BitmapHeader), w, -h, 1, 32, 0, w*h*4, 0, 0, 0, 0)
        dc = gdi.CreateCompatibleDC(None)
        pixels = C.c_void_p()
        dib = gdi.CreateDIBSection(dc, C.byref(header), 0, C.byref(pixels), None, 0)
        if not dc or not dib or not pixels.value:
            return
        old = gdi.SelectObject(dc, dib)
        C.memmove(pixels, background.tobytes('raw', 'BGRX'), w*h*4)
        if user.DrawIconEx(dc, x-left, y-top, cursor.handle, width, height, 0, None, 3):
            gdi.GdiFlush()
            image.paste(Image.frombytes('RGB', (w,h), C.string_at(pixels, w*h*4), 'raw', 'BGRX'), (left,top))
    finally:
        if old: gdi.SelectObject(dc, old)
        if dib: gdi.DeleteObject(dib)
        if dc: gdi.DeleteDC(dc)
        if icon.color: gdi.DeleteObject(icon.color)
        if icon.mask: gdi.DeleteObject(icon.mask)
