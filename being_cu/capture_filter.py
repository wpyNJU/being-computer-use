"""Exclude Being at the source, before scaling, cropping or encoding a frame."""

from __future__ import annotations

import ctypes as ct
from functools import lru_cache
import os
import sys

from PIL import Image


class _Rect(ct.Structure):
    _fields_ = [(name, ct.c_double) for name in ("x", "y", "width", "height")]


@lru_cache(maxsize=1)
def _frameworks():
    cf = ct.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    cg = ct.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    ptr = ct.c_void_p
    cf.CFArrayCreate.argtypes = [ptr, ct.POINTER(ptr), ct.c_long, ptr]
    cf.CFArrayCreate.restype = ptr
    cf.CFRelease.argtypes = [ptr]
    cf.CFRelease.restype = None
    cf.CFDataGetLength.argtypes = [ptr]
    cf.CFDataGetLength.restype = ct.c_long
    cf.CFDataGetBytePtr.argtypes = [ptr]
    cf.CFDataGetBytePtr.restype = ptr
    cg.CGWindowListCreateImageFromArray.argtypes = [_Rect, ptr, ct.c_uint32]
    cg.CGWindowListCreateImageFromArray.restype = ptr
    for func in (cg.CGImageGetWidth, cg.CGImageGetHeight, cg.CGImageGetBitsPerPixel,
                 cg.CGImageGetBytesPerRow):
        func.argtypes = [ptr]
        func.restype = ct.c_size_t
    for func in (cg.CGImageGetDataProvider, cg.CGDataProviderCopyData):
        func.argtypes = [ptr]
        func.restype = ptr
    return cf, cg


def _other_windows(rows, pid):
    # Preserve WindowServer's front-to-back order. Never include an unknown owner.
    ids = []
    for row in rows:
        owner = row.get("kCGWindowOwnerPID")
        number = row.get("kCGWindowNumber")
        if (isinstance(owner, int) and owner > 0 and owner != pid
                and isinstance(number, int) and 0 < number <= 0xFFFFFFFF):
            ids.append(number)
    return ids


def _composite(region, ids):
    if not ids:
        raise RuntimeError("No eligible windows to capture")
    cf, cg = _frameworks()
    # CGWindowListCreateImageFromArray takes unboxed CGWindowIDs cast to
    # pointers. NULL callbacks keep CoreFoundation from retaining them.
    values = (ct.c_void_p * len(ids))(*ids)
    windows = image = data = None
    try:
        windows = cf.CFArrayCreate(None, values, len(ids), None)
        if not windows:
            raise RuntimeError("Failed to create filtered window list")
        rect = _Rect(region["left"], region["top"], region["width"], region["height"])
        # BoundsIgnoreFraming | ShouldBeOpaque. Keep native pixel density.
        image = cg.CGWindowListCreateImageFromArray(rect, windows, 1 | 2)
        if not image:
            raise RuntimeError("Filtered desktop capture failed")
        width = cg.CGImageGetWidth(image)
        height = cg.CGImageGetHeight(image)
        stride = cg.CGImageGetBytesPerRow(image)
        if not width or not height or cg.CGImageGetBitsPerPixel(image) != 32 or stride < 4 * width:
            raise RuntimeError("Unsupported filtered image format")
        provider = cg.CGImageGetDataProvider(image)  # borrowed
        if provider:
            data = cg.CGDataProviderCopyData(provider)
        size = stride * height
        if not data or cf.CFDataGetLength(data) < size:
            raise RuntimeError("Incomplete filtered image")
        address = cf.CFDataGetBytePtr(data)
        if not address:
            raise RuntimeError("Missing filtered image pixels")
        return Image.frombytes("RGB", (width, height), ct.string_at(address, size),
                               "raw", "BGRX", stride, 1)
    finally:
        for owned in (data, image, windows):
            if owned:
                cf.CFRelease(owned)


def mac_capture(region: dict) -> Image.Image:
    """Capture only other processes' windows using logical desktop coordinates."""
    import objc
    import Quartz

    with objc.autorelease_pool():
        rows = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID
        )
        return _composite(region, _other_windows(rows or (), os.getpid()))


def windows_exclude(hwnd: int) -> bool:
    """Apply WDA_EXCLUDEFROMCAPTURE to an owned top-level HWND."""
    if sys.platform != "win32" or not hwnd:
        return False
    from ctypes import wintypes

    try:
        affinity = ct.WinDLL("user32", use_last_error=True).SetWindowDisplayAffinity
        affinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        affinity.restype = wintypes.BOOL
        return bool(affinity(hwnd, 0x11))
    except (AttributeError, OSError):
        return False
