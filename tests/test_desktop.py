"""No real keyboard, mouse, microphone, screen, or clipboard access."""

import io
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PIL import Image

from being_cu.desktop import Desktop, FULL_WIDTH, Rejected, _format_keys, install_escape
from being_cu.config import DEFAULTS, UserError
from being_cu.runtime import validate_desktop_access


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
        self.d.resolution = "medium"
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

    def test_filtered_full_frame_and_zoom_show_native_pixels_behind_windows(self):
        self.d.blocked_rect = (400, 300, 100, 100)
        self.d.other_rects = ((700, 400, 100, 100),)
        source = self.d.filtered_capture = MagicMock()
        source.side_effect = lambda r: Image.new("RGB", (r["width"] * 2, r["height"] * 2), "red")
        for crop, region in (
            (None, self.main),
            ((250, 250, 750, 750), dict(left=300, top=200, width=600, height=400)),
        ):
            with self.subTest(crop=crop):
                data, w, h = self.d.capture(2400, crop)
                source.assert_called_with(region)
                self.assertEqual((w, h), (1200, 800))
                with Image.open(io.BytesIO(data)) as image:
                    self.assertEqual(image.size, (region["width"] * 2, region["height"] * 2))
                    for x, y in ((450, 350), (750, 450)):
                        pixel = ((x - region["left"]) * 2, (y - region["top"]) * 2)
                        self.assertGreater(image.getpixel(pixel)[0], 230)
        self.d._screen.grab.assert_not_called()
        self.assertEqual(self.action("click", x=375, y=438)["error"], "overlay_blocked")

    def test_filtered_capture_failure_never_retries_unfiltered(self):
        self.d.filtered_capture = MagicMock(side_effect=RuntimeError("filtered capture failed"))
        for crop in (None, (250, 250, 750, 750)):
            with self.subTest(crop=crop), self.assertRaisesRegex(RuntimeError, "filtered capture failed"):
                self.d.capture(crop=crop)
        self.d._screen.grab.assert_not_called()

    def test_other_windows_mask_both_positions_during_grab_and_block_input(self):
        self.d.scale = 2
        self.d.other_rects = ((200, 180, 40, 40),)

        def grab(region):
            self.d.other_rects = ((280, 180, 40, 40),)
            return SimpleNamespace(size=(1200, 800), bgra=b"\x10\x10\xff\xff" * (1200 * 800))

        self.d._screen.grab.side_effect = grab
        data, _, _ = self.d.capture(1200)
        with Image.open(io.BytesIO(data)) as image:
            for x in (440, 600):
                self.assertLess(image.getpixel((x, 400))[0], 70)
            self.assertGreater(image.getpixel((520, 400))[0], 230)
        self.assertEqual(self.action("click", x=500, y=500)["error"], "overlay_blocked")
        drag = self.action("drag", x=400, y=500, x2=600, y2=500)
        self.assertEqual(drag["error"], "overlay_blocked")
        self.mouse.click.assert_not_called()
        self.mouse.press.assert_not_called()

    def test_affinity_must_hold_through_entire_grab_to_skip_mask(self):
        self.d.other_rects = ((560, 360, 80, 80),)
        shot = SimpleNamespace(size=(1200, 800), bgra=b"\x10\x10\xff\xff" * (1200 * 800))
        self.d.capture_excluded = True
        self.d._screen.grab.return_value = shot
        self.assertGreater(self.d._grab(self.main).getpixel((600, 400))[0], 230)
        self.assertEqual(self.action("click", x=500, y=500)["error"], "overlay_blocked")

        def change_affinity(region):
            self.d.capture_excluded = not self.d.capture_excluded
            return shot

        self.d._screen.grab.side_effect = change_affinity
        for initial in (True, False):
            self.d.capture_excluded = initial
            self.assertLess(self.d._grab(self.main).getpixel((600, 400))[0], 70)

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
        self.mouse.press.assert_called_with("right")
        self.mouse.release.assert_called_with("right")
        self.assertTrue(self.action("scroll", delta_y=-4)["ok"])
        self.mouse.scroll.assert_called_once_with(0, -4)
        self.assertTrue(self.action("scroll", delta_y=-500)["ok"])
        self.mouse.scroll.assert_called_with(0, -20 if sys.platform == "darwin" else -5)
        self.assertTrue(self.action("scroll", delta_y=300)["ok"])
        self.mouse.scroll.assert_called_with(0, 12 if sys.platform == "darwin" else 3)
        self.assertTrue(self.action("scroll", delta_y=-1500)["ok"])
        self.mouse.scroll.assert_called_with(0, -30 if sys.platform == "darwin" else -10)
        self.assertEqual(self.action("scroll", delta_y=5000)["error"], "out_of_range")

    def test_scroll_waits_for_animation_settle(self):
        with patch("being_cu.desktop.time.sleep") as mock_sleep:
            self.assertTrue(self.action("scroll", delta_y=500)["ok"])
        self.mouse.scroll.assert_called_once_with(0, 20 if sys.platform == "darwin" else 5)
        mock_sleep.assert_any_call(0.15)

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

    def test_click_refocus_forces_fresh_keydown_on_subsequent_key_hold(self):
        self.assertTrue(self.action("key_hold", keys="space", duration_ms=2000)["ok"])
        self.assertEqual(self.keyboard.press.call_count, 1)
        # Continuing a non-repeatable key without a click only extends the deadline.
        self.now += 0.3
        self.assertTrue(self.action("key_hold", keys="space", duration_ms=2000)["ok"])
        self.assertEqual(self.keyboard.press.call_count, 1)
        # Clicking a game iframe changes focus epoch; next key_hold must emit a fresh keyDown.
        self.assertTrue(self.action("click", x=500, y=500)["ok"])
        self.now += 0.3
        self.assertTrue(self.action("key_hold", keys="space", duration_ms=2000)["ok"])
        self.assertEqual(self.keyboard.press.call_count, 2)

    def test_movement_key_renewal_reasserts_press(self):
        self.action("key_hold", keys="right+space", duration_ms=1000)
        self.action("key_hold", keys="right+space", duration_ms=1000)
        # Continuous movement key 'right' re-asserts keydown on renewal; 'space' does not double-trigger.
        pressed = [call.args[0] for call in self.keyboard.press.call_args_list]
        self.assertEqual(pressed.count("right"), 2)
        self.assertEqual(pressed.count("space"), 1)

    def test_key_up_while_focused(self):
        self.action("key_down", keys="left_arrow+arrowup")
        self.d.focused = True
        self.assertEqual(self.action("key_up", keys="left")["held_keys"], ["up"])
        self.assertEqual(self.action("key_up", keys="all")["held_keys"], [])

    def test_keyboard_ownership_allows_pointer_refocus_but_blocks_typing(self):
        self.action("key_down", keys="j")
        self.d.owns_keyboard = True
        self.assertTrue(self.action("click", x=500, y=500)["ok"])
        self.mouse.press.assert_called_once_with("left")
        self.mouse.release.assert_called_once_with("left")
        clipboard = MagicMock()
        with patch.dict(sys.modules, {"pyperclip": clipboard}):
            for kind in ("type", "hotkey", "key_down", "key_hold"):
                result = self.action(kind, text="hello", keys="a")
                self.assertEqual(result["error"], "target_not_focused")
                self.assertEqual(result["held_keys"], [])
        clipboard.paste.assert_not_called()
        clipboard.copy.assert_not_called()
        self.keyboard.press.assert_called_once_with("j")
        self.keyboard.release.assert_called_once_with("j")
        self.d.owns_keyboard = False
        self.assertTrue(self.action("key_down", keys="a")["ok"])
        self.d.owns_keyboard = True
        self.assertEqual(self.action("key_up", keys="all")["held_keys"], [])
        self.keyboard.release.assert_called_with("a")

    def test_editing_overlay_blocks_pointer_and_keyboard_and_releases_held_keys(self):
        self.action("key_down", keys="j")
        self.d.focused = self.d.owns_keyboard = True
        self.assertEqual(self.action("click", x=500, y=500)["error"], "overlay_focused")
        self.assertEqual(self.action("hotkey", keys="a")["error"], "overlay_focused")
        self.mouse.click.assert_not_called()
        self.keyboard.release.assert_called_once_with("j")
        self.assertEqual(self.d.held_keys, [])

    def test_keyboard_focus_change_during_chord_releases_modifier(self):
        self.keyboard.press.side_effect = lambda key: setattr(self.d, "owns_keyboard", True)
        result = self.action("hotkey", keys="ctrl+a")
        self.assertEqual(result["error"], "target_not_focused")
        self.assertEqual(result["held_keys"], [])
        self.keyboard.press.assert_called_once_with("ctrl")
        self.keyboard.release.assert_called_once_with("ctrl")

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
        with patch.dict(sys.modules, {"pynput": SimpleNamespace(keyboard=keyboard)}), patch.object(
            sys, "platform", "win32"
        ):
            listener = install_escape(callback)
        fn = keyboard.Listener.call_args.kwargs["on_press"]
        fn("a")
        callback.assert_not_called()
        fn(keyboard.Key.esc)
        callback.assert_called_once()
        listener.start.assert_called_once()

    def test_mac_keyboard_is_prepared_once_on_the_main_thread(self):
        keyboard = MagicMock()
        calls = []
        keyboard.Controller.side_effect = lambda: calls.append(threading.current_thread()) or MagicMock()
        desktop = Desktop()
        with patch.dict(sys.modules, {"pynput": SimpleNamespace(keyboard=keyboard)}), patch.object(
            sys, "platform", "darwin"
        ), ThreadPoolExecutor(1) as worker:
            with self.assertRaisesRegex(Rejected, "keyboard_not_prepared"):
                worker.submit(desktop._keyboard_init).result()
            desktop.prepare_input()
            worker.submit(desktop._keyboard_init).result()
        self.assertEqual(calls, [threading.main_thread()])

    def test_mac_grants_are_checked_individually(self):
        ax, quartz = MagicMock(), MagicMock()
        with patch.dict(sys.modules, {"HIServices": ax, "Quartz": quartz}), patch(
            "being_cu.runtime.platform.system", return_value="Darwin"
        ), patch("being_cu.runtime.platform.mac_ver", return_value=("27.3", (), "")):
            ax.AXIsProcessTrusted.return_value = False
            quartz.CGPreflightListenEventAccess.return_value = False
            quartz.CGPreflightScreenCaptureAccess.return_value = False
            with self.assertRaisesRegex(UserError, "系统与 App 保护覆盖、输入监控、录屏与系统录音"):
                validate_desktop_access()
            ax.AXIsProcessTrusted.return_value = True
            quartz.CGPreflightScreenCaptureAccess.return_value = True
            with self.assertRaisesRegex(UserError, "使用输入监控。"):
                validate_desktop_access()
            quartz.CGPreflightListenEventAccess.return_value = True
            validate_desktop_access()

    def test_mac_escape_checks_only_esc_and_triggers_once_per_press(self):
        delivered = threading.Event()
        keys = []
        states = iter([False, True, True, False, True])

        def sample(source, code):
            keys.append((source, code))
            return next(states, False)

        calls = []
        def callback():
            calls.append(1)
            if len(calls) == 2:
                delivered.set()

        quartz = SimpleNamespace(CGEventSourceKeyState=sample, kCGEventSourceStateCombinedSessionState=0)
        keyboard = MagicMock()
        keyboard.Key.esc.value.vk = 53
        with patch.dict(sys.modules, {"pynput": SimpleNamespace(keyboard=keyboard), "Quartz": quartz}), patch.object(
            sys, "platform", "darwin"
        ):
            listener = install_escape(callback)
            try:
                listener.wait()
                self.assertTrue(delivered.wait(1))
            finally:
                listener.stop()
                listener.join(1)
        self.assertFalse(listener.is_alive())
        self.assertEqual(calls, [1, 1])
        self.assertEqual(set(keys), {(0, 53)})
        keyboard.Listener.assert_not_called()

    def test_windows_safe_win_shortcuts_and_protected_blocks(self):
        with patch.object(sys, "platform", "win32"), patch("being_cu.desktop.time.sleep"):
            for spec, expected_keys in (
                ("win+d", ["cmd", "d"]),
                ("win+down", ["cmd", "down"]),
                ("windows+m", ["cmd", "m"]),
                ("super+up", ["cmd", "up"]),
                ("win+shift+m", ["cmd", "shift", "m"]),
                ("win+e", ["cmd", "e"]),
                ("win+i", ["cmd", "i"]),
                ("win+s", ["cmd", "s"]),
                ("win+left", ["cmd", "left"]),
                ("win+right", ["cmd", "right"]),
                ("win+tab", ["cmd", "tab"]),
            ):
                with self.subTest(spec=spec):
                    self.keyboard.reset_mock()
                    res = self.action("hotkey", keys=spec)
                    self.assertTrue(res["ok"], res)
                    self.assertEqual([c.args[0] for c in self.keyboard.press.call_args_list], expected_keys)
                    self.assertEqual(
                        [c.args[0] for c in self.keyboard.release.call_args_list],
                        list(reversed(expected_keys)),
                    )
                    self.assertEqual(self.d.held_keys, [])
            self.assertEqual(_format_keys(["cmd", "down"]), "Win + ↓")
            for blocked, err in (
                ("win+l", "protected_shortcut"),
                ("win+r", "protected_shortcut"),
                ("win+x", "protected_shortcut"),
                ("win+q", "protected_shortcut"),
                ("cmd+q", "protected_shortcut"),
                ("win", "invalid_shortcut"),
            ):
                with self.subTest(blocked=blocked):
                    self.keyboard.reset_mock()
                    res = self.action("hotkey", keys=blocked)
                    self.assertFalse(res["ok"])
                    self.assertEqual(res["error"], err)
                    self.keyboard.press.assert_not_called()

        with patch.object(sys, "platform", "linux"):
            res = self.action("hotkey", keys="win+d")
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"], "protected_shortcut")

    def test_default_resolution_is_high_1280(self):
        self.assertEqual(DEFAULTS["resolution"], "high")
        self.assertEqual(Desktop().resolution, "high")
        self.assertEqual(Desktop().resolve_capture(FULL_WIDTH), (1280, 85))


if __name__ == "__main__":
    unittest.main()
