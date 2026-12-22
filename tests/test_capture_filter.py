"""Synthetic sources only. No test reads the desktop."""

import ctypes as ct
import os
import sys
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, call, patch

from being_cu import capture_filter as capture


REGION = {"left": -100, "top": 2, "width": 1, "height": 1}


class CaptureFilterTests(unittest.TestCase):
    def setUp(self):
        self.cf, self.cg = Mock(), Mock()
        self.cf.CFArrayCreate.return_value = 10
        self.cg.CGWindowListCreateImageFromArray.return_value = 20
        self.cg.CGImageGetWidth.return_value = 2
        self.cg.CGImageGetHeight.return_value = 2
        self.cg.CGImageGetBitsPerPixel.return_value = 32
        self.cg.CGImageGetBytesPerRow.return_value = 12
        self.cg.CGImageGetDataProvider.return_value = 30
        self.cg.CGDataProviderCopyData.return_value = 40
        self.pixels = ct.create_string_buffer(
            bytes([0, 0, 255, 255] * 2 + [0] * 4 + [255, 0, 0, 255] * 2 + [0] * 4)
        )
        self.cf.CFDataGetLength.return_value = 24
        self.cf.CFDataGetBytePtr.return_value = ct.addressof(self.pixels)
        self.enterContext(patch.object(capture, "_frameworks", return_value=(self.cf, self.cg)))

    def test_capture_omits_all_owned_and_unknown_windows_and_keeps_native_pixels(self):
        quartz = Mock()
        pid = os.getpid()
        quartz.CGWindowListCopyWindowInfo.return_value = [
            {"kCGWindowOwnerPID": pid, "kCGWindowNumber": 1},
            {"kCGWindowOwnerPID": pid + 1, "kCGWindowNumber": 9},
            {"kCGWindowNumber": 3},
            {"kCGWindowOwnerPID": pid, "kCGWindowNumber": 4},
            {"kCGWindowOwnerPID": 0, "kCGWindowNumber": 5},
            {"kCGWindowOwnerPID": pid + 2, "kCGWindowNumber": 6},
        ]
        with patch.dict(sys.modules, objc=Mock(autorelease_pool=nullcontext), Quartz=quartz):
            image = capture.mac_capture(REGION)
        _, ids, count, callbacks = self.cf.CFArrayCreate.call_args.args
        self.assertEqual((list(ids), count, callbacks), ([9, 6], 2, None))
        rect, windows, _ = self.cg.CGWindowListCreateImageFromArray.call_args.args
        self.assertEqual((rect.x, rect.y, rect.width, rect.height, windows), (-100, 2, 1, 1, 10))
        self.assertEqual((image.mode, image.size), ("RGB", (2, 2)))
        self.assertEqual(image.getpixel((0, 0)), (255, 0, 0))
        self.assertEqual(image.getpixel((1, 1)), (0, 0, 255))
        self.assertEqual(self.cf.CFRelease.call_args_list, [call(40), call(20), call(10)])

    def test_no_eligible_windows_or_failed_capture_never_returns_a_frame(self):
        with self.assertRaises(RuntimeError):
            capture._composite(REGION, [])
        self.cf.CFArrayCreate.assert_not_called()
        self.cg.CGWindowListCreateImageFromArray.return_value = None
        with self.assertRaises(RuntimeError):
            capture._composite(REGION, [9])
        self.cf.CFRelease.assert_called_once_with(10)

    def test_short_buffer_releases_only_owned_references(self):
        self.cf.CFDataGetLength.return_value = 23
        with self.assertRaises(RuntimeError):
            capture._composite(REGION, [9])
        self.cf.CFDataGetBytePtr.assert_not_called()
        self.assertEqual(self.cf.CFRelease.call_args_list, [call(40), call(20), call(10)])

    def test_windows_exclusion_reports_failure(self):
        with patch.object(sys, "platform", "win32"), patch.object(ct, "WinDLL", create=True) as dll:
            affinity = dll.return_value.SetWindowDisplayAffinity
            affinity.side_effect = [1, 0, OSError()]
            self.assertFalse(capture.windows_exclude(0))
            self.assertTrue(capture.windows_exclude(456))
            affinity.assert_called_once_with(456, 0x11)
            self.assertFalse(capture.windows_exclude(457))
            self.assertFalse(capture.windows_exclude(458))
