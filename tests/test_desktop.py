"""No real keyboard, mouse, microphone, screen, or clipboard access."""

import io
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PIL import Image

from being_cu.desktop import Desktop, install_escape


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.now = 10
        self.d = Desktop(clock=lambda: self.now)
        self.keyboard = self.d._keyboard = MagicMock()
        self.mouse = self.d._mouse = MagicMock()
        self.d._buttons = {"left": "left", "right": "right"}
        self.main = dict(left=0, top=0, width=1200, height=800)
        secondary = dict(left=-800, top=0, width=800, height=600)
        self.d._screen = MagicMock(monitors=[{}, secondary, self.main])
        self.addCleanup(self.d.close)

    def action(self, kind, **kw):
        return self.d.execute({"action": kind, **kw})

    def test_capture_retina_crop_and_mask(self):
        # Logical 600x400 capture at 2x backing scale. Overlay on left of crop.
        self.d._screen.grab.return_value = SimpleNamespace(
            size=(1200, 800), bgra=b"\x10\x10\xff\xff" * (1200 * 800)
        )
        self.d.blocked_rect = (250, 250, 160, 80)
        data, w, h = self.d.capture(480, (250, 250, 750, 750))
        self.d._screen.grab.assert_called_once_with(dict(left=300, top=200, width=600, height=400))
        self.assertEqual((w, h), (1200, 800))
        im = Image.open(io.BytesIO(data))
        self.assertEqual(im.size, (480, 320))
        self.assertLess(im.getpixel((30, 60))[0], 70)
        self.assertGreater(im.getpixel((130, 60))[0], 230)

    def test_empty_crop_never_exposes_full_display(self):
        for rect in ((0, 0, 0, 600), (1, 2, 3), (-1, 0, 80, 80), (1, 1, float("nan"), 1)):
            with self.assertRaises(ValueError):
                self.d.capture(crop=rect)
        self.d._screen.grab.assert_not_called()

    def test_pointer_normalized_primary(self):
        self.assertTrue(self.action("double_click", x=500, y=500)["ok"])
        self.assertEqual(self.mouse.position, (600, 400))
        self.mouse.click.assert_called_once_with("left", 2)
        self.assertTrue(self.action("right_click", x=1000, y=1000)["ok"])
        self.assertEqual(self.mouse.position, (1199, 799))
        self.mouse.click.assert_called_with("right", 1)
        self.assertTrue(self.action("scroll", delta_y=-4)["ok"])
        self.mouse.scroll.assert_called_once_with(0, -4)

    def test_overlay_rejected_at_windows_dpi(self):
        self.d.blocked_rect = (300, 190, 50, 30)
        self.d.scale = 2
        self.assertEqual(self.action("click", x=500, y=500)["error"], "overlay_blocked")
        self.assertFalse(self.action("drag", x=400, y=500, x2=600, y2=500)["ok"])
        self.mouse.click.assert_not_called()
        self.mouse.press.assert_not_called()
        self.d.focused = True
        for kind in ("type", "hotkey", "key_down", "key_hold"):
            self.assertFalse(self.action(kind, text="hi", keys="e")["ok"])
        self.keyboard.press.assert_not_called()

    def test_keyboard_independent_deadlines(self):
        self.action("key_down", keys="j")
        self.action("key_hold", keys=["j", "space"], duration_ms=150)
        self.assertEqual(self.d.held_keys, ["j", "space"])
        self.now += 0.2
        self.assertEqual(self.action("wait")["held_keys"], ["j"])
        self.now += 2.7
        self.action("key_down", keys="j", duration_ms=12000)
        self.assertEqual(self.keyboard.press.call_count, 2)
        self.now += 3.1
        self.d.tick()
        self.assertEqual(self.d.held_keys, [])

    def test_key_up_while_focused(self):
        self.action("key_down", keys="left_arrow+arrowup")
        self.d.focused = True
        self.assertEqual(self.action("key_up", keys="left")["held_keys"], ["up"])
        self.assertEqual(self.action("key_up", keys="all")["held_keys"], [])

    def test_reject_unsupported_input(self):
        for keys in ("cmd+q", "ctrl+alt+delete", "shift+delete", "esc", "a+bad", "abc", "cmd"):
            self.assertFalse(self.action("hotkey", keys=keys)["ok"])
        self.assertFalse(self.action("key_down", keys="ctrl")["ok"])
        self.assertFalse(self.action("shell", text="anything")["ok"])
        self.assertFalse(self.action("click", x=-1, y=1000)["ok"])
        self.assertFalse(self.action("move", x=500, y=float("inf"))["ok"])
        self.keyboard.press.assert_not_called()
        self.mouse.click.assert_not_called()

    def test_clipboard_text_restore(self):
        clipboard = MagicMock()
        clipboard.paste.side_effect = ["old", "你好"]
        with patch.dict(sys.modules, {"pyperclip": clipboard}), patch("being_cu.desktop.time.sleep"):
            self.assertTrue(self.action("type", text="你好")["ok"])
        self.assertEqual([c.args[0] for c in clipboard.copy.call_args_list], ["你好", "old"])
        self.assertEqual(self.d.held_keys, [])

    def test_input_error_releases(self):
        self.keyboard.press.side_effect = [None, RuntimeError("private")]
        result = self.action("key_down", keys="up+right")
        self.assertFalse(result["ok"])
        self.assertNotIn("private", str(result))
        self.assertEqual(self.d.held_keys, [])
        self.assertEqual(self.keyboard.release.call_count, 2)

    def test_stop_interrupts_drag_and_releases(self):
        self.action("key_down", keys="j")
        self.d.cancelled = lambda: self.mouse.press.called
        result = self.action("drag", x=100, y=500, x2=600, y2=500)
        self.assertEqual(result["error"], "cancelled")
        self.mouse.release.assert_called_once_with("left")
        self.assertFalse(self.d.held_keys)
        self.assertFalse(self.action("hotkey", keys="j")["ok"])

    def test_global_stop(self):
        callback = MagicMock()
        keyboard = MagicMock()
        with patch.dict(sys.modules, {"pynput": SimpleNamespace(keyboard=keyboard)}):
            listener = install_escape(callback)
        fn = keyboard.Listener.call_args.kwargs["on_press"]
        fn("a")
        callback.assert_not_called()
        fn(keyboard.Key.esc)
        callback.assert_called_once()
        listener.start.assert_called_once()


if __name__ == "__main__":
    unittest.main()
