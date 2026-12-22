"""Single-worker screen and input adapter. The UI never owns device handles."""

from __future__ import annotations

import io
import math
import sys
import time

from PIL import Image

_POINTER = {"move", "click", "double_click", "right_click", "scroll", "drag"}
_KEYBOARD = {"hotkey", "key_down", "key_up", "key_hold"}
_MODS = {"cmd", "alt", "ctrl", "shift"}
_SPECIAL = _MODS | {
    "enter",
    "space",
    "tab",
    "left",
    "right",
    "up",
    "down",
    "backspace",
    "delete",
    "home",
    "end",
    "page_up",
    "page_down",
}
_ALIASES = {
    "command": "cmd",
    "control": "ctrl",
    "option": "alt",
    "return": "enter",
    "spacebar": "space",
    "pgup": "page_up",
    "pgdn": "page_down",
    "pageup": "page_up",
    "pagedown": "page_down",
    "del": "delete",
    **{k: d for d in ("up", "down", "left", "right") for k in ("arrow" + d, "arrow_" + d, d + "_arrow")},
}


class Rejected(ValueError):
    """A short, model-visible refusal without any user data."""


def _number(value, minimum, maximum):
    if isinstance(value, bool) or not isinstance(value, (float, int, str)):
        raise Rejected("invalid_number")
    try:
        value = float(value)
    except (ValueError, OverflowError):
        raise Rejected("invalid_number") from None
    if not math.isfinite(value) or not minimum <= value <= maximum:
        raise Rejected("out_of_range")
    return value


def _keys(spec):
    if isinstance(spec, str):
        spec = spec.split("+")
    if (
        isinstance(spec, (list, tuple))
        and len(spec) == 2
        and spec[0] == "arrow"
        and spec[1] in ("left", "up", "down", "right")
    ):
        spec = spec[1:]
    if not isinstance(spec, (list, tuple)) or not 1 <= len(spec) <= 6:
        raise Rejected("invalid_key_chord")
    result = []
    for raw in spec:
        if not isinstance(raw, str):
            raise Rejected("invalid_key")
        k = raw.lower().strip()
        k = _ALIASES.get(k, k)
        if k not in _SPECIAL and not (len(k) == 1 and k in "abcdefghijklmnopqrstuvwxyz0123456789-=[];',./"):
            raise Rejected("unsupported_key")
        if k not in result:
            result.append(k)
    return sorted(result, key=lambda k: k not in _MODS)


def install_escape(callback):
    """Only observe Escape. The listener does not swallow or store any keystrokes."""
    from pynput import keyboard

    def pressed(k):
        if k == keyboard.Key.esc:
            callback()

    listener = keyboard.Listener(on_press=pressed)
    listener.start()
    return listener


