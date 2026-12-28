"""Plain Unicode text to and from the Windows clipboard."""
import ctypes
import time
from ctypes import wintypes as w

from PIL import ImageGrab

import images

CF_UNICODETEXT, GMEM_MOVEABLE = 13, 2


def _libs():
    user, kernel = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
    for f, res, args in ((user.OpenClipboard, w.BOOL, [w.HWND]), (user.GetClipboardData, w.HANDLE, [w.UINT]),
                         (user.SetClipboardData, w.HANDLE, [w.UINT, w.HANDLE]),
                         (kernel.GlobalAlloc, w.HGLOBAL, [w.UINT, ctypes.c_size_t]),
                         (kernel.GlobalLock, ctypes.c_void_p, [w.HGLOBAL]), (kernel.GlobalUnlock, w.BOOL, [w.HGLOBAL])):
        f.restype, f.argtypes = res, args
    for _ in range(10):  # another program may be holding the clipboard for a moment
        if user.OpenClipboard(None):
            return user, kernel
        time.sleep(.03)
    raise OSError("לוח ההעתקה תפוס")


def sequence():
    """A number that changes whenever anything is copied in Windows."""
    return ctypes.windll.user32.GetClipboardSequenceNumber()


def image():
    """The picture on the clipboard (or a copied picture file) as PNG/JPEG bytes, or None."""
    user, kernel = _libs()
    try:
        kernel.GlobalSize.restype, kernel.GlobalSize.argtypes = ctypes.c_size_t, [w.HGLOBAL]
        handle = user.GetClipboardData(user.RegisterClipboardFormatW("PNG"))  # keeps transparency
        if handle:
            data = ctypes.string_at(kernel.GlobalLock(handle), kernel.GlobalSize(handle))
            kernel.GlobalUnlock(handle)
            return data
    finally:
        user.CloseClipboard()
    found = ImageGrab.grabclipboard()
    if isinstance(found, list):
        found = next((p for p in found if p.lower().endswith(images.TYPES)), None)
        return images.as_is(found) if found else None
    return images.png(found) if found else None


def get():
    user, kernel = _libs()
    try:
        handle = user.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        text = ctypes.wstring_at(kernel.GlobalLock(handle))
        kernel.GlobalUnlock(handle)
        return text.replace("\r\n", "\n")
    finally:
        user.CloseClipboard()


def put(text):
    user, kernel = _libs()
    try:
        data = ctypes.create_unicode_buffer(text.replace("\n", "\r\n"))
        handle = kernel.GlobalAlloc(GMEM_MOVEABLE, ctypes.sizeof(data))
        ctypes.memmove(kernel.GlobalLock(handle), data, ctypes.sizeof(data))
        kernel.GlobalUnlock(handle)
        user.EmptyClipboard()
        user.SetClipboardData(CF_UNICODETEXT, handle)
    finally:
        user.CloseClipboard()