class Desktop:
    """Capture and execute on the same worker. Tick regularly, even during network stalls."""

    def __init__(self, *, clock=time.monotonic):
        self._clock = clock
        self._screen = self._keyboard = self._mouse = None
        self._deadlines: dict[str, float] = {}
        self._key_codes = {}
        self._buttons = {}
        self.blocked_rect = None
        self.focused = False
        self.cancelled = lambda: False
        # MSS uses points on macOS, physical pixels on DPI-aware Windows processes.
        self.scale = 1.0

    @property
    def held_keys(self):
        return sorted(self._deadlines)

    def _monitor(self):
        if self._screen is None:
            import mss

            self._screen = getattr(mss, "MSS", mss.mss)()
        monitors = self._screen.monitors[1:]
        if not monitors:
            raise RuntimeError("没有可用的主显示器")
        return next((m for m in monitors if m.get("is_primary")), None) or next(
            (m for m in monitors if m["left"] == m["top"] == 0), monitors[0]
        )

    def _overlay(self):
        rect = self.blocked_rect
        if rect is None:
            return None
        x, y, w, h = rect
        scale = self.scale
        return (
            math.floor(x * scale),
            math.floor(y * scale),
            math.ceil((x + w) * scale),
            math.ceil((y + h) * scale),
        )

    def capture(self, max_width: int = 960, crop: tuple | None = None) -> tuple[bytes, int, int]:
        """Return JPEG and the uncropped monitor size in the pointer's coordinate system."""
        width = int(_number(max_width, 1, 4096))
        monitor = self._monitor()
        w, h = monitor["width"], monitor["height"]
        x1, y1, x2, y2 = 0, 0, w, h
        if crop is not None:
            if not isinstance(crop, (list, tuple)) or len(crop) != 4:
                raise Rejected("invalid_crop")
            x1, y1, x2, y2 = (round(_number(v, 0, 1000) * dim / 1000) for v, dim in zip(crop, (w, h, w, h)))
            if x2 <= x1 or y2 <= y1:
                raise Rejected("empty_crop")
        x, y = monitor["left"] + x1, monitor["top"] + y1
        region = dict(left=x, top=y, width=x2 - x1, height=y2 - y1)
        shot = self._screen.grab(region)
        # Retina capture may contain several image pixels per pointer point.
        image = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        rect = self._overlay()
        if rect:
            l, t, r, b = rect
            sx, sy = image.width / region["width"], image.height / region["height"]
            mask = (
                max(0, math.floor((l - x) * sx)),
                max(0, math.floor((t - y) * sy)),
                min(image.width, math.ceil((r - x) * sx)),
                min(image.height, math.ceil((b - y) * sy)),
            )
            if mask[2] > mask[0] and mask[3] > mask[1]:
                image.paste((32, 34, 40), mask)
        if image.width > width:
            image = image.resize(
                (width, max(1, round(image.height * width / image.width))),
                Image.Resampling.BILINEAR,
                reducing_gap=2.0,
            )
        data = io.BytesIO()
        image.save(data, "JPEG", quality=82)
        return data.getvalue(), w, h

    def _point(self, x, y):
        monitor = self._monitor()

        def axis(v, dim):
            return min(dim - 1, round(_number(v, 0, 1000) * dim / 1000))

        px, py = axis(x, monitor["width"]), axis(y, monitor["height"])
        if sys.platform == "darwin" and px < 50 and py < 34:
            raise Rejected("protected_system_menu")
        return monitor["left"] + px, monitor["top"] + py

    def _check_point(self, point):
        rect = self._overlay()
        if rect and rect[0] <= point[0] < rect[2] and rect[1] <= point[1] < rect[3]:
            raise Rejected("overlay_blocked")

    def _check_running(self):
        if self.cancelled():
            self.release()
            raise Rejected("cancelled")

    def _pointer(self, kind, action):
        start = self._point(
            action.get("x", 500 if kind == "scroll" else None),
            action.get("y", 500 if kind == "scroll" else None),
        )
        self._check_point(start)
        if kind == "drag":
            end = self._point(action.get("x2"), action.get("y2"))
            duration = _number(action.get("duration_ms", 250), 1, 1500) / 1000
            steps = max(2, round(duration * 60))
            path = [
                tuple(round(a + (b - a) * i / steps) for a, b in zip(start, end))
                for i in range(1, steps + 1)
            ]
            for point in path:
                self._check_point(point)
        if kind == "scroll":
            dx = round(_number(action.get("delta_x", 0), -30, 30))
            dy = round(_number(action.get("delta_y", 0 if dx else -5), -30, 30))
        if self._mouse is None:
            from pynput import mouse

            self._mouse = mouse.Controller()
            self._buttons = {"left": mouse.Button.left, "right": mouse.Button.right}
        self._check_running()
        self._mouse.position = start
        if kind != "move":
            # Pynput posts mouse movement asynchronously on macOS.
            time.sleep(0.012)
            self._check_running()
            self._check_point(start)
        if kind == "scroll":
            self._mouse.scroll(dx, dy)
        elif kind == "drag":
            button = self._buttons["left"]
            self._mouse.press(button)
            try:
                for point in path:
                    time.sleep(duration / steps)
                    self._check_running()
                    self.tick()
                    self._check_point(point)
                    self._mouse.position = point
            finally:
                self._mouse.release(button)
        elif kind != "move":
            self._mouse.click(
                self._buttons["right" if kind == "right_click" else "left"],
                2 if kind == "double_click" else 1,
            )
        return {"px": start[0], "py": start[1]}

    def _keyboard_init(self):
        if self._keyboard is None:
            from pynput import keyboard

            self._keyboard = keyboard.Controller()
            self._key_codes = {k: getattr(keyboard.Key, k) for k in _SPECIAL}

    def _up(self, keys):
        failed = False
        for k in reversed(list(self._deadlines)):
            if k in keys:
                try:
                    self._keyboard.release(self._key_codes.get(k, k))
                    del self._deadlines[k]
                except Exception:
                    failed = True
        if failed:
            raise RuntimeError("部分按键未能释放")

    def tick(self):
        now = self._clock()
        self._up({k for k, deadline in self._deadlines.items() if deadline <= now})

    def release(self):
        self._up(set(self._deadlines))

    def close(self):
        try:
            self.release()
        finally:
            if self._screen is not None:
                self._screen.close()
                self._screen = None

    def _press(self, keys, seconds):
        self._keyboard_init()
        self._check_running()
        if self.focused:
            self.release()
            raise Rejected("overlay_focused")
        until = self._clock() + seconds
        for k in keys:
            if k not in self._deadlines:
                self._deadlines[k] = until
                self._keyboard.press(self._key_codes.get(k, k))
            else:
                self._deadlines[k] = max(self._deadlines[k], until)

    def _chord(self, keys):
        # Modifier shortcuts are atomic; no Ctrl/Alt/Cmd survives the action.
        if sys.platform != "darwin" and "cmd" in keys:
            raise Rejected("protected_shortcut")
        if len(set(keys) - _MODS) != 1:
            raise Rejected("invalid_shortcut")
        combined = set(keys) | set(self._deadlines)
        for unsafe in (
            {"cmd", "q"},
            {"cmd", "delete"},
            {"cmd", "alt", "esc"},
            {"ctrl", "alt", "delete"},
            {"shift", "delete"},
            {"ctrl", "shift", "q"},
            {"cmd", "shift", "q"},
        ):
            if unsafe <= combined:
                raise Rejected("protected_shortcut")
        self.release()
        try:
            self._press(keys, 0.08)
        finally:
            self.release()

    def _key(self, kind, action):
        spec = action.get("keys", action.get("key"))
        if kind == "key_up" and (not spec or spec == "all"):
            self.release()
            return
        names = _keys(spec)
        if kind == "key_up":
            self._up(set(names))
            return
        if set(names) & {"ctrl", "cmd", "alt"}:
            if kind != "hotkey":
                raise Rejected("use_hotkey_for_modifiers")
            self._chord(names)
            return
        if {"shift", "delete"} <= (set(names) | set(self._deadlines)):
            raise Rejected("protected_shortcut")
        default = {"key_down": 3000, "key_hold": 350, "hotkey": 80}[kind]
        duration = min(3000, max(50, _number(action.get("duration_ms", default), 0, 60000)))
        self._press(names, duration / 1000)

    def _type(self, text):
        if not isinstance(text, str) or not text or len(text) > 4000 or "\0" in text:
            raise Rejected("invalid_text")
        import pyperclip

        self.release()
        previous = pyperclip.paste()
        try:
            pyperclip.copy(text)
            if self.focused:
                raise Rejected("overlay_focused")
            self._chord(["cmd" if sys.platform == "darwin" else "ctrl", "v"])
            time.sleep(0.12)
        finally:
            if pyperclip.paste() == text:
                pyperclip.copy(previous)

    def execute(self, action: dict) -> dict:
        kind = action.get("action") if isinstance(action, dict) else None
        before = set(self._deadlines)
        details = {}
        try:
            self.tick()
            if not isinstance(kind, str):
                raise Rejected("unsupported_action")
            if kind != "key_up":
                self._check_running()
            if self.focused and kind not in _POINTER | {"key_up", "wait"}:
                raise Rejected("overlay_focused")
            if kind in _POINTER:
                details = self._pointer(kind, action)
            elif kind in _KEYBOARD:
                self._key(kind, action)
            elif kind == "type":
                self._type(action.get("text"))
            elif kind != "wait":
                raise Rejected("unsupported_action")
        except Rejected as error:
            return dict(ok=False, error=str(error), held_keys=self.held_keys)
        except Exception as error:
            try:
                self.release()
            except Exception:
                pass
            return dict(ok=False, error=type(error).__name__, held_keys=self.held_keys)
        current = set(self._deadlines)
        now = self._clock()
        return dict(
            ok=True,
            action=kind,
            held_keys=self.held_keys,
            pressed=sorted(current - before),
            released=sorted(before - current),
            remaining_ms={k: max(0, round((t - now) * 1000)) for k, t in self._deadlines.items()},
            **details,
        )
